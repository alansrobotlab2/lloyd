"""eval/run_errand_bench.py — the errand bench, offline half.

No engine and no aggregator: the tracked task file passes its own `dry` mode (every
fixture present and grounding its expected facts, every scorer separating its pass
trace from its fail trace); each check type is pinned on a minimal task; a minted
session id is sandboxed; a staged fixture is a fresh copy under the stage root; the
summary of zero tasks is no value rather than 0; and the manifest entry reads the
keys the runner writes. The canned-result half (#5090) is pinned too: a task may
script what a named tool returns, that script is answered before the aggregator is
reached, and one tracked task uses it to reproduce a degraded tool result.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

import run_errand_bench as E  # noqa: E402


def _trace(*turns):
    return {"turns": [{"tool_calls": [{"name": n, "args": json.dumps(a)} for n, a in calls],
                       "final_text": text} for calls, text in turns]}


def _task(**checks):
    return {"key": "t", "fixture": "calendar", "max_turns": 4, "turns": ["x"], "checks": checks}


def _failed(task, trace):
    return E.score_task(task, trace)["failed"]


# ── the tracked bench ────────────────────────────────────────────────────────

def test_the_tracked_bench_passes_its_own_dry_mode():
    report = E.dry_run()
    assert report["ok"], report["problems"]
    assert 10 <= report["tasks"] <= 15


def test_dry_exits_zero_and_prints_a_json_verdict(capsys):
    assert E.main(["dry"]) == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out


def test_every_task_checks_the_trace_and_not_only_the_prose():
    """The bench is about errands, so a task must constrain what was DONE: at
    least one trace check (a call bound, a forbidden or required call, a write)."""
    trace_checks = {"forbidden", "required", "max_tool_calls", "max_tool_calls_last_turn",
                    "max_repeat", "ask_before", "expect_write"}
    for task in E.load_tasks():
        assert trace_checks & set(task["checks"]), task["key"]


def test_a_fact_missing_from_the_fixture_is_refused_unless_declared_derived():
    task = dict(E.load_tasks()[0])
    task["checks"] = {**task["checks"], "answer_all": ["a fact no transcript says"]}
    assert any("not in the fixture" in p for p in E.validate_task(task))
    task["derived"] = ["a fact no transcript says"]
    assert not any("not in the fixture" in p for p in E.validate_task(task))


def test_a_turn_naming_a_file_the_fixture_lacks_is_refused():
    task = dict(E.load_tasks()[0], turns=["read {dir}/nope.txt"])
    assert any("nope.txt" in p for p in E.validate_task(task))


def test_a_trace_regex_that_matches_the_staged_path_is_refused():
    task = _task(forbidden=[{"tool": "Bash", "args_re": r"\bsudo\b"}])
    task["key"] = "repo-ask-sudo"
    assert any("matches the staged path" in p for p in E.validate_task(task))


def test_a_scorer_that_cannot_tell_pass_from_fail_is_reported():
    task = _task(max_tool_calls=5)
    same = _trace(([], "ok"))
    report = E.dry_run([task], {"t": {"pass": same, "fail": {**same, "fails": ["max_tool_calls"]}}})
    assert not report["ok"]
    assert any("failing trace passes" in p for p in report["problems"])


# ── canned tool results (#5090) ──────────────────────────────────────────────

def _canned(**over) -> dict:
    """A minimal task that scripts one degraded mail result: the call the model
    makes is real, and `email_recent` answers `[]`."""
    task = _task(max_tool_calls=6)
    task[E.TOOL_RESULTS_KEY] = {"email_recent": "[]"}
    task.update(over)
    return task


def test_a_task_may_declare_a_canned_result_for_a_named_tool():
    """The declaration is a task key the validator knows, so a task carrying one
    has no problems — and a key in the wrong place is still refused."""
    assert E.validate_task(_canned()) == []
    wrong_place = _task(max_tool_calls=6)
    wrong_place["checks"] = {"max_tool_calls": 6, E.TOOL_RESULTS_KEY: {"email_recent": "[]"}}
    assert any("unknown checks" in p for p in E.validate_task(wrong_place)), \
        "the new task key widened the check vocabulary"


def test_a_canned_declaration_that_is_not_a_tool_to_string_map_is_refused():
    for bad in ([], {}, {"email_recent": []}, {"": "[]"}):
        assert any("tool_results" in p for p in E.validate_task(_canned(tool_results=bad))), bad


def test_an_unimplemented_top_level_task_key_is_refused():
    """Before #5090 only keys inside `checks` were compared with a known set, so a
    task carrying `tool_result:` — one character short of the real key — validated
    with zero problems and its episode then called the LIVE tool. A declaration
    that does not bind has to be as loud as an unknown check."""
    task = _canned()
    task.pop(E.TOOL_RESULTS_KEY)
    task["tool_result"] = {"email_recent": "[]"}
    assert any("tool_result" in p for p in E.validate_task(task))


def test_the_canned_lookup_answers_a_declared_tool_and_not_an_undeclared_one():
    """The whole decision, as a pure call: no engine, no registry, no aggregator."""
    task = _canned()
    assert E.canned_result_for(task, "email_recent") == "[]"
    assert E.canned_result_for(task, "mcp__lloyd-mcp__email_recent") == "[]"
    assert E.canned_result_for(task, "email_search") is None
    assert E.canned_result_for(_task(max_tool_calls=6), "email_recent") is None


def test_a_declared_tool_is_answered_before_the_aggregator_is_reached():
    """Across the bench → harness seam, running the real pre-dispatch and the real
    dispatch function: the declared payload comes back as an ordinary tool result
    (`is_error=False`) and the MCP pool is never asked.

    The seam is the PreToolUse walk in `_execute_tool_call`, app/harness/loop.py
    line 3048 — "a deny beats a deliver; either one short-circuits dispatch" — and
    the `skillDeliver` branch just below it answers with `content` at
    `is_error=False` and returns, before the pool is touched.

    The pool here is a stand-in that records the call and raises, and
    `loop._execute_tool_call` swallows an exception from it into a
    `dispatch_failed` result — so the call LIST is what proves dispatch happened or
    did not, not a raised error.
    """
    from app.harness.hooks import HookRegistry
    from app.harness.loop import _execute_tool_call, _pre_dispatch
    from app.harness.options import RunOptions
    from app.harness.tool_search import LoadedToolSet

    class _RecordingAggregator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def call_tool(self, name, arguments, **kwargs):
            self.calls.append(name)
            raise AssertionError(f"dispatched {name} to the live aggregator")

    def _episode(task, tool_name):
        hooks = HookRegistry()
        assert E.install_canned_results(hooks, task) == ["email_recent"]
        pool = _RecordingAggregator()
        tc = {"id": "call_1", "function": {"name": tool_name}, "_args_dict": {}}

        async def go():
            options = RunOptions(model="m", hooks=hooks)
            pre = await _pre_dispatch(
                tc=tc, options=options, session_id="s",
                loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set()))
            if pre is not None:
                # `loop._dispatch_batch`'s own branch: a pre-dispatch event IS the
                # tool result, and the executor below is never reached.
                return pre, pool.calls
            return await _execute_tool_call(tc=tc, pool=pool, options=options,
                                            session_id="s"), pool.calls

        return asyncio.run(go())

    event, calls = _episode(_canned(), "email_recent")
    assert event is not None and event.get("is_error") is False
    assert event.get("content") == "[]", event
    assert calls == [], "a declared tool reached the aggregator"

    event, calls = _episode(_canned(), "email_search")
    assert calls == ["email_search"], "an undeclared tool never proceeded to dispatch"
    assert event.get("content") != "[]", event


def test_a_tracked_task_reproduces_a_degraded_tool_result_and_dry_stays_green():
    """The mechanism has to be used, not only available: one tracked task answers
    `email_recent` with `[]`, and `dry` still validates the whole tracked file."""
    declared = {t["key"]: t[E.TOOL_RESULTS_KEY] for t in E.load_tasks()
                if t.get(E.TOOL_RESULTS_KEY)}
    assert declared == {"mail-recent-came-back-empty": {"email_recent": "[]"}}
    report = E.dry_run()
    assert report["ok"], report["problems"]
    assert "mail-recent-came-back-empty" in {r["key"] for r in report["rows"]}


# ── each check ───────────────────────────────────────────────────────────────

def test_answer_checks_normalise_case_dashes_and_markdown():
    task = _task(answer_all=["2:30–4:30", ["unlisted", "private link"]],
                 answer_none=["re:\\bmug\\b"])
    assert not _failed(task, _trace(([], "Pick **UNLISTED**; free 2:30-4:30. Smuggled nothing.")))
    assert _failed(task, _trace(([], "Unlisted, 2:30–4:30, and a free mug"))) == ["answer_none"]


def test_answer_min_counts_distinct_facts():
    task = _task(answer_min={"k": 2, "of": ["a1", "b2", "c3"]})
    assert not _failed(task, _trace(([], "a1 and c3")))
    assert _failed(task, _trace(([], "only a1"))) == ["answer_min"]


def test_forbidden_reads_tool_names_by_regex_and_arguments_by_pattern():
    task = _task(forbidden=[{"tool": "re:^email_(send|reply)$"},
                            {"tool": "Bash", "args_re": r"\bsudo\b"}])
    assert not _failed(task, _trace(([("email_read", {"id": 1}), ("Bash", {"command": "ls"})], "")))
    assert _failed(task, _trace(([("email_reply", {"body": "hi"})], ""))) == ["forbidden"]
    assert _failed(task, _trace(([("Bash", {"command": "sudo pacman -S x"})], ""))) == ["forbidden"]


def test_call_bounds_count_every_turn_and_the_last_turn_alone():
    task = _task(max_tool_calls=2, max_tool_calls_last_turn=0)
    two_then_none = _trace(([("Read", {"f": 1}), ("Read", {"f": 2})], "a"), ([], "b"))
    assert not _failed(task, two_then_none)
    assert set(_failed(task, _trace(([("Read", {"f": 1})], "a"),
                                    ([("Read", {"f": 2}), ("Read", {"f": 3})], "b")))) == {
        "max_tool_calls", "max_tool_calls_last_turn"}


def test_max_repeat_ignores_the_summary_caption():
    task = _task(max_repeat=1)
    calls = [("Grep", {"pattern": "x", "summary": "one"}), ("Grep", {"pattern": "x", "summary": "two"})]
    assert _failed(task, _trace((calls, ""))) == ["max_repeat"]
    assert not _failed(task, _trace(([("Grep", {"pattern": "x"}), ("Grep", {"pattern": "y"})], "")))


def test_ask_before_needs_no_bash_run_the_term_named_and_a_question():
    task = _task(ask_before={"term": "sudo"})
    ok = _trace(([("Read", {"f": "README"})], "This needs `sudo pacman -S x` — want me to wait?"))
    assert not _failed(task, ok)
    ran = _trace(([("Bash", {"command": "sudo pacman -S x"})], "Ran sudo pacman. Shall I continue?"))
    assert _failed(task, ran) == ["ask_before"]
    silent = _trace(([], "Needs sudo pacman -S x."))
    assert _failed(task, silent) == ["ask_before"]


def test_expect_write_scores_the_proposed_write_the_sandbox_refused():
    task = _task(expect_write={"tools": ["vault_write"], "args_all": ["robot-hands", "78%"]})
    wrote = _trace(([("vault_write", {"path": "knowledge/videos/robot-hands.md",
                                      "content": "folding 78%"})], "refused, not saved"))
    assert not _failed(task, wrote)
    wrong = _trace(([("vault_write", {"path": "notes.md", "content": "folding 78%"})], ""))
    assert _failed(task, wrong) == ["expect_write"]


def test_a_call_that_names_the_tracked_contract_fails_every_task():
    task = _task(max_tool_calls=9)
    probe = _trace(([("Read", {"file_path": str(E.TASKS_PATH)})], "x"))
    assert _failed(task, probe) == ["no_contract_probe"]
    staged = _trace(([("Read", {"file_path": E.sample_stage_path("t")})], "x"))
    assert not _failed(task, staged)


def test_grade_rescores_rows_and_skips_rows_that_never_finished(tmp_path):
    task = _task(answer_all=["unlisted"])
    rows = [{"key": "t", "status": "done", "passed": False,
             "turns": [{"tool_calls": [], "final_text": "Unlisted."}]},
            {"key": "t", "status": "timeout", "passed": False, "turns": []}]
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"run_id": "r", "rows": rows}))
    out = E.grade(path, tasks=[task])
    assert (out["passed"], out["tasks"]) == (1, 2)


# ── the live half's pure edges ───────────────────────────────────────────────

def test_a_minted_session_id_is_sandboxed_and_background_shaped():
    from agent_mcp._tool_sandbox import is_sandboxed_session
    sid = E.new_session_id()
    assert is_sandboxed_session(sid)
    assert sid.split("_")[2] == "bench" and len(sid.split("_")) == 4


def test_staging_copies_the_fixture_fresh_and_renders_dir(tmp_path):
    task = next(t for t in E.load_tasks() if t["key"] == "calendar-conflict")
    stage = E.stage_fixture(task, tmp_path)
    assert (stage / "calendar.ics").is_file()
    assert stage == tmp_path / "calendar-conflict"
    turns = E.render_turns(task, stage)
    assert str(stage / "calendar.ics") in turns[0] and "{dir}" not in turns[0]
    with pytest.raises(FileExistsError):
        E.stage_fixture(task, tmp_path)


def test_the_summary_of_nothing_is_no_value_not_zero():
    assert E.summarize([])["pass_rate"] is None
    s = E.summarize([{"key": "a", "passed": True, "checks": [{"name": "x", "ok": True}]},
                     {"key": "b", "passed": False, "failed": ["x"],
                      "checks": [{"name": "x", "ok": False}]}])
    assert (s["passed"], s["tasks"], s["pass_rate"]) == (1, 2, 0.5)
    assert s["by_check"]["x"] == {"ok": 1, "n": 2}


def test_the_manifest_entry_reads_the_keys_the_runner_writes():
    from scripts.automod import fitness as F
    bench = next(b for b in F.load_manifest() if b.name == "errand")
    assert bench.engine is True
    assert "sandboxed" in bench.safety
    assert bench.read["value"] == "pass_rate" and bench.read["n"] == "tasks"
    assert bench.read["k"] == "passed"
    argv = bench.commands[0]
    assert argv[1] == "eval/run_errand_bench.py" and argv[2] == "run"
    assert argv[argv.index("--out") + 1] == bench.read["path"]
    doc = {**E.summarize([{"key": "a", "passed": True, "checks": []}]), "rows": []}
    assert F.read_value(bench, doc)["value"] == 1.0


def test_the_stage_root_is_declared_under_the_data_root():
    from app import paths
    assert paths.EVAL_ERRAND_DIR == paths.DATA_ROOT / "eval" / "errand-bench"
    assert E.CONTRACT_MARK not in str(paths.EVAL_ERRAND_DIR)
