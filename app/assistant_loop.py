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
  timeout never delays a reminder.

Switches: `assistant.reminders.enabled`, `assistant.events.<source>.enabled`
(read on every pass, so a config reload needs no restart of the loop), and
`LLOYD_ASSISTANT_LOOP=0`, which tests set so a lifespan-running test client
never fires reminders or opens a Thunderbird bridge. The canary's config overlay
switches all three off (`scripts/automod/canary_config.py`): a canary's backend
would otherwise read the live calendar and toast Alan from a candidate build.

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

_tasks: list[asyncio.Task] = []
_status: dict[str, Any] = {
    "reminders": {"enabled": False, "last_tick": None, "last_fired": [], "errors": 0},
    "calendar_upcoming": {"enabled": False, "last_run": None, "last_report": None, "errors": 0},
    "mail_from_people": {"enabled": False, "last_run": None, "last_report": None, "errors": 0},
}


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
    """Run one event source once. Never raises."""
    from app import assistant_events as ev
    st = _status[name]
    st["last_run"] = _iso_now()
    fn = {"calendar_upcoming": ev.poll_calendar, "mail_from_people": ev.poll_mail}[name]
    try:
        report = await fn()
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
            _status[name]["enabled"] = on
            if not on or now < due_at[name]:
                continue
            await run_source(name)
            try:
                every = max(15.0, float(ev.source_cfg(name).get("poll_seconds") or 60))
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
        _status.setdefault("digest", {})["last"] = {"day": day, **(res or {})}
        return res
    except Exception as exc:  # noqa: BLE001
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
    """What the loop is doing, for Mission Control. In-memory only."""
    return {
        "running": any(not t.done() for t in _tasks),
        "env_off": env_off(),
        **{k: dict(v) for k, v in _status.items()},
    }
