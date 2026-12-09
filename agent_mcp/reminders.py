"""Lloyd MCP Server: reminders ("remind me Friday at 3").

Four tools over `app.reminders`, the store's one writer. The backend's assistant
loop (`app/assistant_loop.py`) fires them and `app.delivery.deliver` reaches
Alan; nothing here sends anything.

Classification (`agent_mcp/annotations.py`, appended at its end): `reminder_list`
is read-only; `reminder_cancel` and `reminder_snooze` are idempotent;
`reminder_set` is a side-effecting writer, so a worker scope effect-ledgers it and
a replay returns the stored result instead of a second reminder. All four are
tier 1 in `app/harness/policy.py`'s ladder (in neither tier set): the effect is a
local row that Alan can cancel, and its only output is a delivery to Alan himself.

Both surfaces. A worker may set a follow-up for Alan (an errand that wants to
come back to something), but two bounds keep a worker that read injected text
from turning that into a nuisance, both in the store so no caller can skip them:
a background session holds at most `BACKGROUND_PENDING_CAP` pending reminders,
and it may cancel or snooze only reminders it created.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp.types import Tool

from agent_mcp._shared import get_bound_session, text_result

_SET_DESC = (
    "Use when Alan asks to be reminded of something at a time, or a task should come "
    "back to him later (recurring work is autonomy's). Delivered when due, even across "
    "restarts. `due` is ISO-8601: resolve 'Friday at 3' or 'in 20 minutes' against "
    "the <now> line and pass Alan's local time (America/Los_Angeles) with no offset, "
    "e.g. 2026-12-11T15:00. A past or unparseable time is refused.")

_LIST_DESC = "Use when Alan asks what he has to remember or before cancelling one: lists reminders (default pending, soonest first) with ids and local due times."

_CANCEL_DESC = "Use when Alan says to forget a reminder: cancels it by id so it never fires again, repeats included."

_SNOOZE_DESC = ("Use when Alan says later or snooze: move a reminder (pending or already fired) to `until`, "
                "in reminder_set's `due` format.")


async def list_tools() -> list[Tool]:
    return [
        Tool(name="reminder_set", description=_SET_DESC, inputSchema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "What to remind Alan of"},
                "due": {"type": "string", "description": "When"},
                "recurrence": {"type": "string", "description": "Repeat",
                               "enum": ["none", "daily", "weekdays", "weekly", "monthly"]},
                "urgency": {"type": "string", "enum": ["low", "normal", "high"],
                            "description": "low = silent note; high also pushes to phone"},
            },
            "required": ["text", "due"],
        }),
        Tool(name="reminder_list", description=_LIST_DESC, inputSchema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Default pending",
                           "enum": ["pending", "delivered", "cancelled", "all"]},
            },
        }),
        Tool(name="reminder_cancel", description=_CANCEL_DESC, inputSchema={
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Reminder id"}},
            "required": ["id"],
        }),
        Tool(name="reminder_snooze", description=_SNOOZE_DESC, inputSchema={
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Reminder id"},
                           "until": {"type": "string", "description": "New time"}},
            "required": ["id", "until"],
        }),
    ]


def _brief(r: dict) -> dict:
    keys = ("id", "text", "due_local", "due_at", "recurrence", "urgency", "status",
            "delivered_at", "snooze_count")
    return {k: r.get(k) for k in keys}


def _dispatch(name: str, args: dict, session_id: str) -> dict:
    from app import reminders as R

    try:
        if name == "reminder_set":
            r = R.add(args.get("text", ""), args.get("due"),
                      recurrence=args.get("recurrence"), urgency=args.get("urgency"),
                      created_from=session_id)
            return {"ok": True, "reminder": _brief(r),
                    "message": f"Reminder {r['id']} set for {r['due_local']}."}
        if name == "reminder_list":
            rows = R.list_reminders(args.get("status") or "pending")
            return {"count": len(rows), "reminders": [_brief(r) for r in rows]}
        if name == "reminder_cancel":
            r = R.cancel(args.get("id"), actor=session_id)
            return {"ok": True, "reminder": _brief(r)}
        if name == "reminder_snooze":
            r = R.snooze(args.get("id"), args.get("until"), actor=session_id)
            return {"ok": True, "reminder": _brief(r),
                    "message": f"Reminder {r['id']} now due {r['due_local']}."}
    except R.ReminderError as exc:
        return {"error": str(exc)}
    return {"error": f"Unknown tool: {name}"}


async def call_tool(name: str, arguments: dict) -> Any:
    session_id = get_bound_session()
    try:
        out = await asyncio.to_thread(_dispatch, name, dict(arguments or {}), session_id)
    except Exception as exc:  # the store unreadable: say so, never a crashed dispatch
        out = {"error": f"reminder store unavailable: {type(exc).__name__}: {exc}"}
    return text_result(json.dumps(out, ensure_ascii=False))
