"""One transcript shape, two writers.

`app/routers/messages.py` (the chat path) and `app/run_recorder.py` (every
background run) both persist the same harness events as session messages. The
shapes used to be built inline in the router, so the recorder would have had to
carry a second private copy — and a second private definition of "what a tool
result row looks like" is how the two would come to disagree about the same
turn while both looking correct.

These tests pin the property that makes the split safe: fed the same events,
both writers produce identical entries.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import transcript_entries as te
from app import turn_usage


# ── Shapes ─────────────────────────────────────────────────────────────

def test_a_tool_call_omits_an_empty_summary_rather_than_storing_one():
    # Every session on disk predates the field and must read the same way.
    assert "summary" not in te.build_tool_call("c1", "Bash", "{}")
    assert te.build_tool_call("c1", "Bash", "{}", "Checking disk")["summary"] \
        == "Checking disk"


def test_a_tool_result_omits_is_error_when_the_writer_does_not_know():
    # The eager path has the event and passes it; the two paths that
    # reconstruct from the call log do not, and inventing False there would
    # turn "we never saw the result" into "the result was fine".
    reconstructed = te.build_tool_result_entry("c1", "out", timestamp="T")
    assert "is_error" not in reconstructed["stats"]
    observed = te.build_tool_result_entry("c1", "out", timestamp="T",
                                          is_error=False)
    assert observed["stats"]["is_error"] is False


def test_a_thinking_entry_keeps_its_content_empty_and_its_role_distinct():
    entry = te.build_thinking_entry("turn1", "thought", 1200, 0, 3, "T")
    assert entry["role"] == "thinking"
    assert entry["content"] == []
    assert entry["reasoning"] == "thought"


def test_an_assistant_entry_drops_a_user_source_and_keeps_any_other():
    assert "source" not in te.build_assistant_text_entry(
        "hi", timestamp="T", source="user")
    assert te.build_assistant_text_entry(
        "hi", timestamp="T", source="ambient")["source"] == "ambient"


def test_a_long_tool_result_is_truncated_with_a_marker():
    out = te.truncate_tool_result("x" * 5000)
    assert len(out) == te.TOOL_RESULT_MAX_CHARS + len("...(truncated)")
    assert out.endswith("...(truncated)")
    assert te.truncate_tool_result("short") == "short"


# ── D1: a long result is a pointer, not a 2 KB cut ─────────────────────

SID = "20260910_120000_test_aaaa"


@pytest.fixture
def spill_dir(tmp_path, monkeypatch):
    """Point the spill module at a scratch sessions dir; return the session's
    `<sid>.tool-results/` directory there."""
    monkeypatch.setattr("app.harness.tool_result_spill.SESSIONS_DIR", tmp_path)
    return tmp_path / f"{SID}.tool-results"


def _body(n: int) -> str:
    return "".join(f"line {i:05d} of the file\n" for i in range(n))


def test_a_result_over_the_cap_is_spilled_and_the_row_points_at_the_file(spill_dir):
    from app.harness.tool_result_spill import PERSISTED_OUTPUT_TAG
    full = _body(800)                      # ~18 kB: over 2k, under the 50k live spill
    out = te.shape_tool_result_for_transcript(
        full, call_id="c1", session_id=SID, tool_name="Read")
    assert out.startswith(PERSISTED_OUTPUT_TAG)
    path = spill_dir / "c1.txt"
    assert path.read_text() == full, "the file must hold the whole result"
    assert f"Full output saved to: {path}" in out
    assert "Read the full file with the Read tool" in out
    # The row names the file, and `result_chars` measures the pointer.
    row = te.build_tool_result_entry("c1", out, timestamp="T")
    assert row["stats"]["persisted_path"] == str(path)
    assert row["stats"]["result_chars"] == len(out) < len(full)
    assert len(out) < te.TOOL_RESULT_MAX_CHARS + 600


def test_a_result_under_the_cap_is_stored_verbatim(spill_dir):
    short = "x" * te.TOOL_RESULT_MAX_CHARS
    assert te.shape_tool_result_for_transcript(
        short, call_id="c1", session_id=SID) == short
    assert not spill_dir.exists(), "nothing to point at, so nothing written"
    assert "persisted_path" not in te.build_tool_result_entry(
        "c1", short, timestamp="T")["stats"]


def test_an_already_spilled_block_is_stored_whole_not_cut_at_2k(spill_dir):
    from app.harness.tool_result_spill import maybe_spill
    block = maybe_spill("y" * 60_000, tool_name="Grep", tool_use_id="c1",
                        session_id=SID)
    assert len(block) > te.TOOL_RESULT_MAX_CHARS + 14   # the old cut would bite
    out = te.shape_tool_result_for_transcript(
        block, call_id="c1", session_id=SID, tool_name="Grep")
    assert out == block
    assert out.rstrip().endswith("</persisted-output>")
    assert te.persisted_path_of(out) == str(spill_dir / "c1.txt")


def test_one_fetched_page_gets_one_recovery_text_at_both_spill_sizes(spill_dir):
    """The recovery sentence comes from the producing tool at BOTH spill
    sites, so the turn and the record cannot tell a fetch opposite stories.

    Two sizes, one defect: the loop spills a result over 50k in front of the
    model (`app/harness/loop.py`, `SPILL_THRESHOLD_CHARS`) and this module
    spills anything over 2k into the row that later history is rebuilt from
    (`TOOL_RESULT_MAX_CHARS` above). Each passes the tool name it was handed —
    `evt["name"]` from the harness event, by `app/routers/messages.py` and
    `app/run_recorder.py` — so one call of one tool must close with one
    sentence. #2067 is the case where it did not: the sentence was chosen from
    the deny list alone, so both sites offered a graph/grep re-run that
    `http_fetch` has no argument for.
    """
    from app.harness.tool_result_spill import (
        PERSISTED_OUTPUT_CLOSING_TAG,
        SPILL_THRESHOLD_CHARS,
        maybe_spill,
        recovery_notice,
    )
    denied = ["Read", "Bash"]
    fetch = "mcp__lloyd-mcp__http_fetch"
    page = _body(4_000)                       # ~84 kB: over the live 50k spill
    assert len(page) > SPILL_THRESHOLD_CHARS

    live = maybe_spill(page, tool_name=fetch, tool_use_id="c_live",
                       session_id=SID, disallowed_tools=denied)
    row_text = te.shape_tool_result_for_transcript(
        page, call_id="c_row", session_id=SID, tool_name=fetch,
        disallowed_tools=denied)

    for label, text, cid in (("the live-turn block", live, "c_live"),
                             ("the 2k row", row_text, "c_row")):
        assert text.endswith(
            recovery_notice(denied, tool_name=fetch,
                            saved_path=str(spill_dir / f"{cid}.txt"))
            + PERSISTED_OUTPUT_CLOSING_TAG
        ), f"{label} did not close with the recovery this tool actually has"
        assert "narrower query" not in text

    def _recovery(text: str, cid: str) -> str:
        return text.split("\n...\n", 1)[1].replace(
            str(spill_dir / f"{cid}.txt"), "<saved path>")
    assert _recovery(live, "c_live") == _recovery(row_text, "c_row"), (
        "the two spill sites told one fetch result two different recoveries")

    # And the row that receives the live block keeps it whole, recovery and
    # all — the other way the two sites could disagree about one result.
    assert te.shape_tool_result_for_transcript(
        live, call_id="c_live", session_id=SID, tool_name=fetch,
        disallowed_tools=denied) == live


def test_a_failed_spill_falls_back_to_the_old_truncation(tmp_path, monkeypatch):
    # A sessions "dir" that is a file: mkdir under it fails, maybe_spill
    # hands the original back, and the row gets the old cut — never 18 kB.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setattr("app.harness.tool_result_spill.SESSIONS_DIR", blocker)
    full = _body(800)
    out = te.shape_tool_result_for_transcript(full, call_id="c1", session_id=SID)
    assert out == te.truncate_tool_result(full)
    assert "persisted_path" not in te.build_tool_result_entry(
        "c1", out, timestamp="T")["stats"]


def test_the_switch_off_and_no_session_both_mean_the_old_cut(spill_dir, monkeypatch):
    full = _body(800)
    assert te.shape_tool_result_for_transcript(
        full, call_id="c1", session_id="") == te.truncate_tool_result(full)
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "compaction", {
        **(CONFIG.get("compaction") or {}),
        "transcript_spill": {"enabled": False}})
    assert te.shape_tool_result_for_transcript(
        full, call_id="c1", session_id=SID) == te.truncate_tool_result(full)
    assert not spill_dir.exists()


def test_the_vault_excerpt_of_a_pointer_is_its_preview_not_its_path(spill_dir):
    out = te.shape_tool_result_for_transcript(
        _body(800), call_id="c1", session_id=SID)
    excerpt = te.tool_result_preview(out)
    assert excerpt.startswith("[full result on disk] line 00000 of the file")
    assert str(spill_dir) not in excerpt[:300]
    assert te.tool_result_preview("plain") == "plain"


def test_deleting_a_session_removes_its_spill_dir(spill_dir, tmp_path, monkeypatch):
    import app.routers.sessions as sess_mod
    monkeypatch.setattr(sess_mod, "SESSIONS_DIR", tmp_path)
    (tmp_path / f"{SID}.json").write_text('{"messages": []}')
    te.shape_tool_result_for_transcript(_body(800), call_id="c1", session_id=SID)
    assert spill_dir.is_dir()
    body = json.loads(asyncio.run(sess_mod.delete_session(SID)).body)
    assert body["deleted"] is True and body["spills_removed"] is True
    assert not spill_dir.exists()
    # A name that is not a plain file name never reaches rmtree.
    body = json.loads(asyncio.run(sess_mod.delete_session("..")).body)
    assert body["spills_removed"] is False


# ── The two writers agree ──────────────────────────────────────────────

def _events():
    """One iteration: think, call a tool, get a result, answer."""
    return [
        {"type": "system", "session_id": "s", "model": "primary"},
        {"type": "thinking_delta", "text": "let me look"},
        {"type": "thinking_done", "text": "let me look", "duration_ms": 900},
        {"type": "tool_call", "call_id": "c1", "name": "Bash",
         "args_json": '{"command": "ls"}', "summary": "Listing files"},
        {"type": "assistant_message", "text": "", "iteration": 1,
         "tool_calls": [{"call_id": "c1"}],
         "usage": {"input_tokens": 10, "output_tokens": 4},
         "duration_ms": 120},
        # `raw_chars` deliberately differs from the length of `content`: a
        # writer that dropped it and recomputed from the content would still
        # agree with the other one, so agreeing would prove nothing (#1052).
        {"type": "tool_result", "call_id": "c1", "name": "Bash",
         "content": "a\nb", "is_error": False, "raw_chars": 81_234},
        # D1: a second call whose 10k result both writers must turn into the
        # same pointer at the same file.
        {"type": "tool_call", "call_id": "c2", "name": "Read",
         "args_json": '{"file_path": "/f.py"}', "summary": "Reading f.py"},
        {"type": "tool_result", "call_id": "c2", "name": "Read",
         "content": "z\n" * 5_000, "is_error": False, "raw_chars": 10_000},
        # A discarded attempt (X2): both writers must take it back off the
        # final answer, or the row reads "ThreeTwo files.".
        {"type": "thinking_delta", "text": "hmm"},
        {"type": "text_delta", "text": "Three"},
        {"type": "iteration_retry", "reason": "stream_stalled", "attempt": 1,
         "discarded_text_chars": 5, "discarded_thinking_chars": 3},
        {"type": "text_delta", "text": "Two files."},
        {"type": "result", "stop_reason": "stop", "num_turns": 2,
         "duration_ms": 400, "response_text": "Two files.",
         "usage": {"input_tokens": 20, "output_tokens": 6}},
    ]


def _normalise(entries: list[dict]) -> list[dict]:
    """Strip what is legitimately per-run: wall-clock stamps, uuid ids and the
    per-iteration timings. What is left is the shape under test."""
    out = []
    for e in entries:
        e = json.loads(json.dumps(e))
        e.pop("timestamp", None)
        if not str(e.get("id", "")).startswith(("msg_", "think_")):
            e.pop("id", None)
        stats = e.get("stats")
        if isinstance(stats, dict):
            stats.pop("duration_ms", None)
        out.append(e)
    return out


def _chat_entries(events: list[dict]) -> list[dict]:
    """What `messages.py` writes, calling the same builders it calls inline."""
    written: list[dict] = []
    text = ""
    thinking = ""
    thinking_ms = 0
    thinking_seq = 0
    iteration_stats: dict = {}
    calls: list[dict] = []
    persisted: set[str] = set()
    for evt in events:
        t = evt["type"]
        if t == "text_delta":
            text += evt["text"]
        elif t == "thinking_delta":
            thinking += evt["text"]
        elif t == "iteration_retry":
            from app.harness.events import trim_discarded
            text, thinking = trim_discarded(text, thinking, evt)
        elif t == "thinking_done":
            thinking, thinking_ms = evt["text"], int(evt["duration_ms"])
            written.append(te.build_thinking_entry(
                "turn1", thinking, thinking_ms, thinking_seq, 1, "T"))
            thinking_seq += 1
            thinking, thinking_ms = "", 0
        elif t == "assistant_message":
            usage = evt["usage"]
            iteration_stats = {
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "cache_read": 0, "cache_create": 0,
                "duration_ms": evt["duration_ms"],
                "iteration": evt["iteration"], "model": "primary",
            }
            if evt.get("tool_calls") and text.strip():
                written.append(te.build_assistant_text_entry(
                    text, timestamp="T", stats=dict(iteration_stats), turn_id="turn1"))
                text = ""
        elif t == "tool_call":
            calls.append(te.build_tool_call(
                evt["call_id"], evt["name"], evt["args_json"], evt["summary"]))
        elif t == "tool_result":
            # The chat half of the parity claim goes through the router's own
            # `_tool_pair`, not a hand-copy of it: a field one writer starts
            # emitting and the other does not fails here, which is the drift
            # this file exists to catch. The router's reconstruct-from-log
            # branch is the `evt=None` call below, in the error path.
            from app.routers.messages import _tool_pair
            result = te.shape_tool_result_for_transcript(
                evt["content"], call_id=evt["call_id"], session_id=SID,
                tool_name=evt["name"])
            tc = next(c for c in calls if c["call_id"] == evt["call_id"])
            persisted.add(evt["call_id"])
            written.extend(_tool_pair(tc, result_str=result, timestamp="T",
                                      iteration_stats=iteration_stats,
                                      evt=evt, turn_id="turn1"))
        elif t == "result":
            usage = evt["usage"]
            # The same mapper `messages.py` applies inline (#859), so this
            # mirror cannot drift from the writer it mirrors again: the turn
            # row now carries the summed pair alongside the peak pair, and
            # hand-copying the key list is how it would have missed it.
            usage_row = turn_usage.turn_usage_row(usage)
            stats = {
                "input_tokens": usage_row["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "cache_read": usage_row["cache_read"], "cache_create": 0,
                "prompt_tokens_sum": usage_row["prompt_tokens_sum"],
                "cache_read_sum": usage_row["cache_read_sum"],
                "duration_ms": evt["duration_ms"],
                "num_turns": evt["num_turns"], "model": "primary",
                # Prefix-miss accounting (app/prefix_miss.py): one
                # iteration counts nothing, so the turn measures zero.
                "reprefill_tokens": 0, "prefix_misses": 0,
            }
            written.append(te.build_assistant_text_entry(
                text, timestamp="T", stats=stats, source="background", turn_id="turn1"))
    return written


@pytest.fixture
def recorder_sessions(tmp_path, monkeypatch):
    """Point the recorder's session store at a scratch directory."""
    import app.sessions_io as sio
    monkeypatch.setattr(sio, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr("app.harness.tool_result_spill.SESSIONS_DIR", tmp_path)
    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", tmp_path / "events")
    monkeypatch.setattr("app.event_log.BLOBS_DIR", tmp_path / "events" / "blobs")
    return tmp_path


def _recorder_entries(events, sessions_dir) -> list[dict]:
    from app.run_recorder import record_events
    from app.sessions_io import create_session

    async def _feed():
        for evt in events:
            yield evt

    create_session("20260910_120000_test_aaaa", platform="autonomy",
                   model="primary", title="t", source="autonomy")

    async def _drive():
        async for _ in record_events(
                _feed(), session_id="20260910_120000_test_aaaa",
                turn_id="turn1", model="primary", source="background"):
            pass

    asyncio.run(_drive())
    data = json.loads((sessions_dir / "20260910_120000_test_aaaa.json").read_text())
    return data["messages"]


def test_both_writers_produce_identical_entries(recorder_sessions):
    """The property the split rests on. If this fails, the chat transcript and
    the background transcript have started describing the same turn
    differently — which is the whole failure mode `transcript_entries.py`
    exists to make impossible."""
    events = _events()
    recorded = _recorder_entries(events, recorder_sessions)
    chat = _chat_entries(events)
    assert _normalise(recorded) == _normalise(chat)
    # X3: every row the turn wrote names it, the tool pair included.
    assert all(e.get("turn_id") == "turn1"
               or e.get("thinking", {}).get("turn_id") == "turn1"
               for e in recorded), recorded
    assert recorded[-1]["content"][0]["text"] == "Two files."
    # D1: the 10k result is a pointer on both sides, at the one file.
    pointer = next(e for e in recorded if e.get("tool_call_id") == "c2")
    path = recorder_sessions / "20260910_120000_test_aaaa.tool-results" / "c2.txt"
    assert pointer["stats"]["persisted_path"] == str(path)
    assert path.read_text() == "z\n" * 5_000


def test_rows_carry_the_turn_that_wrote_them_and_omit_it_when_unknown():
    """X3. A reader grouping a turn's rows reads the id off the row instead of
    inferring the boundary from roles. A writer with no turn id writes exactly
    what it wrote before, so every session on disk reads the same."""
    tc = te.build_tool_call("c1", "Bash", "{}")
    assert te.build_tool_call_entry(tc, timestamp="T", turn_id="t9")["turn_id"] == "t9"
    assert te.build_tool_result_entry("c1", "out", timestamp="T",
                                      turn_id="t9")["turn_id"] == "t9"
    assert te.build_user_entry("hi", timestamp="T", turn_id="t9")["turn_id"] == "t9"
    assert "turn_id" not in te.build_tool_call_entry(tc, timestamp="T")
    assert "turn_id" not in te.build_tool_result_entry("c1", "out", timestamp="T")
    assert "turn_id" not in te.build_user_entry("hi", timestamp="T")

    from app.routers.messages import _tool_pair
    pair = _tool_pair(tc, result_str="out", timestamp="T", iteration_stats={},
                      turn_id="t9")
    assert [r["turn_id"] for r in pair] == ["t9", "t9"]
    assert all("turn_id" not in r for r in _tool_pair(
        tc, result_str="out", timestamp="T", iteration_stats={}))


def test_an_assistant_entry_names_the_turn_that_wrote_it():
    """A turn persists one text row per segment between tool calls. The voice
    worker speaks a turn as it streams and must recognise every one of those
    rows afterwards, or the poller that covers typed turns says the reply a
    second time. An empty turn id stays off the row, so a caller with none
    writes exactly what it wrote before."""
    named = te.build_assistant_text_entry("hi", timestamp="T", turn_id="abc123")
    assert named["turn_id"] == "abc123"
    assert "turn_id" not in te.build_assistant_text_entry("hi", timestamp="T")


# ── #4822: the aggregator credential never reaches the record ──────────
#
# #4634 put the credential on the OUTBOUND argument path. The measured fan-out
# is the other direction: over the 29,563 files in the session store on
# 2026-12-03, 26 occurrences of the value sat in 9 plaintext session JSONs, 17
# of them in `role:"tool"` results — a `Read` of the token file, an echoed
# `token_env` dict, the body of a deleted scratch file, one header ValueError —
# and `outbound_content.DIRECTIONS` is `("out",)`, whose own scope section says
# the scanner "never sees a tool result". So the inbound half has to be closed
# where the result is written down, which is this module.
#
# What is pinned: the value becomes a fixed placeholder in the row AND in the
# spill file the same step writes; a credential-free result is byte-identical;
# the read is the client form that never mints; and a near-miss (the header
# name, the documented shell substitution, another box's token, the value's own
# hash) is left exactly as it came back.

#: 43 base64url characters — the minting form — and NOT the value on this box.
FAKE_TOKEN = "Zq8Lm2TvXy4Nc6RhJk0PdSfAgBiDwEuOiCnMbVsKxY1"


@pytest.fixture
def credential_on_file(monkeypatch):
    """Stand in for the credential on file at `agent_mcp.aggregator_auth.read_token`,
    the one read the mask is allowed to make.

    Patched at that module attribute rather than at the file, because
    `read_token_for_scan` imports it lazily per call — which is what lets a
    monkeypatch reach it and is also what makes the read per-result, never
    cached. It answers the client form only: called with `publish=True` it
    raises, because a mask that minted would create the secret it exists to
    keep out of the record. `calls` is the list of `publish` arguments it
    received, so a mint fails the asserting test rather than writing a file.
    """
    calls: list[bool] = []

    def fake_read(publish: bool = True, **kw):
        calls.append(publish)
        assert publish is False, (
            "the transcript mask asked read_token for publish=True — that mints "
            "and writes a credential the client has no authority to create")
        return FAKE_TOKEN

    monkeypatch.setattr("agent_mcp.aggregator_auth.read_token", fake_read)
    return calls


def test_a_result_carrying_the_credential_is_recorded_with_a_placeholder(spill_dir,
                                                                       credential_on_file):
    """Clause 1: masked in the row, and nowhere in raw form."""
    body = ('HTTP 200\n{"headers": {"X-Lloyd-Aggregator-Token": '
            f'"{FAKE_TOKEN}"}}\n')
    out = te.shape_tool_result_for_transcript(
        body, call_id="c1", session_id=SID, tool_name="Bash")
    assert FAKE_TOKEN not in out
    assert te.CREDENTIAL_MASK in out
    assert '"X-Lloyd-Aggregator-Token"' in out, (
        "only the value is masked; the call's own shape stays readable")
    row = te.build_tool_result_entry("c1", out, timestamp="T")
    assert FAKE_TOKEN not in json.dumps(row)
    assert not spill_dir.exists(), "a short result must not be spilled to dodge the mask"
    # And the read that made it possible is the client form (clause 4).
    assert credential_on_file, "the mask never read the credential it is masking"
    assert all(p is False for p in credential_on_file)


def test_a_credential_free_result_is_recorded_exactly_as_before(spill_dir,
                                                               credential_on_file):
    """Clause 1's other half, byte for byte: this changes nothing about a
    result that holds no credential — the two shapes this module owns are a
    verbatim short row and a `<persisted-output>` pointer whose file holds the
    whole body."""
    short = "x" * te.TOOL_RESULT_MAX_CHARS
    assert te.shape_tool_result_for_transcript(
        short, call_id="c1", session_id=SID) == short
    full = _body(800)
    out = te.shape_tool_result_for_transcript(
        full, call_id="c2", session_id=SID, tool_name="Read")
    assert (spill_dir / "c2.txt").read_text() == full
    assert out == te.shape_tool_result_for_transcript(
        full, call_id="c2", session_id=SID, tool_name="Read"), \
        "shaping one credential-free body twice was not byte-identical"
    row = te.build_tool_result_entry("c2", out, timestamp="T")
    assert row["stats"]["persisted_path"] == str(spill_dir / "c2.txt")
    assert row["stats"]["result_chars"] == len(out) < len(full)


def test_a_spilled_result_is_masked_before_the_spill_file_is_written(spill_dir,
                                                                    credential_on_file):
    """Clause 2: the row is not the only leak. `maybe_spill` writes the body to
    `<sid>.tool-results/<call_id>.txt` and keeps a pointer inline, so a mask on
    the row alone would leave the value in that file — and the scan that checks
    this fix has to read both, because on 2026-12-03 three sessions carried the
    value in a spill file and not in their `.json` at all."""
    full = (f"token file: {FAKE_TOKEN}\n" + _body(800)
            + f"\nand again {FAKE_TOKEN}\n")
    out = te.shape_tool_result_for_transcript(
        full, call_id="c1", session_id=SID, tool_name="Read")
    path = spill_dir / "c1.txt"
    assert out.startswith("<persisted-output>"), "the body must be over the cap"
    assert te.persisted_path_of(out) == str(path)
    spilled = path.read_text()
    assert FAKE_TOKEN not in spilled, "the spill file still holds the value"
    assert te.CREDENTIAL_MASK in spilled
    assert FAKE_TOKEN not in out, (
        "the preview at the head of the body is where the value sat")
    assert FAKE_TOKEN not in json.dumps(
        te.build_tool_result_entry("c1", out, timestamp="T"))
    assert _body(800) in spilled, "masking must not eat the rest of the result"


def test_the_mask_never_mints_and_an_unreadable_credential_never_fails_the_write(
        spill_dir, tmp_path, monkeypatch):
    """Clause 4's second half, through the real read rather than a fake.

    `read_token(publish=False)` answers `None` for a missing, unreadable or
    invalid file (it swallows `OSError` and then applies its own validity test),
    and `read_token_for_scan` answers `""` for one that raises. Either way the
    mask has nothing to compare, so the result is stored unchanged — the
    failure mode that matters is a broken token file making a tool result
    undurable, which would be a worse outage than the leak this fixes."""
    import agent_mcp.aggregator_auth as auth

    monkeypatch.setenv(auth.TOKEN_ENV, "")
    monkeypatch.setenv(auth.TOKEN_FILE_ENV, str(tmp_path / "absent-token"))
    body = "credential at " + FAKE_TOKEN
    assert te.shape_tool_result_for_transcript(
        body, call_id="c1", session_id=SID) == body
    # The spill path is undisturbed too: it still writes, and what it writes is
    # the body as the tool returned it.
    long_body = _body(800) + FAKE_TOKEN
    out = te.shape_tool_result_for_transcript(
        long_body, call_id="c2", session_id=SID, tool_name="Read")
    assert out.startswith("<persisted-output>")
    assert (spill_dir / "c2.txt").read_text() == long_body
    row = te.build_tool_result_entry(
        "c1", te.shape_tool_result_for_transcript(
            body, call_id="c1", session_id=SID), timestamp="T")
    assert row["content"][0]["text"] == body

    def raiser(**kw):
        raise OSError("token file unreadable")

    monkeypatch.setattr(auth, "read_token", raiser)
    assert te.shape_tool_result_for_transcript(
        body, call_id="c3", session_id=SID) == body
    assert te.aggregator_credential() == ""


def test_the_header_the_substitution_another_box_s_token_and_the_hash_are_left_alone(
        spill_dir, credential_on_file):
    """Clause 5: four things that are about the credential and are not it.

    A shape match here would fire on the documented call idiom
    (`architecture/tools.md`: `X-Lloyd-Aggregator-Token:
    $(cat ~/.local/state/lloyd/aggregator-token)`), on any other 43-character
    base64url run, and on the hash a research result quotes while discussing
    the leak — and would silently rewrite the docs and research results that
    are the reason anyone can still diagnose this. Exact-substring substitution
    on the value is what keeps all four intact."""
    import hashlib

    assert len(FAKE_TOKEN) == 43
    other_box = FAKE_TOKEN[::-1]
    assert len(other_box) == 43 and other_box != FAKE_TOKEN
    digest = hashlib.sha256(FAKE_TOKEN.encode()).hexdigest()
    prose = (
        "The request must carry the header X-Lloyd-Aggregator-Token.\n"
        "curl -H 'X-Lloyd-Aggregator-Token: "
        "$(cat ~/.local/state/lloyd/aggregator-token)' "
        "http://127.0.0.1:8101/mcp\n"
        f"A different box mints {other_box} and this one mints 43 chars too.\n"
        f"The sha256 of the leaked value is {digest}.\n")
    out = te.shape_tool_result_for_transcript(
        prose, call_id="c1", session_id=SID, tool_name="Bash")
    assert out == prose, "a near-miss was rewritten"
    assert te.CREDENTIAL_MASK not in out
    # And the same call on a body that DOES carry the value masks only that:
    # the four above survive beside the placeholder.
    both = prose + f"But here it is: {FAKE_TOKEN}\n"
    masked = te.shape_tool_result_for_transcript(
        both, call_id="c2", session_id=SID, tool_name="Bash")
    assert FAKE_TOKEN not in masked
    assert other_box in masked and digest in masked
    assert "$(cat ~/.local/state/lloyd/aggregator-token)" in masked
