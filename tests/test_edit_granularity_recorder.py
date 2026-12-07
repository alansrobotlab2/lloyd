"""The recorder that decided #4973 has to be re-runnable, not re-quotable.

Every figure in `architecture/editing-safeguards.md`'s granularity section came
out of `scripts/context_cost/edit_granularity.py`, so the page is only as
trustworthy as this file: if the recorder silently mis-grouped the unit, the page
would keep asserting a number nothing produces. These tests seed a fixture whose
answer is known by construction — no live store is read, so a change to
`sessions/` cannot turn a correct recorder red or a broken one green.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from scripts.context_cost import edit_granularity as EG


def _call(cid: str, name: str, file_path: str):
    return {"id": cid, "name": name, "arguments": {"file_path": file_path}}


def _assistant(turn_id: str, iteration: int, calls: list[dict]) -> dict:
    return {"role": "assistant", "turn_id": turn_id, "content": "",
            "stats": {"iteration": iteration}, "tool_calls": calls}


def _write_session(store, name: str, session_id: str, source: str, messages: list) -> None:
    (store / name).write_text(json.dumps(
        {"session_id": session_id, "source": source, "messages": messages}),
        encoding="utf-8")


def _fixture(store) -> None:
    """Two sessions whose census answer is 4 iterations, share 0.5, 0.8 per file.

    `S1` carries three mutating iterations — one Edit on `x`, a second Edit on the
    same `x`, then one iteration issuing an Edit and a Write together (parallel
    dispatch, which is the only non-singleton in this session). `S2` is the case
    the grouping is for: TWO assistant messages that share one
    `(turn_id, iteration)` because the harness split a parallel batch across
    messages. Counted per message that is two singleton iterations; counted per
    unit — which is what the harness charges for — it is one iteration carrying
    two edits.
    """
    _write_session(store, "20261201_100000_autocode_aaaa.json", "S1", "autocode", [
        {"role": "user", "content": "go"},
        _assistant("T1", 1, [_call("c1", "Edit", "/tmp/x.py")]),
        {"role": "tool", "tool_call_id": "c1", "content": "Edited /tmp/x.py (1 replacement)"},
        _assistant("T1", 2, [_call("c2", "Edit", "/tmp/x.py")]),
        _assistant("T1", 3, [_call("c3", "Edit", "/tmp/y.py"),
                            _call("c4", "Write", "/tmp/z.py")]),
        # A read-only iteration: it must not enter the denominator at all, or a
        # session that only reads would look like a session of singletons.
        _assistant("T1", 4, [_call("c5", "Read", "/tmp/x.py")]),
    ])
    _write_session(store, "20261202_100000_bench_bbbb.json", "S2", "bench", [
        _assistant("T2", 1, [_call("d1", "Edit", "/tmp/p.py")]),
        _assistant("T2", 1, [_call("d2", "Edit", "/tmp/q.py")]),
    ])
    # A sidecar of cleared call ids, not a transcript: `{"schema": 1,
    # "reduced_call_ids": [...]}` with no messages. Counted as a session it would
    # inflate the sample and silently dilute every share.
    (store / "20261202_100000_bench_bbbb.microcompact-reduced.json").write_text(
        json.dumps({"schema": 1, "reduced_call_ids": ["c1"], "cleared_call_ids": []}),
        encoding="utf-8")


def test_the_fixture_census_is_the_answer_it_is_known_to_be(tmp_path):
    _fixture(tmp_path)

    row = EG.measure_store(tmp_path)

    assert row["mutating_iterations"] == 4, row["edits_per_iteration"]
    assert row["edits_per_iteration"] == {"1": 2, "2": 2}, row["edits_per_iteration"]
    # 2 of 4 iterations carry exactly one edit.
    assert row["singleton_share"] == 0.5, row["singleton_share"]
    # 4 iterations over 5 distinct (session, file) pairs.
    assert row["distinct_edited_files"] == 5
    assert row["mean_iterations_per_edited_file"] == 0.8, row["mean_iterations_per_edited_file"]
    # The second edit to /tmp/x.py is a re-edit. The share is over mutating CALLS
    # (6), not over iterations (4): what is being counted is an edit against a
    # file the session already touched, and one iteration can carry several.
    assert row["mutating_calls"] == 6
    assert row["re_edit_share"] == round(1 / 6, 4), row["re_edit_share"]


def test_a_parallel_batch_shared_across_messages_counts_as_one_iteration(tmp_path):
    """`S2`'s two messages share `(T2, 1)`, so they are one singleton-free row.

    This is the difference between refuting and confirming the item. A recorder
    that counted assistant messages would report S2 as two singleton iterations
    and drive the share up; the unit is the iteration, because the iteration is
    what re-sends the message leg.
    """
    _fixture(tmp_path)

    row = EG.measure_store(tmp_path)

    assert row["sample"]["sessions_with_messages"] == 2, "the sidecar is not a session"
    assert row["sample"]["source_count"] == 2
    assert sorted(row["sample"]["sources"]) == ["autocode", "bench"]
    assert row["mutating_calls"] == 6, "two S2 edits counted once each, not once total"
    assert row["singleton_share"] < (2 + 2) / (2 + 2 + 2), (
        "S2's parallel pair was counted as two singletons")


def test_an_oversized_document_is_counted_and_never_parsed(tmp_path):
    """The streaming claim: peak memory is bounded by a flag, not by luck.

    `sessions/` is ~9k files and the retained store is far past the 1 MiB witness
    ceiling, so the recorder walks names with `scandir` and loads one document at
    a time. The observable half of that promise is this row: a document over
    `max_file_bytes` is skipped AND counted, so a shrunken sample is visible in
    the artifact instead of looking like a quiet store.
    """
    _fixture(tmp_path)
    big = tmp_path / "20261203_100000_autocode_cccc.json"
    big.write_text(json.dumps({
        "session_id": "S3", "source": "autocode",
        "messages": [_assistant("T3", 1, [_call("e1", "Edit", "/tmp/big.py")])
                     for _ in range(200)],
    }), encoding="utf-8")
    # The ceiling sits just under the big document and above every fixture file,
    # so `skipped_oversized == 1` says the flag is what skipped it. A literal
    # would skip the fixture too, and the test would pass on a recorder that read
    # nothing at all.
    fixture_bytes = max(p.stat().st_size for p in tmp_path.iterdir() if p != big)
    assert big.stat().st_size > fixture_bytes, "the big document is not the big one"

    row = EG.measure_store(tmp_path, max_file_bytes=big.stat().st_size - 1)

    assert row["sample"]["skipped_oversized"] == 1, row["sample"]
    assert row["mutating_iterations"] == 4, "the oversized document was parsed anyway"
    assert row["sample"]["session_files_read"] == 2, row["sample"]


def test_the_window_is_named_in_the_row_so_a_quoted_figure_can_be_refuted(tmp_path):
    """A figure outliveable only by its window is a figure nobody can re-derive.

    The filename prefix is the date, which is how the store is ordered; a name
    that does not parse is reported rather than silently dropped into the sample.
    """
    _fixture(tmp_path)

    row = EG.measure_store(tmp_path, since=date(2026, 12, 2), until=date(2026, 12, 31))

    assert row["window"] == {"since": "2026-12-02", "until": "2026-12-31"}
    assert row["mutating_iterations"] == 1, row["edits_per_iteration"]
    assert row["singleton_share"] == 0.0, "S2's parallel pair is the only row left"
    assert row["mean_iterations_per_edited_file"] == 0.5


# ── the decision the figures produced ───────────────────────────────────────

def test_the_architecture_page_quotes_the_committed_run_and_not_a_remembered_one():
    """The page's numbers are the artifact's numbers, checked as strings.

    #4924 pinned its share this way and the reason holds: a decision written into
    `architecture/` is read for months by agents who will not re-run the census,
    so the figures in it are load-bearing prose. Comparing the page's digits to
    the committed row catches the drift that a live session store guarantees —
    each re-run moves these by single iterations, and a page that quotes a run it
    did not commit cannot be refuted by anyone.
    """
    root = Path(__file__).resolve().parents[1]
    page = (root / "architecture" / "editing-safeguards.md").read_text(encoding="utf-8")
    row = json.loads((root / "eval" / "measurements"
                      / "edit-granularity-2026-12-07.jsonl").read_text(encoding="utf-8"))

    # Presentation is normalized, not the document: prose may write 11,313 and the
    # row stores 11313, and the thing under test is whether the page still carries
    # the measured digit, not whether it uses a separator.
    flat = page.replace(",", "")
    for figure in (
        f"{row['singleton_share']:.4f}",
        str(row["singleton_iterations"]),
        str(row["mutating_iterations"]),
        f"{row['mean_iterations_per_edited_file']:.3f}",
        f"{row['priced_observation']['edit_result_bytes_mean']:.1f}",
        str(row["priced_observation"]["results_with_diagnostics"]),
    ):
        assert figure in flat, f"the page no longer carries {figure}"

    assert "2026-12-07" in page, "the measurement date is what dates the decision"
    assert "eval/measurements/edit-granularity-2026-12-07.json" in page
    assert "_gate_check" in page and "_read_records" in page, (
        "the page must say which guards the batch keeps — that is why this route "
        "was chosen over scripting through Bash")
