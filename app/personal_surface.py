"""Surfacing the personal store: the `<open_loops>` prefetch leg and the daily digest.

**`<open_loops>`** — at most `personal.open_loops.max_lines` (3) lines, inside a
human chat or voice turn's `<context>` block (never the system prompt: position
0 stays byte-stable for the prefix cache, `architecture/harness.md`). What earns
a line: an open commitment that is overdue or due within `horizon_days` (7), and
a birthday inside the same horizon. Each item is shown once per session (it then
sits in that session's history) and its `last_surfaced_at` is stamped — by
`mark_shown`, which prefetch calls only once the block is actually spliced. Order:
overdue oldest-first, then due soonest-first, then birthdays; with three or more
commitments and a birthday, the birthday keeps the third slot.

Cost discipline, in the order the leg spends it: switch off → nothing; no
session id or a background-shaped id (`is_background_session_name`, no read) →
nothing; the store file absent → nothing, and it is never created here; the
store holds nothing due → nothing; only then is the session JSON read, for
`is_user_session` (#3082's rule: a read only while a reader can still be
reached). `app.prefetch` runs it on its own thread from the start of the
budgeted half and waits for it only until the 300 ms wall; a leg that misses the
wall is dropped for the turn.

**`daily_digest(now)`** — `(title, body)` or None: today's due and overdue
commitments, birthdays in the next 7 days, routines whose rule falls today.
`python -m app.personal_surface digest` delivers it through `app.delivery`
(`source="personal-digest"`, `urgency="low"` — a next-session note, never a
sound — `key="digest:<date>"`, a day's repeat window).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Optional

from app import personal_store as ps

logger = logging.getLogger("lloyd.prefetch")

DEFAULT_MAX_LINES = 3
DEFAULT_HORIZON_DAYS = 7
OPEN_LOOPS_TAG = "open_loops"
_SESSIONS_TRACKED = 64

#: session id -> keys already shown in that session (bounded LRU, process-local:
#: a restart re-shows an item once, the cheap direction).
_shown: "OrderedDict[str, set[str]]" = OrderedDict()
_shown_lock = threading.Lock()


def _loops_cfg() -> dict:
    return dict(ps._personal_cfg().get("open_loops") or {})


def open_loops_enabled() -> bool:
    val = _loops_cfg().get("enabled", True)
    return val is not False and str(val).lower() not in ("false", "0", "off", "no")


def _int_cfg(key: str, default: int) -> int:
    try:
        return max(1, int(_loops_cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


def _end_of_local_day(day: date, tz) -> datetime:
    return datetime.combine(day, datetime.max.time().replace(microsecond=0), tzinfo=tz)


def loop_items(now: datetime, *, horizon_days: int = DEFAULT_HORIZON_DAYS,
               path=None) -> list[dict]:
    """Every candidate line, ordered, before the per-session filter and the cap.

    `{key, kind, line, commitment_id?, person?}`; `kind` is `overdue`, `due`
    or `birthday`.
    """
    tz = ps.zone()
    now = ps._aware(now)
    today = now.astimezone(tz).date()
    horizon_end = _end_of_local_day(today + timedelta(days=horizon_days - 1), tz)
    items: list[dict] = []
    for c in ps.list_commitments(status="open", due_before=horizon_end, include_undated=False,
                                 limit=50, path=path):
        due = ps.parse_instant(c["due_at"])
        if due is None:
            continue
        overdue = due < now
        when = ps.render_due(c["due_at"], c["due_has_time"], tz)
        who = {"alan": "Alan", "lloyd": "Lloyd", "other": c.get("counterparty") or "someone"}[c["owner"]]
        to = f" → {c['counterparty']}" if c.get("counterparty") and c["owner"] != "other" else ""
        head = f"overdue since {when}" if overdue else f"due {when}"
        items.append({"key": f"c:{c['id']}", "kind": "overdue" if overdue else "due",
                      "commitment_id": c["id"], "sort": due,
                      "line": f"- {head}: {c['text']} ({who}{to}) [#{c['id']}]"})
    items.sort(key=lambda i: (i["kind"] != "overdue", i["sort"]))
    for p in ps.upcoming_birthdays(today, horizon_days, path=path):
        occ: date = p["next_birthday"]
        when = "today" if p["days_until"] == 0 else occ.strftime("%a %m-%d")
        turns = f", turns {p['turns']}" if p.get("turns") else ""
        rel = f" ({p['relation']})" if p.get("relation") else ""
        items.append({"key": f"b:{p['name']}:{occ.isoformat()}", "kind": "birthday",
                      "person": p["name"], "line": f"- birthday {when}: {p['name']}{rel}{turns}"})
    return items


def _cap(items: list[dict], max_lines: int) -> list[dict]:
    commits = [i for i in items if i["kind"] != "birthday"]
    bdays = [i for i in items if i["kind"] == "birthday"]
    if bdays and len(commits) >= max_lines:
        return commits[:max_lines - 1] + bdays[:1]
    return (commits + bdays)[:max_lines]


def _is_user_turn(session_id: str) -> bool:
    from app.sessions_io import is_background_session_name, is_user_session
    if is_background_session_name(session_id):
        return False
    try:
        from app.prefetch import _read_session_meta
        meta = _read_session_meta(session_id)
    except Exception:  # noqa: BLE001
        meta = {}
    return is_user_session(meta)


def pick_open_loops(session_id: Optional[str], now: datetime | None = None, *,
                    path=None) -> tuple[str, list[dict]]:
    """`(block, picked)` for this turn — `("", [])` when it gets nothing. Marks
    nothing: `mark_shown` is called by whoever actually puts the block in a turn,
    so a leg dropped at the prefetch wall does not count as shown. Never raises."""
    try:
        if not session_id or not open_loops_enabled():
            return "", []
        from app.sessions_io import is_background_session_name
        if is_background_session_name(session_id) or not ps.exists(path):
            return "", []
        now = now or ps.utcnow()
        items = loop_items(now, horizon_days=_int_cfg("horizon_days", DEFAULT_HORIZON_DAYS),
                           path=path)
        if not items:
            return "", []
        with _shown_lock:
            seen = set(_shown.get(session_id, set()))
        items = [i for i in items if i["key"] not in seen]
        if not items or not _is_user_turn(session_id):
            return "", []
        picked = _cap(items, _int_cfg("max_lines", DEFAULT_MAX_LINES))
        block = (f"<{OPEN_LOOPS_TAG}>\n"
                 "Alan's open commitments and birthdays coming up (personal store). Mention one "
                 "only if it bears on this turn; close a done one with commitment_done.\n"
                 + "\n".join(i["line"] for i in picked) + f"\n</{OPEN_LOOPS_TAG}>")
        return block, picked
    except Exception:  # noqa: BLE001
        logger.warning("open_loops: leg failed", exc_info=True)
        return "", []


def mark_shown(session_id: str, picked: list[dict], now: datetime | None = None, *,
               path=None) -> None:
    """Record that `picked` reached `session_id`: once per session, and stamped."""
    if not session_id or not picked:
        return
    with _shown_lock:
        bucket = _shown.setdefault(session_id, set())
        bucket.update(i["key"] for i in picked)
        _shown.move_to_end(session_id)
        while len(_shown) > _SESSIONS_TRACKED:
            _shown.popitem(last=False)
    try:
        ps.mark_surfaced([i["commitment_id"] for i in picked if "commitment_id" in i],
                         [i["person"] for i in picked if "person" in i],
                         now=now or ps.utcnow(), path=path)
    except Exception:  # noqa: BLE001
        logger.warning("open_loops: could not stamp last_surfaced_at", exc_info=True)


def open_loops_block(session_id: Optional[str], now: datetime | None = None, *,
                     path=None, mark: bool = True) -> str:
    """`pick_open_loops` + `mark_shown`: the block a turn gets, recorded as shown."""
    block, picked = pick_open_loops(session_id, now, path=path)
    if block and mark:
        mark_shown(session_id, picked, now, path=path)
    return block


def reset_shown() -> None:
    with _shown_lock:
        _shown.clear()


# ── the daily digest ────────────────────────────────────────────────────────

def daily_digest(now: datetime | None = None, *, path=None) -> Optional[tuple[str, str]]:
    """`(title, body)` for today, or None when there is nothing to say."""
    if not ps.exists(path):
        return None
    tz = ps.zone()
    now = ps._aware(now or ps.utcnow())
    today = now.astimezone(tz).date()
    eod = _end_of_local_day(today, tz)
    due = [c for c in ps.list_commitments(status="open", due_before=eod, include_undated=False,
                                          limit=100, path=path)]
    overdue = [c for c in due if ps.parse_instant(c["due_at"]).astimezone(tz).date() < today]
    today_c = [c for c in due if c not in overdue]
    bdays = ps.upcoming_birthdays(today, 7, path=path)
    routines = [r for r in ps.list_routines(path=path) if ps.routine_due_on(r, today)]
    if not (due or bdays or routines):
        return None

    def _c(c: dict) -> str:
        who = "" if c["owner"] == "alan" else f" [{c['owner'] if c['owner'] == 'lloyd' else c.get('counterparty') or 'other'}]"
        to = f" → {c['counterparty']}" if c.get("counterparty") and c["owner"] != "other" else ""
        when = ps.render_due(c["due_at"], c["due_has_time"], tz)
        return f"- {c['text']}{to}{who} (due {when}, #{c['id']})"

    parts: list[str] = []
    if overdue:
        parts.append("Overdue:\n" + "\n".join(_c(c) for c in overdue))
    if today_c:
        parts.append("Due today:\n" + "\n".join(_c(c) for c in today_c))
    if routines:
        parts.append("Routines today:\n" + "\n".join(
            f"- {r['text']}" + (f" ({r['cadence']})" if r.get("cadence") else "") for r in routines))
    if bdays:
        parts.append("Birthdays this week:\n" + "\n".join(
            f"- {p['name']}: " + ("today" if p["days_until"] == 0 else p["next_birthday"].strftime("%a %m-%d"))
            + (f", turns {p['turns']}" if p.get("turns") else "") for p in bdays))
    bits = []
    if due:
        bits.append(f"{len(due)} due" + (f" ({len(overdue)} overdue)" if overdue else ""))
    if routines:
        bits.append(f"{len(routines)} routine{'s' if len(routines) != 1 else ''}")
    if bdays:
        bits.append(f"{len(bdays)} birthday{'s' if len(bdays) != 1 else ''}")
    title = f"Today ({today.strftime('%a %m-%d')}): " + ", ".join(bits)
    return title, "\n\n".join(parts)


def deliver_digest(now: datetime | None = None, *, dry_run: bool = False) -> dict:
    """Build today's digest and hand it to `app.delivery` (low urgency, keyed by date)."""
    tz = ps.zone()
    now = ps._aware(now or ps.utcnow())
    day = now.astimezone(tz).date().isoformat()
    built = daily_digest(now)
    if built is None:
        return {"date": day, "status": "nothing"}
    title, body = built
    if dry_run:
        return {"date": day, "status": "dry-run", "title": title, "body": body}
    from app.delivery import deliver
    d = deliver(title, body, source="personal-digest", urgency="low",
                key=f"digest:{day}", repeat_s=86400.0)
    return {"date": day, "status": "suppressed" if d.suppressed else "delivered",
            "title": title, "sent": d.sent}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.personal_surface")
    sub = ap.add_subparsers(dest="cmd", required=True)
    dg = sub.add_parser("digest", help="deliver today's personal digest (low urgency)")
    dg.add_argument("--dry-run", action="store_true", help="print it, deliver nothing")
    sub.add_parser("loops", help="print the open-loop lines a user turn would get now")
    args = ap.parse_args(argv)
    if args.cmd == "digest":
        print(json.dumps(deliver_digest(dry_run=args.dry_run), indent=1, default=str))
        return 0
    items = loop_items(ps.utcnow()) if ps.exists() else []
    print("\n".join(i["line"] for i in _cap(items, _int_cfg("max_lines", DEFAULT_MAX_LINES)))
          or "(nothing)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
