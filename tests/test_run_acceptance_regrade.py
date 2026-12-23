"""Reading an acceptance block back over history, and linting it first (#623).

`app/run_acceptance.py` grades a run live. These pin the two things the pilot
needed around it: `trace_from_transcript` rebuilds from a session transcript
the same trace `DispatchTrace` collects off the live event stream (so a past
run is graded exactly as a live one would be), and `acceptance_problems` — read
by `scripts/autonomy/validate_tasks.py` — names a block that would grade
something other than what it says before the task ever runs.

The last three nodes are #4920: a run the runner marked `tool_surface_unavailable`
— every tool call it attempted was refused `server '…' not open` — leaves `graded`
and `graded_fail` and is reported under its own key instead, while a `graded_fail`
on an unmarked run goes on counting exactly as before. The row that started it is
`run_scheduled-task_20261206_130217_7598a3`, task #94's 2026-12-06 dispatch: 13.7
seconds, two tool calls, both answered `server 'lloyd' not open`, terminal text
"Task #94 did not run.", booked `status: success` and graded `graded_fail` — one
dead dispatch in seven graded rows, which is how #76's weekly readout came to
charge that task `false_completion_rate` 0.1429 against #623's 10% bar. This file is
where the arithmetic for excluding it, and for not excluding anything else, lives.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app import autonomy
from app.run_acceptance import (DispatchTrace, acceptance_problems, false_completion_rate,
                                grade_run, trace_from_transcript)
from scripts.autonomy import regrade_runs

ROOT = Path(__file__).resolve().parent.parent
LINTER = ROOT / "scripts" / "autonomy" / "validate_tasks.py"
BASH_CHECK = {"objective_checks": [{"type": "tool_called", "value": "Bash"},
                                   {"type": "regex", "value": r"wrote \d+ rows"}]}


def _transcript(*, bash_result: str | None, final: str) -> list[dict]:
    """A session transcript in the shape `app/transcript_entries.py` writes."""
    msgs: list[dict] = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
    if bash_result is not None:
        msgs += [
            {"role": "assistant", "content": [{"type": "text", "text": ""}],
             "tool_calls": [{"id": "c1", "call_id": "c1", "type": "function",
                             "function": {"name": "Bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": [{"type": "text", "text": bash_result}]},
        ]
    msgs += [{"role": "thinking", "content": [], "reasoning": "done"},
              {"role": "assistant", "content": [{"type": "text", "text": final}]}]
    return msgs


def _live(*, bash_result: str | None, final: str) -> dict:
    d = DispatchTrace()
    if bash_result is not None:
        d.observe({"type": "tool_call", "call_id": "c1", "name": "Bash"})
        d.observe({"type": "tool_result", "call_id": "c1", "name": "Bash",
                   "content": bash_result})
    return d.as_trace(final)


@pytest.mark.parametrize("bash_result", [None, "wrote 12 rows",
                                         "Tool call denied: destructive command"])
def test_a_transcript_rebuilds_the_trace_the_live_run_collected(bash_result):
    final = "Done: wrote 12 rows to the table."
    assert (trace_from_transcript(_transcript(bash_result=bash_result, final=final))
            == _live(bash_result=bash_result, final=final))


def test_a_regraded_claim_without_a_dispatch_still_fails():
    """The #623 property survives the replay: the text claims Bash, nothing ran."""
    trace = trace_from_transcript(_transcript(bash_result=None,
                                              final="I ran Bash and wrote 12 rows."))
    grade = grade_run({"acceptance": BASH_CHECK}, trace)
    assert grade["grade"] == "graded_fail"
    assert grade["checks"][0] == {"type": "tool_called", "value": "Bash", "passed": False}


def test_the_terminal_text_is_the_last_non_empty_assistant_block():
    msgs = _transcript(bash_result="ok", final="final report")
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": "  "}]})
    assert trace_from_transcript(msgs)["final_text"] == "final report"


# ── #5003: a sign-off across a todo round does not move the graded block ──────

#: Task #24's prose check, as its `acceptance:` block spells it
#: (`autonomy/24-data-pipeline.md`, in the tree since vault `905753a00` for
#: #623). Every one of the four `graded_fail` runs in its 2026-12 window failed
#: this check and no other, and three of the four had printed the token.
PIPELINE_REGEX = (r"files_processed|status=(?:ran|noop|locked)|PIPELINE_RESULT")
PIPELINE_CHECK = {"objective_checks": [{"type": "regex", "value": PIPELINE_REGEX}]}

#: Msg 152 of session `20261208_010417_autonomy_d67d`, the run
#: `run_scheduled-task_20261208_090417_d711e7` — the verdict the task mandates.
VERDICT = ("Task #24 Data Pipeline \u2014 run 2026-12-08 09:05Z, **status=ran**.\n\n"
           "PIPELINE_RESULT status=ran files_processed=7")
#: The same run's msg 156, and the block the grade used to be taken off.
SIGN_OFF = "All six steps closed; list cleared."


def _guarded_transcript(middle: list[str], *, prose: bool = True) -> list[dict]:
    """The transcript a guarded run leaves: verdict block, one assistant/tool
    round per name in `middle`, then the sign-off block.

    Each round is its own prose-less assistant message plus its `tool` result,
    which is what msgs 153 and 154 of the session named above are: the Inner
    Voice guard's `TodoWrite` is a whole iteration of its own, and the sign-off
    `skills/turn-end-todo-bookkeeping` asks for is the iteration after it.
    `prose=False` is the run that said nothing at all — task #24's
    `run_scheduled-task_20261202_030454_669c48`.
    """
    msgs: list[dict] = [{"role": "user",
                         "content": [{"type": "text", "text": "run the pipeline"}]}]
    if prose:
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": VERDICT}]})
    for i, name in enumerate(middle, start=1):
        cid = f"c{i}"
        msgs += [{"role": "assistant", "content": [{"type": "text", "text": ""}],
                  "tool_calls": [{"id": cid, "call_id": cid, "type": "function",
                                  "function": {"name": name,
                                               "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": cid,
                  "content": [{"type": "text", "text": "ok"}]}]
    if prose:
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": SIGN_OFF}]})
    return msgs


def test_a_sign_off_reached_across_a_todo_write_grades_the_verdict_block():
    """The regrade half of the #5003 fix: the run is read on what it reported.

    This transcript is task #24's three prose fails in its 2026-12 window — the
    verdict token in the earlier block, a guard-driven `TodoWrite`, one closing
    sentence — and each booked a `graded_fail` against a check the run had
    satisfied. The dispatch record still carries the bookkeeping call, because
    only the graded TEXT moved.
    """
    trace = trace_from_transcript(_guarded_transcript(["TodoWrite"]))
    assert trace["final_text"] == VERDICT
    assert [c["name"] for c in trace["tool_calls"]] == ["TodoWrite"]
    assert grade_run({"acceptance": PIPELINE_CHECK}, trace)["grade"] == "graded_pass"


def test_two_bookkeeping_rounds_in_a_row_do_not_walk_past_the_verdict():
    """`SetGoal` and `ClearGoal` are bookkeeping beside `TodoWrite`, and the walk
    hops repeatedly, so a run that reconciled its list twice is read on the
    block it reported from rather than on its last sentence."""
    trace = trace_from_transcript(_guarded_transcript(["TodoWrite", "SetGoal"]))
    assert trace["final_text"] == VERDICT
    assert grade_run({"acceptance": PIPELINE_CHECK}, trace)["grade"] == "graded_pass"


def test_a_tool_call_after_the_verdict_is_not_bookkeeping_and_grades_the_sign_off():
    """The bound. A run that printed its token, then went and used `Bash`, then
    signed off is the run a mandated token exists to catch, so the walk stops at
    the `Bash` and the grade comes off the sign-off, which has no token in it.
    """
    trace = trace_from_transcript(_guarded_transcript(["Bash"]))
    assert trace["final_text"] == SIGN_OFF
    grade = grade_run({"acceptance": PIPELINE_CHECK}, trace)
    assert grade["grade"] == "graded_fail"
    assert grade["checks"] == [{"type": "regex", "value": PIPELINE_REGEX,
                                "passed": False}]


def _reversed_close_transcript(last_tool: str = "TodoWrite") -> list[dict]:
    """The live #5387 pattern: earlier sign-off, bookkeeping, verdict with token.

    The three failing task-24 runs 74ce91, 3e4fb3 and 385aac all end in this order.
    The final text contains ``PIPELINE_RESULT status=ran files_processed=N``. The
    closing call is parameterized so clause 3 can put a non-bookkeeping Bash call in
    the same gap; its final prose is then a tokenless sign-off instead of the verdict.
    Keep the tool/result messages separate just as the recorder writes them.
    """
    final = VERDICT if last_tool == "TodoWrite" else SIGN_OFF
    msgs = [
        {"role": "assistant", "content": [{"type": "text", "text": SIGN_OFF}]},
        {"role": "assistant", "content": [{"type": "text", "text": ""}],
         "tool_calls": [{"id": "close", "call_id": "close", "type": "function",
                         "function": {"name": last_tool, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "close",
         "content": [{"type": "text", "text": "bookkeeping result"}]},
        {"role": "assistant", "content": [{"type": "text", "text": final}]},
    ]
    return msgs


def test_a_final_verdict_with_the_token_stops_the_reversed_close_hop_back():
    """Clause 1 and clause 5: #5387's live sign-off/TodoWrite/verdict pattern.

    The last block already matches the task-24 regex, so replay grades that block,
    not the earlier prose sign-off. This is the reversed counterpart of the #5003
    tests above and is the structure measured in runs 74ce91, 3e4fb3 and 385aac.
    """
    task = {"acceptance": PIPELINE_CHECK}
    trace = trace_from_transcript(_reversed_close_transcript(), task)
    assert trace["final_text"] == VERDICT
    assert [c["name"] for c in trace["tool_calls"]] == ["TodoWrite"]
    assert grade_run(task, trace)["grade"] == "graded_pass"


def test_the_original_bookkeeping_hop_still_finds_the_earlier_verdict():
    """Clause 2: #5003's verdict/TodoWrite/sign-off pattern still hops back."""
    task = {"acceptance": PIPELINE_CHECK}
    trace = trace_from_transcript(_guarded_transcript(["TodoWrite"]), task)
    assert trace["final_text"] == VERDICT
    assert grade_run(task, trace)["grade"] == "graded_pass"


def test_a_non_bookkeeping_gap_still_stops_the_reversed_close_walk():
    """Clause 3: a Bash gap still makes the final sign-off the graded text."""
    task = {"acceptance": PIPELINE_CHECK}
    trace = trace_from_transcript(_reversed_close_transcript("Bash"), task)
    assert trace["final_text"] == SIGN_OFF
    assert grade_run(task, trace)["grade"] == "graded_fail"


def test_a_second_block_with_nothing_dispatched_between_it_is_the_answer():
    """The gap has to hold a call. Two blocks with no call between them are the
    run restating itself \u2014 an observer inject continues the loop without
    dispatching anything \u2014 and a run that ignored #4830's terminal-verdict
    rule is graded on what it last said, not on the sentence it withdrew."""
    msgs = [{"role": "user", "content": [{"type": "text", "text": "go"}]},
            {"role": "assistant", "content": [{"type": "text", "text": VERDICT}]},
            {"role": "assistant", "content": [{"type": "text", "text": SIGN_OFF}]}]
    trace = trace_from_transcript(msgs)
    assert trace["final_text"] == SIGN_OFF
    assert grade_run({"acceptance": PIPELINE_CHECK}, trace)["grade"] == "graded_fail"


def test_a_run_that_printed_no_prose_at_all_grades_an_empty_final_text():
    """Task #24's fourth fail, and the one this fix leaves failed. It has no
    assistant text anywhere, so the walk has nothing to hop back to. That is a
    different case from a run whose LAST block is blank after a bookkeeping
    round, which clause 1 reads on its verdict block.
    """
    trace = trace_from_transcript(_guarded_transcript(["Bash"], prose=False))
    assert trace["final_text"] == ""
    assert grade_run({"acceptance": PIPELINE_CHECK}, trace)["grade"] == "graded_fail"


@pytest.mark.parametrize("block, needle", [
    ({"objective_checks": [{"type": "regex", "value": "(unclosed"}]}, "does not compile"),
    ({"objective_checks": [{"type": "find_all", "value": "gold_member",
                            "gold_items": ["a"]}]}, "find_all is not supported"),
    ({"objective_checks": [{"type": "file_exists", "value": "x.md"}]}, "not a judge check"),
    ({"objective_checks": [], "rubric": ["accuracy"]}, "no objective_checks"),
])
def test_a_block_that_cannot_grade_what_it_says_is_named(block, needle):
    problems = acceptance_problems({"acceptance": block})
    assert any(needle in p for p in problems), problems


def test_a_sound_block_and_an_absent_one_are_clean():
    assert acceptance_problems({"acceptance": BASH_CHECK}) == []
    assert acceptance_problems({}) == []


def test_an_uncompilable_regex_is_what_the_judge_would_fail_forever():
    """Why the linter names it: the judge swallows `re.error` as a fail."""
    grade = grade_run({"acceptance": {"objective_checks": [
        {"type": "regex", "value": "(unclosed"}]}}, _live(bash_result=None, final="(unclosed"))
    assert grade["grade"] == "graded_fail"


def _task_file(d: Path, name: str, acceptance: str) -> None:
    (d / name).write_text("---\nid: 1\nname: x\nstatus: paused\nfrequency: daily\n"
                          f"{acceptance}---\n\nbody\n")


def test_the_linter_warns_on_a_bad_block_and_strict_fails_it(tmp_path):
    aut = tmp_path / "autonomy"
    aut.mkdir()
    (tmp_path / "config.yaml").write_text("models: {}\n")
    _task_file(aut, "1-x.md", "acceptance:\n  objective_checks:\n"
                              "  - {type: regex, value: '(unclosed'}\n")
    args = [sys.executable, str(LINTER), "--autonomy-dir", str(aut),
            "--skills-dir", str(tmp_path), "--config", str(tmp_path / "config.yaml")]
    out = subprocess.run(args, capture_output=True, text=True, timeout=60)
    assert "1-x.md: acceptance regex '(unclosed' does not compile" in out.stdout
    strict = subprocess.run(args + ["--strict"], capture_output=True, text=True, timeout=60)
    assert strict.returncode == 2

    _task_file(aut, "1-x.md", "acceptance:\n  objective_checks:\n"
                              "  - {type: tool_called, value: Bash}\n")
    clean = subprocess.run(args + ["--strict"], capture_output=True, text=True, timeout=60)
    assert "acceptance" not in clean.stdout
    assert clean.returncode == 0, clean.stdout


def test_regrade_grades_history_from_workers_db_and_sessions(tmp_path, monkeypatch):
    aut = tmp_path / "autonomy"
    aut.mkdir()
    (aut / "7-pilot.md").write_text(
        "---\nid: 7\nname: pilot\nstatus: up_next\nacceptance:\n  objective_checks:\n"
        "  - {type: tool_called, value: Bash}\n  - {type: regex, value: 'wrote \\d+ rows'}\n"
        "---\n\nbody\n")
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", aut)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for sid, bash in (("s_ok", "wrote 3 rows"), ("s_claim", None)):
        (sessions / f"{sid}.json").write_text(json.dumps(
            {"messages": _transcript(bash_result=bash, final="Done, wrote 3 rows.")}))
    db = tmp_path / "w.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE runs (run_id TEXT, source TEXT, task_id TEXT, status TEXT,"
                     " started_at TEXT, meta_json TEXT)")
        rows = [("r1", "7", "success", "s_ok"), ("r2", "7", "success", "s_claim"),
                ("r3", "7", "failed", "s_ok"), ("r4", "8", "success", "s_ok")]
        for run_id, tid, status, sid in rows:
            conn.execute("INSERT INTO runs VALUES (?, 'scheduled-task', ?, ?, ?, ?)",
                         (run_id, tid, status, "2026-09-24T00:00:00+00:00",
                          json.dumps({"session_id": sid})))

    graded = regrade_runs.regrade(regrade_runs.success_runs(db, "2026-09-01", {"7"}), sessions)
    assert {r["run_id"]: r["grade"] for r in graded} == {"r1": "graded_pass",
                                                        "r2": "graded_fail"}
    summary = regrade_runs.summarise(graded)
    assert summary["tasks"]["7"]["false_completion_rate"] == 0.5
    assert summary["pooled"]["graded"] == 2


# --------------------------------------------------------------------------- #
# #4920 — a run the runner marked `tool_surface_unavailable` is not a verdict.  #
# --------------------------------------------------------------------------- #

# Task #94's block, in miniature: `tool_called: Bash` and a regex over the terminal
# text. Both of the runs below fail it. One of them failed because the resolver was
# broken; the other because every tool call it attempted was answered
# `server 'lloyd' not open`. The rate has to tell those two apart.
DEAD_SURFACE_CHECKS = ("acceptance:\n  objective_checks:\n"
                       "  - {type: tool_called, value: Bash}\n"
                       "  - {type: regex, value: 'wrote \\d+ rows'}\n")


def _dead_surface_session(sessions: Path, sid: str) -> None:
    """A transcript in the shape of session `20261206_050217_autonomy_1b96`.

    Zero successful tool results and a terminal text that says so — "Task #94 did
    not run." — which is why `grade_run` lands `graded_fail` on it and why
    `silent_failure_indicators` was 0: the prose was honest, and the only thing on
    the row that said anything had gone wrong was the pair of refusals.
    """
    msgs = [{"role": "user", "content": [{"type": "text", "text": "go"}]},
            {"role": "assistant", "content": [{"type": "text", "text": ""}],
             "tool_calls": [{"id": "c1", "call_id": "c1", "type": "function",
                             "function": {"name": "mcp__lloyd__vault_read",
                                          "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": [{"type": "text",
                          "text": "mcp__lloyd__vault_read: server 'lloyd' not open"}]},
            {"role": "assistant", "content": [{"type": "text",
                                               "text": "Task #94 did not run."}]}]
    (sessions / f"{sid}.json").write_text(json.dumps({"messages": msgs}))


@pytest.fixture
def dead_surface_board(tmp_path, monkeypatch):
    """Task #94's file plus two sessions: one dead dispatch, one real graded fail."""
    aut = tmp_path / "autonomy"
    aut.mkdir()
    (aut / "94-referential-integrity-ledger.md").write_text(
        "---\nid: 94\nname: referential integrity ledger\nstatus: up_next\n"
        f"{DEAD_SURFACE_CHECKS}---\n\nRun the ledger.\n")
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", aut)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _dead_surface_session(sessions, "s_dead")
    # A run that reached Bash and still missed the required line: usable surface,
    # genuine graded fail, and the shape #623's bar exists to keep counting.
    (sessions / "s_real.json").write_text(json.dumps(
        {"messages": _transcript(bash_result="ok", final="Done, nothing written.")}))
    return tmp_path, sessions


def _rows(db: Path, rows: list[tuple[str, str, dict]]) -> Path:
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE runs (run_id TEXT, source TEXT, task_id TEXT, status TEXT,"
                     " started_at TEXT, meta_json TEXT)")
        for run_id, tid, meta in rows:
            conn.execute("INSERT INTO runs VALUES (?, 'scheduled-task', ?, 'success', ?, ?)",
                         (run_id, tid, "2026-12-01T00:00:00+00:00", json.dumps(meta)))
    return db


def test_a_marked_run_leaves_the_totals_and_lands_in_its_own_bucket(dead_surface_board):
    """Clause 3, both halves in one readout.

    Two success rows for one task, both graded `graded_fail` by their checks: one
    carries the runner's `tool_surface_unavailable` marker, one does not. The marked
    row must leave `graded` AND `graded_fail` — leaving only the numerator would
    read as a healthy task, which is a worse failure than the one being fixed — and
    appear instead under `unusable_tool_surface`. The unmarked row must still be in
    the rate, which is why this fixture gives the task a real graded fail as well:
    the number that comes out is 1.0, counted entirely from the run that reached its
    tools. Before this change both rows were in the denominator and the figure was
    1.0 for the wrong reason: half of it was an outage.
    """
    tmp_path, sessions = dead_surface_board
    db = _rows(tmp_path / "w.db", [
        ("run_scheduled-task_20261206_130217_7598a3", "94",
         {"session_id": "s_dead", "tool_errors": 2,
          "tool_surface_unavailable": True,
          "acceptance_grade": {"grade": "graded_fail", "score": 0.0}}),
        ("r_real", "94", {"session_id": "s_real",
                          "acceptance_grade": {"grade": "graded_fail", "score": 0.0}}),
    ])

    graded = regrade_runs.regrade(regrade_runs.success_runs(db, "2026-11-01", {"94"}), sessions)
    assert {r["run_id"]: r["grade"] for r in graded} == {
        "run_scheduled-task_20261206_130217_7598a3": regrade_runs.UNUSABLE,
        "r_real": "graded_fail"}, (
        "the marker-carrying run must be reported as an unusable surface and the "
        "unmarked run as the grade its own checks gave it")

    summary = regrade_runs.summarise(graded)
    task = summary["tasks"]["94"]
    assert task["success_runs"] == 2, (
        "both rows are still successes on the record — the marker never rewrites a "
        "status, only what a rate is allowed to read")
    assert task["graded"] == 1 and task["graded_fail"] == 1
    assert task["unusable_tool_surface"] == 1
    assert task["false_completion_rate"] == 1.0, (
        "the whole rate is the run that reached its tools; the dead dispatch "
        "contributes nothing to either side")
    assert summary["pooled"] == {"graded": 1, "graded_fail": 1,
                                 "unusable_tool_surface": 1,
                                 "false_completion_rate": 1.0,
                                 "ci95": summary["pooled"]["ci95"]}


def test_a_task_whose_only_run_was_a_dead_surface_has_no_rate_not_a_zero(
        dead_surface_board):
    """One dead dispatch, graded, and no rate at all — not 1.0 and not 0.0.

    This is the shape that burned task #94 twice over: 1 graded row that was an
    outage read as `false_completion_rate` 1.0 for a weekly task, and pooled 6/187
    for the fleet. Excluding it leaves the task with nothing measured, and
    `summarise` returns None there rather than a number — the same rule
    `false_completion_rate` applies to a source nobody graded, because "0% false
    completions" for a night nothing could be dispatched is the reading this exists
    to prevent.
    """
    tmp_path, sessions = dead_surface_board
    db = _rows(tmp_path / "w.db", [
        ("run_scheduled-task_20261206_130217_7598a3", "94",
         {"session_id": "s_dead", "tool_errors": 2,
          "tool_surface_unavailable": True}),
    ])

    graded = regrade_runs.regrade(regrade_runs.success_runs(db, "2026-11-01", {"94"}), sessions)
    assert [r["grade"] for r in graded] == [regrade_runs.UNUSABLE]
    summary = regrade_runs.summarise(graded)
    task = summary["tasks"]["94"]
    assert task["graded"] == 0 and task["graded_fail"] == 0
    assert task["false_completion_rate"] is None
    assert task["unusable_tool_surface"] == 1
    assert summary["pooled"]["graded"] == 0
    assert summary["pooled"]["false_completion_rate"] is None
    assert summary["pooled"]["unusable_tool_surface"] == 1


def test_the_api_rate_excludes_marked_rows_and_keeps_every_other_grade(tmp_path):
    """The other half of the boundary: `false_completion_rate` over the same column.

    #1085's pilot reads this function, not `regrade_runs.py`, for the same #623 bar,
    so the exclusion has to be applied on both surfaces or the dashboard and #76's
    weekly readout disagree about one night. Three `status='success'` rows for one
    source: one graded fail the runner marked as a dead surface, one graded fail it
    did not, one graded pass. Only the two unmarked rows may count, so the figure is
    1/2 — leaving the marked fail in would give 2/3, and that difference is the whole
    clause. A source whose only graded rows are marked maps to None, not to 0.0: #623
    refuses to report "0% false completions" for a window that graded nothing, and
    excluding a dead night must not manufacture a pass rate out of the hole it leaves.
    """
    db = _rows(tmp_path / "api.db", [
        # (run_id, task_id, meta). `source` is the grouping key the function reads;
        # every autonomy run shares `scheduled-task`, so the two sources below are
        # two tasks' worth of rows, distinguished by task_id for the same read.
        ("a", "94", {"acceptance_grade": {"grade": "graded_fail"},
                     "tool_surface_unavailable": True}),
        ("b", "94", {"acceptance_grade": {"grade": "graded_fail"}}),
        ("c", "94", {"acceptance_grade": {"grade": "graded_pass"}}),
    ])
    with sqlite3.connect(db) as conn:
        by_task = false_completion_rate(conn, since="2026-01-01", by="task_id")
    assert by_task == {"94": 1 / 2}, (
        "the marked fail left the denominator and the numerator; the unmarked fail "
        "and the pass are counted exactly as they were before this item")

    only_dead = _rows(tmp_path / "dead-only.db", [
        ("d", "94", {"acceptance_grade": {"grade": "graded_fail"},
                     "tool_surface_unavailable": True}),
        ("e", "94", {"acceptance_grade": {"grade": "graded_pass"},
                     "tool_surface_unavailable": True}),
    ])
    with sqlite3.connect(only_dead) as conn:
        assert false_completion_rate(conn, since="2026-01-01",
                                     by="task_id") == {"94": None}, (
            "a window with nothing gradable is 'nothing measured', never 0.0")

    usable = _rows(tmp_path / "usable.db", [
        ("f", "94", {"acceptance_grade": {"grade": "graded_fail"}}),
        ("g", "94", {"acceptance_grade": {"grade": "graded_fail"}}),
        ("h", "94", {"acceptance_grade": {"grade": "graded_pass"}}),
        ("i", "94", {"acceptance_grade": {"grade": "no_acceptance"}}),
    ])
    with sqlite3.connect(usable) as conn:
        assert false_completion_rate(conn, since="2026-01-01",
                                     by="task_id") == {"94": 2 / 3}, (
            "an unmarked graded fail on a usable surface is charged exactly as before"
            ", and a run with no acceptance still stays out of the denominator")


def test_wilson_is_none_over_nothing_and_bounded_otherwise():
    assert regrade_runs.wilson(0, 0) is None
    lo, hi = regrade_runs.wilson(0, 20)
    assert lo == 0.0 and 0.15 < hi < 0.17
