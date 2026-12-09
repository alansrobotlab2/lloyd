"""The empty-turn nudge (#5030), driven through the real `run_query`.

A turn whose last iteration ran tools, read the results and then wrote nothing
visible — empty, or reasoning only — used to end silently (`is_terminal_stall`
is False for ""), so the router wrote its placeholder and a worker lost its
verdict. `turn_guards` now nudges once per turn. Pinned on the replay seams
(`_replay.py`): it fires once, never on a turn whose last message has text,
never on an empty first iteration that followed no tool result, and never
twice.
"""
from __future__ import annotations

import pytest

from app import event_log, usage_store
from app.harness.hooks import HookRegistry
from app.harness.options import RunOptions
from app.harness.tests import _replay as R
from app.harness.turn_guards import install_turn_guards
from app.inner_voice import guards as g


@pytest.fixture
def guarded(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr(usage_store, "record_inner_voice_observation",
                        lambda **kw: (rows.append(kw), len(rows))[1])
    monkeypatch.setattr(event_log, "log_event", lambda *a, **kw: None)

    def make(**cfg):
        hooks = HookRegistry()
        state = install_turn_guards(hooks, session_id="20261209_120000_autocode_ab12",
                                    turn_id="t1", platform="worker")
        state.cfg.update(cfg)
        opts = RunOptions(model="m", max_turns=8, tool_search_enabled=False,
                          hooks=hooks, runaway_repetition=False)
        return opts, state

    make.rows = rows
    return make


def _injects(req: R.Request) -> list[str]:
    return [m["content"] for m in req.messages
            if m.get("role") == "user"
            and str(m.get("content", "")).startswith("[INNER VOICE]")]


def _tool_step(cid: str = "c1") -> R.Step:
    return R.Step(text="", tool_calls=[R.tool_call(cid, "Read", "look", file_path="/x")])


async def test_a_thinking_only_end_after_a_tool_result_is_nudged_once(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _tool_step(),
        R.Step(reasoning="The file is fine. Report: all clean."),
        R.Step(text="All clean."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(opts)

    assert len(engine.requests) == 3
    [inject] = _injects(engine.requests[2])
    assert inject == "[INNER VOICE] " + g.THINKING_ONLY_AFTER_TOOL_CONTENT
    assert [f.guard for f in state.fires] == ["empty_turn"]
    assert "thinking-only" in state.fires[0].reason
    [res] = R.of_type(out, "result")
    assert res["stop_reason"] == "stop" and res["response_text"] == "All clean."


async def test_an_empty_end_after_a_tool_result_gets_the_empty_wording(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([_tool_step(), R.Step(text=""), R.Step(text="ok")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    [inject] = _injects(engine.requests[2])
    assert inject == "[INNER VOICE] " + g.EMPTY_AFTER_TOOL_CONTENT


async def test_it_never_fires_twice_in_a_turn(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _tool_step("c1"),
        R.Step(reasoning="thinking only"),
        # Answers the nudge with more tools, then ends empty again.
        _tool_step("c2"),
        R.Step(reasoning="thinking only, again"),
        R.Step(text="never requested"),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(opts)

    assert len(engine.requests) == 4, "the second empty end must end the turn"
    assert [f.guard for f in state.fires] == ["empty_turn"]
    assert sum(len(_injects(r)) for r in engine.requests[-1:]) == 1
    [res] = R.of_type(out, "result")
    assert res["stop_reason"] == "stop"


async def test_a_turn_whose_last_message_has_text_is_left_alone(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([_tool_step(), R.Step(reasoning="r", text="Done: it is clean.")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert len(engine.requests) == 2
    assert state.fires == []


async def test_an_empty_first_iteration_followed_no_tool_result(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([R.Step(reasoning="hmm"), R.Step(text="never")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert len(engine.requests) == 1
    assert state.fires == []


async def test_the_switch_turns_it_off(monkeypatch, guarded):
    opts, state = guarded(empty_turn=False)
    engine = R.ReplayEngine([_tool_step(), R.Step(reasoning="only"), R.Step(text="never")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert len(engine.requests) == 2
    assert state.fires == []


def test_the_shipped_config_turns_it_on():
    from pathlib import Path

    import yaml

    cfg = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "config.yaml").read_text())
    assert cfg["inner_voice"]["turn_guards"]["empty_turn"] is True
