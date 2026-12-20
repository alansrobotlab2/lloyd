"""The `[SILENT]` contract is about the run's LAST block, not everything it said.

Why this file exists
--------------------
`run_task` accumulates one string — the join of every `text_delta` of every
agent-loop iteration — and used to read four different verdicts off it,
including the two that decide whether the run asked to be left alone:

    is_silent      = final_response.strip() == "[SILENT]"
    silent_failures = _detect_silent_failures(final_response, ...)

Equality against a join means a run that narrated while it worked — "Now let me
classify the hits" — can never equal the sentinel, whatever it signed off with.
The harness prints that contract into every autonomy prompt, so it was
unreachable for exactly the runs that did work. Measured on this machine over
task #68's records for 2026-09-14/16: 173 records, 104 of which end their
`## Response` on a line that is exactly `[SILENT]`, and 65 of those 104 were
written `silent: false`. The sentinel landed in under 40 % of the runs that
emitted it.

The fix is a second accumulator, not new plumbing: the harness already flushes
one `assistant_message` event per iteration carrying that block's own text
(`app/harness/events.py::assistant_message`, emitted at the end of an iteration
in `app/harness/loop.py`), so `last_block` is a sibling assignment beside the
`text_delta` one.

What stays on the join, deliberately, because other items own it: the `##
Response` body and the transcript (clause 3 below — deciding silence on the last
block must lose nothing), and the `summary` / `response_preview` slicing, which
is #642's, and the empty-response status decision, whose terminal-block half is
#832's. The delivery-side substring test in
`workers/sources/scheduled_task.py` runs against the 300-char head preview and
is #642's to move as well.

The last section (#5340) does move the STATUS, on one shape only: a run whose
terminal block is the sentinel AND which dispatched no tool call at all. That is a
different question from the four above — those ask 'did the run ask to be left
alone', this one asks 'was there any run to leave alone' — and it is bounded the
other way too: a sentinel that followed a tool call, and a tool-less run that
answered in ordinary prose, both stay successes. Read the four `silent: true`
records quoted there before widening either half of that predicate.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import yaml

from app import autonomy

NARRATION = ("Now let me classify the hits against prefs and dedup state.\n\n"
             "**Calendar:** nothing in the window.")
PROSE = "1 new actionable email: invoice from the vet. Injected it."
# A phrase `_SILENT_FAILURE_PATTERNS` matches, sitting in the narration where
# the old scan read it and the new one must not.
INDICATOR = "The probe failed because the media port is unbound."


def _assistant_blocks(*blocks: str, tool_after: int | None = None) -> list[dict]:
    """Build a harness event stream from a sequence of assistant blocks.

    Each block becomes what the real loop emits for one iteration: a
    `text_delta` chunk carrying the block's text plus an `assistant_message`
    flush carrying that block's OWN text — not the accumulation, which is why
    the last one identifies how the run ended. `tool_after` drops a
    tool_call/tool_result pair after that 1-based iteration, because the runs
    this pins are runs that worked before they answered.
    """
    events: list[dict] = []
    for i, text in enumerate(blocks, start=1):
        # Newline-terminated like a real assistant turn. `final_response` is a
        # bare concatenation with no separator inserted, so without this the
        # join would run the blocks together into one line and the fixture
        # would not look like the records it is meant to reproduce.
        text = text + "\n"
        events.append({"type": "text_delta", "text": text})
        events.append({"type": "assistant_message", "text": text,
                       "tool_calls": [], "iteration": i,
                       "finish_reason": "tool_calls" if tool_after == i else "stop"})
        if tool_after == i:
            events.append({"type": "tool_call", "call_id": f"c{i}", "name": "Bash",
                           "args_json": "{}", "summary": "Classifying"})
            events.append({"type": "tool_result", "call_id": f"c{i}",
                           "content": "classified 4 hits"})
    events.append({"type": "result", "stop_reason": "stop",
                   "num_turns": len(blocks), "usage": {}})
    return events


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    """Real `_write_run_record`, pointed off the real runs directory.

    The assertion that matters is what a person greps — `^silent:` in the
    front matter of `autonomy-runs/<id>/<run>.md` — so the record is written
    for real rather than captured as kwargs.
    """
    d = tmp_path / "autonomy-runs"
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", d)
    return d


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Stub everything around `run_task` except the event loop itself."""
    captured: dict = {}

    def _stub(task: dict, events: list[dict]):
        monkeypatch.setattr(autonomy, "_find_task_file", lambda tid: tmp_path / "t.md")
        monkeypatch.setattr(autonomy, "_parse_task_file", lambda p: task)
        monkeypatch.setattr(autonomy, "_load_skill_content", lambda s: "SKILL BODY")
        monkeypatch.setattr(autonomy, "_update_task_field", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_append_activity_log", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_get_model_env", lambda m: {})
        # Watching is a separate mechanism with its own tests; a round of
        # Inner Voice here would only make the fixture slower.
        monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: False)
        # Transcript recording has its own file; here it would only add
        # directories to keep alive.
        monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False)

        async def _run_query(messages, options):
            captured["prompt"] = messages[0]["content"]
            for evt in events:
                yield evt

        class Opts:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        import app.harness as harness_mod
        import app.harness.mcp_pool as mcp_pool
        monkeypatch.setattr(harness_mod, "run_query", _run_query)
        monkeypatch.setattr(harness_mod, "RunOptions", Opts)
        monkeypatch.setattr(mcp_pool, "DEFAULT_LLOYD_MCP_SERVERS", {}, raising=False)
        monkeypatch.setattr("app.prompt_builder.build_system_prompt", lambda **_kw: "SYS")
        monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
        return captured

    return _stub


def _task(task_id: int = 68, **extra) -> dict:
    task = {"id": task_id, "name": "Email & Calendar Triage", "skill_name": "triage",
            "status": "up_next", "timeout_seconds": 300,
            "notify_on_complete": True}
    task.update(extra)
    return task


def _record(runs_dir, task_id: int) -> tuple[dict, str]:
    """(front matter, whole file) for the single run record this test wrote."""
    files = list((runs_dir / str(task_id)).glob("run_*.md"))
    assert len(files) == 1, [p.name for p in files]
    text = files[0].read_text(encoding="utf-8")
    head, fm, body = text.split("---\n", 2)
    assert head == ""
    return yaml.safe_load(fm), body


def _front_silent(runs_dir, task_id: int) -> bool:
    fm, _ = _record(runs_dir, task_id)
    return fm["silent"]


# ── clause 1: narrated, then [SILENT] ────────────────────────────────────────

def test_a_run_that_narrated_and_signed_off_silent_is_recorded_silent(
        harness, runs_dir):
    """The defect, pinned. `silent: false` here is 65 of the 104 sentinel-terminated
    task-#68 records from Sep 14-16 saying the opposite of what the run asked.

    Under the join this fails: `NARRATION + "[SILENT]"` has a non-empty prefix,
    so equality against the sentinel is false and the record says `false`.
    """
    harness(_task(), _assistant_blocks(NARRATION, "[SILENT]", tool_after=1))

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is True
    assert out["meta"]["silent"] is True
    assert _front_silent(runs_dir, 68) is True


def test_the_sentinel_still_honours_the_run_when_no_block_event_arrives(
        harness, runs_dir):
    """The fallback, pinned. `last_block` is None until an
    `assistant_message` is seen, so a stream that carries only `text_delta`
    (which is what every other autonomy test in this suite feeds) keeps the
    pre-existing behaviour instead of reading an empty terminal block.
    """
    harness(_task(), [
        {"type": "text_delta", "text": "[SILENT]"},
        {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}},
    ])

    out = asyncio.run(autonomy.run_task(68))

    assert out["meta"]["silent"] is True
    assert _front_silent(runs_dir, 68) is True


# ── clause 2: a mid-run [SILENT] is not a verdict ────────────────────────────

def test_a_silence_sentinel_earlier_than_the_last_block_does_not_suppress(
        harness, runs_dir):
    """The sentinel counts as the WHOLE terminal block, never as a substring.

    The accumulation here contains `[SILENT]` — asserted below, because that is
    what makes this test fail for the wrong fix as well as the old one: a
    containment test on the join (`"[SILENT]" in final_response`, the form
    `workers/sources/scheduled_task.py` still uses) records this run as silent
    and buries a run that reported an invoice.
    """
    harness(_task(), _assistant_blocks(
        "[SILENT]", "Checked the inbox; nothing yet.", PROSE))

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    assert "[SILENT]" in fm["summary"] or "[SILENT]" in body
    assert fm["silent"] is False
    assert out["meta"]["silent"] is False


def test_a_run_that_ends_in_ordinary_prose_is_not_silent(harness, runs_dir):
    harness(_task(), _assistant_blocks(NARRATION, PROSE, tool_after=1))

    out = asyncio.run(autonomy.run_task(68))

    assert _front_silent(runs_dir, 68) is False
    assert out["meta"]["silent"] is False


# ── clause 3: judging silence on the last block loses no transcript ──────────

def test_the_response_body_still_holds_every_turns_text(harness, runs_dir):
    """Silence is a verdict about the last block; the record is still the whole
    run. Dropping the intermediate narration to make the first assertion pass
    would destroy the only record of what an unattended run did.
    """
    harness(_task(), _assistant_blocks(
        NARRATION, "Reading prefs.", "[SILENT]", tool_after=2))

    asyncio.run(autonomy.run_task(68))

    _, body = _record(runs_dir, 68)
    response = body.split("## Response", 1)[1]
    assert NARRATION in response
    assert "Reading prefs." in response
    assert "[SILENT]" in response
    # The sentinel is the last line a person greps for, exactly as it was
    # before the verdict moved off the join.
    assert [l for l in response.splitlines() if l.strip()][-1].strip() == "[SILENT]"


# ── clause 4: the indicator scan reads the terminal block ────────────────────

def test_an_indicator_only_in_narration_does_not_flag_a_silent_run(harness, runs_dir):
    """`failed because` is a `_SILENT_FAILURE_PATTERNS` hit. Spoken mid-run by
    a run that then declined to be surfaced, it used to brand the run a silent
    failure and write the indicator section into its record.
    """
    harness(_task(), _assistant_blocks(INDICATOR, "[SILENT]"))

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    assert fm["silent_failure_indicators"] == 0
    assert out["meta"]["silent_failure_indicators"] == 0
    assert "Silent failure indicators detected" not in body
    assert fm["silent"] is True


def test_an_indicator_in_the_final_block_still_flags_the_run(harness, runs_dir):
    """Moving the scan must not neuter it: the same phrase, said last, is still
    the thing that stops a clean-looking failure from reading as a success.
    """
    harness(_task(), _assistant_blocks(NARRATION, INDICATOR))

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    assert fm["silent_failure_indicators"] == 1
    assert out["meta"]["silent_failure_indicators"] == 1
    assert "Silent failure indicators detected" in body
    assert fm["silent"] is False


# ── clause 5: the empty-response failure is untouched ────────────────────────

def test_a_run_with_no_assistant_text_is_still_a_failure(harness, runs_dir):
    """#832 owns the terminal-block half of run STATUS; this round changes none
    of it. A run that dispatched a tool and said nothing is still recorded
    failed, its summary still begins "empty response after", and `empty` is
    still in the front matter — the guard that ended a week of phantom
    "successes" from an empty window on 2026-09-01.
    """
    harness(_task(), [
        {"type": "tool_call", "call_id": "c1", "name": "Bash",
         "args_json": "{}", "summary": "Triaging"},
        {"type": "tool_result", "call_id": "c1", "content": "did something"},
        {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}},
    ])

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is False
    assert out["status"] == "failed"
    assert out["error"].startswith("empty response after")
    fm, _ = _record(runs_dir, 68)
    assert fm["status"] == "failed"
    assert fm["empty"] is True


def test_empty_assistant_blocks_do_not_make_an_empty_run_look_silent(
        harness, runs_dir):
    """`assistant_message` events with no text leave `last_block` as None, so an
    empty run cannot reach the success path and be judged on a terminal block
    that never existed.
    """
    harness(_task(), [
        {"type": "assistant_message", "text": "", "tool_calls": [], "iteration": 1},
        {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}},
    ])

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is False
    assert out["error"].startswith("empty response after")
    fm, _ = _record(runs_dir, 68)
    assert fm["empty"] is True
    # `silent` is never written on the failure path at all: no verdict was made.
    assert "silent" not in fm


# ── #5003: what acceptance grades moved; the sentinel did not ─────────────────

#: Task #24's mandated verdict line, and the closing sentence that
#: `skills/turn-end-todo-bookkeeping` requires once the Inner Voice guard has had
#: the run mark its todos completed. Since #5003 a `regex`/`contains` acceptance
#: check is scored on VERDICT; `terminal_text`, which the sentinel and the
#: indicator scan read, is still SIGN_OFF.
VERDICT = "Task #24 Data Pipeline ran. PIPELINE_RESULT status=ran files_processed=7"
SIGN_OFF = "All six steps closed; list cleared."
PIPELINE_CHECK = {"objective_checks": [{"type": "regex", "value": r"PIPELINE_RESULT"}]}


def _guarded_run(*, sign_off: str = SIGN_OFF) -> list[dict]:
    """VERDICT, a bookkeeping round, then the sign-off.

    One `assistant_message` flush per iteration as the real loop emits them, each
    carrying its OWN calls: the guard's `TodoWrite` is a whole iteration of its
    own with no text of its own, which is what puts the sign-off one call away
    from the verdict rather than one paragraph away.
    """
    events = [{"type": "text_delta", "text": VERDICT + "\n"},
              {"type": "assistant_message", "text": VERDICT + "\n",
               "tool_calls": [], "iteration": 1, "finish_reason": "tool_calls"},
              {"type": "assistant_message", "text": "",
               "tool_calls": [{"name": "TodoWrite"}],
               "iteration": 2, "finish_reason": "tool_calls"},
              {"type": "tool_call", "call_id": "b1", "name": "TodoWrite",
               "args_json": "{}", "summary": "Closing the list"},
              {"type": "tool_result", "call_id": "b1",
               "content": "All items were completed, so the list has been cleared."}]
    if sign_off:
        events += [{"type": "text_delta", "text": sign_off + "\n"},
                   {"type": "assistant_message", "text": sign_off + "\n",
                    "tool_calls": [], "iteration": 3, "finish_reason": "stop"}]
    events.append({"type": "result", "stop_reason": "stop", "num_turns": 3,
                   "usage": {}})
    return events


def test_a_guarded_run_grades_its_verdict_and_is_still_judged_on_its_sign_off(
        harness, runs_dir):
    """The two surfaces, held apart by one run.

    Task #24's 2026-12 prose fails graded `graded_fail` because the grader read
    SIGN_OFF; widening it to VERDICT must not move the four readers #1507 put on
    the true last block. Here `silent` is false because SIGN_OFF is ordinary
    prose, and the `## Response` body still ends on it.
    """
    harness(_task(acceptance=PIPELINE_CHECK), _guarded_run())

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    assert fm["silent"] is False and out["meta"]["silent"] is False
    assert fm["silent_failure_indicators"] == 0
    assert out["meta"]["acceptance_grade"]["grade"] == "graded_pass"
    response = body.split("## Response", 1)[1]
    assert VERDICT in response
    assert [l for l in response.splitlines() if l.strip()][-1].strip() == SIGN_OFF


def test_a_guarded_run_that_signs_off_silent_is_still_recorded_silent(
        harness, runs_dir):
    """The edge that would be a regression: widening the graded block past a
    `[SILENT]` sign-off would un-silence runs that asked not to be surfaced, so
    the sentinel keeps reading the last block while the grade reads the one the
    bookkeeping round sits across.
    """
    harness(_task(acceptance=PIPELINE_CHECK), _guarded_run(sign_off="[SILENT]"))

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    assert fm["silent"] is True and out["meta"]["silent"] is True
    assert out["meta"]["acceptance_grade"]["grade"] == "graded_pass"
    assert [l for l in body.split("## Response", 1)[1].splitlines()
            if l.strip()][-1].strip() == "[SILENT]"


# ── #5340: a `[SILENT]` sign-off that never dispatched a tool ─────────────────
#
# The two records one run left, and they disagree:
# `~/lloyd-data/autonomy-runs/108/run_108_20261219_212704.md` is `status: success`
# with `silent: true`, `num_turns: 1`, `duration_seconds: 6.2` and zero tool calls,
# and its `workers.db` row `run_scheduled-task_20261219_212703_6b10db` (queue_id
# 36071) carries `summary` and `response_json` both `"\n\n[SILENT]"`. Task #108 is
# the solidcraft repo sync; the run that "completed" reached no tool at all, and
# `~/Projects/solidcraft/.git/FETCH_HEAD` is stamped `2026-12-18 13:26:11 -0800` —
# the PREVIOUS run's own minute — so no fetch happened on the 19th. The decline was
# real; the completion was not. What booked it as a completion is this file's own
# `silent` flag read as a verdict on delivery, with nothing asking whether the run
# had done anything to deliver news about.
#
# The false-positive bound, so nobody has to re-derive it: of the 1374 retained
# records in `~/lloyd-data/autonomy-runs` that carry a `silent` key, exactly 4 are
# `silent: true`. Three of them worked first and legitimately declined delivery —
# `run_24_20261219_150312` (1015.4 s, 49 turns), `run_53_20261208_100907` (921.1 s,
# 52 turns) and `run_53_20261214_203743` (1394.2 s, 53 turns) — so the predicate
# below is the sentinel AND the absence of a tool call, and it fires on one run in
# 1374. Reading the sentinel alone would fail all three of those; reading the
# absence of tools alone would fail a run that had nothing to do but say so.

def test_a_silent_sign_off_that_dispatched_no_tool_call_is_recorded_failed(
        harness, runs_dir):
    """Clause 1. `[SILENT]` declines DELIVERY; it has never been a claim that the
    task ran. A run that signed off without reaching a tool cannot know whether
    there was anything to report, because it looked at nothing.

    Under the code being changed this fails: the sentinel path wrote
    `status: success`, `failure_count: 0`, `last_run` stamped and the task back to
    `up_next`, which is precisely the state in which nothing downstream alerts —
    #108 sat at 0 failures and 0 consecutive failures across the whole 7-day window
    while its daily fetch did not run.
    """
    harness(_task(), _assistant_blocks("[SILENT]"))

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is False
    assert out["status"] == "failed", (
        "a sentinel with no tool call behind it is zero work, and zero work is not "
        "a completion; the record a person greps has to say so too")
    fm, body = _record(runs_dir, 68)
    assert fm["status"] == "failed"
    assert fm["silent"] is True, (
        "the decline still stands and is still the reason no notification fired; "
        "what changed is the run's status, not the sentinel's meaning")
    assert out["meta"]["silent"] is True
    assert "[SILENT]" in body, "the record has to show the block it judged"


def test_the_zero_work_silent_failure_is_infra_and_spends_no_retry_budget(
        harness, runs_dir, monkeypatch):
    """Clause 2. The retry budget belongs to the task; this shape is the model
    signing off, which is the same charge the empty-response branch already makes
    for a fast, tool-less turn (`infra = (not saw_tool_call) and duration <
    _INFRA_EMPTY_MAX_SECONDS`). Reclassifying it as `task` would let a model that
    stubs out nightly disable its own schedule, which is the fleet-wide disable
    `1d1bbb6` exists to prevent.

    A task starting at `failure_count: 2` of `max_retries: 5`, because `0 → 1` is
    the same assertion wearing the fixture's own default clothes.
    """
    fields_written: list[dict] = []

    def _spy(_task_id, **fields):
        fields_written.append(fields)

    harness(_task(failure_count=2, max_retries=5), _assistant_blocks("[SILENT]"))
    # Re-patched after `harness`, which installs its own no-op for this symbol.
    monkeypatch.setattr(autonomy, "_update_task_field", _spy)

    out = asyncio.run(autonomy.run_task(68))

    assert out["failure_kind"] == "infra"
    fm, _ = _record(runs_dir, 68)
    assert fm["failure_kind"] == "infra"
    assert fm["failure_count"] == 2, (
        f"the record carries the count the next task failure will be counted "
        f"against, unchanged; got {fm.get('failure_count')}")
    assert out["disabled"] is False
    assert not [f for f in fields_written if "failure_count" in f], (
        f"the task file was written a spent budget; the calls were "
        f"{fields_written}")
    assert [f for f in fields_written if "infra_failure_count" in f], (
        "the failure went down the infra route rather than merely being labelled "
        "it, so #1085's bounded rest is what applies here")


def test_the_zero_work_silent_record_names_the_sentinel_not_the_empty_wording(
        harness, runs_dir):
    """Clause 3. Two different things a reader has to be able to tell apart: a turn
    that returned no text at all (the server said nothing) and a turn that said
    exactly `[SILENT]` and reached no tool (the model declined, having done nothing).
    Before this they were one summary string, and the only text difference was that
    one of them had the word "empty" in it.
    """
    harness(_task(), _assistant_blocks("[SILENT]"))

    out = asyncio.run(autonomy.run_task(68))

    fm, body = _record(runs_dir, 68)
    summary = str(fm["summary"])
    assert "[SILENT]" in summary, f"summary was {summary!r}"
    assert "0 tool call" in summary, f"summary was {summary!r}"
    assert not summary.startswith("empty response"), (
        f"the empty-response wording has to stay the empty-response wording, or "
        f"'the server returned nothing' and 'the model signed off having done "
        f"nothing' collapse into one row; summary was {summary!r}")
    assert "empty" not in fm, (
        "`empty: true` is the empty-turn marker and this turn was not empty — it "
        f"returned the sentinel itself; keys were {sorted(fm)}")
    assert "[SILENT]" in str(out["error"]) and "0 tool call" in str(out["error"])
    assert "## Why this is recorded as a failure" in body, (
        "the record has to say which way it went where a person reads it, not only "
        "in front matter")


def test_a_silent_sign_off_that_dispatched_a_tool_call_is_still_a_success(
        harness, runs_dir):
    """Clause 4. The three legitimate `silent: true` records of the 1374 —
    `run_24_20261219_150312` (1015.4 s, 49 turns), `run_53_20261208_100907` (921.1 s,
    52 turns) and `run_53_20261214_203743` (1394.2 s, 53 turns) — all did the work
    and then declined to be surfaced. A guard that read the sentinel alone would
    fail every one of them and, worse, charge three healthy tasks with failures.
    """
    harness(_task(), _assistant_blocks(NARRATION, "[SILENT]", tool_after=1))

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is True
    fm, _ = _record(runs_dir, 68)
    assert fm["status"] == "success"
    assert fm["silent"] is True
    assert "failure_kind" not in fm, (
        "a run that worked and declined delivery is not a failure at all, so it "
        "carries no failure classification")


def test_a_zero_tool_run_that_returned_ordinary_prose_is_still_a_success(
        harness, runs_dir):
    """Clause 5. The guard reads the sentinel, not the absence of tools. Plenty of
    tasks have nothing to do and say so in prose without ever opening a tool — a
    guard keyed on the zero would fail every quiet night the fleet has ever had.
    """
    harness(_task(), _assistant_blocks(PROSE))

    out = asyncio.run(autonomy.run_task(68))

    assert out["success"] is True
    fm, _ = _record(runs_dir, 68)
    assert fm["status"] == "success"
    assert fm["silent"] is False
    assert "failure_kind" not in fm


def test_the_zero_work_silent_failure_survives_the_adapter_onto_the_runs_row(
        harness, monkeypatch, tmp_path):
    """The process boundary the item's own evidence sits on: `run_task` →
    `workers/sources/scheduled_task.py::execute` → `workers.pool.normalize_result`
    → `runs.status` / `runs.meta_json` in `workers.db`.

    The row this change is about, `run_scheduled-task_20261219_212703_6b10db`, is
    `status: success` THERE, with `summary` and `response_json` both
    `"\n\n[SILENT]"` — and `execute` ends in a hand-written whitelist that lifts
    named keys only, which is how `claims` was severed from its verifier (#945). A
    verdict that lived only in `run_task`'s dict would die on that whitelist and the
    fix would be a no-op in production, so the assertion that matters is on the
    normalised row, not on the dict.
    """
    from workers import sources
    from workers.pool import normalize_result
    from workers.sources import scheduled_task

    harness(_task(failure_count=2, max_retries=5), _assistant_blocks("[SILENT]"))
    result = asyncio.run(autonomy.run_task(68))
    assert result["status"] == "failed" and result["failure_kind"] == "infra", (
        "the guard never fired, so the row below would be asserted against a run "
        "that was never a failure")

    async def _run_task(_task_id, max_duration=None):
        return result

    monkeypatch.setattr(autonomy, "run_task", _run_task)
    monkeypatch.setattr(scheduled_task, "_vllm_healthy", lambda *_a, **_k: True,
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_discord_notify_task_complete",
                        _no_notify, raising=False)
    monkeypatch.setattr(scheduled_task, "_find_task_file",
                        lambda _tid: tmp_path / "108-solidcraft-repo-sync.md",
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_parse_task_file",
                        lambda _p: {"id": "108", "name": "solidcraft-repo-sync",
                                    "status": "up_next", "frequency": "daily",
                                    "notify_on_complete": False}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {})

    item = SimpleNamespace(
        id=36071, source="scheduled-task",
        payload={"task_id": "108", "attempt": 1, "max_attempts": 2},
        run_id="run_scheduled-task_20261219_212703_6b10db")
    norm = normalize_result(item, asyncio.run(scheduled_task.execute(item)))

    assert norm["status"] == "failed", (
        f"the queue row still reads the run as a completion; status was "
        f"{norm['status']!r}")
    assert norm["meta"].get("failure_kind") == "infra", (
        f"`failure_kind` did not survive the adapter into what becomes "
        f"`runs.meta_json`; meta was {norm['meta']}")
    assert "[SILENT]" in norm["summary"] and "0 tool call" in norm["summary"], (
        f"the row's summary is the one thing the fleet watchdog prints; it was "
        f"{norm['summary']!r}")


async def _no_notify(*_a, **_k):
    return None
