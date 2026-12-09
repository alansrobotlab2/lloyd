"""#5032 — steering a running chat turn.

Three things are pinned here, each driven rather than quoted:

* delivery order through the REAL agent loop (`app/harness/tests/_replay.py`):
  a steer submitted while a tool batch runs is in the NEXT request, after the
  batch's tool result and as a plain user message, and in no earlier request —
  and the system prompt at position 0 is byte-identical across both requests;
* persistence order through the real `_run_turn`: the steer row is a
  `role="user"` row with `source: "steer"`, written after the tool pair it
  follows and before the answer;
* the route and the buffer's admission rules: 409 with no running turn, 202
  with one, and the turn-end handoff of a steer no iteration head ever took.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

from app import sessions_io, steer as steer_mod
from app.harness.options import RunOptions
from app.harness.tests import _replay
from app.sessions_io import SessionQueue, SessionTurn


SID = "20261209_120000_steer1"


@pytest.fixture(autouse=True)
def _clean():
    steer_mod.clear()
    sessions_io._session_queues.pop(SID, None)
    yield
    steer_mod.clear()
    sessions_io._session_queues.pop(SID, None)


def _running(source: str = "user", payload: dict | None = None,
             turn_id: str = "t1") -> SessionTurn:
    """Make `SID` look like it has a turn running, the way the consumer does."""
    turn = SessionTurn(turn_id=turn_id, source=source, payload=payload or {},
                       enqueued_at=None, session_id=SID)
    q = sessions_io._get_or_create_queue(SID)
    q.current = turn
    q.cancel_event = asyncio.Event()
    return turn


def _copy(monkeypatch):
    from tests._messages_copy import load_messages_copy
    return load_messages_copy(monkeypatch, name="messages_under_steer_test")


# ── the buffer's admission rules ────────────────────────────────────────────

def test_a_steer_with_no_running_turn_is_refused_with_409():
    with pytest.raises(steer_mod.SteerRefused) as exc:
        steer_mod.submit(SID, "use the other file")
    assert exc.value.status == 409
    assert steer_mod.pending(SID) == 0


def test_a_steer_is_bound_to_the_running_turn():
    _running(turn_id="abc")
    s = steer_mod.submit(SID, "  use the other file  ")
    assert s.turn_id == "abc" and s.text == "use the other file"
    assert steer_mod.pending(SID) == 1
    # Another turn's drain cannot take it.
    assert steer_mod.take(SID, "other") == []
    assert [x.steer_id for x in steer_mod.take(SID, "abc")] == [s.steer_id]
    assert steer_mod.pending(SID) == 0


@pytest.mark.parametrize("source,payload,cancel,status", [
    ("ambient", {}, False, 409),
    ("user", {"kind": "compact"}, False, 409),
    ("user", {}, True, 409),
])
def test_turns_that_take_no_steer_refuse(source, payload, cancel, status):
    _running(source=source, payload=payload)
    if cancel:
        sessions_io._session_queues[SID].cancel_event.set()
    with pytest.raises(steer_mod.SteerRefused) as exc:
        steer_mod.submit(SID, "x")
    assert exc.value.status == status
    assert steer_mod.pending(SID) == 0


def test_empty_long_and_overflowing_steers_are_refused():
    _running()
    with pytest.raises(steer_mod.SteerRefused) as e1:
        steer_mod.submit(SID, "   ")
    assert e1.value.status == 400
    with pytest.raises(steer_mod.SteerRefused) as e2:
        steer_mod.submit(SID, "x" * (steer_mod.DEFAULT_MAX_CHARS + 1))
    assert e2.value.status == 413
    for _ in range(steer_mod.DEFAULT_MAX_PENDING):
        steer_mod.submit(SID, "again")
    with pytest.raises(steer_mod.SteerRefused) as e3:
        steer_mod.submit(SID, "one too many")
    assert e3.value.status == 429


def test_the_config_switch_turns_it_off(monkeypatch):
    monkeypatch.setattr(steer_mod, "_cfg", lambda: {"enabled": False})
    _running()
    with pytest.raises(steer_mod.SteerRefused) as exc:
        steer_mod.submit(SID, "x")
    assert exc.value.status == 503


# ── the route ───────────────────────────────────────────────────────────────

class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_the_route_refuses_409_when_no_turn_runs_and_accepts_202_when_one_does(
        monkeypatch, tmp_path):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)
    (tmp_path / f"{SID}.json").write_text(json.dumps(
        {"platform": "mission-control", "messages": []}))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(msg.post_session_steer(SID, _Req({"text": "hi"})))
    assert exc.value.status_code == 409

    _running(turn_id="live")
    resp = asyncio.run(msg.post_session_steer(SID, _Req({"text": "hi"})))
    assert resp.status_code == 202
    body = json.loads(resp.body)
    assert body["accepted"] is True and body["turn_id"] == "live"
    assert body["pending"] == 1


def test_the_route_refuses_a_machine_session(monkeypatch, tmp_path):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg, "SESSIONS_DIR", tmp_path)
    (tmp_path / f"{SID}.json").write_text(json.dumps(
        {"platform": "worker", "messages": []}))
    _running()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(msg.post_session_steer(SID, _Req({"text": "hi"})))
    assert exc.value.status_code == 403
    assert steer_mod.pending(SID) == 0


# ── delivery order through the real loop ───────────────────────────────────

def test_a_steer_lands_after_the_tool_batch_and_before_the_next_request(monkeypatch):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)
    persisted: list[dict] = []

    async def _append(sid, rows):
        persisted.extend(rows)

    monkeypatch.setattr(msg, "_append_messages", _append)
    turn = _running(turn_id="loop")

    def _read_answer(name, args):
        # The user steers while the batch is running.
        steer_mod.submit(SID, "actually, check the other file")
        return "FILE CONTENTS"

    engine = _replay.ReplayEngine([
        _replay.Step(tool_calls=[_replay.tool_call("c1", "Read", file_path="/a")]),
        _replay.Step(text="done"),
    ])
    pool = _replay.ReplayPool(answers={"Read": _read_answer})
    _replay.install(monkeypatch, engine, pool)

    options = RunOptions(model="primary", session_id=SID, tool_search_enabled=False)
    options.notification_drain = msg._with_steer_drain(None, SID, turn)
    system = {"role": "system", "content": "SYSTEM PROMPT"}
    asyncio.run(_replay.drive(options, [system, {"role": "user", "content": "go"}]))

    assert len(engine.requests) == 2
    first, second = engine.requests[0].messages, engine.requests[1].messages
    assert all("other file" not in json.dumps(m) for m in first)
    # Appended after the batch's result, as a plain user message, last.
    assert second[-1] == {"role": "user", "content": "actually, check the other file"}
    assert second[-2]["role"] == "tool" and second[-2].get("tool_call_id") == "c1"
    # Position 0 never touched.
    assert first[0] == second[0] == system
    # Persisted before it was handed to the loop, as a user row.
    rows = [r for r in persisted if r.get("source") == "steer"]
    assert len(rows) == 1
    assert rows[0]["role"] == "user"
    assert rows[0]["content"] == [{"type": "text", "text": "actually, check the other file"}]
    assert rows[0]["turn_id"] == "loop"
    # The stream told the client.
    frames = []
    while not turn.events.empty():
        frames.append(turn.events.get_nowait())
    assert [f["event"] for f in frames] == ["steer_delivered"]
    assert steer_mod.pending(SID) == 0


def test_a_failing_notification_drain_does_not_cost_the_steer(monkeypatch):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)

    async def _append(sid, rows):
        return None

    monkeypatch.setattr(msg, "_append_messages", _append)
    turn = _running(turn_id="t")
    steer_mod.submit(SID, "go left")

    async def _boom():
        raise RuntimeError("aggregator gone")

    out = asyncio.run(msg._with_steer_drain(_boom, SID, turn)())
    assert out == [{"role": "user", "content": "go left"}]


# ── persistence order through the real `_run_turn` ─────────────────────────

def test_the_steer_is_persisted_between_the_tool_pair_and_the_answer(
        monkeypatch, tmp_path):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)

    async def _none(*a, **k):
        return None

    async def _compact(*a, **k):
        return {"history": [], "truncated": False, "tokens_before": 0,
                "tokens_after": 0, "context_window": 262144, "threshold": 0}

    async def _prepare(history, model=None, **k):
        return list(history)

    persisted: list[dict] = []

    async def _append(sid, rows):
        persisted.extend(rows)

    monkeypatch.setattr(msg, "attach_observer_for_turn", _none)
    monkeypatch.setattr(msg, "_build_state_anchor", lambda *a, **k: None)
    monkeypatch.setattr(msg, "load_and_compact_session", _compact)
    monkeypatch.setattr(msg, "_prepare_messages_for_harness", _prepare)
    monkeypatch.setattr(msg, "_append_messages", _append)
    monkeypatch.setattr(msg, "_build_notification_drain", lambda *a, **k: None)
    monkeypatch.setattr(msg, "_fetch_files_changed", _none)

    handed: list[list[dict]] = []

    async def _run_query(harness_messages, options):
        # The loop's order: a batch's events, then the next iteration's head
        # calls the drain, then that iteration's request streams the answer.
        yield {"type": "assistant_message", "iteration": 1, "text": "",
               "tool_calls": [{"id": "c1"}], "usage": {}}
        yield {"type": "tool_call", "call_id": "c1", "name": "Read",
               "args_json": "{\"file_path\": \"/a\"}"}
        steer_mod.submit(SID, "use /b instead")
        yield {"type": "tool_result", "call_id": "c1", "name": "Read",
               "content": "A"}
        handed.append(await options.notification_drain())
        yield {"type": "text_delta", "text": "reading /b"}
        yield {"type": "assistant_message", "iteration": 2, "text": "reading /b",
               "tool_calls": [], "usage": {}}
        yield {"type": "result", "usage": {}, "stop_reason": "stop",
               "duration_ms": 1, "num_turns": 2, "response_text": "reading /b"}

    monkeypatch.setattr(msg, "run_query", _run_query)

    meta_path = tmp_path / f"{SID}.json"
    meta_path.write_text(json.dumps({"messages": [], "model": "primary"}))
    turn = SessionTurn(
        turn_id="e2e", source="user",
        payload={"text": "read /a", "prefetched_text": "read /a",
                 "model": "primary",
                 "options": RunOptions(model="primary", max_turns=60),
                 "meta_path": meta_path, "deadline_seconds": 0.0},
        enqueued_at=None, session_id=SID,
    )
    q = sessions_io._get_or_create_queue(SID)
    q.current = turn
    q.cancel_event = asyncio.Event()
    asyncio.run(msg._run_turn(SID, turn, q))

    assert handed == [[{"role": "user", "content": "use /b instead"}]]
    shape = [(r.get("role"), r.get("source")) for r in persisted
             if r.get("role") in ("user", "assistant", "tool")]
    i_steer = shape.index(("user", "steer"))
    # The prompt first, the tool pair before the steer, the answer after it.
    assert shape[0] == ("user", None)
    assert ("tool", None) in shape[:i_steer]
    assert ("assistant", None) in shape[i_steer + 1:]


# ── the turn-end handoff ───────────────────────────────────────────────────

def _settle(monkeypatch, *, stop: bool):
    msg = _copy(monkeypatch)
    monkeypatch.setattr(msg._event_log, "log_event", lambda *a, **k: None)
    built: list[tuple] = []
    queued: list[SessionTurn] = []

    async def _build(session_id, data, text):
        built.append((session_id, data, text))
        return SessionTurn(turn_id="follow", source="user", payload={},
                           enqueued_at=None)

    async def _enqueue(session_id, turn, consumer_factory):
        queued.append(turn)
        return {}

    monkeypatch.setattr(msg, "build_user_turn", _build)
    monkeypatch.setattr(msg, "enqueue_turn", _enqueue)
    turn = _running(turn_id="ended")
    steer_mod.submit(SID, "one more thing")
    q = sessions_io._session_queues[SID]
    if stop:
        q.cancel_event.set()
    asyncio.run(msg._settle_leftover_steers(SID, turn, q))
    frames = []
    while not turn.events.empty():
        frames.append(turn.events.get_nowait())
    return built, queued, frames


def test_a_steer_no_iteration_head_took_becomes_the_next_user_turn(monkeypatch):
    built, queued, frames = _settle(monkeypatch, stop=False)
    assert built == [(SID, {"text": "one more thing", "session_id": SID},
                      "one more thing")]
    assert [t.turn_id for t in queued] == ["follow"]
    assert frames[-1]["event"] == "steer_followup"
    assert steer_mod.pending(SID) == 0


def test_a_stop_drops_the_leftover_steer_and_hands_its_text_back(monkeypatch):
    built, queued, frames = _settle(monkeypatch, stop=True)
    assert built == [] and queued == []
    assert frames[-1]["event"] == "steer_returned"
    assert frames[-1]["data"]["text"] == "one more thing"
    assert frames[-1]["data"]["reason"] == "stopped"
    assert steer_mod.pending(SID) == 0
