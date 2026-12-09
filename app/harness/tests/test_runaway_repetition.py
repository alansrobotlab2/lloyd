"""Runaway repetition while a reply streams (#5027).

The detector is `app/harness/runaway_repetition.py`; the action is the loop's,
and it is pinned here by driving the REAL `run_query` on the replay seams
(`_replay.py`): a looping channel is cut mid-stream, the iteration is discarded
and re-requested once, and a second loop ends the turn on the marker — with the
looped reasoning stored nowhere, under neither `reasoning` nor
`reasoning_content`.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.harness import client as C
from app.harness import loop as L
from app.harness import runaway_repetition as RR
from app.harness.options import RunOptions
from app.harness.tests import _replay as R

LOOP_UNIT = "Wait, let me re-check the config value once more before answering.\n"
LOOPED = LOOP_UNIT * 600          # ~41k chars of one line
OK_REASONING = "Thinking it through. " * 20


def _opts(**kw) -> RunOptions:
    kw.setdefault("max_turns", 6)
    kw.setdefault("tool_search_enabled", False)
    kw.setdefault("runaway_repetition", True)
    return RunOptions(model="m", **kw)


@pytest.fixture
def logged(monkeypatch):
    rows: list[tuple[str, dict]] = []
    monkeypatch.setattr(L, "log_harness_event",
                        lambda sid, name, data, **kw: rows.append((name, data)))
    monkeypatch.setattr(L, "_log_harness_event",
                        lambda sid, name, data, **kw: rows.append((name, data)))
    return rows


def _result(out):
    [res] = R.of_type(out, "result")
    return res


def _all_reasoning(requests) -> str:
    return "".join(
        str(m.get("reasoning") or "") + str(m.get("reasoning_content") or "")
        for req in requests for m in req.messages)


# ── the detector ────────────────────────────────────────────────────────────

def test_the_watch_checks_nothing_below_its_floor():
    w = RR.RunawayStreamWatch()
    # 15,960 chars of pure repetition: under MIN_CHECK_CHARS, never judged.
    assert not any(w.feed("ab" * 30) for _ in range(266))
    assert w.chars < RR.MIN_CHECK_CHARS


def test_the_watch_trips_on_a_loop_and_reads_only_a_tail():
    w = RR.RunawayStreamWatch()
    hit = None
    for i in range(0, len(LOOPED), 32):
        if w.feed(LOOPED[i:i + 32]):
            hit = w.chars
            break
    assert hit is not None and RR.MIN_CHECK_CHARS <= hit < RR.MIN_CHECK_CHARS + 64
    # What it holds is bounded by the tail, however long the stream ran.
    assert sum(len(p) for p in w._parts) <= RR.TAIL_CHARS + 32


def test_long_legitimately_repetitive_output_is_not_a_runaway():
    # Distinct rows sharing a long prefix (a batch of INSERTs, a table):
    # repetition-dominated by windows, but every line is distinct.
    rows = "".join(
        f"INSERT INTO metrics (host, metric, value) VALUES ('gpu-node', 'util', {i});\n"
        for i in range(600))
    assert len(rows) > RR.MIN_CHECK_CHARS
    assert not RR.is_runaway_repetition(rows[-RR.TAIL_CHARS:])
    w = RR.RunawayStreamWatch()
    assert not any(w.feed(rows[i:i + 64]) for i in range(0, len(rows), 64))


def test_the_watch_total_work_is_linear(monkeypatch):
    """Checks happen at a doubling stride capped at one tail: a 1 MB stream
    is judged ~16 times, each on at most one tail window."""
    calls = []
    monkeypatch.setattr(RR, "is_runaway_repetition",
                        lambda text: calls.append(len(text)) or False)
    w = RR.RunawayStreamWatch()
    chunk = "x" * 1000
    for _ in range(1000):
        w.feed(chunk)
    assert len(calls) <= 20
    assert max(calls) <= RR.TAIL_CHARS


# ── the loop: abort path, driven through run_query ──────────────────────────

async def test_a_looping_reasoning_channel_is_cut_discarded_and_retried_once(
        monkeypatch, logged):
    engine = R.ReplayEngine([
        R.Step(reasoning=LOOPED, text="never reached", delta_chars=48),
        R.Step(reasoning=OK_REASONING, text="the answer"),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(_opts(system_prompt="S", preserve_thinking_iterations=4))

    # Cut mid-stream: the engine's generator was closed long before its end.
    assert 0 in engine.abandoned
    assert engine.abandoned[0] < len(LOOPED) // 48
    # Re-requested with the identical messages.
    assert len(engine.requests) == 2
    assert engine.requests[0].messages == engine.requests[1].messages
    [retry] = R.of_type(out, "iteration_retry")
    assert retry["reason"] == "runaway_repetition" and retry["attempt"] == 1
    streamed = sum(len(e["text"]) for e in R.of_type(out, "thinking_delta"))
    assert retry["discarded_thinking_chars"] > 0
    assert retry["discarded_thinking_chars"] == streamed - len(OK_REASONING)
    # The looping attempt never produced a thinking_done or assistant_message.
    assert [e["text"] for e in R.of_type(out, "thinking_done")] == [OK_REASONING]
    assert len(R.of_type(out, "assistant_message")) == 1
    res = _result(out)
    assert res["stop_reason"] == "stop" and res["response_text"] == "the answer"
    assert res["num_turns"] == 1
    assert [d["action"] for n, d in logged
            if n == "harness.runaway_repetition"] == ["retry"]


async def test_a_second_loop_ends_the_turn_on_the_marker_and_stores_no_looped_reasoning(
        monkeypatch, logged):
    engine = R.ReplayEngine([
        R.Step(reasoning=LOOPED, delta_chars=48, reasoning_key="reasoning"),
        R.Step(reasoning=LOOPED, delta_chars=48, reasoning_key="reasoning_content"),
        R.Step(text="must never be requested"),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    handle: list[dict] = []
    out = await R.drive(_opts(system_prompt="S", preserve_thinking_iterations=4,
                              chat_messages_handle=handle))

    assert len(engine.requests) == 2, "a second loop must not be retried"
    assert set(engine.abandoned) == {0, 1}
    retries = R.of_type(out, "iteration_retry")
    assert [r["attempt"] for r in retries] == [1, 2]
    assert all(r["reason"] == "runaway_repetition" for r in retries)
    # The visible marker: the turn's last text delta, its response, and the
    # assistant message history ends on.
    deltas = R.of_type(out, "text_delta")
    assert deltas[-1]["text"] == RR.RUNAWAY_MARKER
    res = _result(out)
    assert res["stop_reason"] == "runaway_repetition"
    assert res["response_text"] == RR.RUNAWAY_MARKER
    assert handle[-1]["role"] == "assistant"
    assert handle[-1]["content"] == RR.RUNAWAY_MARKER
    # The looped reasoning is stored under neither key, anywhere.
    for m in handle:
        assert LOOP_UNIT not in str(m.get("reasoning") or "")
        assert LOOP_UNIT not in str(m.get("reasoning_content") or "")
    assert LOOP_UNIT not in _all_reasoning(engine.requests)
    assert not R.of_type(out, "thinking_done")
    assert [d["action"] for n, d in logged
            if n == "harness.runaway_repetition"] == ["retry", "abort"]


async def test_a_looping_text_channel_is_watched_separately(monkeypatch, logged):
    # Reasoning is fine and short; the visible answer loops. Fed separately,
    # so the reasoning cannot dilute the text's tail.
    engine = R.ReplayEngine([
        R.Step(reasoning=OK_REASONING, text=LOOPED, delta_chars=48),
        R.Step(text="fine"),
    ])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(_opts())
    [retry] = R.of_type(out, "iteration_retry")
    assert retry["discarded_text_chars"] >= RR.MIN_CHECK_CHARS
    assert [d["channel"] for n, d in logged
            if n == "harness.runaway_repetition"] == ["text"]
    assert _result(out)["response_text"] == "fine"


async def test_off_means_the_loop_streams_to_its_end(monkeypatch, logged):
    engine = R.ReplayEngine([R.Step(reasoning=LOOPED, text="end", delta_chars=48)])
    R.install(monkeypatch, engine, R.ReplayPool())
    out = await R.drive(_opts(runaway_repetition=False))
    assert not R.of_type(out, "iteration_retry")
    assert engine.abandoned == {}
    assert _result(out)["stop_reason"] == "stop"


async def test_none_reads_the_config_key(monkeypatch):
    from app import config as cfg_mod

    monkeypatch.setitem(cfg_mod.CONFIG, "harness",
                        {**(cfg_mod.CONFIG.get("harness") or {}),
                         "runaway_repetition": {"enabled": False}})
    assert L._runaway_enabled(_opts(runaway_repetition=None)) is False
    monkeypatch.setitem(cfg_mod.CONFIG, "harness",
                        {**(cfg_mod.CONFIG.get("harness") or {}),
                         "runaway_repetition": {"enabled": True}})
    assert L._runaway_enabled(_opts(runaway_repetition=None)) is True


def test_the_shipped_config_turns_it_on():
    from pathlib import Path

    import yaml

    cfg = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "config.yaml").read_text())
    assert cfg["harness"]["runaway_repetition"]["enabled"] is True


# ── the bounded 4xx body (client.py) ────────────────────────────────────────

class _EndlessBody(httpx.AsyncByteStream):
    def __init__(self):
        self.sent = 0

    async def __aiter__(self):
        while True:
            self.sent += 4096
            yield b"x" * 4096
            await asyncio.sleep(0)


def _route_client(monkeypatch, handler) -> None:
    """Every `httpx.AsyncClient` stream_chat opens answers from `handler`."""
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = transport
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


async def _drain_stream():
    async for _ in C.stream_chat(
        base_url="http://engine", model="m",
        messages=[{"role": "user", "content": "x"}], tools=None,
        extra_body=None, cancel_event=None, timeout_s=5.0,
    ):
        pass


async def test_an_endless_4xx_body_is_read_to_a_bound_and_raised(monkeypatch):
    body = _EndlessBody()
    _route_client(monkeypatch, lambda request: httpx.Response(400, stream=body))
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await asyncio.wait_for(_drain_stream(), timeout=20)
    assert body.sent <= C.ERROR_BODY_MAX_BYTES + 2 * 4096
    assert "error body truncated" in str(exc_info.value)


async def test_a_slow_4xx_body_is_read_to_a_clock(monkeypatch):
    class _Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial "
            await asyncio.sleep(30)
            yield b"never"

    monkeypatch.setattr(C, "ERROR_BODY_TIMEOUT_S", 0.2)
    _route_client(monkeypatch, lambda request: httpx.Response(400, stream=_Trickle()))
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await asyncio.wait_for(_drain_stream(), timeout=10)
    assert "partial" in str(exc_info.value)
    assert "never" not in str(exc_info.value)


async def test_a_short_4xx_body_still_reaches_the_overflow_check(monkeypatch):
    from app.harness.errors import ContextOverflowError

    msg = json.dumps({"message": "This model's maximum context length is 1000 "
                      "tokens. However, your prompt contains at least 2000 "
                      "input tokens"})
    _route_client(monkeypatch, lambda request: httpx.Response(400, content=msg.encode()))
    with pytest.raises(ContextOverflowError) as exc_info:
        await _drain_stream()
    assert exc_info.value.requested_input_tokens == 2000
    assert "truncated" not in str(exc_info.value)
