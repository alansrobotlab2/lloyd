"""#5321 — an unparseable model reply was booked as `llm call failed (endpoint down?)`.

`_call_llm_v4` (scripts/memory/classify-relationships-v4.py) had five ways to
hand back `None`. Four of them print a `[llm] …` line to stderr; the fifth,
`return _v2._extract_json(content)`, prints nothing on any path. `classify_edge_v4`
turned ANY of them into the same synthetic `mentions @ 0.1` record with
`verdict_adjustment: call_failed`, and `classify-v4-batch.py` reported every one
of them with the one hard-coded string `llm call failed (endpoint down?)`. So a
reply that arrived complete but carried no parseable JSON object was booked
under a label whose only stated cause is an endpoint outage — and that label is
the trigger `skills/kg-mention-classifier/procedure.md` and SKILL rule 14 act
on: re-classify hours of work, consider quarantining the `call_failed` batch.

Measured on the 2026-12-19 cycle, not inferred: the failing pair took 285 ms
inside a window whose 585 successful calls ran p50 785 ms / p90 1,190 ms /
max 1,610 ms, `_endpoint_alive` answered True in 0.050 s, `/v1/models` returned
200, and the run's merged stdout+stderr held zero `[llm]` lines of any kind. The
only silent route is the parse.

Every test here puts the fake at the HTTP transport (`urllib.request.urlopen`),
so the real `_call_llm_v4`, the real `_extract_json`, the real
`classify_edge_v4` and the real runner `main()` are all on the path under test.
No request leaves the process.
"""
import importlib.util
import json
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLASSIFIER = ROOT / "scripts" / "memory" / "classify-relationships-v4.py"
RUNNER = ROOT / "scripts" / "memory" / "classify-v4-batch.py"

ENDPOINT = "http://stub.invalid/v1/chat/completions"
MODEL = "stub-model"
CTX = "Isaac Lab trains locomotion policies. Unitree RL Lab ships the RL kit."

# A reply that arrived in full and is plain prose: no braces, no code fence, so
# all three of `_extract_json`'s attempts fall through to its bare `return None`.
UNPARSEABLE_REPLY = (
    "I cannot determine the relationship between these two entities "
    "from the text provided."
)
# 300 distinct four-char-plus tokens, ~2,000 chars: the cap has to bite, and
# because every token is unique, an assertion that a late token is absent from
# the log line can actually fail. A periodic string would repeat inside the
# first 200 characters and make that assertion vacuous.
LONG_REPLY = " ".join(f"tok{i:03d}" for i in range(300))
# The first 200 collapsed characters of LONG_REPLY end mid-token: tok027 is the
# last whole token inside the cap, and tok028 survives only as the four-char
# fragment "tok0". Asserting the whole name `tok028` is absent is therefore real
# evidence that the cut happened, not that the fixture was short.
CAP_LAST_TOKEN = "tok027"
CAP_FIRST_DROPPED_TOKEN = "tok028"


class _FakeHttpMessage:
    """The context manager `urlopen` returns, reading a scripted body."""

    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _completion(content, finish_reason="stop") -> bytes:
    """A vLLM `/chat/completions` body carrying `content` verbatim."""
    return json.dumps({
        "id": "cmpl-stub",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": finish_reason,
        }],
    }).encode("utf-8")


class _Transport:
    """The scripted transport's call log, so a test can prove how far it got."""

    def __init__(self):
        self.calls = 0


def _stub_transport(monkeypatch, *responses) -> _Transport:
    """Replace `urllib.request.urlopen` for the real `_call_llm_v4`.

    Each entry is the bytes of a completion body to return, or an exception to
    raise. A call past the scripted end is a test bug, not a silent stub.
    """
    remaining = list(responses)
    transport = _Transport()

    def fake_urlopen(req, *args, **kwargs):
        transport.calls += 1
        assert remaining, "the classifier asked for a reply this test did not script"
        item = remaining.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _FakeHttpMessage(item)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return transport


@pytest.fixture
def mod(tmp_path, monkeypatch):
    """Import the hyphenated v4 classifier by path, with a throwaway kg store.

    The store is configured only because importing the module resolves store
    and alias paths; the alias table stays empty, so nothing here depends on
    the live graph, and `Isaac Lab` / `Unitree RL Lab` resolve to themselves.
    """
    monkeypatch.setenv("LLOYD_KG_DB", str(tmp_path / "kg.sqlite"))
    from app import kg_store
    kg_store.configure(tmp_path / "kg.sqlite")
    name = "classify_v4_failure_reason_under_test"
    spec = importlib.util.spec_from_file_location(name, str(CLASSIFIER))
    m = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, m)
    spec.loader.exec_module(m)
    try:
        yield m
    finally:
        kg_store.reset()


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """The hyphenated batch runner by path — its real `main()` is under test."""
    monkeypatch.setenv("LLOYD_KG_DB", str(tmp_path / "kg.sqlite"))
    from app import kg_store
    kg_store.configure(tmp_path / "kg.sqlite")
    name = "classify_v4_batch_failure_reason_under_test"
    spec = importlib.util.spec_from_file_location(name, str(RUNNER))
    m = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, m)
    spec.loader.exec_module(m)
    # The runner installs SIGTERM/SIGINT handlers on the process; a test
    # process keeps its own.
    monkeypatch.setattr(m, "_install_signal_handlers", lambda: None)
    m._stop.clear()
    try:
        yield m
    finally:
        m._stop.clear()
        kg_store.reset()


def _drive_runner(monkeypatch, mod, tmp_path, *responses):
    """Run the real `main()` over one candidate pair against the fake transport.

    Only the candidate list and the fact-tree read are stubbed: the classifier,
    the JSON parse and the reporting are the real ones, so the cause has to
    travel the whole distance from `_call_llm_v4` to the printed FAIL line.
    Returns (rc, resume-file path).
    """
    edges = [{"source": "Isaac Lab", "target": "Unitree RL Lab",
              "type": "mentions", "provenance": "EXTRACTED"}]
    store = types.SimpleNamespace(edges=types.SimpleNamespace(
        all=lambda: list(edges)))
    monkeypatch.setattr(mod, "_v4", types.SimpleNamespace(
        _kg_store=lambda: store, VOCABULARY=mod._v4.VOCABULARY))
    monkeypatch.setattr(mod, "_load_existing_records", lambda: {})
    monkeypatch.setattr(mod, "_prepare_candidate",
                        lambda edge, prior, max_chars: (edge, CTX, "ctxhash"))
    out = tmp_path / "classified-v4-batch.jsonl"
    monkeypatch.setattr(sys, "argv", [
        "classify-v4-batch.py", "--no-resume", "--concurrency", "1",
        "--endpoint", ENDPOINT, "--model", MODEL, "--timeout", "5",
        "--output", str(out)])
    _stub_transport(monkeypatch, *responses)
    rc = mod.main()
    return rc, out


def _fail_lines(captured) -> list[str]:
    return [ln for ln in captured.err.splitlines() if "FAIL" in ln]


# ---------------------------------------------------------------------------
# Clauses 1 and 2: the cause is named on the record, and the judgement it
# carries is the one the resume rule has pinned since e1f18894a.
# ---------------------------------------------------------------------------

def test_reply_with_no_parseable_json_object_names_cause_unparseable(mod, monkeypatch):
    """A complete reply that is prose names `unparseable`, not a network guess."""
    _stub_transport(monkeypatch, _completion(UNPARSEABLE_REPLY, "stop"))
    result = mod.classify_edge_v4("Isaac Lab", "Unitree RL Lab", CTX,
                                  ENDPOINT, MODEL, 5)
    assert result["call_failure"]["cause"] == "unparseable"


def test_connection_refusal_names_cause_transport(mod, monkeypatch):
    """A refused connection names `transport`, the other half of clause 1."""
    _stub_transport(monkeypatch, urllib.error.URLError(
        ConnectionRefusedError(111, "Connection refused")))
    result = mod.classify_edge_v4("Isaac Lab", "Unitree RL Lab", CTX,
                                  ENDPOINT, MODEL, 5)
    assert result["call_failure"]["cause"] == "transport"


def test_failure_record_keeps_the_judgement_shape_and_carries_the_cause_beside_it(
        mod, monkeypatch):
    """The synthetic judgement is untouched; the cause arrives beside it.

    `type: mentions` at `confidence: 0.1` with `verdict_adjustment:
    call_failed` is what the runner's never-persist rule keys on, so clause 2
    requires those four values to stay exactly as they were and the cause to be
    additional information rather than a replacement.
    """
    _stub_transport(monkeypatch, _completion(UNPARSEABLE_REPLY, "stop"))
    result = mod.classify_edge_v4("Isaac Lab", "Unitree RL Lab", CTX,
                                  ENDPOINT, MODEL, 5)
    assert result["type"] == "mentions"
    assert result["confidence"] == 0.1
    assert result["verdict_adjustment"] == "call_failed"
    assert result["reason"] == "classifier call failed"
    assert result["direction_check"] is None
    assert result["quote_verified"] is False
    assert result["call_failure"]["cause"] == "unparseable"


def test_a_parseable_reply_still_classifies_and_carries_no_failure(mod, monkeypatch):
    """The happy path is untouched: a JSON reply yields a judgement, no cause."""
    reply = json.dumps({"type": "uses", "confidence": 0.9,
                        "reason": "the snippet has the first entity relying on the second"})
    _stub_transport(monkeypatch, _completion(reply, "stop"))
    result = mod.classify_edge_v4("Isaac Lab", "Unitree RL Lab", "",
                                  ENDPOINT, MODEL, 5)
    assert "call_failure" not in result
    assert result["type"] == "uses"
    # Empty context caps confidence at 0.4 and skips the direction check.
    assert result["confidence"] == 0.4
    assert result["verdict_adjustment"] == "none"


def test_unparseable_direction_check_reply_is_still_swallowed(mod, monkeypatch):
    """The direction-check route keeps today's behaviour, deliberately.

    A `None` from the direction-check call leaves `verdict_adjustment` at its
    default, so an unparseable direction reply is booked as a clean judgement.
    #5321's ask is the `call_failed` label; widening the fix there would change
    which pairs get re-classified, so it stays as it is and is named on the item
    — this test only pins that this round did not move it.
    """
    classifier_reply = json.dumps(
        {"type": "uses", "confidence": 0.9,
         "reason": "the snippet has the first entity relying on the second"})
    transport = _stub_transport(monkeypatch,
                                _completion(classifier_reply, "stop"),
                                _completion(UNPARSEABLE_REPLY, "stop"))
    result = mod.classify_edge_v4("Isaac Lab", "Unitree RL Lab", CTX,
                                  ENDPOINT, MODEL, 5)
    assert transport.calls == 2, "the direction check did not run, so this proves nothing"
    assert "call_failure" not in result
    assert result["direction_check"] is None
    assert result["verdict_adjustment"] == "none"


# ---------------------------------------------------------------------------
# Clauses 3 and 4: the runner's FAIL line names the cause, and no longer
# guesses at an outage.
# ---------------------------------------------------------------------------

def test_unparseable_fail_line_does_not_guess_at_the_endpoint(
        runner, tmp_path, monkeypatch, capsys):
    rc, out = _drive_runner(monkeypatch, runner, tmp_path,
                            _completion(UNPARSEABLE_REPLY, "stop"))
    lines = _fail_lines(capsys.readouterr())
    assert len(lines) == 1, f"expected exactly one FAIL line, got {lines}"
    line = lines[0]
    assert "endpoint down" not in line
    assert "(endpoint down?)" not in line
    assert "cause=unparseable" in line
    assert rc == 1


def test_transport_fail_line_names_the_transport_cause(
        runner, tmp_path, monkeypatch, capsys):
    rc, _ = _drive_runner(
        monkeypatch, runner, tmp_path,
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")))
    lines = _fail_lines(capsys.readouterr())
    assert len(lines) == 1, f"expected exactly one FAIL line, got {lines}"
    line = lines[0]
    assert "endpoint down" not in line
    assert "cause=transport" in line
    assert "Connection refused" in line
    assert rc == 1


def test_unparseable_fail_line_carries_finish_reason_and_a_200_char_excerpt(
        runner, tmp_path, monkeypatch, capsys):
    """The served reply's own evidence is on the line, capped at 200 chars."""
    _drive_runner(monkeypatch, runner, tmp_path,
                  _completion(LONG_REPLY, "length"))
    lines = _fail_lines(capsys.readouterr())
    assert len(lines) == 1, f"expected exactly one FAIL line, got {lines}"
    line = lines[0]
    assert "finish_reason='length'" in line
    excerpt = " ".join(LONG_REPLY.split())[:200]
    assert len(excerpt) == 200, "the fixture must be long enough for the cap to bite"
    assert excerpt in line
    assert CAP_LAST_TOKEN in line
    assert CAP_FIRST_DROPPED_TOKEN not in line
