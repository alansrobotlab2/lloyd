"""Mission Control's handle on durable errands (`app/errands.py`).

`GET /api/errands[?status=open|<status>]`, `GET /api/errands/{id}`,
`POST /api/errands/{id}/resume` (`{"note": "..."}`) and
`POST /api/errands/{id}/cancel`. The same store calls the chat tools make
(`agent_mcp/errands.py`); a refused transition is a 409 carrying the store's
reason, an unknown id a 404.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from app import errands as store

router = APIRouter()


def _refused(exc: store.ErrandError) -> JSONResponse:
    code = 404 if str(exc).startswith("no errand") else 409
    return JSONResponse({"error": str(exc)}, status_code=code)


@router.get("/api/errands")
async def list_errands(status: str = "") -> JSONResponse:
    try:
        rows = await asyncio.to_thread(store.list_errands, status or None)
    except store.ErrandError as exc:
        return _refused(exc)
    return JSONResponse({"errands": [store.brief(e) for e in rows]})


@router.get("/api/errands/{errand_id}")
async def errand_detail(errand_id: int) -> JSONResponse:
    try:
        e = await asyncio.to_thread(store.get, errand_id)
    except store.ErrandError as exc:
        return _refused(exc)
    if e is None:
        return JSONResponse({"error": f"no errand #{errand_id}"}, status_code=404)
    return JSONResponse(store.describe(e))


@router.post("/api/errands/{errand_id}/resume")
async def errand_resume(errand_id: int, body: dict = Body(default_factory=dict)) -> JSONResponse:
    try:
        e = await asyncio.to_thread(store.resume, errand_id, str(body.get("note") or ""))
    except store.ErrandError as exc:
        return _refused(exc)
    return JSONResponse({"resumed": True, **store.brief(e)})


@router.post("/api/errands/{errand_id}/cancel")
async def errand_cancel(errand_id: int) -> JSONResponse:
    try:
        e, was = await asyncio.to_thread(store.cancel, errand_id, "cancelled from Mission Control")
    except store.ErrandError as exc:
        return _refused(exc)
    stopped = False
    if was == "running" and e.get("session_id"):
        # Same process as the turn: set its cancel event directly.
        from app.sessions_io import get_cancel_event
        event = get_cancel_event(e["session_id"])
        if event is not None:
            event.set()
            stopped = True
    return JSONResponse({"cancelled": True, "was": was, "turn_stopped": stopped,
                         **store.brief(e)})
