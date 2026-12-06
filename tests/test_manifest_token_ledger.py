"""#4924: the manifest token ledger must report numbers or refuse the window.

`app/component_manifest.py` has priced a request in BYTES since 2026-09-19 and its
three readers have never converted that into a token figure — `git grep -in
'tool_schema_share|schema_share|tool_definition_token|resend_amplification|crossover_index'
-- '*.py' '*.md'` returned zero on tree `a018562d8`. `scripts/context_cost/token_ledger.py`
is the first thing that derives one, so this file pins the four properties that make
the derived figure worth having:

1. a run over a real window appends ONE row carrying four numeric figures, and a
   window below the 30-turn floor exits non-zero rather than recording that the
   instrument "now exists";
2. every token figure is priced through `/tokenize` with a `tools` key really sent,
   and the estimator (`app/prompt_builder.py:50`, chars/4) is confined to fields
   whose names say they are estimates;
3. each component class reports byte share, token share and a cache-adjusted share
   taken from the session's own persisted `cache_read`/`input_tokens`;
4. amplification counts a digest once per request line WITHIN one session, counting
   a single send as 1, and crossover is the first iteration the message leg passes
   the prefix.

The seams this crosses, and the test across each:

  * **HTTP to the engine's `/tokenize`** — the recorder takes an injected
    `post(url, payload)`; `FakeTokenizer` below is the only thing standing between
    these tests and a live engine, and it records every payload so a missing
    `tools` key in a future edit is a red test, not a silently estimator-derived
    number.
  * **the manifest NDJSON store on disk** — fixtures are real day files under a tmp
    store root; `POLICY.md` and a malformed line are in one fixture because the two
    existing readers (`eval/step_replay_fidelity.py:179`,
    `scripts/maintenance/components_unrecorded_tally.py:71`) skip both, and this
    reader must agree with them about what a line is.
  * **`<session_id>.json` files** — the per-iteration `stats` join, including the
    two shapes that produce a false zero if read wrong: the list is under
    `messages`, not `entries`, and not every `stats` dict has `input_tokens`.
  * **the series file** — every test repoints `--out`/`out=` at tmp, so the live
    `~/lloyd-data/_pipeline/context-cost/token-ledger.jsonl` is never written from a
    test run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "context_cost" / "token_ledger.py"
SOURCE = SCRIPT.read_text(encoding="utf-8")


def _code_only(text: str) -> str:
    """`text` with every docstring deleted, so a mechanical check reads CODE.

    Half of the names this file forbids are named in the script's own prose — it
    cites `prune_store`, `read_manifest`, the qmd 20-34x comment and
    `automod_regression.py` precisely to say it does not use them. Grepping the raw
    text for those names therefore fails on a correct file; grepping the AST-
    stripped text asks the question that was actually meant.
    """
    import ast as _ast

    tree = _ast.parse(text)
    drops = []
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.Module, _ast.FunctionDef, _ast.AsyncFunctionDef,
                             _ast.ClassDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], _ast.Expr)
                    and isinstance(body[0].value, _ast.Constant)
                    and isinstance(body[0].value.value, str)):
                drops.append((body[0].lineno, body[0].end_lineno))
    lines = text.splitlines(keepends=True)
    keep = [True] * (len(lines) + 2)
    for start, end in drops:
        for ln in range(start, end + 1):
            keep[ln - 1] = False
    return "".join(ln for ln, keep_it in zip(lines, keep) if keep_it)


CODE = _code_only(SOURCE)
sys.path.insert(0, str(ROOT))

from app.prompt_builder import prompt_token_estimate  # noqa: E402

_spec = __import__("importlib.util").util.spec_from_file_location(
    "token_ledger", SCRIPT)
tl = __import__("importlib.util").util.module_from_spec(_spec)
_spec.loader.exec_module(tl)

BASE = "http://127.0.0.1:9"  # never dialed: every test injects FakeTokenizer
SOUL_BYTES, MEM_BYTES, SKILL_BYTES = 7_130, 19_007, 11_500
TOOLS_BYTES = 38_000
PREFETCH_BYTES = 26_514
SYSTEM_BYTES = 44_383


class FakeTokenizer:
    """Deterministic stand-in for `POST {base}/tokenize`, with the payloads kept.

    The served endpoint answers `{"count": N}`; this answers with a chars/4 reading
    of the posted payload, which is deliberately monotone in payload size so the
    probe's three points differ in the order the calibration expects. The point of
    recording payloads is clause 2: `count_no_tools_calls()` proves the no-tools
    probe happened exactly once and that the two priced probes sent a `tools`
    array.
    """

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def __call__(self, url: str, payload: dict) -> dict:
        self.payloads.append({"url": url, "payload": payload})
        chars = len(tl.canonical_json(payload.get("messages")))
        if payload.get("tools") is not None:
            chars += len(tl.canonical_json(payload["tools"]))
        return {"count": int(chars // 4)}

    def count_no_tools_calls(self) -> int:
        return sum(1 for p in self.payloads if "tools" not in p["payload"])

    def count_with_tools_calls(self) -> int:
        return sum(1 for p in self.payloads if "tools" in p["payload"])


def _message(index: int, role: str, sha: str, size: int) -> dict:
    """One `messages[]` entry in the shape the store really writes."""
    return {"index": index, "role": role, "bytes": size, "sha256": f"sha256:{sha}"}


def _line(source: str, session_id: str, iteration: int, *,
          tool_shas: "tuple[str, ...]" = ("tA",),
          tool_size: int = 900, assistant_size: int = 1_200,
          tools_bytes: int = TOOLS_BYTES,
          prefetch_bytes: "int | None" = PREFETCH_BYTES,
          components: "tuple[tuple[str, int], ...]" = (
              ("SOUL.md", SOUL_BYTES), ("memories", MEM_BYTES),
              ("skills_index", SKILL_BYTES))) -> dict:
    """One manifest line: named components, a tools block, an indexed message list."""
    messages = [_message(0, "system", f"sys-{session_id}", SYSTEM_BYTES)]
    idx = 1
    for sha in tool_shas:
        messages.append(_message(idx, "tool", sha, tool_size))
        idx += 1
    messages.append(_message(idx, "assistant", f"as-{session_id}-{iteration}",
                             assistant_size))
    tools = {"sha256": f"sha256:tools-{session_id}", "bytes": tools_bytes,
             "count": 32,
             "definitions": [{"name": f"tool{i}", "sha256": f"sha256:d{i}",
                              "bytes": tools_bytes // 32} for i in range(32)]}
    prefetch = ({"bytes": prefetch_bytes, "sha256": f"sha256:pf-{session_id}"}
                if prefetch_bytes is not None else {})
    return {"schema": 1, "request_id": f"r-{session_id}-{iteration}",
            "ts": "2026-12-06T07:00:00Z", "session_id": session_id,
            "source": source, "send_site": "app/harness/client.py::stream_chat",
            "iteration": iteration, "base_url": BASE, "model": "primary",
            "provider": "vllm", "chat_template": "qwen", "build_ms": 40,
            "components": [{"name": n, "bytes": b, "sha256": f"sha256:{n}"}
                           for n, b in components],
            "components_captured": True, "tools": tools, "prefetch": prefetch,
            "messages": messages}


def _write_store(root: Path, lines: "list[dict]", *, date: str = "2026-12-06") -> Path:
    """Write a real store the recorder has to stream, with the noise its other
    readers already tolerate: a `POLICY.md` beside the day file and one line that
    is not JSON at all."""
    manifests = root / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    day = manifests / f"{date}.ndjson"
    with day.open("w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")
        fh.write("{not json at all\n")
    (root / "POLICY.md").write_text("confidentiality note\n", encoding="utf-8")
    (manifests / "NOT-A-DAY-FILE.ndjson").write_text(
        json.dumps(_line("ghost", "ghost-session", 1)) + "\n", encoding="utf-8")
    return day


def _write_sessions(root: Path, lines: "list[dict]", *, cache_read: int = 0,
                    input_tokens: "int | None" = 60_000) -> "dict[str, dict]":
    """Write `<session_id>.json` files whose `messages[].stats` carry the join keys.

    `input_tokens=None` leaves a session with NO parsable stats, which must cost the
    join and not invent a number. `stats` dicts without `input_tokens` are written
    too, because 30-of-78 and 12-of-743 on 2026-12-06 means most stats are not
    joinable and a reader that counted message rows would over-count the window.
    """
    root.mkdir(parents=True, exist_ok=True)
    by_session: dict[str, list[dict]] = {}
    for line in lines:
        by_session.setdefault(line["session_id"], []).append(line)
    for sid, rows in by_session.items():
        messages = []
        for row in rows:
            stats: dict = {"iteration": row["iteration"],
                           "cache_read": cache_read,
                           "cache_create": 22_400,
                           "output_tokens": 120,
                           "duration_ms": 900,
                           "model": "primary"}
            if input_tokens is not None:
                stats["input_tokens"] = input_tokens
            messages.append({"role": "assistant", "stats": stats})
            # A stats dict with no `input_tokens` — the shape that makes a
            # message-count denominator wrong.
            messages.append({"role": "tool",
                             "stats": {"iteration": row["iteration"],
                                       "result_chars": 400}})
        (root / f"{sid}.json").write_text(
            json.dumps({"session_id": sid, "messages": messages}), encoding="utf-8")
    return by_session


def _fixture(tmp_path: Path, *, sessions: int = 3, per_session: int = 14,
             sources: "tuple[str, ...]" = ("chat", "autocode"),
             cache_read: int = 0, input_tokens: "int | None" = 60_000):
    """A store + session root big enough to clear the floor (default 42 requests
    over 3 sessions and 2 sources), returned with the paths the recorder needs."""
    lines = []
    for i in range(sessions):
        sid = f"2026120{i}_sess_{i:04d}"
        source = sources[i % len(sources)]
        for it in range(1, per_session + 1):
            # The message leg grows with the iteration, which is what a real
            # session's history does and is the only way a crossover exists.
            lines.append(_line(source, sid, it, tool_shas=(f"t{sid}-{it}",),
                               tool_size=900 + 8_000 * it,
                               assistant_size=1_200 + 2_000 * it))
    store = tmp_path / "store"
    _write_store(store, lines)
    session_root = tmp_path / "sessions"
    _write_sessions(session_root, lines, cache_read=cache_read,
                    input_tokens=input_tokens)
    return lines, store, session_root


def _row(out: Path) -> dict:
    """The one row the recorder appended, read back off disk."""
    text = out.read_text(encoding="utf-8")
    rows = [json.loads(r) for r in text.splitlines() if r.strip()]
    assert len(rows) == 1, f"expected exactly one appended row, got {len(rows)}"
    return rows[0]


def _walk_numbers(node, prefix=""):
    """Every `(dotted key, value)` in the row that is an int or float."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk_numbers(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk_numbers(value, f"{prefix}[{i}]")
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        yield prefix, node


# ── clause 1: the four numbers, or a non-zero refusal ──────────────────────────


def test_the_recorder_appends_one_row_carrying_the_four_figures(tmp_path):
    """Clause 1: a qualifying window produces numeric figures, not a claim."""
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())

    assert code == 0, row.get("error")
    assert out.is_file(), "the artifact is the deliverable, not stdout"
    disk = _row(out)
    assert disk["schema"] == tl._SCHEMA
    assert disk["artifact"] == str(out)
    assert disk["turns"] >= 30, "the acceptance floor is 30 turns"
    assert len(disk["sources"]) >= 2, disk["sources"]
    for key in ("tool_schema_share",):
        assert isinstance(disk[key], float) and disk[key] > 0, disk[key]
    assert isinstance(disk["resend_amplification"]["mean"], float)
    assert disk["resend_amplification"]["p95"] is not None
    assert isinstance(disk["crossover_index"]["mean"], float)
    assert isinstance(disk["residual"]["mean"], float)
    # The row also has to survive a JSON round trip through the file, which is how
    # a reader gets at it; a nan or inf would not.
    assert json.loads(json.dumps(disk)) == disk


def test_a_window_below_the_turn_floor_exits_non_zero_and_writes_no_row(tmp_path):
    """Clause 1, the refusal half: 29 qualifying requests is not a measurement.

    One short of the floor on purpose, and the assertion is both halves of the
    promise — a non-zero code AND no appended row. An artifact that recorded "the
    instrument now exists" over an under-sized window is the failure #4924's
    acceptance names, and the file is the artifact, so a refusal that still wrote
    a line would fail here even with the right exit code.
    """
    # 42 qualifying requests exist; the window is cut to one short of the floor, so
    # the refusal is about the floor and not about a thin store.
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          limit=29, post=FakeTokenizer())

    assert code != 0, "a 29-request window must not be accepted as a measurement"
    assert "29" in row["error"] and str(tl.MIN_TURNS) in row["error"], row["error"]
    assert not out.exists(), "a refused window appended a row anyway"


def test_a_window_from_one_source_alone_is_refused_even_at_the_floor(tmp_path):
    """The second half of the floor: 30 requests from one writer proves nothing.

    The item asks for >= 2 writers; today's store has ten `source` values, so the
    only way to test the bar is to build the single-writer window the live store
    will not hand you.
    """
    lines = [_line("chat", f"20261206_only_{i:04d}", it)
             for i in range(15) for it in (1, 2)]
    store = tmp_path / "store"
    _write_store(store, lines)
    session_root = tmp_path / "sessions"
    _write_sessions(session_root, lines)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          limit=30, post=FakeTokenizer())

    assert code != 0, row
    assert str(tl.MIN_SOURCES) in row["error"], row["error"]
    assert not out.exists()


def test_main_returns_the_refusal_code_and_prints_no_row(tmp_path, capsys):
    """The CLI is what the nightly run uses, so the refusal has to reach a shell."""
    _, store, session_root = _fixture(tmp_path, sessions=1, per_session=5)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code = tl.main(["--store", str(store), "--days", "1",
                    "--session-root", str(session_root), "--out", str(out),
                    "--limit", "5"])

    assert code != 0
    assert "REFUSED" in capsys.readouterr().err
    assert not out.exists()


# ── clause 2: the token route is the served tokenizer, with tools sent ─────────


def test_the_probe_posts_a_tools_key_and_the_row_records_the_measured_delta(tmp_path):
    """Clause 2: `/tokenize` is asked WITH a `tools` array, and the delta is recorded.

    This is the seam the whole artifact rests on. `count_tokens` at
    `eval/run_context_rot_eval.py:771` has never posted a `tools` key, so whether
    the endpoint prices one was measured (fixture: 59 without, 407 with one
    definition, delta 348, measured 2026-12-06 on model `primary`), and the recorder
    must keep doing that at every run. The fake records every payload, so an edit
    that stopped sending `tools` fails HERE rather than quietly turning the schema
    share into an estimate.
    """
    _, store, session_root = _fixture(tmp_path)
    fake = FakeTokenizer()
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=fake)

    assert code == 0, row.get("error")
    assert fake.count_no_tools_calls() == 1, "the baseline of the probe was not asked"
    assert fake.count_with_tools_calls() == 2, (
        "both priced probe points must post a tools array; without them the "
        "schema figure has no served measurement behind it")
    assert all("tools" in p["payload"] and isinstance(p["payload"]["tools"], list)
               and p["payload"]["tools"] for p in fake.payloads
               if "tools" in p["payload"])
    assert all("add_generation_prompt" in p["payload"] and p["payload"]["model"]
               for p in fake.payloads), "the tokenize body the eval harness uses"

    probe = row["token_route"]["fixture_probe"]
    for leg in ("minimal", "padded"):
        assert probe[f"{leg}_tools_delta"] == (probe[f"{leg}_tools_tokens"]
                                               - probe["without_tools_tokens"])
    assert probe["schema_tokens_per_byte"] > 0
    assert probe["fixture_with_minus_without_delta"] == probe["padded_tools_delta"]
    assert probe["probe_calls"] == 3
    assert row["token_route"]["name"] == (
        "vllm POST /tokenize with a tools key sent")
    # Every priced figure is labelled with the route it came from, and none of
    # them claims to be a served count of that request.
    assert row["token_route"]["message_leg"] == tl.ROUTE_CALIBRATED
    assert row["token_route"]["tool_schema_leg"] == tl.ROUTE_CALIBRATED
    for comp in row["components"]:
        assert comp["token_share_method"] in (tl.ROUTE_ALLOCATED, tl.ROUTE_CALIBRATED)


def test_the_estimator_appears_only_under_a_name_that_marks_it_an_estimate(tmp_path):
    """Clause 2, second half: chars/4 is a cross-check and must be named as one.

    Every numeric field whose name mentions tokens is checked against the set of
    chars/4 values the estimator would produce for the classes in this row: a
    figure matching one may live ONLY under `est_tokens_chars_over_4`. That is what
    stops a future edit from promoting the estimator into a `token_share`.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    est_values = {prompt_token_estimate(c["bytes"]) for c in row["components"]}
    est_keys: set[str] = set()
    for dotted, value in _walk_numbers(row):
        key = dotted.split(".")[-1].split("[")[0]
        if key.startswith("est_"):
            est_keys.add(key)
            continue
        if "token" in key and isinstance(value, int) and value in est_values:
            raise AssertionError(
                f"{dotted}={value} is an app.prompt_builder chars/4 figure sitting "
                f"under a name that does not mark it as an estimate")
    assert est_keys == {"est_tokens_chars_over_4"}, est_keys
    for comp in row["components"]:
        assert comp["est_tokens_chars_over_4"] == prompt_token_estimate(comp["bytes"])
        # A share is a fraction; the estimate is a count. If they ever coincide the
        # row has conflated them.
        assert comp["token_share"] < 1.0
        assert comp["est_tokens_chars_over_4"] > 1


# ── clause 3: three shares per class, from the row's own persisted stats ──────


def test_every_component_class_reports_three_shares_and_names_one_decision(tmp_path):
    """Clause 3: byte share, token share, cache-adjusted share, and which decides."""
    _, store, session_root = _fixture(tmp_path, cache_read=15_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    names = [c["name"] for c in row["components"]]
    assert "tools" in names, "the schema block is a component class too"
    assert {"SOUL.md", "memories", "skills_index"} <= set(names)
    for comp in row["components"]:
        for field in ("byte_share", "token_share", "cache_adjusted_token_share"):
            assert isinstance(comp[field], float), (comp["name"], field)
        assert comp["cache_adjusted_token_share"] <= comp["token_share"] + 1e-9
    assert row["decision_variable"] == "cache_adjusted_token_share"
    assert row["decision_variable_why"]
    # The schema row is the priced one: its token share comes from the calibration,
    # not from a byte proportion, so its method is named differently from the
    # text classes'.
    schema_row = next(c for c in row["components"] if c["name"] == "tools")
    assert schema_row["token_share_method"] == tl.ROUTE_CALIBRATED
    text_row = next(c for c in row["components"] if c["name"] == "SOUL.md")
    assert text_row["token_share_method"] == tl.ROUTE_ALLOCATED
    assert row["tool_schema_share"] == pytest.approx(schema_row["token_share"])


def test_the_cache_adjusted_share_uses_persisted_stats_and_never_a_gauge(tmp_path):
    """Clause 3, the provenance half: the adjustment moves only when the ROW moves.

    Same store, same tokenizer answers, two different persisted `cache_read` values.
    The token share must not move and the cache-adjusted share must, in the
    direction the uncached fraction implies. An implementation that asked an engine
    gauge would give the same answer twice — and the third assertion is that this
    file never mentions the gauge module at all.
    """
    warm = tmp_path / "warm"
    cold = tmp_path / "cold"
    for root, cache in ((warm, 54_000), (cold, 0)):
        _, store, session_root = _fixture(root, cache_read=cache)
        code, row = tl.record(store=store, days=1, out=root / "out.jsonl",
                              session_root=session_root, post=FakeTokenizer())
        assert code == 0, row.get("error")
        (root / "row.json").write_text(json.dumps(row), encoding="utf-8")
    warm_row = json.loads((warm / "row.json").read_text())
    cold_row = json.loads((cold / "row.json").read_text())

    assert warm_row["tool_schema_share"] == pytest.approx(cold_row["tool_schema_share"])
    assert (warm_row["cache_adjustment"]["tool_schema_share_uncached"]
            < cold_row["cache_adjustment"]["tool_schema_share_uncached"])
    assert warm_row["cache_adjustment"]["mean_uncached_fraction"] == pytest.approx(
        1 - 54_000 / 60_000)
    assert "from app.vllm_metrics" not in CODE
    assert "import vllm_metrics" not in CODE
    assert "requests.get" not in CODE and "httpx.get" not in CODE, \
        "no ad-hoc gauge read: the only HTTP this file makes is via the poster"
    assert "prefix_cache_hit_rate" in warm_row and warm_row["prefix_cache_hit_rate"] is None
    assert "owed-check" in warm_row["prefix_cache_hit_rate_note"]


def test_a_session_with_no_parsable_stats_is_lost_from_the_window_not_guessed(tmp_path):
    """The join is the cache leg's only source, so no stats must mean no turn.

    `input_tokens=None` writes stats dicts that carry everything EXCEPT
    `input_tokens` — the shape measured on 2026-12-06, where 30 of 78 messages in
    one file were joinable and the rest were not. A recorder that counted message
    rows would report a window this one has to refuse.
    """
    _, store, session_root = _fixture(tmp_path, input_tokens=None)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())

    assert code != 0
    assert row["qualifying_requests"] == 0, row
    assert not out.exists()


# ── clause 4: amplification counts a digest per request line, per session ─────


def _amp_line(session_id: str, shas: tuple[str, ...], iteration: int = 1) -> dict:
    return _line("chat", session_id, iteration, tool_shas=shas, tools_bytes=100,
                 prefetch_bytes=None, components=(("SOUL.md", 100),))


def test_amplification_counts_each_digest_once_per_request_line():
    """Clause 4: three lines carrying one digest is an amplification of 3.

    Hand-built rather than sampled, so the expected mean is arithmetic: session S
    sends digest A on three request lines and digest B on one, so
    mean = (3 + 1) / 2 = 2.0 and p95 = 3.0.
    """
    lines = [_amp_line("S", ("A", "B"), 1), _amp_line("S", ("A",), 2),
             _amp_line("S", ("A",), 3)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(2.0)
    assert out["p95"] == 3.0
    assert out["tool_result_messages"] == 4, "4 tool_result messages were sent"
    assert out["distinct_tool_results"] == 2, "…holding 2 distinct digests"
    assert out["sessions"] == 1


def test_amplification_never_mixes_two_sessions():
    """`within one session_id`, tested by the case that would break it.

    Digest A is sent once in S and once in T. Pooled across sessions it would
    count as 2 — a re-send that never happened — so the expected mean is exactly
    1.0, twice over.
    """
    lines = [_amp_line("S", ("A",), 1), _amp_line("T", ("A",), 1)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(1.0)
    assert out["sessions"] == 2


def test_a_tool_result_sent_once_counts_as_one_not_zero():
    """A singleton is a real send. An all-singleton window means 1.0, not absence.

    The distinction matters because the honest reading of a low-amplification store
    is "tool output is not re-sent", and a `0` would read as "nothing measured"
    instead.
    """
    lines = [_amp_line("S", ("A",), 1), _amp_line("S", ("B",), 2)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(1.0)
    assert out["p95"] == 1.0
    assert out["singleton_counts_as"] == 1
    # Non-tool roles are excluded: the system digest is in every line of a session
    # and counting it would report the session length, not an amplification.
    assert out["tool_result_messages"] == 2


def test_amplification_of_an_empty_window_is_none_not_zero():
    """No tool results at all is a `None` mean with a count of 0.

    `0.0` here would be a claim about re-sending; `None` is the absence, and the
    recorder's own row distinguishes them.
    """
    out = tl.resend_amplification([_amp_line("S", (), 1)])
    assert out["mean"] is None and out["p95"] is None
    assert out["tool_result_messages"] == 0


# ── the crossover index ──────────────────────────────────────────────────────


def _cross_line(session_id: str, iteration: int, *, tool_size: int) -> dict:
    """A line whose message leg grows with `tool_size`, prefix held constant."""
    return _line("chat", session_id, iteration, tool_shas=("t1", "t2"),
                 tool_size=tool_size, tools_bytes=TOOLS_BYTES,
                 prefetch_bytes=PREFETCH_BYTES,
                 components=(("SOUL.md", SOUL_BYTES), ("memories", MEM_BYTES)))


def test_crossover_index_is_the_first_iteration_the_message_leg_passes_prefix():
    """The prefix here is 7,130 + 19,007 + 38,000 + 26,514 = 90,651 bytes.

    Message legs 44,383+900+1,200 = 46,483 (iteration 1) then
    44,383+2*30,000+1,200 = 105,583 (iteration 2): the crossover is iteration 2, and
    the recorder must report the ITERATION, not the row count.
    """
    lines = [_cross_line("S", 1, tool_size=900),
             _cross_line("S", 2, tool_size=30_000),
             _cross_line("S", 3, tool_size=31_000)]
    out = tl.crossover_indices(lines)
    assert out["mean"] == pytest.approx(2.0)
    assert out["sessions"] == 1
    assert out["never_crossed_sessions"] == 0


def test_a_session_that_never_crosses_is_excluded_from_the_mean_and_counted():
    """A short session has no crossover. It must not enter the mean as a 0."""
    lines = [_cross_line("S", 1, tool_size=900), _cross_line("S", 2, tool_size=900)]
    out = tl.crossover_indices(lines)
    assert out["mean"] is None
    assert out["sessions"] == 0
    assert out["never_crossed_sessions"] == 1


def test_the_crossover_prefix_legs_tolerate_an_absent_prefetch():
    """`prefetch` is `null` on some lines and `{}` on others — measured 2026-12-06.

    A prefix sum that assumes the key reads a TypeError, and one that assumes a
    dict reads `{}` as no bytes; both are wrong here, and the line that started
    today's store is the `null` shape.
    """
    for prefetch in (None, {}, {"bytes": 0}, {"bytes": 26_514}):
        line = _line("chat", "S", 1, tools_bytes=1_000, components=(("SOUL.md", 10),))
        line["prefetch"] = prefetch
        sizes = tl.prefix_bytes(line)
        expected = 0 if prefetch in (None, {}, {"bytes": 0}) else 26_514
        assert sizes["prefetch_bytes"] == expected, prefetch
    line = _line("chat", "S", 1, tools_bytes=1_000, prefetch_bytes=None,
                 components=(("SOUL.md", 10),))
    assert line["prefetch"] == {}, "the builder's own null-shaped case is covered above"


def test_p95_is_the_nearest_rank_95th_percentile():
    """Recomputable by hand, which is the reason it is not `statistics.quantiles`."""
    assert tl.p95([]) is None
    assert tl.p95([1.0]) == 1.0
    assert tl.p95([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]) == 10.0
    assert tl.p95([5.0, 1.0, 3.0]) == 5.0


# ── the residual ─────────────────────────────────────────────────────────────


def test_the_residual_is_signed_and_never_clamped_toward_zero(tmp_path):
    """Item step 5: a negative residual is a double count, published as a finding.

    Persisted `input_tokens` is forced to 4x the priced total, so the honest
    residual is about -0.75 and every turn is negative. The assertion is that the
    recorder REPORTS that — a mean below zero and `negative_turns` equal to the turn
    count — instead of taking an absolute value or renormalising to make the gap
    disappear.
    """
    _, store, session_root = _fixture(tmp_path, input_tokens=240_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    res = row["residual"]
    assert res["mean"] < 0, res
    assert res["negative_turns"] == row["turns"], res
    assert res["over_10pct_turns"] == row["turns"]
    assert "double counted" in res["reading"]


def test_a_residual_above_the_publish_fraction_is_counted_not_hidden(tmp_path):
    """The other direction: priced total well above the persisted count."""
    _, store, session_root = _fixture(tmp_path, input_tokens=10_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    res = row["residual"]
    assert res["mean"] > 0
    assert res["publish_fraction"] == tl.RESIDUAL_PUBLISH_FRACTION
    assert res["over_10pct_turns"] == row["turns"]


# ── the store contract its other readers depend on ───────────────────────────


def test_the_store_is_streamed_and_the_shared_reader_contract_is_untouched():
    """Three readers already open this store; this script may not change their one.

    `read_manifest()` (`app/component_manifest.py:1272`) is what
    `eval/step_replay_fidelity.py:179` and
    `scripts/maintenance/components_unrecorded_tally.py:71` go through, so the first
    assertion is that this file never imports or calls it. The rest is the volume
    bound: 114 MB across the retained day files on 2026-12-06, so the store is
    streamed line by line and `read_text()` on it would be the failure.
    """
    assert "read_manifest" not in CODE
    assert ".read_text(" not in CODE.split("path.read_text(")[0], \
        "the store itself is streamed; only a session JSON is read whole"
    assert "store.read_text" not in CODE and "day.read_text" not in CODE
    assert "subprocess" not in CODE and "sqlite3" not in CODE, \
        "read-only over files: no database and no shell out to a reader"


def test_an_undated_file_and_a_malformed_line_are_skipped_like_the_other_readers(tmp_path):
    """`POLICY.md` survives, an undated `.ndjson` is not this store's file, and a
    line that is not JSON is skipped — the three things `read_manifest()` also does,
    so the readers agree on what a line is."""
    store = tmp_path / "store"
    lines = [_line("chat", "S", 1)]
    _write_store(store, lines)

    read = tl.iter_lines(tl.day_files(store, 1))

    assert len(read) == 1, [l.get("request_id") for l in read]
    assert read[0]["session_id"] == "S"
    assert not (store / "manifests" / "NOT-A-DAY-FILE.ndjson").name in [
        p.name for p in tl.day_files(store, 30)]
    assert tl._day_key("POLICY.md") is None
    assert tl._day_key("2026-12-06.ndjson") == "2026-12-06"


def test_day_files_are_newest_first_and_bounded_by_days(tmp_path):
    """`--days 1` must mean today's file, chosen by the NAME's date."""
    store = tmp_path / "store"
    manifests = store / "manifests"
    manifests.mkdir(parents=True)
    for date in ("2026-12-04", "2026-12-06", "2026-12-05"):
        (manifests / f"{date}.ndjson").write_text("", encoding="utf-8")

    names = [p.name for p in tl.day_files(store, 2)]

    assert names == ["2026-12-06.ndjson", "2026-12-05.ndjson"], names


# ── what this instrument deliberately does not say ───────────────────────────


def test_the_row_refuses_to_price_tokens_in_dollars(tmp_path):
    """`app/cost_outlier.py:10`: `cost_usd` is 0.0 on every usage row.

    A dollar figure here would be a number from a column that is always zero, which
    is worse than no number.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    assert row["money"] is None
    assert "cost_usd" in row["money_note"]
    assert not any("usd" in dotted or "dollar" in dotted.lower()
                   for dotted, _ in _walk_numbers(row))
    assert "cost_usd" in row["money_note"]


def test_the_row_does_not_quote_the_qmd_embedding_cache_as_a_prefill_price():
    """`workers/sources/automod_regression.py:242-243` is the qmd daemon's query
    embedding cache, stated so in that file's own comment. It is not a vLLM prefill
    price and a context-cost artifact that quoted it would be comparing an
    embedding lookup to a forward pass."""
    assert "20-34" not in CODE and "34x" not in CODE.lower()
    assert "automod_regression" not in CODE


def test_the_recorder_opens_no_database_and_no_store_writes():
    """Read-only is the item's first sentence, so it is pinned mechanically.

    `app.component_manifest` is imported for `store_root` (where to read) and
    `canonical_json` (the writer's own byte unit, so the calibration's bytes and the
    store's bytes are the same measure). Nothing from it that writes is in scope,
    and the session files are opened read-only.
    """
    for name in ("write_line", "record_request", "prune_store", "maybe_record",
                 "_tools_block"):
        assert name not in CODE, name
    assert "open(path" in SOURCE or "open(p" in SOURCE or ".open(" in SOURCE
    assert 'open(path, encoding="utf-8", errors="replace")' in SOURCE
    assert ".open(\"a\"" in SOURCE, "the only append is the series file itself"


def test_the_probe_arrays_are_measured_in_the_stores_byte_unit(tmp_path):
    """Same claim, run against the real recorder on a tmp store."""
    fake = FakeTokenizer()
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=fake)

    probe = row["token_route"]["fixture_probe"]
    for leg in ("minimal", "padded"):
        posted = next(p["payload"]["tools"] for p in fake.payloads
                      if "tools" in p["payload"]
                      and p["payload"]["tools"][0]["function"]["description"]
                      == probe[f"{leg}_tools_array"][0]["function"]["description"])
        assert probe[f"{leg}_tools_array_bytes"] == len(
            tl.canonical_json(posted).encode("utf-8"))
    assert probe["padded_tools_array_bytes"] > probe["minimal_tools_array_bytes"]
    assert probe["schema_tokens_per_byte"] > 0


def test_the_store_is_never_dialed_for_a_token_count(tmp_path):
    """The seam, from the other side: nothing reaches the network in a test.

    `BASE` is a port nothing listens on, so if any code path built its own client
    instead of using the injected poster, these tests would fail with a connection
    error rather than pass on a fake.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"
    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())
    assert code == 0
    assert row["base_url"] == BASE

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--store", str(store), "--days", "1",
         "--session-root", str(session_root), "--out", str(tmp_path / "cli.jsonl"),
         "--limit", "3"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert result.returncode != 0, (
        "a 3-request window must be refused, and the CLI must not reach for a "
        f"live engine to price it: {result.stdout[-400:]} {result.stderr[-400:]}")
