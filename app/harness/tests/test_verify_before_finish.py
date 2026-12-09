"""The verify-before-finish nudge (#5031), driven through the real `run_query`.

A turn that edited code and then stopped with no test run after its last edit
is told once to run the tests that cover the change, or to say why it cannot.
Pinned on the replay seams (`_replay.py`): once only, prose-only edits
skipped, a passing (or unreadable) test run after the edit suppressing it, a
failing one not, scratch files skipped, bench/sandboxed sessions skipped, and
the `final_schema` verdict completion — a request the finalizer sends after
the loop, which fires no hook — never the thing it fires on.
"""
from __future__ import annotations

import pytest

from app import event_log, usage_store
from app.harness import turn_guards as TG
from app.harness.hooks import HookRegistry
from app.harness.options import RunOptions
from app.harness.tests import _replay as R
from app.harness.turn_guards import install_turn_guards
from app.inner_voice import guards as g

PASSING = "============================= 3 passed in 0.52s =============================="
FAILING = "FAILED tests/test_x.py::test_a - assert 1 == 2\n========= 1 failed, 2 passed in 0.6s ========="


@pytest.fixture
def guarded(monkeypatch):
    monkeypatch.setattr(usage_store, "record_inner_voice_observation",
                        lambda **kw: 1)
    monkeypatch.setattr(event_log, "log_event", lambda *a, **kw: None)

    def make(*, session_id: str = "20261209_120000_autocode_ab12", on: bool = True,
             **opt_kw):
        hooks = HookRegistry()
        state = install_turn_guards(hooks, session_id=session_id, turn_id="t1",
                                    platform="worker")
        state.cfg["verify_before_finish"] = on
        opts = RunOptions(model="m", max_turns=10, tool_search_enabled=False,
                          hooks=hooks, runaway_repetition=False, **opt_kw)
        return opts, state

    return make


def _edit(cid: str, path: str) -> R.Step:
    return R.Step(tool_calls=[R.tool_call(cid, "Edit", "fix", file_path=path,
                                          old_string="a", new_string="b")])


def _bash(cid: str, command: str) -> R.Step:
    return R.Step(tool_calls=[R.tool_call(cid, "Bash", "test", command=command)])


def _injects(engine: R.ReplayEngine) -> list[str]:
    last = engine.requests[-1].messages
    return [m["content"] for m in last if m.get("role") == "user"
            and str(m.get("content", "")).startswith("[INNER VOICE]")]


async def test_an_unverified_code_edit_is_nudged_once(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/app/thing.py"),
        R.Step(text="Fixed it."),
        R.Step(text="Fixed it; I could not run tests here."),
        R.Step(text="never requested"),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(opts)

    assert len(engine.requests) == 3, "a second stop is not told again"
    assert [f.guard for f in state.fires] == ["verify_before_finish"]
    [inject] = _injects(engine)
    assert "/home/u/repo/app/thing.py" in inject
    assert "run the tests" in inject
    [res] = R.of_type(out, "result")
    assert res["stop_reason"] == "stop"


async def test_prose_only_edits_are_skipped(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/README.md"),
        _edit("e2", "/home/u/repo/config.yaml"),
        _edit("e3", "/home/u/repo/notes.txt"),
        R.Step(text="Docs updated."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert len(engine.requests) == 4
    assert state.fires == []


async def test_a_passing_test_run_after_the_edit_suppresses_it(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/app/thing.py"),
        _bash("b1", "python -m pytest tests/test_thing.py -q"),
        R.Step(text="Fixed and tested."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool(answers={"b1": PASSING}))
    await R.drive(opts)
    assert len(engine.requests) == 3
    assert state.fires == []


async def test_a_test_run_before_the_last_edit_does_not_count(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/app/thing.py"),
        _bash("b1", "pytest tests/test_thing.py"),
        _edit("e2", "/home/u/repo/app/other.ts"),
        R.Step(text="Done."),
        R.Step(text="Done, untested."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool(answers={"b1": PASSING}))
    await R.drive(opts)
    assert [f.guard for f in state.fires] == ["verify_before_finish"]
    [inject] = _injects(engine)
    assert "/home/u/repo/app/other.ts" in inject
    assert "/home/u/repo/app/thing.py" not in inject


async def test_a_failing_run_after_the_edit_is_named(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/app/thing.py"),
        # Piped: exit 0, red text — the reader's own rule, not the flag.
        _bash("b1", "python -m pytest tests/test_thing.py | tail -3"),
        R.Step(text="Done."),
        R.Step(text="Done; the failure is pre-existing."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool(answers={"b1": FAILING}))
    await R.drive(opts)
    [inject] = _injects(engine)
    assert "did not pass" in inject


async def test_an_automod_gate_counts_as_the_test_run(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/wt/app/thing.py"),
        R.Step(tool_calls=[R.tool_call("g1", "automod_gate", "gate", round_id="SM_1")]),
        R.Step(text="Gated."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool(
        tools={"Edit": False, "Bash": False, "automod_gate": False}))
    await R.drive(opts)
    assert state.fires == []


async def test_scratch_files_are_not_code_to_verify(monkeypatch, guarded):
    opts, state = guarded()
    engine = R.ReplayEngine([_edit("e1", "/tmp/probe_123.py"), R.Step(text="Probed.")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert state.fires == []


@pytest.mark.parametrize("sid", ["bench_abc123", "20261209_120000_bench_ab12",
                                 "pt-eval-0001"])
async def test_a_bench_or_sandboxed_session_is_never_nudged(monkeypatch, guarded, sid):
    opts, state = guarded(session_id=sid)
    engine = R.ReplayEngine([_edit("e1", "/home/u/repo/app/thing.py"),
                             R.Step(text="Fixed.")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert len(engine.requests) == 2
    assert state.fires == []


async def test_the_final_schema_completion_is_not_where_it_fires(monkeypatch, guarded):
    """The finalizer's request is sent after the loop with no hook: the nudge
    fires on the model's own terminal iteration, once, and the verdict is
    restated from a transcript that already holds the answer to it."""
    from app.harness import finalizer

    seen: list[list[dict]] = []

    async def fake_finalizer(**kw):
        seen.append(list(kw["chat_messages"]))
        return {"ok": True}, "", {}

    monkeypatch.setattr(finalizer, "run_finalizer", fake_finalizer)
    opts, state = guarded(final_schema={"type": "object"})
    engine = R.ReplayEngine([
        _edit("e1", "/home/u/repo/app/thing.py"),
        R.Step(text="Fixed."),
        R.Step(text="Fixed; tests not runnable here."),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(opts)

    assert [f.guard for f in state.fires] == ["verify_before_finish"]
    assert len(seen) == 1
    assert seen[0][-1]["role"] == "assistant"
    assert "tests not runnable" in str(seen[0][-1]["content"])
    [res] = R.of_type(out, "result")
    assert res["structured"] == {"ok": True}


async def test_off_by_default(monkeypatch, guarded):
    assert TG._cfg()["verify_before_finish"] is False
    opts, state = guarded(on=False)
    engine = R.ReplayEngine([_edit("e1", "/home/u/repo/app/thing.py"),
                             R.Step(text="Fixed.")])
    R.install(monkeypatch, engine, R.ReplayPool())
    await R.drive(opts)
    assert state.fires == []


def test_code_paths():
    assert g.is_code_path("/r/app/x.py") and g.is_code_path("/r/web/src/a.tsx")
    for p in ("/r/README.md", "/r/config.yaml", "/r/a.yml", "/r/notes.txt",
              "/r/data.json", "/r/Makefile", "/tmp/x.py", "/var/tmp/y.sh", ""):
        assert not g.is_code_path(p), p
