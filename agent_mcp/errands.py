#!/usr/bin/env python3
"""Lloyd MCP Server: durable errands — the chat's handle on `app/errands.py`.

`errand_start` / `errand_list` / `errand_status` / `errand_resume` /
`errand_cancel`. Chat surface only (`annotations.CHAT_ONLY`): an errand is
something Alan hands Lloyd, and a worker turn — an errand's own run included —
may not start or answer one. The work itself is done by the `errand` worker
source (`workers/sources/errand.py`) in the errand's own session.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.types import Tool

from agent_mcp._shared import get_bound_session, text_result

logger = logging.getLogger("lloyd-errands")

TOOL_NAMES = ("errand_start", "errand_list", "errand_status", "errand_resume",
              "errand_cancel")

_START_DESC = (
    "Use for multi-step work that may outlive this turn (long downloads/uploads, "
    "several sites) or will need Alan mid-way (sign-in, decision, approval): it runs "
    "in its own background session and tells Alan when done or blocked. Quick work: "
    "just do it.")
_LIST_DESC = "Use when Alan asks what errands are open or how they stand: lists errands (newest first) with status and blocker; for one in full use errand_status."
_STATUS_DESC = "Use when Alan asks about one errand: blocker, result, artifacts, events, grant scope, session id."
_RESUME_DESC = ("Use when Alan answers a blocked errand: continue a blocked/failed/done errand in its own session with Alan's "
                "answer. Mint any grant it asked for (its scope) first.")
_CANCEL_DESC = "Use only when Alan says to drop an errand: cancels an open one (queued, running or blocked); a running turn is stopped."

_ID = {"type": "integer", "description": "Errand id."}


async def list_tools():
    return [
        Tool(name="errand_start", description=_START_DESC, inputSchema={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "The outcome, in Alan's terms."},
                "context": {"type": "string",
                            "description": "What Alan said, links, ids: the errand sees only this."},
                "not_before": {"type": "string",
                               "description": "ISO time or +30m/+2h/+1d. Omit to start now."},
            },
            "required": ["goal"],
        }),
        Tool(name="errand_list", description=_LIST_DESC, inputSchema={
            "type": "object",
            "properties": {"status": {"type": "string", "description": "Default: all.", "enum": [
                "open", "queued", "running", "blocked", "done", "failed", "cancelled"]}},
        }),
        Tool(name="errand_status", description=_STATUS_DESC, inputSchema={
            "type": "object", "properties": {"id": _ID}, "required": ["id"]}),
        Tool(name="errand_resume", description=_RESUME_DESC, inputSchema={
            "type": "object",
            "properties": {"id": _ID, "note": {"type": "string",
                                               "description": "What Alan did, decided or added."}},
            "required": ["id", "note"],
        }),
        Tool(name="errand_cancel", description=_CANCEL_DESC, inputSchema={
            "type": "object", "properties": {"id": _ID}, "required": ["id"]}),
    ]


async def _stop_turn(session_id: str) -> bool:
    """Ask the backend to stop the errand's running turn. Best effort."""
    if not session_id:
        return False
    try:
        from agent_mcp._shared import make_http_client
        from app.config import service_url
        base = service_url("backend", "http://127.0.0.1:8080").rstrip("/")
        async with make_http_client(timeout=10.0) as client:
            r = await client.post(f"{base}/api/sessions/{session_id}/cancel", json={})
        return r.status_code < 400
    except Exception as exc:  # noqa: BLE001 — the store already says cancelled
        logger.warning("errand_cancel: could not stop turn in %s: %s", session_id, exc)
        return False


async def _call(name: str, args: dict[str, Any]) -> dict:
    from app import errands as store

    if name == "errand_start":
        e = await asyncio.to_thread(
            store.create, args.get("goal", ""), args.get("context", "") or "",
            created_from=get_bound_session(), not_before=args.get("not_before"))
        return {"started": True, **store.brief(e),
                "note": "Runs in the background; Alan is told when it finishes or needs him."}
    if name == "errand_list":
        rows = await asyncio.to_thread(store.list_errands, args.get("status") or None)
        return {"errands": [store.brief(e) for e in rows]}
    if name == "errand_status":
        e = await asyncio.to_thread(store.get, args.get("id"))
        if e is None:
            return {"error": f"no errand #{args.get('id')}"}
        return store.describe(e)
    if name == "errand_resume":
        e = await asyncio.to_thread(store.resume, args.get("id"), args.get("note", ""))
        return {"resumed": True, **store.brief(e)}
    if name == "errand_cancel":
        e, was = await asyncio.to_thread(store.cancel, args.get("id"), "cancelled from chat")
        stopped = await _stop_turn(e.get("session_id", "")) if was == "running" else False
        return {"cancelled": True, "was": was, "turn_stopped": stopped, **store.brief(e)}
    return {"error": f"Unknown tool: {name}"}


async def call_tool(name: str, arguments: dict):
    from app.errands import ErrandError
    try:
        out = await _call(name, dict(arguments or {}))
    except ErrandError as exc:
        out = {"error": str(exc)}
    return text_result(json.dumps(out, ensure_ascii=False, default=str))
