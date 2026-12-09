"""Reminders and event triggers, for Mission Control.

GET  /api/assistant/reminders?status=pending|delivered|cancelled|all
POST /api/assistant/reminders/{id}/cancel
GET  /api/assistant/status     — the loop's in-memory state plus reminder counts

Sync handlers on purpose: FastAPI runs them on its threadpool, so the sqlite
reads in `app.reminders` never touch the event loop. A cancel from here is the
operator's, so it is never subject to the background-session ownership rule
the MCP tool applies (`actor=""`).
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app import assistant_loop, reminders

router = APIRouter()


@router.get("/api/assistant/reminders")
def list_reminders(status: str = "pending", limit: int = 200):
    try:
        rows = reminders.list_reminders(status, limit=limit)
    except reminders.ReminderError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"reminders": rows, "count": len(rows), "status": status}


@router.post("/api/assistant/reminders/{reminder_id}/cancel")
def cancel_reminder(reminder_id: int):
    try:
        row = reminders.cancel(reminder_id)
    except reminders.ReminderError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return {"reminder": row}


@router.get("/api/assistant/status")
def assistant_status():
    out = assistant_loop.status()
    try:
        out["reminder_counts"] = reminders.counts()
    except Exception as exc:  # the store being unreadable is itself the status
        out["reminder_counts"] = {"error": f"{type(exc).__name__}: {exc}"}
    return out
