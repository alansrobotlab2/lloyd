"""The backlog MCP write and list run off the aggregator's event loop.

A create costs a lexical dedupe pass over every item file (~1.7 s at 5,300
files) and a status write a ledger read; both ran on the loop that answers
every other tool call (finding 12 of the 2026-12-23 triage review).
"""
from __future__ import annotations

import asyncio
import json
import threading

from agent_mcp import backlog as BL


def test_the_write_runs_in_a_worker_thread_with_the_session_context(monkeypatch):
    from agent_mcp._task_registry import current_session_id
    seen = {}

    def fake_write(args):
        seen["thread"] = threading.current_thread() is threading.main_thread()
        seen["sid"] = current_session_id.get("")
        seen["locked"] = BL._WRITE_LOCK.locked()
        return json.dumps({"success": True})
    monkeypatch.setattr(BL, "_handle_write", fake_write)

    async def go():
        token = current_session_id.set("sess_bg_1")
        try:
            return await BL.call_tool("backlog_write_task", {"task_id": 1})
        finally:
            current_session_id.reset(token)
    asyncio.run(go())
    assert seen == {"thread": False, "sid": "sess_bg_1", "locked": True}


def test_the_list_runs_in_a_worker_thread(monkeypatch):
    seen = {}

    def fake_tasks(args):
        seen["main"] = threading.current_thread() is threading.main_thread()
        return json.dumps({"tasks": []})
    monkeypatch.setattr(BL, "_handle_tasks", fake_tasks)
    asyncio.run(BL.call_tool("backlog_tasks", {}))
    assert seen["main"] is False
