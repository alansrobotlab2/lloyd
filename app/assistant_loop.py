"""The assistant loop: reminders and event sources, on the backend's own clock.

Two asyncio tasks started from the backend's startup hooks (`server.py`), never
the worker pool. The pool is paused for every landing and whenever the operator
pauses it; a reminder Alan asked for must fire anyway, and a calendar heads-up
that waits out a landing has missed its ten minutes.

* **reminders** — every `assistant.reminders.tick_seconds` (20) runs
  `app.reminders.fire_due` on a thread. Restart safety lives in the store, not
  here: whatever came due while the backend was down is `pending` with a past
  `due_at`, so the first tick after boot delivers it (marked late past
  `late_after_minutes`).
* **events** — one task wakes every few seconds and runs each enabled source
  (`app/assistant_events.py`) when its own `poll_seconds` has elapsed. Kept
  apart from the reminders task so a Thunderbird call that takes its full
  timeout never delays a reminder. The once-a-day personal digest
  (`_maybe_digest`) rides this same task.

ONE task carries every source and the digest, so a fault that escapes it stops
them all together while `status()` goes on answering `running: true` on the
strength of the reminders task — each source's own `last_run` is the only figure
that shows the truth. That is why the source list lives in
`app/assistant_events.py` alone: `SOURCES` there maps every `DEFAULTS` name to
the coroutine `run_source` awaits, and the per-source status row, the dispatch
and the canary's off-overlay are all built from that one mapping (#5058: the
hand-written lists here meant the third source ever added would have taken the
first two down on its first tick). A source with no poll fn registered, or one
that raises on every pass, costs only its own polls, and the fault is recorded in
its own status row.

Switches: `assistant.reminders.enabled`, `assistant.events.<source>.enabled` and
`personal.digest.enabled` (all read on every pass, so a config reload needs no
restart of the loop), plus `LLOYD_ASSISTANT_LOOP=0`, which tests set so a
lifespan-running test client never fires reminders or opens a Thunderbird bridge.
The canary's config overlay switches the three config ones off
(`scripts/automod/canary_config.py`): a canary's backend would otherwise read the
live calendar and toast Alan from a candidate build. The digest needs its own line
there because it is not a registry source — the events block covers what
`app/assistant_events.py` registers, and `_run_events` awaits `_maybe_digest`
whatever the source names are.

Nothing here blocks the event loop: sqlite and `deliver` run on threads, and
the Thunderbird client is the aggregator's async MCP session.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("lloyd-assistant-loop")

ENV = "LLOYD_ASSISTANT_LOOP"
DEFAULT_TICK_S = 20.0
EVENTS_WAKE_S = 5.0
#: The shortest interval between two passes of one source, however small its
#: `poll_seconds`. A config typo (`poll_seconds: 0`) must not make a source that
#: reaches Thunderbird spin. Lowered only by a test that needs several ticks.
POLL_FLOOR_S = 15.0

_tasks: list[asyncio.Task] = []
_status: dict[str, Any] = {
    "reminders": {"enabled": False, "last_tick": None, "last_fired": [], "errors": 0},
}


def _status_for(name: str) -> dict:
    """The status row of one event source, created on first sight. The `DEFAULTS`
    registry in `app/assistant_events.py` is what decides which names the loop
    polls, so every one of them has a row before its first pass — and a name the
    registry has never heard of gets one too, because the row is where that mistake
    is written down.
    A row is never dropped: `/api/assistant/status` serves this dict as the loop's
    only health view, and `running` cannot tell a dead source from a quiet one."""
    row = _status.get(name)
    if not isinstance(row, dict):
        _status[name] = row = {"enabled": False, "last_run": None,
                               "last_report": None, "errors": 0}
    return row


def _digest_status() -> dict:
    """The personal digest's status row, created on first sight like a source's.

    It used to have no creator: the only line that wrote `_status["digest"]` was the
    success path inside `_maybe_digest`'s `try` (`_status.setdefault("digest", {})
    ["last"] = ...`), so the row appeared on the digest's first success and carried no
    `errors` key ever — a digest that threw every morning was indistinguishable on
    `/api/assistant/status` from one that had nothing to say. It cannot ride
    `_status_for`, which seeds `last_run`/`last_report`: the digest is not a registry
    source (it polls no `poll_seconds`, and the canary's events block does not name
    it), so it gets its own seeded shape and its own seed call in `status()`."""
    row = _status.get("digest")
    if not isinstance(row, dict):
        _status["digest"] = row = {"last": None, "errors": 0}
    return row


def env_off() -> bool:
    return str(os.environ.get(ENV, "1")).strip().lower() in ("0", "false", "no", "off")


def _reminders_on() -> bool:
    from app.reminders import reminders_cfg
    return bool(reminders_cfg().get("enabled", True))


def _source_on(name: str) -> bool:
    from app.assistant_events import source_cfg
    return bool(source_cfg(name).get("enabled"))


def _tick_s() -> float:
    from app.reminders import reminders_cfg
    try:
        return max(5.0, float(reminders_cfg().get("tick_seconds", DEFAULT_TICK_S)))
    except (TypeError, ValueError):
        return DEFAULT_TICK_S


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


async def reminders_tick() -> list[dict]:
    """One pass: deliver every due reminder. Never raises."""
    from app import reminders
    st = _status["reminders"]
    st["last_tick"] = _iso_now()
    try:
        fired = await asyncio.to_thread(reminders.fire_due)
    except Exception as exc:
        st["errors"] += 1
        st["last_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("assistant loop: reminder tick failed: %s", exc)
        return []
    if fired:
        st["last_fired"] = fired[-10:]
        logger.info("assistant loop: fired %d reminder(s): %s", len(fired),
                    ", ".join(str(f.get("id")) for f in fired))
    return fired


async def _run_reminders() -> None:
    while True:
        on = _reminders_on()
        _status["reminders"]["enabled"] = on
        if on:
            await reminders_tick()
        await asyncio.sleep(_tick_s())


async def run_source(name: str) -> dict | None:
    """Run one event source once. Never raises.

    The poll fn is the registry lookup `app/assistant_events.py` owns, and it is
    inside the `try` with everything else it can fail on. Before #5058 this
    function looked the name up in a hand-written map one line ABOVE the `try`, and
    read `_status[name]` the same way, so an unknown name raised `KeyError` out of a
    function whose entire contract is not to raise — and the caller was the single
    asyncio task carrying every other source and the daily digest."""
    from app import assistant_events as ev
    st = _status_for(name)
    st["last_run"] = _iso_now()
    try:
        report = await ev.SOURCES[name]()
    except Exception as exc:
        st["errors"] += 1
        st["last_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("assistant loop: %s failed: %s", name, exc)
        return None
    st["last_report"] = report
    if report and report.get("delivered"):
        logger.info("assistant loop: %s delivered %d", name, len(report["delivered"]))
    return report


async def _run_events() -> None:
    from app import assistant_events as ev
    due_at = {name: 0.0 for name in ev.DEFAULTS}
    last_prune = 0.0
    while True:
        now = time.monotonic()
        for name in ev.DEFAULTS:
            on = _source_on(name)
            _status_for(name)["enabled"] = on
            if not on or now < due_at.setdefault(name, 0.0):
                continue
            await run_source(name)
            try:
                every = max(POLL_FLOOR_S,
                            float(ev.source_cfg(name).get("poll_seconds") or 60))
            except (TypeError, ValueError):
                every = 60.0
            due_at[name] = time.monotonic() + every
        await _maybe_digest()
        if now - last_prune > 6 * 3600:
            last_prune = now
            try:
                await asyncio.to_thread(ev.EventState().prune)
            except Exception:
                pass
        await asyncio.sleep(EVENTS_WAKE_S)


#: The local date the personal digest was last attempted for (`_maybe_digest`).
_digest_day: list[str] = [""]
DIGEST_AT = (7, 30)


async def _maybe_digest(now=None) -> dict | None:
    """Once per local day, at or after 07:30, deliver `personal_surface`'s digest
    (due/overdue commitments, birthdays this week, routines due today). Low
    urgency, so it lands as a next-session note; `deliver`'s per-day key keeps a
    restart from sending it twice. Switch: `personal.digest.enabled` (default on).
    Never raises."""
    try:
        from app.config import CONFIG
        if not (((CONFIG.get("personal") or {}).get("digest") or {}).get("enabled", True)):
            return None
        from app.personal_store import zone
        local = (now or datetime.now(timezone.utc)).astimezone(zone())
        day = local.date().isoformat()
        if _digest_day[0] == day or (local.hour, local.minute) < DIGEST_AT:
            return None
        _digest_day[0] = day
        from app.personal_surface import deliver_digest
        res = await asyncio.to_thread(deliver_digest, local)
        st = _digest_status()
        st["last"] = {"day": day, **(res or {})}
        st.pop("last_error", None)
        return res
    except Exception as exc:  # noqa: BLE001
        # Never take the shared task down for the digest's own fault — and record the
        # fault in the row the health route reads, the way run_source does. Before
        # #5084 this line only logged a warning and the row itself existed only after
        # a success, so a digest that threw every morning was indistinguishable on
        # /api/assistant/status from one that had nothing to say.
        st = _digest_status()
        st["errors"] = int(st.get("errors", 0)) + 1
        st["last_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("assistant loop: digest failed: %s", exc)
        return None


async def start() -> None:
    """Startup hook. Idempotent; starts nothing under `LLOYD_ASSISTANT_LOOP=0`."""
    if env_off():
        logger.info("assistant loop: off (%s=0)", ENV)
        return
    if any(not t.done() for t in _tasks):
        return
    _tasks[:] = [
        asyncio.create_task(_run_reminders(), name="lloyd-assistant-reminders"),
        asyncio.create_task(_run_events(), name="lloyd-assistant-events"),
    ]
    logger.info("assistant loop: started (reminders every %.0f s)", _tick_s())


async def stop() -> None:
    tasks, _tasks[:] = list(_tasks), []
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
    if tasks:
        from app import assistant_events
        await assistant_events.shutdown()


def status() -> dict:
    """What the loop is doing, for Mission Control. In-memory only.

    Seeded from the registry, so every source the loop can poll has a row here
    before its first pass: this is the route that has to answer for a source that
    stopped polling, and `running` is true whenever ANY task lives — the reminders
    task says nothing about the events task. The personal digest gets its own seed
    line because it is not a registry source: until #5084 its row appeared only on the
    digest's first success, so the behaviour this route could least afford to be blind
    to was the one it did not mention until it worked."""
    from app import assistant_events as ev

    for name in ev.DEFAULTS:
        _status_for(name)
    _digest_status()
    return {
        "running": any(not t.done() for t in _tasks),
        "env_off": env_off(),
        **{k: dict(v) for k, v in _status.items()},
    }
