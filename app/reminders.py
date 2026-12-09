"""Reminders: "remind me Friday at 3", stored, fired, and delivered.

Autonomy stays recurring-only by ruling (2026-09-26), so a reminder is its own
thing rather than a run-once scheduled task: a row in a small SQLite store under
the data root, fired by the backend's assistant loop (`app/assistant_loop.py`)
and delivered through `app.delivery.deliver` like every other unprompted word.

This module is the store's ONE writer. The MCP tools (`agent_mcp/reminders.py`,
in the aggregator process) and the Mission Control route
(`app/routers/assistant.py`, in the backend) both call the functions below, so
two processes open the same file; WAL plus a busy timeout is what makes that
safe, and every write is one short statement.

Times. `due_at` is stored as an aware UTC ISO string (`...+00:00`, seconds
precision, one format so string order is time order). Input arrives as ISO-8601
from the model, which resolves "Friday at 3" against the `<now>` line in its
prompt; a naive input is read in Alan's zone (`assistant.timezone`, default
America/Los_Angeles — the zone the `<now>` line is printed in on this box).
Recurrence is computed in that zone's wall time from the reminder's anchor, so a
daily 09:00 stays 09:00 across a DST change.

Firing (`fire_due`) is restart-safe by construction: whatever is `pending` with
`due_at <= now` fires on the next tick, including the first tick after a boot,
and a reminder more than `late_after_minutes` past due says "(late)". A
recurring reminder fires once for however many occurrences it missed and then
moves to its next occurrence after now — a backend that was down overnight does
not deliver seven "drink water" reminders at once. The delivery key is
`reminder:<id>:<due>`, so a crash between delivering and marking is caught by
delivery's own repeat suppression rather than delivered twice.

Blocking (sqlite3 + `deliver`): call from a thread on the event loop.
"""

from __future__ import annotations

import calendar
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app import paths

DEFAULT_TZ = "America/Los_Angeles"
RECURRENCES = ("none", "daily", "weekdays", "weekly", "monthly")
URGENCIES = ("low", "normal", "high")
STATUSES = ("pending", "delivered", "cancelled")
DB_ENV = "LLOYD_REMINDERS_DB"
TEXT_MAX = 500
#: How far ahead a reminder may be set. Past this a typo ("2062") is likelier
#: than intent, and the tool says so rather than storing it.
MAX_AHEAD_DAYS = 3 * 366
#: Pending reminders one background (non-chat) session may hold. A worker that
#: wants a follow-up needs one or two; a worker that read an injected "set 50
#: reminders" should not be able to fill Alan's day with them.
BACKGROUND_PENDING_CAP = 5
#: Delivery's repeat window for one reminder occurrence. Long enough to cover a
#: crash between `deliver` and the status write, short enough to stay inside
#: the 7-day map `app.delivery` keeps.
REPEAT_WINDOW_S = 2 * 86400.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    text          TEXT    NOT NULL,
    due_at        TEXT    NOT NULL,
    anchor_at     TEXT    NOT NULL,
    recurrence    TEXT    NOT NULL DEFAULT 'none',
    urgency       TEXT    NOT NULL DEFAULT 'normal',
    created_from  TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'pending',
    delivered_at  TEXT,
    fire_count    INTEGER NOT NULL DEFAULT 0,
    snooze_count  INTEGER NOT NULL DEFAULT 0,
    cancelled_at  TEXT,
    last_delivery TEXT
);
CREATE INDEX IF NOT EXISTS reminders_status_due ON reminders(status, due_at);
"""


class ReminderError(ValueError):
    """A request the store refuses; the message is written for the model."""


# ── config ──────────────────────────────────────────────────────────────

def assistant_cfg() -> dict:
    """The `assistant:` block of config.yaml (read live; {} when absent)."""
    try:
        from app import config as _config
        block = _config.CONFIG.get("assistant") or {}
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def reminders_cfg() -> dict:
    block = assistant_cfg().get("reminders") or {}
    return block if isinstance(block, dict) else {}


def local_tz() -> ZoneInfo:
    """Alan's zone: `assistant.timezone`, else America/Los_Angeles."""
    name = str(assistant_cfg().get("timezone") or DEFAULT_TZ)
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def late_after_s() -> float:
    try:
        return max(0.0, float(reminders_cfg().get("late_after_minutes", 10))) * 60.0
    except (TypeError, ValueError):
        return 600.0


# ── time helpers ────────────────────────────────────────────────────────

def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_stored(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def _now(now: datetime | float | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(timezone.utc)


def local_text(dt: datetime, tz: ZoneInfo | None = None) -> str:
    """`Fri 2026-12-11 15:00 PST` — how a time is shown to Alan and the model."""
    return dt.astimezone(tz or local_tz()).strftime("%a %Y-%m-%d %H:%M %Z")


def parse_due(value: Any, *, now: datetime | float | None = None,
              tz: ZoneInfo | None = None, field: str = "due") -> datetime:
    """An ISO-8601 time → aware UTC, or `ReminderError` saying what is wrong.

    Naive input is wall time in Alan's zone. A date with no time is refused —
    "Friday" alone is the model's to resolve to a time, not this function's to
    guess. A time at or before now is refused with the current time in the
    message, which is the correction the model needs.
    """
    tz = tz or local_tz()
    current = _now(now)
    raw = str(value or "").strip()
    if not raw:
        raise ReminderError(f"{field} is required: an ISO-8601 time such as "
                            f"'{(current + timedelta(hours=1)).astimezone(tz).strftime('%Y-%m-%dT%H:%M')}'")
    if len(raw) <= 10 and raw.count("-") == 2 and "T" not in raw.upper():
        raise ReminderError(f"{field} {raw!r} is a date with no time of day; "
                            "give the time too, e.g. 'YYYY-MM-DDTHH:MM'")
    text = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ReminderError(
            f"{field} {raw!r} is not an ISO-8601 time. Resolve relative times "
            "('Friday at 3', 'in 20 minutes') against the <now> line yourself and "
            "pass e.g. '2026-12-11T15:00' (Alan's local time) or one with an offset."
        ) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    dt = dt.astimezone(timezone.utc)
    if dt <= current:
        raise ReminderError(
            f"{field} {raw!r} ({local_text(dt, tz)}) is in the past; it is now "
            f"{local_text(current, tz)}. Re-resolve against the <now> line.")
    if dt - current > timedelta(days=MAX_AHEAD_DAYS):
        raise ReminderError(f"{field} {raw!r} is more than {MAX_AHEAD_DAYS} days "
                            "away; check the year")
    return dt


def _add_months(d: date, months: int, day: int) -> date:
    """`d` moved `months` months on, on `day` clamped to that month's length."""
    m0 = d.month - 1 + months
    y, m = d.year + m0 // 12, m0 % 12 + 1
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


def occurrence(anchor: datetime, recurrence: str, n: int,
               tz: ZoneInfo | None = None) -> datetime:
    """The n-th occurrence (n=0 is the anchor) in local wall time, as UTC."""
    tz = tz or local_tz()
    local = anchor.astimezone(tz)
    wall = local.time()
    d = local.date()
    if recurrence == "daily":
        d = d + timedelta(days=n)
    elif recurrence == "weekly":
        d = d + timedelta(days=7 * n)
    elif recurrence == "monthly":
        d = _add_months(d, n, local.day)
    elif recurrence == "weekdays":
        step = 0
        while step < n:
            d = d + timedelta(days=1)
            if d.weekday() < 5:
                step += 1
    elif n:
        raise ValueError(f"no occurrence {n} for recurrence {recurrence!r}")
    return datetime.combine(d, wall, tzinfo=tz).astimezone(timezone.utc)


def next_occurrence(anchor: datetime, recurrence: str, after: datetime,
                    tz: ZoneInfo | None = None) -> datetime | None:
    """First occurrence strictly after `after`, or None for `none`."""
    if recurrence not in RECURRENCES or recurrence == "none":
        return None
    tz = tz or local_tz()
    # Jump close first so a years-old daily anchor is not walked day by day.
    span_days = max(0, (after - anchor).days)
    per = {"daily": 1, "weekdays": 1, "weekly": 7, "monthly": 31}[recurrence]
    n = max(0, span_days // per - 2) if recurrence != "weekdays" else max(0, span_days * 5 // 7 - 3)
    for _ in range(4000):
        occ = occurrence(anchor, recurrence, n, tz)
        if occ > after:
            return occ
        n += 1
    return None


# ── the store ───────────────────────────────────────────────────────────

def db_path() -> Path:
    override = os.environ.get(DB_ENV, "").strip()
    return Path(override) if override else paths.REMINDERS_DB


def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    conn.executescript(_SCHEMA)
    return conn


def to_dict(row: sqlite3.Row | dict, tz: ZoneInfo | None = None) -> dict:
    d = dict(row)
    tz = tz or local_tz()
    try:
        d["due_local"] = local_text(_parse_stored(d["due_at"]), tz)
    except Exception:
        d["due_local"] = ""
    try:
        d["last_delivery"] = json.loads(d.get("last_delivery") or "null")
    except ValueError:
        pass
    return d


def _is_background(session_id: str) -> bool:
    if not session_id:
        return False
    # A `Task` child (`task:<id>`) is bounded like a background session: its parent
    # may be a worker, and the cap is cheap for a chat's subagent to live under.
    if session_id.startswith("task:"):
        return True
    try:
        from app.sessions_io import is_background_session_name
        return bool(is_background_session_name(session_id))
    except Exception:
        return False


def add(text: str, due: Any, *, recurrence: str | None = None, urgency: str | None = None,
        created_from: str = "", now: datetime | float | None = None,
        path: Path | None = None) -> dict:
    """Store a reminder; returns it. `ReminderError` on any invalid input."""
    text = " ".join(str(text or "").split())
    if not text:
        raise ReminderError("text is required: what to remind Alan of")
    if len(text) > TEXT_MAX:
        raise ReminderError(f"text is {len(text)} chars; keep it under {TEXT_MAX}")
    recurrence = str(recurrence or "none").strip().lower()
    if recurrence not in RECURRENCES:
        raise ReminderError(f"recurrence {recurrence!r} is not one of {', '.join(RECURRENCES)}")
    urgency = str(urgency or "normal").strip().lower()
    if urgency not in URGENCIES:
        raise ReminderError(f"urgency {urgency!r} is not one of {', '.join(URGENCIES)}")
    tz = local_tz()
    current = _now(now)
    due_dt = parse_due(due, now=current, tz=tz)
    created_from = str(created_from or "")
    with closing(_connect(path)) as conn:
        if _is_background(created_from):
            (held,) = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE status='pending' AND created_from=?",
                (created_from,)).fetchone()
            if held >= BACKGROUND_PENDING_CAP:
                raise ReminderError(
                    f"this background session already holds {held} pending reminders "
                    f"(cap {BACKGROUND_PENDING_CAP}); cancel one or fold them together")
        cur = conn.execute(
            "INSERT INTO reminders(text, due_at, anchor_at, recurrence, urgency, "
            "created_from, created_at, status) VALUES (?,?,?,?,?,?,?, 'pending')",
            (text, _utc_iso(due_dt), _utc_iso(due_dt), recurrence, urgency,
             created_from, _utc_iso(current)))
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (cur.lastrowid,)).fetchone()
    return to_dict(row, tz)


def get(reminder_id: int, *, path: Path | None = None) -> dict | None:
    with closing(_connect(path)) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (int(reminder_id),)).fetchone()
    return to_dict(row) if row else None


def list_reminders(status: str | None = "pending", *, limit: int = 200,
                   path: Path | None = None) -> list[dict]:
    """Newest-due-last for `pending`, newest-first otherwise. `all` lists every status."""
    status = str(status or "pending").strip().lower()
    if status != "all" and status not in STATUSES:
        raise ReminderError(f"status {status!r} is not one of {', '.join(STATUSES)}, all")
    limit = max(1, min(int(limit or 200), 1000))
    with closing(_connect(path)) as conn:
        if status == "all":
            rows = conn.execute("SELECT * FROM reminders ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
        elif status == "pending":
            rows = conn.execute("SELECT * FROM reminders WHERE status='pending' "
                                "ORDER BY due_at ASC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM reminders WHERE status=? ORDER BY id DESC "
                                "LIMIT ?", (status, limit)).fetchall()
    tz = local_tz()
    return [to_dict(r, tz) for r in rows]


def _owned_or_refuse(row: sqlite3.Row, actor: str, verb: str) -> None:
    """A background session may change only reminders it created itself."""
    if _is_background(actor) and row["created_from"] != actor:
        raise ReminderError(
            f"reminder {row['id']} was not set by this session; a background "
            f"session may {verb} only its own reminders")


def cancel(reminder_id: Any, *, actor: str = "", now: datetime | float | None = None,
           path: Path | None = None) -> dict:
    try:
        rid = int(reminder_id)
    except (TypeError, ValueError):
        raise ReminderError(f"id {reminder_id!r} is not a reminder id (an integer)") from None
    current = _now(now)
    with closing(_connect(path)) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ReminderError(f"no reminder {rid}")
        _owned_or_refuse(row, actor, "cancel")
        if row["status"] == "cancelled":
            return to_dict(row)  # idempotent
        conn.execute("UPDATE reminders SET status='cancelled', cancelled_at=? WHERE id=?",
                     (_utc_iso(current), rid))
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone()
    return to_dict(row)


def snooze(reminder_id: Any, until: Any, *, actor: str = "",
           now: datetime | float | None = None, path: Path | None = None) -> dict:
    """Move a pending or already-delivered reminder to `until` (pending again).

    A recurring reminder's snooze moves only this occurrence: after it fires,
    the next one is computed from the original anchor.
    """
    try:
        rid = int(reminder_id)
    except (TypeError, ValueError):
        raise ReminderError(f"id {reminder_id!r} is not a reminder id (an integer)") from None
    tz = local_tz()
    current = _now(now)
    until_dt = parse_due(until, now=current, tz=tz, field="until")
    with closing(_connect(path)) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ReminderError(f"no reminder {rid}")
        _owned_or_refuse(row, actor, "snooze")
        if row["status"] == "cancelled":
            raise ReminderError(f"reminder {rid} is cancelled; set a new one instead")
        conn.execute("UPDATE reminders SET status='pending', due_at=?, "
                     "snooze_count=snooze_count+1 WHERE id=?", (_utc_iso(until_dt), rid))
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone()
    return to_dict(row, tz)


# ── firing ──────────────────────────────────────────────────────────────

def _default_deliver(title: str, body: str, **kw):
    from app.delivery import deliver
    return deliver(title, body, **kw)


def fire_due(*, now: datetime | float | None = None, deliver_fn: Callable | None = None,
             path: Path | None = None, limit: int = 25) -> list[dict]:
    """Deliver every pending reminder that is due; returns what fired.

    Never raises on one bad row: it is logged in the returned list as
    `{"id", "error"}` and the rest still fire.
    """
    deliver_fn = deliver_fn or _default_deliver
    current = _now(now)
    tz = local_tz()
    late_s = late_after_s()
    fired: list[dict] = []
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status='pending' AND due_at <= ? "
            "ORDER BY due_at ASC LIMIT ?", (_utc_iso(current), int(limit))).fetchall()
    for row in rows:
        try:
            due_dt = _parse_stored(row["due_at"])
            lag = (current - due_dt).total_seconds()
            late = lag > late_s
            title = f"Reminder: {row['text']}" + (" (late)" if late else "")
            body = f"{row['text']}\nDue {local_text(due_dt, tz)}"
            if late:
                body += f" — delivered {int(lag // 60)} min late (Lloyd was not running)."
            if row["recurrence"] != "none":
                body += f"\nRepeats {row['recurrence']}."
            d = deliver_fn(title, body, source="reminder", urgency=row["urgency"],
                           key=f"reminder:{row['id']}:{row['due_at']}",
                           repeat_s=REPEAT_WINDOW_S)
            summary = {
                "at": _utc_iso(current), "late": late,
                "planned": list(getattr(d, "planned", []) or []),
                "sent": dict(getattr(d, "sent", {}) or {}),
                "suppressed": bool(getattr(d, "suppressed", False)),
            }
            nxt = None
            if row["recurrence"] != "none":
                nxt = next_occurrence(_parse_stored(row["anchor_at"]), row["recurrence"],
                                      max(current, due_dt), tz)
            with closing(_connect(path)) as conn:
                if nxt is None:
                    conn.execute(
                        "UPDATE reminders SET status='delivered', delivered_at=?, "
                        "fire_count=fire_count+1, last_delivery=? "
                        "WHERE id=? AND status='pending' AND due_at=?",
                        (_utc_iso(current), json.dumps(summary), row["id"], row["due_at"]))
                else:
                    conn.execute(
                        "UPDATE reminders SET due_at=?, delivered_at=?, "
                        "fire_count=fire_count+1, last_delivery=? "
                        "WHERE id=? AND status='pending' AND due_at=?",
                        (_utc_iso(nxt), _utc_iso(current), json.dumps(summary),
                         row["id"], row["due_at"]))
            fired.append({"id": row["id"], "text": row["text"], "late": late,
                          "next_due_at": _utc_iso(nxt) if nxt else None, **summary})
        except Exception as exc:  # one bad row never stops the rest
            fired.append({"id": row["id"], "error": f"{type(exc).__name__}: {exc}"})
    return fired


def counts(*, path: Path | None = None) -> dict:
    """{status: n} plus the next pending due time, for status surfaces."""
    with closing(_connect(path)) as conn:
        out = {s: 0 for s in STATUSES}
        for status, n in conn.execute("SELECT status, COUNT(*) FROM reminders GROUP BY status"):
            out[status] = n
        nxt = conn.execute("SELECT MIN(due_at) FROM reminders WHERE status='pending'").fetchone()[0]
    out["next_due_at"] = nxt
    return out
