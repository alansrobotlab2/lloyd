"""#5033 — blocking calls on the backend event loop.

Pinned here, each driven:

* a `sessions_io` write made on the event-loop thread is caught, with the
  CALLER's file and line as its site, and warned about exactly once per site
  however often it repeats (then reminded at most once per `REMIND_EVERY_S`);
* the same write from a worker thread (`asyncio.to_thread`, which is how
  `mutate_session` and `_save_session_meta` run since P13.5) or from plain
  synchronous code is not;
* the guard never raises in production mode — a guard whose own machinery
  breaks still lets the write land;
* the lag sampler measures a real block on the loop, and `/health` carries its
  p50/p99/max under `loop`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

from app import loop_guard, sessions_io


@pytest.fixture(autouse=True)
def _fresh():
    loop_guard.clear()
    loop_guard.set_mode("warn")
    yield
    loop_guard.set_mode(None)
    loop_guard.clear()


def _create(tmp_path, sid="20261209_120000_lg"):
    return sessions_io.create_session(sid, platform="mission-control",
                                      sessions_dir=tmp_path)


def _guard_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "loop_guard:" in r.getMessage()]


def test_a_write_on_the_loop_thread_warns_once_per_call_site(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="lloyd-server")

    async def chat_route():
        for i in range(3):                       # one site, three calls
            sessions_io.create_session(f"20261209_12000{i}_lg", platform="mission-control", sessions_dir=tmp_path)

    asyncio.run(chat_route())

    recs = loop_guard.sites()
    assert len(recs) == 1, recs
    rec = recs[0]
    assert rec["kind"] == "sessions_io.create_session"
    assert rec["site"].startswith("tests/test_loop_guard.py:"), rec["site"]
    assert rec["function"] == "chat_route"
    assert rec["count"] == 3
    warnings = _guard_warnings(caplog)
    assert len(warnings) == 1, [w.getMessage() for w in warnings]
    assert "tests/test_loop_guard.py" in warnings[0].getMessage()
    assert (tmp_path / "20261209_120002_lg.json").exists()


def test_two_call_sites_are_two_warnings(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="lloyd-server")

    async def two_sites():
        sessions_io.create_session("20261209_120000_a1", platform="x", sessions_dir=tmp_path)
        sessions_io.create_session("20261209_120000_a2", platform="x", sessions_dir=tmp_path)

    asyncio.run(two_sites())
    assert len(loop_guard.sites()) == 2
    assert len(_guard_warnings(caplog)) == 2


def test_a_repeating_site_is_reminded_at_most_once_per_window(tmp_path, caplog,
                                                              monkeypatch):
    caplog.set_level(logging.WARNING, logger="lloyd-server")
    clock = [1_000_000.0]
    monkeypatch.setattr(loop_guard.time, "time", lambda: clock[0])

    n = [0]

    async def site():
        n[0] += 1
        sid = f"20261209_12000{n[0]}_rm"
        sessions_io.create_session(sid, platform="x", sessions_dir=tmp_path)

    asyncio.run(site())                       # first: warning with stack
    clock[0] += 10
    asyncio.run(site())                       # inside the window: silent
    clock[0] += loop_guard.REMIND_EVERY_S
    asyncio.run(site())                       # past it: one reminder
    msgs = [w.getMessage() for w in _guard_warnings(caplog)]
    assert len(msgs) == 2, msgs
    assert "still runs on the event-loop thread" in msgs[1]
    assert loop_guard.sites()[0]["count"] == 3


def test_writes_off_the_loop_thread_are_not_flagged(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="lloyd-server")
    sid = "20261209_120000_off"

    # Plain synchronous code: no loop at all.
    _create(tmp_path, sid)

    async def through_threads():
        # The two P13.5 writers run their write in asyncio.to_thread.
        await sessions_io.mutate_session(
            sid, lambda d: d.update(title="x"), path=tmp_path / f"{sid}.json")
        await asyncio.to_thread(_create, tmp_path, "20261209_120001_off")

    asyncio.run(through_threads())
    assert loop_guard.sites() == []
    assert _guard_warnings(caplog) == []
    assert json.loads((tmp_path / f"{sid}.json").read_text())["title"] == "x"


def test_record_mode_keeps_the_site_without_logging(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="lloyd-server")
    loop_guard.set_mode("record")

    async def route():
        _create(tmp_path)

    asyncio.run(route())
    assert len(loop_guard.sites()) == 1
    assert _guard_warnings(caplog) == []


def test_off_mode_records_nothing(tmp_path):
    loop_guard.set_mode("off")

    async def route():
        _create(tmp_path)

    asyncio.run(route())
    assert loop_guard.sites() == []


@pytest.mark.parametrize("breakage", ["stack", "caller", "lock"])
def test_the_guard_never_raises_in_production_mode(tmp_path, monkeypatch, breakage):
    """`warn` is the production mode. Whatever breaks inside the guard, the write
    lands and nothing propagates."""
    def boom(*a, **k):
        raise RuntimeError("guard machinery broke")

    if breakage == "stack":
        monkeypatch.setattr(loop_guard.traceback, "extract_stack", boom)
    elif breakage == "caller":
        monkeypatch.setattr(loop_guard, "_caller", boom)
    else:
        class _Bad:
            def __enter__(self):
                raise RuntimeError("lock broke")

            def __exit__(self, *a):
                return False
        monkeypatch.setattr(loop_guard, "_lock", _Bad())

    async def route():
        return _create(tmp_path, "20261209_120000_nr")

    assert loop_guard.mode() == "warn"
    try:
        assert asyncio.run(route()) == "20261209_120000_nr"
        assert (tmp_path / "20261209_120000_nr.json").exists()
    finally:
        monkeypatch.undo()               # before the autouse teardown uses the lock


def test_no_mode_raises():
    assert "raise" not in loop_guard.MODES
    loop_guard.set_mode("raise")          # an unknown mode reads as warn
    assert loop_guard.mode() == "warn"


def test_the_default_mode_is_warn(monkeypatch):
    loop_guard.set_mode(None)
    monkeypatch.setattr(loop_guard, "_cfg", lambda: {})
    assert loop_guard.mode() == "warn"


# ── the lag sampler ────────────────────────────────────────────────────────

@pytest.fixture
def _lag_reset(monkeypatch):
    monkeypatch.setattr(loop_guard, "_lags", loop_guard.deque(maxlen=100))
    monkeypatch.setattr(loop_guard, "_lag_max_since_boot", 0.0)
    monkeypatch.setattr(loop_guard, "_lag_over_warn", 0)
    monkeypatch.setattr(loop_guard, "_lag_interval", 0.5)
    yield


def test_lag_stats_are_percentiles_of_the_window(_lag_reset):
    for ms in range(1, 101):              # 1..100 ms
        loop_guard.record_lag(ms / 1000.0, warn_ms=10_000)
    st = loop_guard.lag_stats()
    assert st["samples"] == 100
    assert 49 <= st["p50_ms"] <= 52
    assert 98 <= st["p99_ms"] <= 100
    assert st["max_ms"] == 100.0
    assert st["window_s"] == 50.0


def test_the_sampler_measures_a_real_block(_lag_reset, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="lloyd-server")
    monkeypatch.setattr(loop_guard, "_cfg", lambda: {
        "lag_interval_s": 0.05, "lag_window": 100, "lag_warn_ms": 100})
    monkeypatch.setattr(loop_guard, "_task", None)

    async def main():
        await loop_guard.start()
        await asyncio.sleep(0.12)
        time.sleep(0.3)                   # the blocking call
        await asyncio.sleep(0.12)
        st = loop_guard.lag_stats()
        await loop_guard.stop()
        return st

    st = asyncio.run(main())
    assert st["samples"] >= 2
    assert st["max_ms"] >= 200, st
    assert st["over_warn_since_boot"] >= 1
    assert any("event loop was blocked" in w.getMessage()
               for w in _guard_warnings(caplog))


def test_health_carries_the_loop_section(monkeypatch, tmp_path):
    import server
    from fastapi.testclient import TestClient

    from app.routers import health
    monkeypatch.setattr(health, "_startup_complete", True)
    loop_guard.record_lag(0.004, warn_ms=10_000)

    async def route():
        _create(tmp_path, "20261209_120000_hc")

    asyncio.run(route())
    body = TestClient(server.app).get("/health")
    assert body.status_code == 200
    section = body.json()["loop"]
    assert set(section["lag"]) >= {"p50_ms", "p99_ms", "max_ms", "samples"}
    assert section["guard_mode"] == "warn"
    assert section["blocking_calls"]["sites"] == 1
    assert section["blocking_calls"]["top"][0]["kind"] == "sessions_io.create_session"


def test_the_health_section_never_raises(monkeypatch):
    monkeypatch.setattr(loop_guard, "sites", lambda: 1 / 0)
    assert loop_guard.health_section() == {"error": "ZeroDivisionError"}
