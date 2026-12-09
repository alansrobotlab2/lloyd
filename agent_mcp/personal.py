#!/usr/bin/env python3
"""Lloyd MCP Server: personal — Alan's commitments, people and routines.

A thin tool surface over `app.personal_store` (the store's only writer; this
module never opens the SQLite file itself). Chat surface only
(`annotations.CHAT_ONLY`): these are things Alan tells Lloyd in a conversation,
and a worker has nobody to have promised anything to. The three readers
(`commitment_list`, `person_get`, `routine_list`) are in `annotations.READ_ONLY`.

What the model sees of the store unasked is the `<open_loops>` prefetch leg
(`app.personal_surface`): overdue and soon-due commitments and coming
birthdays. What reaches the store unasked is the post-chat capture pass
(`app.personal_capture`), which keeps only items quoted verbatim from the
conversation. These tools are the deliberate path between the two.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from mcp.types import Tool

from agent_mcp._shared import get_bound_session, text_result
from app import personal_store as ps

logger = logging.getLogger("lloyd-personal")

_OWNER = {"type": "string", "enum": list(ps.OWNERS),
          "description": "alan (his), lloyd (asked of Lloyd), other (someone else owes it)"}
_DUE = {"type": "string", "description": "YYYY-MM-DD, or ISO datetime for a set time"}
_ID = {"type": "integer", "description": "commitment id"}


def _s(desc: str, **kw) -> dict:
    return dict({"type": "string", "description": desc}, **kw)


def _obj(props: dict, required: list[str] | None = None) -> dict:
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


TOOLS: list[Tool] = [
    Tool(name="commitment_add", description=(
        "Use when Alan states a promise or deadline: records it — his own (\"I'll send "
        "Dani the file Friday\", \"remind me to renew the domain\"), one he gives Lloyd "
        "(\"follow up on the RMA next week\"), or someone else's. Due ones resurface later."),
        inputSchema=_obj({"text": _s("what is owed, short"), "owner": _OWNER,
                          "counterparty": _s("who it is for or with"), "due": _DUE,
                          "evidence": _s("Alan's words")}, ["text"])),
    Tool(name="commitment_list", description=(
        "List Alan's commitments, soonest due first; open ones unless status says otherwise."),
        inputSchema=_obj({"status": _s("default open", enum=["open", "done", "dropped", "all"]),
                          "owner": _s("filter by owner", enum=list(ps.OWNERS)),
                          "due_within_days": {"type": "integer",
                                              "description": "due within N days, overdue included"}})),
    Tool(name="commitment_update", description=(
        "Use when a commitment Alan stated changes (new date, owner, wording): updates it by id instead of adding a duplicate."),
        inputSchema=_obj({"id": _ID, "text": _s("new text"), "due": _s("as commitment_add; \"\" clears"),
                          "owner": _OWNER, "counterparty": _s("who it is for or with"),
                          "status": _s("open, done or dropped", enum=list(ps.STATUSES))}, ["id"])),
    Tool(name="commitment_done", description=(
        "Use when Alan says a commitment is done or dropped: closes it by id (dropped: true if abandoned)."),
        inputSchema=_obj({"id": _ID, "dropped": {"type": "boolean", "description": "abandoned"}},
                         ["id"])),
    Tool(name="person_get", description=(
        "Use when someone Alan knows comes up, before guessing: name or alias to relation, birthday, notes, last contact."),
        inputSchema=_obj({"name": _s("name or alias")}, ["name"])),
    Tool(name="person_upsert", description=(
        "Use when Alan says who someone is, gives a birthday, or "
        "mentions something to remember about them: creates or updates that person."),
        inputSchema=_obj({"name": _s("full name"), "relation": _s("e.g. sister, coworker"),
                          "birthday": _s("MM-DD or YYYY-MM-DD"), "note": _s("line to append"),
                          "aliases": {"type": "array", "items": {"type": "string"},
                                      "description": "other names, merged"},
                          "last_contact": _s("YYYY-MM-DD last spoke")}, ["name"])),
    Tool(name="routine_add", description=(
        "Use when Alan mentions something he does on a schedule (\"dog bath every other week\", \"DPRG "
        "meeting Tuesdays\"): records it with a rule: weekdays, every_days from anchor, or month_day."),
        inputSchema=_obj({"text": _s("what he does"), "cadence": _s("as Alan said it"),
                          "weekdays": _s("e.g. tue or mon,thu"),
                          "every_days": {"type": "integer", "description": "14 = every other week"},
                          "anchor": _s("YYYY-MM-DD of one occurrence"),
                          "month_day": {"type": "integer", "description": "day of month"}},
                         ["text"])),
    Tool(name="routine_list", description=(
        "Use when Alan asks what he usually does or what is due today: lists his routines, each marked due_today when its rule falls today."),
        inputSchema=_obj({})),
]

NAMES = frozenset(t.name for t in TOOLS)


async def list_tools() -> list[Tool]:
    return list(TOOLS)


def _out(obj: Any, *, error: bool = False):
    return text_result(json.dumps(obj, default=str, ensure_ascii=False), is_error=error)


def _view_commitment(c: dict | None) -> dict | None:
    if c is None:
        return None
    keep = ("id", "text", "owner", "counterparty", "status", "source", "evidence", "duplicate_of")
    out = {k: c[k] for k in keep if c.get(k) not in (None, "")}
    if c.get("due_at"):
        out["due"] = ps.render_due(c["due_at"], c.get("due_has_time", False))
        out["due_at"] = c["due_at"]
    return out


def _dispatch(name: str, a: dict, session_id: str) -> Any:
    if name == "commitment_add":
        c = ps.add_commitment(a.get("text") or "", owner=a.get("owner") or "alan",
                              counterparty=a.get("counterparty") or "", due=a.get("due"),
                              source="tool", source_session=session_id,
                              evidence=a.get("evidence") or "")
        return {"commitment": _view_commitment(c),
                "note": "already open; nothing added" if c.get("duplicate_of") else "added"}
    if name == "commitment_list":
        due_before = None
        if a.get("due_within_days") not in (None, ""):
            days = max(0, int(a["due_within_days"]))
            due_before = ps.utcnow() + timedelta(days=days)
        rows = ps.list_commitments(status=a.get("status") or "open", owner=a.get("owner") or None,
                                   due_before=due_before, include_undated=due_before is None,
                                   limit=50)
        return {"commitments": [_view_commitment(c) for c in rows], "count": len(rows)}
    if name == "commitment_update":
        fields = {k: a[k] for k in ("text", "due", "owner", "counterparty", "status") if k in a}
        return {"commitment": _view_commitment(ps.update_commitment(int(a["id"]), **fields))}
    if name == "commitment_done":
        c = ps.complete_commitment(int(a["id"]), dropped=bool(a.get("dropped")))
        return {"commitment": _view_commitment(c)}
    if name == "person_get":
        p = ps.get_person(a.get("name") or "")
        if p is None:
            return {"person": None, "note": f"no one named {a.get('name')!r} in the store"}
        p.pop("last_surfaced_at", None)
        return {"person": p}
    if name == "person_upsert":
        p = ps.upsert_person(a.get("name") or "", aliases=a.get("aliases") or None,
                             relation=a.get("relation") or None, birthday=a.get("birthday") or None,
                             append_note=a.get("note") or None,
                             last_contact=a.get("last_contact") or None, source="tool")
        p.pop("last_surfaced_at", None)
        return {"person": p}
    if name == "routine_add":
        r = ps.add_routine(a.get("text") or "", cadence=a.get("cadence") or "",
                           weekdays=a.get("weekdays") or None,
                           interval_days=a.get("every_days") or None,
                           anchor_date=a.get("anchor") or None,
                           month_day=a.get("month_day") or None, source="tool")
        return {"routine": r}
    if name == "routine_list":
        today = ps.local_date(ps.utcnow())
        rows = ps.list_routines()
        return {"routines": [dict(r, due_today=ps.routine_due_on(r, today)) for r in rows]}
    raise KeyError(name)


async def call_tool(name: str, arguments: dict):
    if name not in NAMES:
        return _out({"error": f"Unknown tool: {name}"}, error=True)
    session_id = get_bound_session() or ""
    try:
        result = await asyncio.to_thread(_dispatch, name, dict(arguments or {}), session_id)
    except (ValueError, KeyError) as e:
        return _out({"error": str(e).strip("'\"")}, error=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("personal: %s failed: %s", name, e, exc_info=True)
        return _out({"error": f"{type(e).__name__}: {e}"}, error=True)
    return _out(result)
