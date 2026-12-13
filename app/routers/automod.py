"""Self-modification control surface: the drain flag and status.

The **drain flag** closes the one race the idle gate cannot: a user turn can
arrive between the promoter's last quiet poll and its `stopProcess` call.
Losing that turn costs the user their message — `shutdown_cleanup` cancels
in-flight turns with a 2s grace — and under auto-landing that would happen
regularly. While drain is set, `POST /api/message/stream` refuses new turns
with a 503 telling the caller to retry.

Two properties make the flag safe rather than a new way to wedge the backend:

  * **The TTL is mandatory and absolute.** A promoter that dies after setting
    the flag cannot leave the backend refusing turns — the lease expires on
    its own. This is the whole reason to prefer a TTL over a persistent mode.
  * **It is in-memory**, so the landing restart clears it for free. The
    promoter only needs to clear it explicitly on its abort path.

**One caller is let through: a review grader, while something else is still
running** (`drain_admits`, 2026-09-19). With several rounds open at once the
drain deadlocked against the rounds it was waiting for. A landing arms the
drain and waits for every turn in flight to end; a sibling round's turn is
waiting on its gate; the gate's review rung needs a grader turn on THIS
backend, which the drain refuses. Only the grader's 420 s give-up broke the
cycle, usually twice, and the turn then ended with its round open. On the
night of 2026-09-18 that was 17 of 51 review attempts, 189 of 840 minutes
spent draining, and about eleven rounds redone. Admitting the grader can only
shorten the wait: the landing is already waiting on the turn that is waiting
on it.
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.background_sources import AUTOMOD_REVIEW

router = APIRouter()
logger = logging.getLogger("lloyd-automod")

# Absolute epoch after which the drain lapses. 0 = not draining.
_drain_until: float = 0.0
_DRAIN_MAX_TTL = 600.0


def drain_active() -> bool:
    return time.time() < _drain_until


def drain_remaining() -> float:
    return max(0.0, _drain_until - time.time())


def set_drain(on: bool, ttl_s: float = 180.0) -> float:
    global _drain_until
    if not on:
        _drain_until = 0.0
    else:
        _drain_until = time.time() + max(1.0, min(float(ttl_s), _DRAIN_MAX_TTL))
    return _drain_until


# The `source` the review rung stamps on the session it mints
# (`scripts/automod/review.py::write_session`). One literal, imported from the
# registry both sides now read (`app/background_sources.py`): the backend never
# did import the automod CLI package on a chat path, and it still does not —
# this module imports nothing but `dataclass` and a string (#5162). A second
# spelling of the same source is how `/api/workers/health` can report a name the
# mint no longer writes.
REVIEW_SESSION_SOURCE = AUTOMOD_REVIEW


def drain_admits(session_id: str, *, busy: bool | None = None) -> bool:
    """Whether a turn for `session_id` may start although the drain is armed.

    Only a review grader's session (`source: automod-review`, a non-user
    platform), and only while something else is in flight on this backend.
    The second half is what keeps the drain's own guarantee: the promoter
    restarts after N consecutive QUIET polls, so a grader admitted onto a quiet
    backend could be the turn the restart kills — while one admitted beside a
    running turn resets the count and is itself counted until it ends. A
    grader refused here waits the landing out as before; with nothing else
    running that is a minute or two, not the deadlock.

    Fails closed: an unreadable session, or a liveness read that raises, is a
    refusal.
    """
    if not session_id:
        return False
    try:
        import json
        from app.paths import SESSIONS_DIR
        from app.sessions_io import NON_USER_PLATFORMS, active_turn_summary
        path = SESSIONS_DIR / f"{session_id}.json"
        # A grader session is minted empty for one turn. Anything large is not
        # one, and is not worth parsing on the refusal path.
        if not path.is_file() or path.stat().st_size > 256 * 1024:
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("source") != REVIEW_SESSION_SOURCE:
            return False
        if data.get("platform") not in NON_USER_PLATFORMS:
            return False
        if busy is None:
            turns = active_turn_summary()
            busy = bool(turns.get("active") or turns.get("queued")
                        or turns.get("harness_runs"))
        return bool(busy)
    except Exception:  # noqa: BLE001
        return False


def landing_refusal():
    """The 503 a turn gets while the drain is armed (`/api/message/stream`).

    The detail string is parsed downstream — `run_prompt_in_session` raises
    `DrainActive` on "is landing a code update" and the review grader reads
    the `retry in Ns` hint out of it — so its shape is a contract; never
    reword it. `X-Lloyd-Landing` is the machine-readable form the web client
    keys on to hold the refused message and resend it when the drain clears
    (`api.ts::streamMessage`), and `Retry-After` carries the same hint for
    anything generic.
    """
    from fastapi import HTTPException
    remaining = drain_remaining()
    return HTTPException(
        status_code=503,
        detail=f"Lloyd is landing a code update; retry in {remaining:.0f}s.",
        headers={"Retry-After": str(max(1, round(remaining))),
                 "X-Lloyd-Landing": "1"},
    )


def _is_loopback(request: Request) -> bool:
    host = getattr(getattr(request, "client", None), "host", "") or ""
    return host in ("127.0.0.1", "::1", "localhost")


@router.post("/api/automod/drain")
async def post_drain(request: Request):
    # Loopback only. `server.py`'s auth middleware enforces the client-cert
    # allowlist for /api/* routes only when a fingerprint is actually
    # forwarded, so on the tailnet this endpoint was an unauthenticated way to
    # make the backend refuse every user turn for up to 10 minutes. Its only
    # legitimate caller is the promoter, which runs on this box.
    if not _is_loopback(request):
        return JSONResponse({"error": "drain is loopback-only"}, status_code=403)
    data = await request.json()
    on = bool(data.get("on", True))
    ttl = float(data.get("ttl_s", 180.0))
    set_drain(on, ttl)
    logger.info("automod drain %s (ttl=%.0fs)", "ON" if on else "OFF", drain_remaining())
    return JSONResponse({"draining": drain_active(), "remaining_s": round(drain_remaining(), 1)})


@router.post("/api/automod/loaded")
async def post_loaded(request: Request):
    """Which of `paths` this process has loaded as modules. The promoter's
    question before a landing: does anything here need a restart to change?
    (`app/loaded_paths.py`.) Loopback-only, read-only."""
    if not _is_loopback(request):
        return JSONResponse({"error": "loopback-only"}, status_code=403)
    from app.loaded_paths import answer
    try:
        data = await request.json()
    except Exception:
        data = {}
    body = answer((data or {}).get("paths"))
    return JSONResponse(body, status_code=400 if "error" in body else 200)


@router.get("/api/automod/drain")
async def get_drain():
    """The drain flag, plus what the land train holds. The web client polls
    this while it is holding a 503'd message (`X-Lloyd-Landing`), so the flag
    must answer even when the automod state dir cannot — the extras are
    best-effort. Two small file reads; fine at a client's poll cadence."""
    out = {"draining": drain_active(), "remaining_s": round(drain_remaining(), 1)}
    try:
        from scripts.automod import state as S
        entries = S.read_pending()
        out["pending"] = len(entries)
        out["restart_needed"] = sum(1 for e in entries if e.get("restart"))
        out["flushing"] = bool(S.flush_in_progress())
    except Exception:  # noqa: BLE001 — the flag alone is still an answer
        pass
    return JSONResponse(out)


@router.get("/api/automod/status")
async def get_status(limit: int = 25):
    """State + ledger tail, for the Mission Control banner."""
    try:
        from scripts.automod import state as S
    except Exception as exc:
        return JSONResponse({"available": False, "error": str(exc)[:200]}, status_code=200)

    # Off the loop: a cold read decodes the whole ledger (`S.ledger_rows`).
    events = await asyncio.to_thread(S.read_events, limit=limit)
    acked = {e.get("commit") for e in events if e.get("event") == "ack"}
    unacked = [
        e for e in events
        if e.get("event") in ("rollback_succeeded", "rollback_failed", "quarantined")
        and e.get("commit") not in acked
    ]

    guardian = None
    try:
        import json as _json
        from pathlib import Path
        hb = Path.home() / ".local" / "state" / "lloyd-guardian" / "heartbeat.json"
        raw = _json.loads(hb.read_text(encoding="utf-8"))
        raw["age_s"] = round(time.time() - float(raw.get("ts", 0)), 1)
        raw["stale"] = raw["age_s"] > 60
        guardian = raw
    except Exception:
        guardian = None

    return JSONResponse({
        "available": True,
        "last_known_good": S.read_lkg(),
        "current": S.read_current(),
        "halted": S.is_halted(),
        "broken": S.is_broken(),
        "pause_remaining_s": round(S.pause_remaining(), 1),
        "draining": drain_active(),
        "guardian": guardian,
        "unacknowledged": unacked,
        "events": events,
    })


@router.post("/api/automod/ack")
async def post_ack(request: Request):
    data = await request.json()
    commit = str(data.get("commit") or "")
    from scripts.automod import state as S
    await asyncio.to_thread(S.append_event, {"event": "ack", "commit": commit, "by": "user"})
    return JSONResponse({"acked": commit})
