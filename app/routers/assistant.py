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


# ── Alan's iPhone app: APNs device registration (app/phone_push.py) ──────
# The app POSTs its APNs device token here on launch (and whenever iOS rotates
# it). Reachable like every other route: loopback or the tailnet (ApiPeerGate).

@router.post("/api/devices/register")
def register_device(body: dict):
    from app import phone_push
    try:
        row = phone_push.register(body.get("token", ""), name=body.get("name", ""),
                                  env=body.get("env", "production"),
                                  bundle_id=body.get("bundle_id", ""))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"device": {**row, "token": row["token"][:8] + "…"},
            "apns_configured": phone_push.configured()}


@router.get("/api/devices")
def list_devices():
    from app import phone_push
    return {"devices": [{**d, "token": d["token"][:8] + "…"} for d in phone_push.devices()],
            "apns_configured": phone_push.configured()}


@router.post("/api/devices/unregister")
def unregister_device(body: dict):
    from app import phone_push
    return {"removed": phone_push.unregister(body.get("token", ""))}


@router.post("/api/devices/test")
def test_push(body: dict | None = None):
    """Send one push to every registered device (Alan's 'did it work?' button)."""
    from app import phone_push
    ok = phone_push.send("Lloyd", (body or {}).get("text") or "Test push from Lloyd.",
                         urgency="normal", source="test")
    return {"sent": ok, "devices": len(phone_push.devices()),
            "apns_configured": phone_push.configured()}


@router.post("/api/devices/action")
def device_action(body: dict):
    """A notification action tapped on the phone or Watch (`phone_push.CATEGORIES`)."""
    from app import phone_push
    res = phone_push.handle_action(str(body.get("action") or ""), str(body.get("key") or ""))
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)
