"""Topic watch tools — Alan says "keep an eye on X" in chat, a watch is made.

A thin surface over `app.watches`, which is the registry's only writer; the
`watch` worker source runs what is due. `watch_list` and `watch_report` read;
the four mutators are chat-only (`annotations.CHAT_ONLY`) because a watch is a
request a person makes, not something a background turn should start.

`watch_run_now` sets a flag the source reads on its next tick rather than
reaching into the backend's queue from this process: the aggregator has no
handle on `workers.db`'s pool, and the tick is minutes away at most.

Every store call is hopped onto a thread: this module's `call_tool` runs on the
aggregator's one event loop, which serves every session's tool calls.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp.types import Tool

from agent_mcp._shared import get_bound_session, text_result

_WATCH_FIELDS: dict[str, Any] = {
    "brief": {"type": "string", "description": "What counts as news; what to ignore."},
    "queries": {"type": "array", "items": {"type": "string"},
                "description": "Search strings (max 6). Default: from the topic."},
    "urls": {"type": "array", "items": {"type": "string"},
             "description": "Pages to check each run (max 6)."},
    "cadence": {"type": "string", "description": "daily (default), weekly, or 'every 6h'."},
    "run_at": {"type": "string", "description": "Local time for daily runs; default 06:30."},
    "until": {"type": "string",
              "description": "End: 2027-01-15 or 30d/2w/3 months. Default 30d, max 180d."},
    "notify": {"type": "string", "enum": ["note", "desk", "phone"],
               "description": "note (default, silent), desk (toast+voice), phone (push)."},
}
#: `watch_update` takes the same fields; restating each description would pay for
#: the same prose twice on every turn's catalog.
_UPDATE_FIELDS: dict[str, Any] = {
    k: {**{kk: vv for kk, vv in v.items() if kk != "description"},
        "description": "As in watch_create."}
    for k, v in _WATCH_FIELDS.items()}
_ID = {"id": {"type": "integer", "description": "Watch id, from watch_list."}}


async def list_tools() -> list[Tool]:
    """Pure and unable to raise: nothing here touches the database."""
    return [
        Tool(name="watch_create", description=(
            "Use when Alan asks to keep an eye on something, check regularly for news "
            "about X, or be told when a page changes. A recurring watch that reports "
            "only what is new (with links it found), keeps a dated vault note, and "
            "ends by itself."
        ), inputSchema={
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "What to watch, by name."},
                "kind": {"type": "string", "enum": ["topic", "page"],
                         "description": "topic (default) searches; page diffs the urls."},
                **_WATCH_FIELDS,
            },
            "required": ["topic"],
        }),
        Tool(name="watch_list", description=(
            "Use when Alan asks what Lloyd is keeping an eye on: lists topic watches with status, cadence, end date, next and last run."
        ), inputSchema={
            "type": "object",
            "properties": {"all": {"type": "boolean",
                                   "description": "Include ended watches."}},
        }),
        Tool(name="watch_update", description=(
            "Use when Alan says to extend, pause or retune a watch: changes it; a new `until` revives an ended one."
        ), inputSchema={
            "type": "object",
            "properties": {
                **_ID,
                "status": {"type": "string", "enum": ["active", "paused"],
                           "description": "Pause or resume."},
                **_UPDATE_FIELDS,
            },
            "required": ["id"],
        }),
        Tool(name="watch_stop", description="Use only when Alan says to stop watching a topic: stops it for good (watch_update pauses instead).",
             inputSchema={"type": "object", "properties": dict(_ID), "required": ["id"]}),
        Tool(name="watch_run_now", description="Run a topic watch within minutes instead of at its next slot.",
             inputSchema={"type": "object", "properties": dict(_ID), "required": ["id"]}),
        Tool(name="watch_report", description=(
            "Use when Alan asks what a watch found: its recent runs, new items and their links."
        ), inputSchema={
            "type": "object",
            "properties": {**_ID,
                           "last_n": {"type": "integer", "description": "Runs; default 3."}},
            "required": ["id"],
        }),
    ]


def _fields(arguments: dict) -> dict:
    return {k: arguments.get(k) for k in _WATCH_FIELDS if arguments.get(k) not in (None, "")}


def _handle(name: str, arguments: dict) -> dict:
    from app import watches as W

    st = W.store()
    if name == "watch_create":
        w = st.create(arguments.get("topic", ""), kind=arguments.get("kind") or "",
                      created_by=get_bound_session() or "chat", **_fields(arguments))
        return {"created": W.summarize(w, st)}
    if name == "watch_list":
        rows = st.list(None if arguments.get("all") else ("active", "paused"))
        return {"watches": [W.summarize(w, st) for w in rows]}
    if name == "watch_update":
        fields = _fields(arguments)
        if arguments.get("status"):
            fields["status"] = arguments["status"]
        return {"updated": W.summarize(st.update(arguments.get("id"), **fields), st)}
    if name == "watch_stop":
        return {"stopped": W.summarize(st.stop(arguments.get("id")), st)}
    if name == "watch_run_now":
        w = st.request_run(arguments.get("id"))
        return {"requested": W.summarize(w, st),
                "note": "queued for the watch worker's next tick (a few minutes)"}
    if name == "watch_report":
        w = st.require(arguments.get("id"))
        last_n = max(1, min(int(arguments.get("last_n") or 3), 20))
        runs = st.runs(w["id"], last_n)
        for r in runs:
            r.pop("dropped", None)
        return {"watch": W.summarize(w, st), "runs": runs}
    return {"error": f"Unknown tool: {name}"}


async def call_tool(name: str, arguments: dict):
    from app.watches import WatchError
    try:
        out = await asyncio.to_thread(_handle, name, arguments or {})
    except WatchError as exc:
        out = {"error": str(exc)}
    except (TypeError, ValueError) as exc:
        out = {"error": f"{name}: {exc}"}
    return text_result(json.dumps(out, ensure_ascii=False, default=str))
