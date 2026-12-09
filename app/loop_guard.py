"""Event-loop block detection for the backend (#5033).

The backend serves every request, SSE stream, worker slot and ambient producer
from one asyncio loop, and it has been blocked at least three times by
synchronous work on that thread (2026-11-05 the memory graph, 2026-11-12
autoresearch's promote/restore, and the active-procs scan). Each time the
symptom was a stalled Mission Control, and each time the cause was found by
reading code after the fact. This module gives the two instruments that would
have shown it directly:

1. **A call-site guard** (`check`), wired into `sessions_io`'s write path —
   `create_session`, and the read-modify-write bodies of `mutate_session` and
   `_save_session_meta`. When one of them runs on a thread that is running an
   event loop it logs ONE warning per call site, naming the caller's file and
   line and a short stack, then at most one reminder per site per
   `REMIND_EVERY_S` with the count since. The two `to_thread` bodies are
   expected never to fire (P13.5 moved them off the loop); `create_session` is
   synchronous and its async callers are the finding.
   Adapted from hermes-agent `hermes_state_loop_guard.py` (MIT), minus its
   `raise` mode: in this process the guard is never a decision input, so it
   has no mode that raises, and every path through `check` swallows its own
   failures.

2. **A loop-lag sampler** (`start`/`stop`), a task that sleeps
   `lag_interval_s` and records how late it woke. A late wake-up is time the
   loop spent on something that did not yield. The last `lag_window` samples'
   p50/p99/max are on `GET /health` under `loop`, which the guardian already
   polls, and a single lag past `lag_warn_ms` is logged (rate-limited).

Config: `server.loop_guard` in config.yaml — `mode` (`warn` | `record` |
`off`; `record` keeps the sites without logging, for tests), `lag_sampler`,
`lag_interval_s`, `lag_window`, `lag_warn_ms`. Pure hardening, so on by default.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import traceback
from collections import deque
from typing import Any

logger = logging.getLogger("lloyd-server")

MODES = ("warn", "record", "off")
#: A site that keeps firing is reminded at most this often.
REMIND_EVERY_S = 3600.0
#: Sites remembered; past this, new sites are counted but not stored.
MAX_SITES = 200

DEFAULT_LAG_INTERVAL_S = 0.5
DEFAULT_LAG_WINDOW = 1200          # 10 minutes at 0.5 s
DEFAULT_LAG_WARN_MS = 1000.0
LAG_WARN_EVERY_S = 60.0

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: Frames inside these files are the guarded path, not its caller.
_SKIP_FILES = {
    os.path.join(_REPO, "app", "sessions_io.py"),
    os.path.join(_REPO, "app", "loop_guard.py"),
    os.path.join(_REPO, "app", "atomic_io.py"),
}

_lock = threading.Lock()
_sites: dict[str, dict[str, Any]] = {}
_overflow = 0
_mode_override: str | None = None


def _cfg() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict(((CONFIG.get("server") or {}).get("loop_guard")) or {})
    except Exception:  # noqa: BLE001
        return {}


def mode() -> str:
    if _mode_override is not None:
        return _mode_override
    m = str(_cfg().get("mode", "warn") or "warn").strip().lower()
    return m if m in MODES else "warn"


def set_mode(m: str | None) -> None:
    """Tests: force a mode (None restores the config's)."""
    global _mode_override
    _mode_override = m if (m is None or m in MODES) else "warn"


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _caller(stack: list[traceback.FrameSummary]) -> traceback.FrameSummary:
    for frame in reversed(stack):
        if os.path.abspath(frame.filename) in _SKIP_FILES:
            continue
        name = os.path.basename(frame.filename)
        if name in ("threading.py", "contextlib.py"):
            continue
        return frame
    return stack[-1]


def _site_label(frame: traceback.FrameSummary) -> str:
    path = os.path.abspath(frame.filename)
    if path.startswith(_REPO + os.sep):
        path = os.path.relpath(path, _REPO)
    return f"{path}:{frame.lineno}"


def check(kind: str) -> None:
    """Note `kind` (e.g. "sessions_io.create_session") if it is running on an
    event-loop thread. Never raises, whatever the mode."""
    global _overflow
    try:
        m = mode()
        if m == "off" or not _on_event_loop():
            return
        stack = traceback.extract_stack()[:-1]
        caller = _caller(stack)
        site = _site_label(caller)
        now = time.time()
        first = False
        remind = False
        with _lock:
            rec = _sites.get(site)
            if rec is None:
                if len(_sites) >= MAX_SITES:
                    _overflow += 1
                    return
                rec = _sites[site] = {
                    "site": site, "kind": kind, "function": caller.name,
                    "count": 0, "first_at": now, "last_at": now,
                    "warned_at": 0.0, "warned_count": 0,
                    "thread": threading.current_thread().name,
                }
                first = True
            rec["count"] += 1
            rec["last_at"] = now
            if m == "warn":
                if first:
                    rec["warned_at"], rec["warned_count"] = now, rec["count"]
                elif now - rec["warned_at"] >= REMIND_EVERY_S:
                    remind = True
                    since = rec["count"] - rec["warned_count"]
                    rec["warned_at"], rec["warned_count"] = now, rec["count"]
        if m != "warn":
            return
        if first:
            logger.warning(
                "loop_guard: %s ran on the event-loop thread from %s (%s) — a "
                "blocking write stalls every request; await it through "
                "asyncio.to_thread. Further calls from this site are counted on "
                "/health (loop.blocking_calls). Stack:\n%s",
                kind, site, caller.name,
                "".join(traceback.format_list(stack[-8:])))
        elif remind:
            logger.warning(
                "loop_guard: %s still runs on the event-loop thread from %s "
                "(%d more calls in the last %.0f min)",
                kind, site, since, REMIND_EVERY_S / 60)
    except Exception:  # noqa: BLE001 — the guard is never a reason to fail a write
        return


def sites() -> list[dict[str, Any]]:
    with _lock:
        return [dict(r) for r in _sites.values()]


def clear() -> None:
    global _overflow
    with _lock:
        _sites.clear()
        _overflow = 0


# ── the lag sampler ────────────────────────────────────────────────────────

_lags: deque[float] = deque(maxlen=DEFAULT_LAG_WINDOW)
_lag_max_since_boot = 0.0
_lag_over_warn = 0
_lag_interval = DEFAULT_LAG_INTERVAL_S
_task: asyncio.Task | None = None


def _num(key: str, default: float, lo: float) -> float:
    try:
        return max(lo, float(_cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


def record_lag(lag_s: float, *, warn_ms: float = DEFAULT_LAG_WARN_MS,
               _last: list = [0.0]) -> None:  # noqa: B006 — a one-cell rate limiter
    """Fold one sample in. Split out of the task so tests can feed it."""
    global _lag_max_since_boot, _lag_over_warn
    lag_s = max(0.0, float(lag_s))
    _lags.append(lag_s)
    if lag_s > _lag_max_since_boot:
        _lag_max_since_boot = lag_s
    if lag_s * 1000.0 >= warn_ms:
        _lag_over_warn += 1
        now = time.monotonic()
        if now - _last[0] >= LAG_WARN_EVERY_S:
            _last[0] = now
            logger.warning(
                "loop_guard: the event loop was blocked for %.0f ms (sampler woke "
                "that late; %d samples over %.0f ms since boot)",
                lag_s * 1000.0, _lag_over_warn, warn_ms)


async def _run(interval: float, warn_ms: float) -> None:
    loop = asyncio.get_running_loop()
    while True:
        t0 = loop.time()
        await asyncio.sleep(interval)
        try:
            record_lag(loop.time() - t0 - interval, warn_ms=warn_ms)
        except Exception:  # noqa: BLE001 — a sampler that dies says nothing
            pass


async def start() -> None:
    """Startup hook. Idempotent; a no-op when `lag_sampler` is false."""
    global _task, _lags, _lag_interval
    cfg = _cfg()
    if not cfg.get("lag_sampler", True) or mode() == "off":
        logger.info("loop_guard: lag sampler off")
        return
    if _task is not None and not _task.done():
        return
    _lag_interval = _num("lag_interval_s", DEFAULT_LAG_INTERVAL_S, 0.05)
    window = int(_num("lag_window", DEFAULT_LAG_WINDOW, 10))
    if _lags.maxlen != window:
        _lags = deque(_lags, maxlen=window)
    warn_ms = _num("lag_warn_ms", DEFAULT_LAG_WARN_MS, 10.0)
    _task = asyncio.create_task(_run(_lag_interval, warn_ms),
                                name="lloyd-loop-lag")
    logger.info("loop_guard: sampling loop lag every %.2fs (window %d)",
                _lag_interval, window)


async def stop() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
    return values[idx]


def lag_stats() -> dict[str, Any]:
    vals = sorted(_lags)
    return {
        "sampling": _task is not None and not _task.done(),
        "interval_s": _lag_interval,
        "samples": len(vals),
        "window_s": round(len(vals) * _lag_interval, 1),
        "p50_ms": round(_pct(vals, 0.50) * 1000.0, 2),
        "p99_ms": round(_pct(vals, 0.99) * 1000.0, 2),
        "max_ms": round((vals[-1] if vals else 0.0) * 1000.0, 2),
        "max_ms_since_boot": round(_lag_max_since_boot * 1000.0, 2),
        "over_warn_since_boot": _lag_over_warn,
    }


def health_section() -> dict[str, Any]:
    """What `/health` carries under `loop`. In-memory, never raises."""
    try:
        recs = sorted(sites(), key=lambda r: -r["count"])
        return {
            "guard_mode": mode(),
            "lag": lag_stats(),
            "blocking_calls": {
                "sites": len(recs),
                "calls": sum(r["count"] for r in recs),
                "unrecorded_sites": _overflow,
                "top": [{"site": r["site"], "kind": r["kind"], "count": r["count"]}
                        for r in recs[:10]],
            },
        }
    except Exception as exc:  # noqa: BLE001 — diagnostics never break liveness
        return {"error": type(exc).__name__}
