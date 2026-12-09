"""Read-only import of contact birthdays from Thunderbird into the personal store.

Thunderbird is reached the way the aggregator reaches it (`agent_mcp/thunderbird.py`):
the bridge `mcp-bridge.cjs` run as a stdio MCP server through `MCPPool`, talking to
the Thunderbird MCP extension. Only the bridge's `searchContacts` read is called —
nothing is created, updated or deleted in Thunderbird. Its contact objects carry
`birthday` as `YYYY-MM-DD` or `--MM-DD` (year unknown), normalised by the extension
from either a vCard `BDAY` or the legacy `BirthYear/Month/Day` card properties.

`searchContacts` caps one answer at 200 contacts and says `hasMore` when it cut. An
empty query matches every card; when that is cut the import sweeps one query per
letter and digit and de-duplicates by contact UID, and any sweep query that was
itself cut is reported (`truncated_queries`) rather than read as complete.

Writes go through `personal_store.upsert_person(..., overwrite=False, source="import")`:
a birthday already in the store is never replaced, and a disagreement is reported as
a `conflict` for Alan to settle. Dry run by default:

    .venvs/lloyd/bin/python -m app.personal_birthdays            # report only
    .venvs/lloyd/bin/python -m app.personal_birthdays --apply    # write the store
"""

from __future__ import annotations

import argparse
import asyncio
import json
import string
import sys
from typing import Any, Awaitable, Callable

from app import personal_store as ps

#: `(bridge tool name, arguments) -> {"content": str, "is_error": bool}` — the shape
#: `MCPPool.call_tool` returns, so a test hands in a fake with no Thunderbird.
BridgeCall = Callable[[str, dict], Awaitable[dict]]

PAGE = 200


def _parse(result: dict) -> tuple[list[dict], bool]:
    if not isinstance(result, dict) or result.get("is_error"):
        raise RuntimeError(f"searchContacts failed: {str((result or {}).get('content'))[:200]}")
    content = result.get("content")
    data = json.loads(content) if isinstance(content, str) else content
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)], False
    if isinstance(data, dict):
        if data.get("error"):
            raise RuntimeError(f"searchContacts failed: {data['error']}")
        return [c for c in data.get("contacts") or [] if isinstance(c, dict)], bool(data.get("hasMore"))
    raise RuntimeError("searchContacts returned an unreadable answer")


async def fetch_contacts(call: BridgeCall) -> tuple[list[dict], list[str]]:
    """Every contact the bridge will hand over, plus the queries that were still cut."""
    first, more = _parse(await call("searchContacts", {"query": "", "maxResults": PAGE}))
    if not more:
        return first, []
    by_id: dict[str, dict] = {c.get("id") or json.dumps(c, sort_keys=True): c for c in first}
    truncated: list[str] = []
    for q in string.ascii_lowercase + string.digits:
        got, cut = _parse(await call("searchContacts", {"query": q, "maxResults": PAGE}))
        if cut:
            truncated.append(q)
        for c in got:
            by_id.setdefault(c.get("id") or json.dumps(c, sort_keys=True), c)
    return list(by_id.values()), truncated


def contact_name(c: dict) -> tuple[str, list[str]]:
    """`(name, aliases)`: "First Last" when both parts are present, else the display
    name; a "Last, First" display name becomes an alias of the natural order."""
    first, last = (c.get("firstName") or "").strip(), (c.get("lastName") or "").strip()
    display = " ".join((c.get("displayName") or "").split())
    name = f"{first} {last}".strip() if first and last else (display or first or last)
    aliases = []
    if display and display != name:
        aliases.append(display)
    return name, aliases


async def import_birthdays(call: BridgeCall, *, apply: bool = False, path=None) -> dict:
    contacts, truncated = await fetch_contacts(call)
    report: dict[str, Any] = {"contacts": len(contacts), "with_birthday": 0, "created": 0,
                              "updated": 0, "unchanged": 0, "conflicts": [], "invalid": [],
                              "truncated_queries": truncated, "applied": apply, "people": []}
    for c in contacts:
        raw = (c.get("birthday") or "").strip()
        if not raw:
            continue
        report["with_birthday"] += 1
        name, aliases = contact_name(c)
        if not name:
            continue
        try:
            bday = ps.normalize_birthday(raw)
        except ValueError:
            report["invalid"].append({"name": name, "birthday": raw})
            continue
        existing = ps.get_person(name, path=path) if ps.exists(path) else None
        if existing and existing.get("birthday"):
            if existing["birthday"] == bday or existing["birthday"].endswith(bday) \
                    or bday.endswith(existing["birthday"]):
                report["unchanged"] += 1   # same day; a year only one side knows is kept as is
                continue
            report["conflicts"].append({"name": existing["name"], "store": existing["birthday"],
                                        "thunderbird": bday})
            continue
        report["people"].append({"name": name, "birthday": bday})
        if existing:
            report["updated"] += 1
        else:
            report["created"] += 1
        if apply:
            ps.upsert_person(name, aliases=aliases, birthday=bday, source="import",
                             overwrite=False, path=path)
    return report


async def _live_call() -> tuple[BridgeCall, Callable[[], Awaitable[None]]]:
    from agent_mcp import thunderbird as tb
    pool = await tb._get_pool()

    async def call(name: str, args: dict) -> dict:
        return await pool.call_tool(name, args)

    return call, tb.shutdown


async def _main_async(apply: bool) -> dict:
    call, close = await _live_call()
    try:
        return await import_birthdays(call, apply=apply)
    finally:
        await close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.personal_birthdays")
    ap.add_argument("--apply", action="store_true", help="write the store (default: report only)")
    args = ap.parse_args(argv)
    report = asyncio.run(_main_async(args.apply))
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
