"""The recorder that decided #4973 has to be re-runnable, not re-quotable.

Every figure in `architecture/editing-safeguards.md`'s granularity section came
out of `scripts/context_cost/edit_granularity.py`, so the page is only as
trustworthy as this file: if the recorder silently mis-grouped the unit, the page
would keep asserting a number nothing produces. These tests seed a fixture whose
answer is known by construction — no live store is read, so a change to
`sessions/` cannot turn a correct recorder red or a broken one green.

The batched-arm tests below (#5256) are the same instrument pointed at the arm
`Edit` gained in #4973. That arm's usage had to be counted by ad-hoc scan for two
keep-versus-retire rulings, because the recorder appended one entry per *call* and
never read `arguments.edits` — so the published falsifier could not fire. A figure
that decides whether an advertised schema arm stays has to come out of a recorder
with a known answer, which is what these fixtures are.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from scripts.context_cost import edit_granularity as EG

# The post-landing row #5256 commits, produced by the widened recorder over the
# window that starts at #4973's landing being live (2026-12-12, as the architecture
# page names it). It is the only committed artifact anywhere that carries a
# batched-call share, so it is what the page's usage figure has to be recomputable
# from — the whole point of widening the recorder.
POST_LANDING_ROW = (Path(__file__).resolve().parents[1]
                    / "eval" / "measurements" / "edit-granularity-2026-12-16.jsonl")


def _call(cid: str, name: str, file_path: str):
    return {"id": cid, "name": name, "arguments": {"file_path": file_path}}


def _batch(cid: str, file_path: str, n: int, *, openai: bool = False):
    """One `Edit` call in the batched arm: `edits` is an n-entry array.

    `openai=True` sends the other transcript spelling — `arguments` a JSON string
    under `function` — because both shapes are in the retained sessions and a
    classifier that read only the harness shape would book the arm only for the
    era whose calls happen to arrive as a dict.
    """
    args = {"file_path": file_path,
            "edits": [{"old_string": f"before {i}", "new_string": f"after {i}"}
                      for i in range(n)]}
    if openai:
        return {"id": cid, "type": "function",
                "function": {"name": "Edit", "arguments": json.dumps(args)}}
    return {"id": cid, "name": "Edit", "arguments": args}


def _result(cid: str, text: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": text}


def _one_session(store, *messages) -> None:
    """One session holding `messages`, so a test reads as its own message list."""
    _write_session(store, "20261207_a.json", "s1", "chat", list(messages))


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


# ---------------------------------------------------------------------------
# The batched arm (#5256)
# ---------------------------------------------------------------------------

# Both shapes the real tool answers an `Edit` with. `_edit_steps` settles the whole
# array or refuses the call naming the entry that failed, so one result is one
# call's outcome — and these two sentences are what the classifier reads.
_APPLIED = "Edited /x/a.py (2 replacements) across 3 edits"
_REFUSED = ('{"error": "Edit refused: /x/a.py has not been Read in this session. '
            'Read it first (a partial Read with offset/limit is enough), then retry '
            'the Edit."}')
# The harness-layer policy refusal, which is prose rather than a JSON error object.
_DENIED = "Tool call denied: /x/a.py is outside the allow-list for this session"


def _batch_fixture(store) -> None:
    """One 3-entry batch plus three single-pair edits, in four separate iterations.

    The answer is known by hand: 4 mutating calls, 6 hunks (3 array entries + 3
    pairs), a histogram of `{"1": 3, "3": 1}` — the batched iteration is NOT a
    singleton — and one batched call whose result applied it.
    """
    _one_session(
        store,
        _assistant("t1", 1, [_batch("B", "/x/a.py", 3)]),
        _result("B", _APPLIED),
        _assistant("t2", 1, [_call("C", "Edit", "/x/b.py")]),
        _result("C", "Edited /x/b.py (1 replacement)"),
        _assistant("t3", 1, [_call("D", "Edit", "/x/c.py")]),
        _result("D", _REFUSED),
        _assistant("t4", 1, [_call("E", "Edit", "/x/d.py")]),
        _result("E", "Edited /x/d.py (1 replacement)"),
    )


def test_a_three_entry_batch_is_one_call_and_three_hunks(tmp_path):
    """The ratio between those two counts is the arm's whole usage figure.

    #4973 shipped `edits: [...]`; #5114 then had to rule on keeping it after
    counting its usage by ad-hoc scan, because the recorder appended one entry per
    *call* and never read `arguments.edits`. An iteration that applied three hunks
    in one array call was filed as a singleton — the recorder reported the exact
    opposite of the thing it exists to distinguish, and the falsifier built on it
    could not fire.
    """
    store = tmp_path / "sessions"
    store.mkdir()
    _batch_fixture(store)

    row = EG.measure_store(store, resend_amplification=None)

    assert row["mutating_calls"] == 4, "the array call is one call, not three"
    assert row["mutating_hunks"] == 6, "and three hunks, not one"
    assert row["edit_call_count"] == 4, "all four are Edit calls; there is no Write here"
    assert row["edits_per_iteration"] == {"1": 3, "3": 1}, (
        "the batched iteration contributes its 3 entries to the histogram")
    assert row["singleton_iterations"] == 3
    assert row["singleton_share"] == 0.75, (
        "0.75 and not 1.0: counting hunks is what moves the share the arm used to be "
        "judged on, which is why that share is no longer the usage test")
    assert row["batched_calls"] == 1
    assert row["batched_entries"] == 3
    assert row["batched_entries_per_call"] == 3.0
    assert row["batched_share"] == 0.25, "1 batched call of 4 Edit calls"
    # The pair-side figures the page quotes must not have moved shape-wise.
    assert row["mean_iterations_per_edited_file"] == 1.0
    assert row["distinct_edited_files"] == 4


def test_the_batch_is_seen_whichever_shape_the_call_arrives_in(tmp_path):
    """Two stores, one per transcript spelling, must report the same arm usage.

    The retained sessions carry both the harness shape (`arguments` a dict) and the
    OpenAI shape (`arguments` a JSON string under `function`). A classifier that
    parsed only one would book the array for one era's traffic and report the
    shortfall as the model not using the arm.
    """
    harness = tmp_path / "harness"
    openai = tmp_path / "openai"
    harness.mkdir()
    openai.mkdir()
    _one_session(harness, _assistant("t1", 1, [_batch("B", "/x/a.py", 3)]),
                 _result("B", _APPLIED))
    _one_session(openai, _assistant("t1", 1, [_batch("B", "/x/a.py", 3, openai=True)]),
                 _result("B", _APPLIED))

    for store in (harness, openai):
        row = EG.measure_store(store, resend_amplification=None)
        assert row["batched_calls"] == 1, store.name
        assert row["batched_entries"] == 3, store.name
        assert row["batched_applied"] == 1, store.name
        assert row["mutating_hunks"] == 3, store.name


def test_a_batched_call_outcome_is_read_off_the_result_matched_by_id(tmp_path):
    """Applied versus refused, from the same `tool_call_id` match the bytes block uses.

    The outcome is a per-CALL fact: `_edit_steps` applies every entry or refuses the
    call naming the failing `edits[i]`, so there is no per-entry outcome to read.
    """
    store = tmp_path / "sessions"
    store.mkdir()
    _batch_fixture(store)

    row = EG.measure_store(store, resend_amplification=None)

    assert row["batched_applied"] == 1, "the one batch's result is the Edited sentence"
    assert row["batched_refused"] == 0, (
        "the refused call in this fixture is a pair call, not a batch, so the batch "
        "counters must not see it")
    assert (row["batched_applied"] + row["batched_refused"]
            + row["batched_outcome_unclassified"]
            + row["batched_calls_without_result"] == row["batched_calls"])
    # A pair call's refusal is still counted where the old census could see it.
    assert row["priced_observation"]["edit_results_observed"] == 4


def test_every_batched_call_shape_lands_in_exactly_one_counter(tmp_path):
    """Applied, refused, denied-prose, an unrecognisable result, and no result at all.

    The identity `batched_applied + batched_refused == batched_calls` is the figure the
    architecture page is allowed to quote, and it holds only when the two escape
    hatches are zero. An unrecognised result must therefore reach
    `batched_outcome_unclassified` rather than quietly inflate either side — this is
    what decides whether an advertised schema arm stays.
    """
    store = tmp_path / "sessions"
    store.mkdir()
    _one_session(
        store,
        _assistant("t1", 1, [
            _batch("A", "/x/a.py", 2), _batch("B", "/x/b.py", 2, openai=True),
            _batch("C", "/x/c.py", 2), _batch("D", "/x/d.py", 2),
            _batch("E", "/x/e.py", 2)]),
        _result("A", _APPLIED),
        _result("B", _REFUSED),
        _result("C", _DENIED),
        _result("D", '{"note": "something the tool does not emit"}'),
    )
    # `E` deliberately has no result message: an aborted turn, or a result cut to the
    # `.tool-results/` sidecar this recorder will not read.

    row = EG.measure_store(store, resend_amplification=None)

    assert row["batched_calls"] == 5
    assert row["batched_entries"] == 10
    assert row["batched_applied"] == 1
    assert row["batched_refused"] == 2, "the JSON error and the deny-set prose"
    assert row["batched_outcome_unclassified"] == 1, "a JSON result with no error key"
    assert row["batched_calls_without_result"] == 1, "the call with no result message"
    assert (row["batched_applied"] + row["batched_refused"]
            + row["batched_outcome_unclassified"]
            + row["batched_calls_without_result"] == row["batched_calls"])
    assert row["batched_applied"] + row["batched_refused"] < row["batched_calls"], (
        "and the headline identity does NOT close here, which is what the two escape "
        "keys are for")


def test_the_array_arm_is_an_edit_thing_and_the_row_says_which_rule_it_booked(tmp_path):
    """A `Write` carrying an `edits` list is not the arm, and a 1-entry array IS it.

    `Write` takes `content`, never entries, so `_edit_steps` cannot route it through
    the batch path; booking it there would attribute a malformed Write to the arm.
    The 1-entry array is booked, which is the rule the row carries in
    `batched_definition`: the tool really did route it. The competing 2+-entry rule is
    a different population — on post-landing traffic 253 calls against 371 — so the
    row has to name which one it measured, and this test is what pins that it named
    the one the recorder actually used.
    """
    store = tmp_path / "sessions"
    store.mkdir()
    _one_session(
        store,
        _assistant("t1", 1, [_batch("A", "/x/a.py", 1)]),
        _result("A", "Edited /x/a.py (1 replacement)"),
        _assistant("t2", 1, [{"id": "W", "name": "Write",
                             "arguments": {"file_path": "/x/w.py",
                                           "content": "x",
                                           "edits": [{"old_string": "a",
                                                      "new_string": "b"},
                                                     {"old_string": "c",
                                                      "new_string": "d"}]}}]),
        _result("W", "Write refused: /x/w.py already exists and has not been Read."),
    )

    row = EG.measure_store(store, resend_amplification=None)

    assert row["batched_calls"] == 1, "only the 1-entry Edit array"
    assert row["batched_entries"] == 1
    assert row["edit_call_count"] == 1, "the Write is a mutating call, not an Edit call"
    assert row["mutating_calls"] == 2
    assert row["mutating_hunks"] == 2, "the Write is one hunk whatever it carried"
    assert row["batched_definition"] == EG.BATCHED_DEFINITION
    assert "at least one entry" in row["batched_definition"]
    assert "2+" in row["batched_definition"], (
        "the row has to say which competing rule it did NOT apply, or a later reader "
        "re-derives a different share from the same sessions")


def test_the_committed_post_landing_row_is_the_page_s_batched_source():
    """The page's usage figure must be recomputable from the row #5256 commits.

    Two keep-versus-retire rulings on the batched arm (#5114, #4973) counted its
    usage by ad-hoc scan because the committed recorder could not see a batch, so
    the published falsifier had nothing to fire on and the usage figure lived only
    in owed-check prose. That is the loop this closes: the row is produced by the
    widened recorder, names its window, and is what the page cites.

    The falsifier that is withdrawn here — a drop in the singleton share as the test
    for whether the arm is used — is asserted absent rather than re-published, and
    the 2026-12-07 row's digits stay: they are the pre-array baseline, and the page's
    own 0.9741 reading is pinned by the test above.
    """
    import re

    root = Path(__file__).resolve().parents[1]
    page = (root / "architecture" / "editing-safeguards.md").read_text(encoding="utf-8")
    row = json.loads(POST_LANDING_ROW.read_text(encoding="utf-8"))
    flat = page.replace(",", "")

    assert row["window"]["since"] == "2026-12-12", (
        "the window is what makes a quoted figure refutable, and the batched arm has "
        "existed only since 2026-12-07")
    assert row["batched_calls"] > 0, "a row reporting no batched usage re-opens the void"
    assert row["batched_entries"] > row["batched_calls"], (
        "more hunks than calls: the array really carried batches, which is the claim "
        "the call share alone cannot support")
    assert row["batched_applied"] > 0 and row["batched_refused"] > 0
    assert row["batched_outcome_unclassified"] == 0
    assert row["batched_calls_without_result"] == 0, (
        "on a live store both escape hatches are empty, which is what licenses the "
        "page quoting applied + refused == calls")
    assert (row["batched_applied"] + row["batched_refused"] == row["batched_calls"])
    assert row["batched_definition"] == EG.BATCHED_DEFINITION

    share = round(row["batched_calls"] / row["edit_call_count"], 4)
    assert share == row["batched_share"], "the row must agree with its own denominator"
    assert share != row["singleton_share"], (
        "the batched share and the singleton share are different quantities; the page "
        "must not have quietly kept the old one under a new name")

    # The competing definition, recomputable from the row rather than re-scanned: the
    # page quotes both shares, and a figure with no committed source is how #5114's
    # 230/168/62 became an uncarried baseline.
    assert row["batched_calls_one_entry"] > 0, (
        "if no call ever passed a single-entry array the definitional question is moot, "
        "and the row would say so by being zero")
    multi = row["batched_calls"] - row["batched_calls_one_entry"]
    share_multi = round(multi / row["edit_call_count"], 4)
    assert share_multi < share, "excluding the single-entry arrays can only lower it"

    for figure in (f"{share:.4f}", f"{share_multi:.4f}", str(row["batched_calls"]),
                   str(row["batched_calls_one_entry"]),
                   str(multi), str(row["edit_call_count"]),
                   str(row["batched_entries"]), str(row["batched_applied"]),
                   str(row["batched_refused"]),
                   f"{row['batched_entries_per_call']:.3f}",
                   # The same window read two ways: 0.9774 against this figure is the
                   # batching itself, and the page carries both so the gap is checkable.
                   f"{row['singleton_share']:.4f}"):
        assert figure in flat, f"the page no longer carries the batched figure {figure}"
    assert "0.9774" in flat, (
        "the withdrawn test's own reading has to stay quoted, or a later reader cannot "
        "see that it rose while the arm was being used")
    assert POST_LANDING_ROW.relative_to(root).as_posix() in page, (
        "the page must name the file the figure comes from")

    assert not re.search(r"below 0[.]974", page), (
        "the singleton-share falsifier has to be gone, not merely demoted: as written "
        "it fires 'the array is dead schema weight' against traffic that is using it")
    assert "Still owed, and not measured here" not in page, (
        "the owed sentence is what the committed row replaces")
    assert "0.9741" in flat, "the pre-array baseline digit stays — it is not the falsifier"
    assert "eval/measurements/edit-granularity-2026-12-07.json" in page
    assert '"batched_calls": 0' not in page
