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


def _read_call(path, call_id: str) -> dict:
    """The call row behind a ``Read`` of ``path``, in the writers' own shape.

    `build_tool_call` is exactly what `app/routers/messages.py` appends to its
    call log and what `app/run_recorder.py` appends to `self.tool_calls`, and
    those two rows are what the shaper is now handed: a result event carries
    content and never arguments, so the row is the only place its `file_path`
    lives. A test that handed the shaper anything else would be testing a shape
    no writer produces.
    """
    return te.build_tool_call(call_id, "Read",
                              json.dumps({"file_path": str(path)}))


def _read_back(pointer: str, *, call_id: str) -> str:
    """Shape the row for the ``Read`` a pointer's own sentence asks for.

    The pointer block says "Read the full file with the Read tool if you need
    more than the preview", so this is the whole loop a turn can run on the
    chat surface: open the file the block names, and hand the answer to the
    same shaper with the same session id and the call row that produced it,
    which is what `app/routers/messages.py` and `app/run_recorder.py` pass. The
    result is the row that later history is rebuilt from, so whatever comes
    back here is what the next turn gets.
    """
    from pathlib import Path
    path = te.persisted_path_of(pointer)
    assert path, "the row must name a file for the recovery to open"
    return te.shape_tool_result_for_transcript(
        Path(path).read_text(), call_id=call_id, session_id=SID,
        tool_name="Read", tool_call=_read_call(path, call_id))


def test_a_reread_of_this_session_s_own_spill_file_is_stored_inline(spill_dir):
    """Following the pointer's instruction returns content, clause 2.

    The failure this pins is the loop the pointer's recovery sentence could not
    escape: this shaper turns a 3,093-char result into a `<persisted-output>`
    row naming `<sid>.tool-results/c1.txt`, and before this change it turned
    the `Read` of exactly that file, at the same session id, into *another*
    pointer naming a second file — so no turn after the one that made the call
    ever saw the content. The arm at the end of this test is that pre-change
    shape, still available to a caller that withholds the call row.

    The witness is session `20261214_204808_ivf469`
    (`~/lloyd-data/sessions/`): rows [7] and [10] of its `messages` begin
    `<persisted-output>` and read "Output too large (3.0 KB, 3,093 chars)" and
    "(27.5 KB, 28,157 chars)" at 2,415 and 2,433 chars of row, while the
    sibling `.tool-results/` dir holds the 3,097- and 28,158-byte files. The
    content reached the model inline in the turn that made the call and never
    again: `TOOL_RESULT_MAX_CHARS` (2,000) re-pointed the re-read, so the row
    the next turn's history is rebuilt from held a preview of a preview.

    A re-read of this session's own spill file is therefore exempt down to
    `SPILL_THRESHOLD_CHARS` (50,000), the same size the live turn keeps inline:
    reading the pointer's file back must not cost more than never having
    spilled it in the first place.
    """
    from app.harness.tool_result_spill import (
        PERSISTED_OUTPUT_TAG, SPILL_THRESHOLD_CHARS,
    )
    body = _body(120)                        # 2,760 chars: over 2k, far under 50k
    assert te.TOOL_RESULT_MAX_CHARS < len(body) <= SPILL_THRESHOLD_CHARS
    pointer = te.shape_tool_result_for_transcript(
        body, call_id="c1", session_id=SID, tool_name="Bash")
    assert pointer.startswith(PERSISTED_OUTPUT_TAG)

    row_text = _read_back(pointer, call_id="c2")
    assert row_text == body, (
        "the re-read must be the file's content, not a preview of it")
    assert not row_text.startswith(PERSISTED_OUTPUT_TAG)
    row = te.build_tool_result_entry("c2", row_text, timestamp="T")
    assert "persisted_path" not in row["stats"], (
        "a row that holds its whole result points at nothing")
    assert sorted(p.name for p in spill_dir.iterdir()) == ["c1.txt"], (
        "the re-read wrote a second spill file, so it was pointed, not stored")

    # The falsifier, same body, same session, same file: with the call row
    # withheld — which is what both writers passed before this change, and what
    # the shaper's documented default does for a caller that did not look — the
    # re-read is still a pointer, and to a *second* file. So the exemption is
    # what returns content above, not the fixture.
    pre_change = te.shape_tool_result_for_transcript(
        body, call_id="c2b", session_id=SID, tool_name="Read")
    assert pre_change.startswith(PERSISTED_OUTPUT_TAG)
    assert te.persisted_path_of(pre_change) == str(spill_dir / "c2b.txt")
    assert (spill_dir / "c2b.txt").read_text() == body


def test_the_2k_guard_still_points_every_other_long_result_at_a_file(spill_dir):
    """Clause 1: the guard that keeps a 250 kB Grep out of the session store.

    The exemption above is a route back to one file, not a raised cap. A long
    result from a tool with no file argument to name — the case the guard
    exists for — still goes to a file and still leaves the row a pointer whose
    `persisted_path` names it, at the two sizes that bracket the exemption: an
    18,400-char sweep sitting inside the 2,001-50,000 band a followed pointer may
    now return inline, and a 253,000-char one over the 50,000-char live spill
    size, which would otherwise sit in every later turn's history.
    """
    from app.harness.tool_result_spill import PERSISTED_OUTPUT_TAG
    for label, size in (("inside the exemption's band", 800),
                        ("over the live spill size", 11_000)):
        full = _body(size)                   # 18,400 and 253,000 chars
        out = te.shape_tool_result_for_transcript(
            full, call_id=f"g{size}", session_id=SID, tool_name="Grep")
        path = spill_dir / f"g{size}.txt"
        assert out.startswith(PERSISTED_OUTPUT_TAG), label
        assert path.read_text() == full, f"{label}: the file must hold it all"
        assert te.persisted_path_of(out) == str(path), label
        assert te.build_tool_result_entry(
            f"g{size}", out, timestamp="T")["stats"]["persisted_path"] == str(path)
        assert len(out) < len(full), label


def test_only_this_session_s_own_spill_dir_is_read_back_inline(spill_dir, tmp_path):
    """Clause 3: the exemption is scoped to one directory, not to `Read`.

    Four arms, each still a pointer, so the exemption cannot widen into
    "any Read under 50k is inline" — which would put every vault note, /tmp
    dump and repo file over 2 KB into the session store and out of the guard's
    reach:

      * a file inside `SESSIONS_DIR` but outside this session's spill dir;
      * a file inside *another* session's spill dir;
      * a file somewhere else entirely (the vault, /tmp, the repo are all this
        arm — a path with no claim on this session);
      * and these same bytes returned by a tool that is not `Read`, which has
        no file argument to scope, so it keeps the guard.
    """
    from app.harness.tool_result_spill import PERSISTED_OUTPUT_TAG
    body = _body(120)                        # 2,760 chars, as above

    in_sessions = tmp_path / "loose-result.txt"
    in_sessions.write_text(body)
    other_session = tmp_path / "20260911_090000_other_bbbb.tool-results"
    other_session.mkdir()
    (other_session / "c1.txt").write_text(body)
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere" / "note.txt"
    elsewhere.parent.mkdir(exist_ok=True)
    elsewhere.write_text(body)

    cases = {"sessions dir, not the spill dir": in_sessions,
             "another session's spill dir": other_session / "c1.txt",
             "no claim on this session": elsewhere}
    for label, path in cases.items():
        out = te.shape_tool_result_for_transcript(
            body, call_id="r", session_id=SID, tool_name="Read",
            tool_call=_read_call(path, "r"))
        assert out.startswith(PERSISTED_OUTPUT_TAG), (
            f"{label}: a Read from here must still be pointed at a file")
        assert te.persisted_path_of(out) == str(spill_dir / "r.txt"), label
    assert (tmp_path / "20260911_090000_other_bbbb.tool-results" / "c1.txt"
            ).read_text() == body, "the other session's file is untouched"

    # Same file, same bytes, a tool that is not `Read`: no exemption. A Bash
    # `cat` of the session's own spill file still gets the guard, because the
    # block that offered `Read` is the only recovery this scopes.
    pointer = te.shape_tool_result_for_transcript(
        body, call_id="c1", session_id=SID, tool_name="Bash")
    own = te.persisted_path_of(pointer)
    out = te.shape_tool_result_for_transcript(
        body, call_id="c2", session_id=SID, tool_name="Bash",
        tool_call=te.build_tool_call("c2", "Bash",
                                     json.dumps({"command": f"cat {own}"})))
    assert out.startswith(PERSISTED_OUTPUT_TAG)


def test_a_call_row_that_cannot_be_placed_keeps_the_pointer(spill_dir):
    """Clause 3's defaults: every odd call row lands on the guard, not on content.

    `read_target_in_own_spill_dir` answers `""` for anything it cannot place
    inside this session's spill directory, and `""` is the miss the shaper falls
    through to a pointer on. Each arm is pinned twice — at the predicate, which
    is where the answer is given, and at the shaper, which is where the answer
    becomes a row — because a predicate that started returning a path here would
    put content in the row without any test above noticing.

    Seven arms: args JSON that is not JSON; args JSON that is a JSON value but
    not an object; no `file_path`; a blank one; a relative path, which the
    `Read` tool itself refuses and which cannot be placed without a cwd; the
    spill directory itself rather than a file in it; and a real path in a real
    spill directory asked about with no session id.
    """
    from app.harness.tool_result_spill import (
        PERSISTED_OUTPUT_TAG, read_target_in_own_spill_dir,
    )
    body = _body(120)                        # 2,760 chars: in the exemption's band
    spill_dir.mkdir(parents=True, exist_ok=True)
    (spill_dir / "c1.txt").write_text(body)
    own = spill_dir / "c1.txt"

    arms = {
        "args JSON that is not JSON": "not json at all",
        "JSON, but not an object": json.dumps(["file_path", str(own)]),
        "no file_path key": json.dumps({"path": str(own)}),
        "blank file_path": json.dumps({"file_path": "   "}),
        "a relative path": json.dumps({"file_path": "c1.txt"}),
        "the spill directory itself": json.dumps({"file_path": str(spill_dir)}),
    }
    for label, args_json in arms.items():
        assert read_target_in_own_spill_dir(args_json, SID) == "", label
        out = te.shape_tool_result_for_transcript(
            body, call_id="r", session_id=SID, tool_name="Read",
            tool_call=te.build_tool_call("r", "Read", args_json))
        assert out.startswith(PERSISTED_OUTPUT_TAG), (
            f"{label}: the guard's default is a pointer, never inline content")
        assert te.persisted_path_of(out) == str(spill_dir / "r.txt"), label
    # The same file, the same predicate, with the session id taken away.
    assert read_target_in_own_spill_dir(
        json.dumps({"file_path": str(own)}), "") == "", (
        "no session means no directory of its own, so no exemption")
    assert read_target_in_own_spill_dir(
        json.dumps({"file_path": str(own)}), SID) == str(own), (
        "the arms above are the difference, not the fixture")


def test_a_reread_over_the_live_spill_size_is_still_a_pointer(spill_dir):
    """Clause 4: the exemption stops at 50,000 chars, the live turn's own cap.

    A file big enough that the loop would have spilled it in front of the model
    is not stored inline in the row either — otherwise the row that every later
    turn's history is rebuilt from could carry 55 kB that the model itself was
    never shown whole. It stays a pointer, and the pointer names a new file
    holding it, which is the behaviour clause 2 exempts only below 50k.
    """
    from app.harness.tool_result_spill import (
        PERSISTED_OUTPUT_TAG, SPILL_THRESHOLD_CHARS, persist_for_compaction,
    )
    body = _body(2_400)                      # 55,200 chars: over the live 50k spill
    assert len(body) > SPILL_THRESHOLD_CHARS
    own = persist_for_compaction(body, tool_use_id="c1", session_id=SID)
    assert own and own.parent == spill_dir

    out = te.shape_tool_result_for_transcript(
        body, call_id="c2", session_id=SID, tool_name="Read",
        tool_call=_read_call(own, "c2"))
    assert out.startswith(PERSISTED_OUTPUT_TAG)
    assert te.persisted_path_of(out) == str(spill_dir / "c2.txt")
    assert (spill_dir / "c2.txt").read_text() == body, (
        "the pointer must name a file that holds the whole result")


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
            # Looked up before the shaping and passed in, because that is what
            # the router does: the shaper decides whether a long result is the
            # `Read` of this session's own spill file, and only the call row
            # carries the `file_path` that answers it (#5218).
            tc = next(c for c in calls if c["call_id"] == evt["call_id"])
            result = te.shape_tool_result_for_transcript(
                evt["content"], call_id=evt["call_id"], session_id=SID,
                tool_name=evt["name"], tool_call=tc)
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


_FOLLOW_UP_BODY = "z\n" * 5_000             # 10,000 chars, as `_events()`'s c2


def _pointer_then_follow_up(own_path) -> list[dict]:
    """The two calls a pointer's own recovery sentence makes a turn run.

    A `Read` of `/f.py` whose 10,000-char answer the transcript guard points at
    `<sid>.tool-results/c2.txt`, then the `Read` of exactly that file the block
    names. One builder because clause 5 is graded against both writers: the
    recorder and the router must be fed byte-identical event streams, or a
    difference in their rows could be a difference in the input.
    """
    return [
        {"type": "system", "session_id": "s", "model": "primary"},
        {"type": "tool_call", "call_id": "c2", "name": "Read",
         "args_json": '{"file_path": "/f.py"}', "summary": "Reading f.py"},
        {"type": "assistant_message", "text": "", "iteration": 1,
         "tool_calls": [{"call_id": "c2"}],
         "usage": {"input_tokens": 10, "output_tokens": 2},
         "duration_ms": 120},
        {"type": "tool_result", "call_id": "c2", "name": "Read",
         "content": _FOLLOW_UP_BODY, "is_error": False, "raw_chars": 10_000},
        {"type": "tool_call", "call_id": "c3", "name": "Read",
         "args_json": json.dumps({"file_path": str(own_path),
                                  "summary": "Following the pointer"}),
         "summary": "Following the pointer"},
        {"type": "assistant_message", "text": "", "iteration": 2,
         "tool_calls": [{"call_id": "c3"}],
         "usage": {"input_tokens": 12, "output_tokens": 2},
         "duration_ms": 130},
        {"type": "tool_result", "call_id": "c3", "name": "Read",
         "content": _FOLLOW_UP_BODY, "is_error": False, "raw_chars": 10_000},
        {"type": "result", "stop_reason": "stop", "num_turns": 2,
         "duration_ms": 100, "response_text": "read it back",
         "usage": {"input_tokens": 20, "output_tokens": 6}},
    ]


def _result_row(entries: list[dict], call_id: str) -> dict:
    return next(e for e in entries if e.get("tool_call_id") == call_id)


def test_following_a_pointer_back_gives_both_writers_the_same_content_row(recorder_sessions):
    """The recovery loop through the two writers, not just through the shaper.

    The exemption lives in `shape_tool_result_for_transcript`, but the argument
    that decides it — the call's `file_path` — is read off the call row by each
    writer separately, in two different modules. This drives both for one
    two-call sequence. The background half goes through the real
    `app.run_recorder.record_events`; the chat half through the router's own
    `_tool_pair` and the same lookup its `tool_result` branch performs. The
    router's own branch, executing inside `app/routers/messages.py`, is
    `test_the_chat_router_itself_stores_a_followed_pointer_as_content` below —
    that node is what fails if the router stops passing the call row; this one
    pins the field-level parity the whole split rests on.
    """
    own = recorder_sessions / f"{SID}.tool-results" / "c2.txt"
    events = _pointer_then_follow_up(own)

    written = {"the run recorder": _recorder_entries(events, recorder_sessions),
               "the chat writer": _chat_entries(events)}
    assert own.read_text() == _FOLLOW_UP_BODY, "the first pointer promised this file"
    for label, entries in written.items():
        first = _result_row(entries, "c2")
        assert first["stats"]["persisted_path"] == str(own), (
            f"{label}: a Read of /f.py over the cap is still a pointer")
        second = _result_row(entries, "c3")
        assert second["content"][0]["text"] == _FOLLOW_UP_BODY, (
            f"{label}: obeying the pointer returned another pointer, not content")
        assert "persisted_path" not in second["stats"], label
    assert _normalise([_result_row(written["the run recorder"], "c3")]) \
        == _normalise([_result_row(written["the chat writer"], "c3")]), (
        "the two writers disagree about the row a followed pointer writes")


def _chat_router_rows(events, sessions_dir, monkeypatch,
                      *, session_id: str) -> list[dict]:
    """Run the REAL `app/routers/messages.py::_run_turn` over these events.

    Returns the rows it handed to `_append_messages` — the transcript this
    session's next turn is rebuilt from, which is the surface the reported
    defect lives on, so clause 5 cannot be graded on a mirror of it.

    The turn runs on a private copy of the router (`tests/_messages_copy.py`),
    because `tests/test_session_queue.py` rebinds the live module's `_run_turn`
    to its own recording stubs; a test that drove the live attribute would be
    driving somebody else's fake. The harness is a generator over `events` and
    then it ends. Everything that would leave the process is faked — the event
    log, the observer, the history rebuild, the row write — and nothing else:
    shaping the tool result is the router's own code, including the call-row
    lookup its `tool_result` branch does before it calls the shaper.
    """
    from tests._messages_copy import load_messages_copy
    from app.harness.options import RunOptions
    from app.sessions_io import SessionQueue, SessionTurn

    msg = load_messages_copy(monkeypatch,
                             name="messages_under_pointer_reread_test")

    rows: list[dict] = []

    async def _append(sid, entries):
        rows.extend(entries)

    async def _harness(harness_messages, options):
        for evt in events:
            yield evt

    async def _quiet(*a, **k):
        return None

    async def _compact(*a, **k):
        return {"history": [], "truncated": False, "tokens_before": 0,
                "tokens_after": 0, "context_window": 262144, "threshold": 0}

    async def _prepare(history, model=None, **k):
        return list(history)

    monkeypatch.setattr(msg, "attach_observer_for_turn", _quiet)
    monkeypatch.setattr(msg, "_build_state_anchor", lambda *a, **k: "")
    monkeypatch.setattr(msg, "load_and_compact_session", _compact)
    monkeypatch.setattr(msg, "_prepare_messages_for_harness", _prepare)
    monkeypatch.setattr(msg, "_append_messages", _append)
    monkeypatch.setattr(msg, "run_query", _harness)
    monkeypatch.setattr(msg, "_fetch_files_changed", _quiet)
    monkeypatch.setattr(msg, "_memory_flush_after_turn", _quiet)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)

    turn = SessionTurn(
        turn_id="turn1", source="user",
        payload={"text": "go", "prefetched_text": "go", "model": "primary",
                 "options": RunOptions(model="primary", max_turns=60),
                 "meta_path": sessions_dir / f"{session_id}.json",
                 "deadline_seconds": 0.0},
        enqueued_at=None,
    )
    q = SessionQueue()
    q.cancel_event = asyncio.Event()

    async def _drive():
        await msg._run_turn(session_id, turn, q)
        while not turn.events.empty():      # the SSE frames are not under test
            turn.events.get_nowait()

    asyncio.run(_drive())
    return rows


def test_the_chat_router_itself_stores_a_followed_pointer_as_content(
        recorder_sessions, monkeypatch):
    """Clause 5, on the surface the defect was reported from.

    The reported failure is a chat turn that obeyed its own pointer and got a
    preview of a preview back, and the row that loop lived in was written inside
    `_run_turn`. A mirror of that branch cannot fail when the branch regresses,
    so this drives the real function: the same two calls
    `_pointer_then_follow_up` feeds the recorder, through the router's own
    `tool_call`/`tool_result` handling.

    Three things must hold of the rows the router itself wrote: the first result
    is still the pointer that named the file, the second is the file's content
    and points at nothing, and taking the router's `tool_call=` argument away
    would therefore be a failing change here. The recorder's row for the same
    call is asserted alongside, because the clause is that the two records of one
    turn agree — not that either one is right in isolation.
    """
    own = recorder_sessions / f"{SID}.tool-results" / "c2.txt"
    events = _pointer_then_follow_up(own)

    chat = _chat_router_rows(events, recorder_sessions, monkeypatch,
                             session_id=SID)
    recorded = _recorder_entries(events, recorder_sessions)

    first = _result_row(chat, "c2")
    assert first["stats"]["persisted_path"] == str(own), (
        "the router's first row must still be the pointer the guard writes")
    assert first["content"][0]["text"].startswith("<persisted-output>"), (
        "clause 1 must not regress on the chat surface either")
    second = _result_row(chat, "c3")
    assert second["content"][0]["text"] == _FOLLOW_UP_BODY, (
        "the chat router turned the pointer it just wrote back into a pointer")
    assert "persisted_path" not in second["stats"], (
        "a row holding its whole result points at nothing")
    rec_second = _result_row(recorded, "c3")
    assert rec_second["content"][0]["text"] == second["content"][0]["text"], (
        "the recorder and the chat router disagree about the row a followed "
        "pointer writes")
    assert _normalise([rec_second]) == _normalise([second]), (
        "the two records of one turn differ beyond the content itself")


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
