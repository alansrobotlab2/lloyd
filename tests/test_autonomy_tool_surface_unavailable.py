"""A run that reached a turn with no working tool is marked, not blamed (#4920).

The row this exists for is `run_scheduled-task_20261206_130217_7598a3` — task #94
(referential integrity ledger), 2026-12-06T13:02:17Z, 13.7 s, 2 turns. It attempted
two tool calls, `mcp__lloyd__autonomy_get_task` and `mcp__lloyd__vault_read`, and
both results read `server 'lloyd' not open`. Its terminal text was "Task #94 did not
run." It was recorded `status: success`, `tool_errors: 2`,
`silent_failure_indicators: 0`, graded `graded_fail` score 0.5, and #76's weekly
regrade charged task #94 `false_completion_rate` 0.1429 — above #623's 10% bar — on
the strength of that one row out of seven graded.

Nothing in the tree reached that shape. The loop's toolless-turn guard
(`app/harness/loop.py`) fires only when NO server advertised a tool, and that
catalog advertised plenty; `_failure_kind_of` in `app/autonomy.py` — the #1807 fix,
`1cf090af` — is reached only through a RAISED exception, and this turn raised none,
because the model answered in prose. The silent-failure detector greps the agent's
PROSE, and the prose here was an honest statement that nothing ran. What was already
in hand at the record site, and used for neither, was `tool_errors` and the run's
clean tool results. Those two numbers are now the reading.

The marker changes no status, no retry and no schedule. What it changes is a
denominator — see `tests/test_run_acceptance_regrade.py` and
`tests/test_autonomy_discovery_infra_kind.py` for the two places that read it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import autonomy  # noqa: E402
from app.tool_surface import TOOL_SURFACE_KEY, unusable_tool_surface  # noqa: E402

# The two results the 2026-12-06 dispatch really got, verbatim from
# `~/lloyd-data/autonomy-runs/94/run_94_20261206_130217.md`. An error result's text
# is what `MCPPool.call_tool` raises for a server it has not opened
# (`app/harness/mcp_pool.py`), and `tool_errors` stores that content — so this is
# the string the predicate has to match: prefixed by the tool name, unanchored, the
# refused name inside single quotes.
DEAD_GET_TASK = "mcp__lloyd__autonomy_get_task: server 'lloyd' not open"
DEAD_VAULT_READ = "mcp__lloyd__vault_read: server 'lloyd' not open"

# Task #94's own block: a `tool_called: Bash` check plus a regex over the terminal
# text, the two that dispatch failed. The regex is why the grade lands
# `graded_fail` rather than `not_measurable` in the nodes below — its final text
# always misses — so a marker and a real graded fail sit on one record exactly as
# they did on that run.
TASK_BODY = r"""---
id: 94
name: Referential integrity ledger
status: up_next
frequency: daily
model: primary
skill_name: referential-integrity-ledger
acceptance:
  objective_checks:
    - {type: tool_called, value: Bash}
    - {type: regex, value: "referential integrity: run \\d+"}
---

Run the referential integrity ledger.
"""

# The same task with no `acceptance:` block, for the node that proves the marker
# does not need a grade to exist: #623's `no_acceptance` run carries no grade key.
TASK_BODY_NO_ACCEPTANCE = r"""---
id: 94
name: Referential integrity ledger
status: up_next
frequency: daily
model: primary
skill_name: referential-integrity-ledger
---

Run the referential integrity ledger.
"""


def _dead(name: str, call_id: str) -> list[dict]:
    """One tool call whose result was the pool's not-open refusal."""
    return [{"type": "tool_call", "call_id": call_id, "name": name,
             "args_json": "{}", "summary": f"Reading {name}"},
            {"type": "tool_result", "call_id": call_id, "name": name,
             "content": f"{name}: server 'lloyd' not open", "is_error": True}]


def _answered(name: str, call_id: str, content: str = '{"ok": true}') -> list[dict]:
    """One tool call that round-tripped and came back without `is_error`."""
    return [{"type": "tool_call", "call_id": call_id, "name": name,
             "args_json": "{}", "summary": f"Reading {name}"},
            {"type": "tool_result", "call_id": call_id, "name": name,
             "content": content, "is_error": False}]


def _errored(name: str, call_id: str, content: str) -> list[dict]:
    """One tool call that failed for a reason OTHER than a closed server."""
    return [{"type": "tool_call", "call_id": call_id, "name": name,
             "args_json": "{}", "summary": f"Running {name}"},
            {"type": "tool_result", "call_id": call_id, "name": name,
             "content": content, "is_error": True}]


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    """Drive the REAL `run_task` over a scripted stream; record written for real.

    Everything AROUND the turn is stubbed — the turn loop and the record writer are
    the code under test, and the claim is about what lands on disk and, one hop
    later, in `runs.meta_json`. The same shape as `real_run` in
    `tests/test_autonomy_run_record.py`, which pins #2619's alarm marker on these
    same two surfaces.
    """
    def _stub(events: list[dict], final_text: str, *,
              task_body: str = TASK_BODY, task_id: int = 94):
        task_file = tmp_path / f"{task_id}-referential-integrity-ledger.md"
        task_file.write_text(task_body, encoding="utf-8")
        monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
        monkeypatch.setattr(autonomy, "_find_task_file", lambda tid: task_file)
        monkeypatch.setattr(autonomy, "_load_skill_content", lambda s: "SKILL BODY")
        monkeypatch.setattr(autonomy, "_update_task_field", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_append_activity_log", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_get_model_env", lambda m: {})
        monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: False)
        monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False)
        monkeypatch.setattr("app.prompt_builder.build_system_prompt",
                            lambda **_kw: "SYS")
        monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")

        # The 2026-12-06 transcript's shape: an opening line, one reply per result,
        # then the terminal block. The whole stream is built here rather than
        # passed in because the marker is decided at the RECORD site — after the
        # loop stops and before anything is written — so a fixture that returned
        # early would be testing the predicate and not the booking.
        stream: list[dict] = [{"type": "text_delta",
                               "text": "I will run the resolver now."}]
        for event in events:
            stream.append(event)
            if event["type"] == "tool_result":
                stream.append({"type": "text_delta",
                               "text": f"Result received for {event['name']}."})
        stream.append({"type": "assistant_message", "text": final_text,
                       "tool_calls": [], "iteration": 2, "finish_reason": "stop"})
        stream.append({"type": "result", "stop_reason": "stop", "num_turns": 2,
                       "usage": {"input_tokens": 100, "output_tokens": 20}})

        async def _run_query(messages, options):
            for evt in stream:
                yield evt

        class Opts:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        import app.harness as harness_mod
        import app.harness.mcp_pool as mcp_pool
        monkeypatch.setattr(harness_mod, "run_query", _run_query)
        monkeypatch.setattr(harness_mod, "RunOptions", Opts)
        monkeypatch.setattr(mcp_pool, "DEFAULT_LLOYD_MCP_SERVERS", {}, raising=False)

        result = asyncio.run(autonomy.run_task(task_id))
        records = sorted((tmp_path / "runs" / str(task_id)).glob("*.md"))
        assert records, f"no run record under {tmp_path / 'runs'} — the writer did not run"
        return result, records[-1].read_text(encoding="utf-8")

    return _stub


def _front_matter(record_text: str) -> dict:
    lines = record_text.split("\n")
    return yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))


# --------------------------------------------------------------------------- #
# Clause 1: the marker is written, to both surfaces, beside the success claim.  #
# --------------------------------------------------------------------------- #

def test_a_run_whose_every_tool_call_was_refused_is_marked_unusable(dispatch):
    """Two calls, both refused `server 'lloyd' not open`, nothing clean: #4920's run.

    Asserted on the record FILE and on the dict the worker pool receives, because
    those are the two surfaces the item names: the run record's front matter, which
    a person greps, and `runs.meta_json`, the only thing the later readers parse.
    `status` is checked UNCHANGED — the marker is a reading beside the literal,
    never a verdict on it.
    """
    result, record = dispatch(
        _dead("mcp__lloyd__autonomy_get_task", "c1")
        + _dead("mcp__lloyd__vault_read", "c2"),
        "Task #94 did not run.")

    assert result["status"] == "success", (
        "the item asks for a marker beside the success claim, not a different "
        "status: the retry and schedule logic is not this change's")
    meta = result["meta"]
    assert meta[TOOL_SURFACE_KEY] is True
    assert meta["tool_errors"] == 2, (
        "both refusals are still counted on the record: the marker explains them, "
        "it does not swallow them")
    assert meta["acceptance_grade"]["grade"] == "graded_fail", (
        "the run is graded exactly as it was before this change: a dead surface is "
        "not a pass, and the marker does not overwrite the grade")
    # Top level too — the only place the worker adapter's whitelist can lift from.
    assert result[TOOL_SURFACE_KEY] is True

    front = _front_matter(record)
    assert front["status"] == "success"
    assert front[TOOL_SURFACE_KEY] is True, (
        f"the marker is missing from the front matter that carries "
        f"`status: success`; keys were {sorted(front)}")
    assert front["tool_errors"] == 2
    assert "## ⚠ Unusable tool surface" in record, (
        "the record has to say what this run was where a person reads it: the "
        "2026-12-06 file listed the two refusals and excused nothing")
    assert "server 'lloyd' not open" in record


def test_the_marker_survives_the_worker_adapter_onto_the_runs_row(dispatch,
                                                                  monkeypatch,
                                                                  tmp_path):
    """The process boundary the item's argument crosses: `run_task` → `runs.meta_json`.

    `workers/sources/scheduled_task.py`'s `execute` ends in a hand-written
    whitelist, and `meta` is the only field `normalize_result` writes into
    `runs.meta_json` — the sole thing `regrade_runs.py` and the health rollup ever
    read. `claims` was severed one hop upstream of its verifier that way (#945), so
    a marker that lived only inside `run_task`'s own dict would die here and the fix
    would be a no-op in production. Same chain as
    `test_the_marker_survives_the_adapter_into_the_runs_row` in
    `tests/test_autonomy_run_record.py`: runner → pool → queue row.
    """
    from workers import sources
    from workers.pool import normalize_result
    from workers.sources import scheduled_task

    result, _ = dispatch(
        _dead("mcp__lloyd__vault_read", "c1"), "Task #94 did not run.")
    assert result[TOOL_SURFACE_KEY] is True, (
        "the marker was never produced — this node would otherwise pass on an "
        "empty meta and prove nothing")

    async def _run_task(task_id, max_duration=None):
        return result

    async def _notify(*_a, **_k):
        return None

    monkeypatch.setattr(autonomy, "run_task", _run_task)
    monkeypatch.setattr(scheduled_task, "_vllm_healthy", lambda *_a, **_k: True,
                        raising=False)
    monkeypatch.setattr(scheduled_task, "run_trigger",
                        lambda _s: SimpleNamespace(__enter__=lambda _s: None,
                                                   __exit__=lambda *a: False),
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_discord_notify_task_complete", _notify,
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_find_task_file",
                        lambda _tid: tmp_path / "94-referential-integrity-ledger.md",
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_parse_task_file",
                        lambda _p: {"id": "94", "name": "Referential integrity ledger",
                                    "status": "up_next", "frequency": "daily",
                                    "notify_on_complete": False}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {})

    item = SimpleNamespace(
        id=7002, source="scheduled-task",
        payload={"task_id": "94", "attempt": 1, "max_attempts": 2},
        run_id="run_scheduled-task_20261206_130217_7598a3")
    norm = normalize_result(item, asyncio.run(scheduled_task.execute(item)))

    assert norm["status"] == "success", (
        "the row is still a success row: this item moves a denominator, not a "
        "status")
    assert norm["meta"].get(TOOL_SURFACE_KEY) is True, (
        f"the marker did not survive the adapter into what becomes "
        f"`runs.meta_json`; meta was {norm['meta']}")
    assert norm["meta"].get("acceptance_grade", {}).get("grade") == "graded_fail", (
        "the row carries the dead surface and its real grade together, exactly as "
        "the 2026-12-06 row did — one is why the other does not count")


def test_an_unmarked_run_carries_the_key_as_false_not_absent(dispatch):
    """The producer answers every run, so absence keeps meaning "no dead surface".

    `script_alarm` is carried every run for this same reason: a reader that finds
    nothing cannot tell a healthy run from a run whose producer never looked. Here
    the top-level boolean is False while `meta` stays clean — the record and the row
    carry the marker only on the nights it is true, the way #2619's alarm does.
    """
    result, record = dispatch(
        _answered("mcp__lloyd__vault_read", "c1", '{"facts": 12}'),
        "referential integrity: run 7 | 12 cites, 0 dangling, 3 exempt, "
        "0 newly dangling")

    assert result[TOOL_SURFACE_KEY] is False
    assert TOOL_SURFACE_KEY not in result["meta"]
    assert TOOL_SURFACE_KEY not in _front_matter(record)
    assert "## ⚠ Unusable tool surface" not in record


# --------------------------------------------------------------------------- #
# Clause 2: one answered call means the run is never marked.                    #
# --------------------------------------------------------------------------- #

def test_one_clean_tool_result_means_the_run_is_never_marked(dispatch):
    """Clause 2 on the record: a partial outage is still a usable surface.

    The 2026-12-06 run's worse neighbour is the one that gets a server back, does
    some of the job, then fails a check — and that row is exactly what #623's bar
    exists to keep. So the marker has to survive an erroring call and refuse to
    appear whenever any call answered, in whatever order they arrived: here dead,
    clean, dead again, with both refusals still on the record and the grade still
    `graded_fail`.
    """
    result, record = dispatch(
        _dead("mcp__lloyd__autonomy_get_task", "c1")
        + _answered("mcp__lloyd__vault_read", "c2", '{"task": "ok"}')
        + _dead("mcp__lloyd__vault_read", "c3"),
        "I could not produce the ledger line.")

    assert result["meta"]["tool_errors"] == 2, (
        "the two refusals are real and still recorded; the clean call between them "
        "is the only reason this run is not marked")
    assert result["status"] == "success"
    assert result["meta"]["acceptance_grade"]["grade"] == "graded_fail", (
        "a usable surface that still failed its checks is the row the bar is for: "
        "graded, unmarked, and still counted")
    assert TOOL_SURFACE_KEY not in result["meta"]
    assert TOOL_SURFACE_KEY not in _front_matter(record)
    assert result[TOOL_SURFACE_KEY] is False


def test_a_mixed_error_set_is_not_an_unusable_surface(dispatch):
    """A traceback and a closed server together are not "the surface was dead".

    The other shapes each already have their own reader — `script_alarm` for a
    script that exited nonzero, `silent_failure_indicators` for prose that names its
    own failure — and folding them in here would quietly remove those rows from the
    rate as well, which is the opposite of what the bar is for.
    """
    result, _ = dispatch(
        _dead("mcp__lloyd__vault_read", "c1")
        + _errored("Bash", "c2", "command not found: resolver.py (exit 127)"),
        "I could not run the resolver.")

    assert result["meta"]["tool_errors"] == 2
    assert TOOL_SURFACE_KEY not in result["meta"]
    assert result[TOOL_SURFACE_KEY] is False


def test_a_run_that_attempted_nothing_is_not_an_unusable_surface(dispatch):
    """No tool call at all is another guard's case, not this marker's.

    The clause is "at least one tool call, every one of which returned a not-open
    error". A turn that never tried anything gives the predicate nothing to read, and
    marking it would let a model that simply stopped talking be excused as an
    outage. No `acceptance:` block either, so this run carries no grade at all.
    """
    result, _ = dispatch([], "I did nothing.",
                         task_body=TASK_BODY_NO_ACCEPTANCE)

    assert result["status"] == "success"
    assert result["meta"]["tool_errors"] == 0
    assert result["meta"]["acceptance_grade"]["grade"] == "no_acceptance", (
        "the fixture declares no block, so this is #623's `no_acceptance` shape: a "
        "grade that is not a grade, and the marker does not invent one either")
    assert TOOL_SURFACE_KEY not in result["meta"]
    assert result[TOOL_SURFACE_KEY] is False


# --------------------------------------------------------------------------- #
# The one predicate, and the strings it is allowed to match.                    #
# --------------------------------------------------------------------------- #

def test_the_predicate_reads_only_the_two_numbers_the_runner_holds():
    """`unusable_tool_surface` is the single reading four callers share.

    It is a function in its own module rather than an expression at the record site
    because the runner, the health rollup and both rate surfaces need the identical
    answer about the same row. Every edge of its contract is pinned here, including
    the exact string `MCPPool.call_tool` raises: a predicate that stopped matching
    after a reword would fail CLOSED, turning every dead night back into a false
    completion — the bug this item exists to remove — so the string is asserted
    rather than assumed.
    """
    assert unusable_tool_surface([DEAD_VAULT_READ], 0) == ["lloyd"]
    # Two refused servers: the names come back sorted, so one row's wording never
    # depends on which call errored first.
    assert unusable_tool_surface(
        [DEAD_GET_TASK, "mcp__lloyd-mcp__vault_read: server 'lloyd-mcp' not open"], 0
    ) == ["lloyd", "lloyd-mcp"]
    # One answered call → the surface answered at least once.
    assert unusable_tool_surface([DEAD_VAULT_READ], 1) is None
    # Nothing attempted → nothing to read.
    assert unusable_tool_surface([], 0) is None
    # A mix → some other marker's business.
    assert unusable_tool_surface(
        [DEAD_VAULT_READ, "Bash: command not found (exit 127)"], 0) is None
    # Every reader spells the key off one constant.
    assert TOOL_SURFACE_KEY == "tool_surface_unavailable"
