"""Event sources: things that happen outside Lloyd and are worth telling Alan.

Deterministic, no model turn. Each source reads Thunderbird through the same
client the aggregator's 49 mail/calendar tools use (`agent_mcp.thunderbird`,
which opens its own `node mcp-bridge.cjs` stdio session inside whichever process
imports it — here, the backend), decides in plain code, and reaches Alan through
`app.delivery.deliver`. They run on the backend's assistant loop
(`app/assistant_loop.py`), not the worker pool: the pool is paused for every
landing and by the operator, and a ten-minute calendar heads-up that waits out a
landing is no heads-up at all.

Every source is a name in `DEFAULTS` with a poll fn in `SOURCES` at the foot of this
file — those two, and nothing else, is what it takes to add one. Each is behind its
own switch under `assistant.events` in config.yaml:

* **calendar_upcoming** (on) — a timed event starting within `lead_minutes`
  is announced once per *instance* (calendar id + event id + the occurrence's
  own start, so one series' instances are separate — the #982 lesson: the
  morning-brief keyed a recurring series on its id alone and could neither
  suppress one phantom instance nor announce the next real one). Skipped: an
  event whose STATUS is cancelled or whose title says "Canceled:", one Alan
  declined (`myParticipationStatus`), one marked free/transparent when the
  bridge says so, and a recurring master the bridge could not expand (its dates
  are the series' first, not this one's). An event whose own text — or a
  time-overlapping event's on the same calendar — says "cancelled", "no
  meeting", "stood down" or "called off" is downgraded to a `low` note naming
  why, never announced aloud: that is exactly the #982 phantom (a live
  recurrence for a meeting a note beside it said was off). All-day events are
  one `low` summary per day at `all_day_summary_at`.
* **mail_from_people** (off until Alan supplies `vip`) — unread mail whose
  sender address is *exactly* one in `vip` (never a domain or recipient match:
  #1162's newsletter got through on Alan's own address sitting in the watch
  list, so his own account identities are excluded whatever the list says),
  and that carries no list marker: a bulk-looking sender address, a
  `List-Unsubscribe` (the extension's `getUnsubscribeInfo`), or in the raw
  headers `List-Id`/`Precedence: bulk|list|junk`/`Auto-Submitted`. A message
  whose headers could not be read at all is delivered `low` and says so rather
  than announced. Deduped per Message-ID. And it reads silence carefully: if the
  newest message in the inbox cache is older than `stale_hours`, it delivers one
  `low` "mail cache looks stale since <date>" per day — the 2026-11-30 failure
  was an INBOX cache six days stale that read as "nothing new".

Either source failing to reach Thunderbird for longer than its outage window
writes one `low` note per day saying so, for the same reason.

Only sender and subject reach a delivery, never a body or preview: the `note`
channel lands in the next chat turn's context, and a mail body is untrusted text.

State (seen keys, outage clocks, the all-day and stale once-a-day marks) is one
SQLite file, `paths.ASSISTANT_EVENTS_DB`, whose one writer is this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from app import paths

logger = logging.getLogger("lloyd-assistant-events")

DB_ENV = "LLOYD_ASSISTANT_EVENTS_DB"
SEEN_RETENTION_S = 21 * 86400
TB_TIMEOUT_S = 45.0

CANCEL_MARKER_RE = re.compile(
    r"\b(cancel+ed|no meeting|stood down|called off)\b", re.I)
CANCEL_TITLE_RE = re.compile(r"^\s*(cancel+ed|canceled)\s*[:\-–]", re.I)
BULK_LOCAL_RE = re.compile(
    r"^(no-?reply|do-?not-?reply|newsletters?|mailer(-daemon)?|bounces?|"
    r"notifications?|marketing|digest|promo(tions)?)([+._-].*)?$", re.I)
_SKIP_FOLDER_WORDS = ("trash", "junk", "spam", "sent", "draft", "deleted", "outbox",
                      "archive", "templates")

DEFAULTS = {
    "calendar_upcoming": {
        "enabled": True, "poll_seconds": 60, "lead_minutes": 10,
        "all_day_summary_at": "07:30", "calendars": [], "exclude_calendars": [],
        "outage_hours": 12,
    },
    "mail_from_people": {
        "enabled": False, "poll_seconds": 300, "vip": [], "require_contact": False,
        "lookback_hours": 24, "stale_hours": 12, "max_per_poll": 3,
    },
}


# ── config ──────────────────────────────────────────────────────────────

def source_cfg(name: str) -> dict:
    from app.reminders import assistant_cfg
    events = assistant_cfg().get("events") or {}
    block = events.get(name) if isinstance(events, dict) else None
    out = dict(DEFAULTS[name])
    if isinstance(block, dict):
        out.update(block)
    return out


def _num(cfg: dict, key: str, floor: float = 0.0) -> float:
    try:
        return max(floor, float(cfg.get(key, DEFAULTS_FLAT.get(key, 0))))
    except (TypeError, ValueError):
        return max(floor, float(DEFAULTS_FLAT.get(key, 0)))


DEFAULTS_FLAT = {k: v for block in DEFAULTS.values() for k, v in block.items()}


# ── state store ─────────────────────────────────────────────────────────

def db_path() -> Path:
    override = os.environ.get(DB_ENV, "").strip()
    return Path(override) if override else paths.ASSISTANT_EVENTS_DB


class EventState:
    """Seen keys and small named values. Blocking; one short statement each."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else db_path()

    def _conn(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, "
                     "source TEXT NOT NULL, seen_at REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        return conn

    def seen(self, key: str) -> bool:
        with closing(self._conn()) as c:
            return c.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone() is not None

    def mark(self, key: str, source: str, now: float | None = None) -> None:
        with closing(self._conn()) as c:
            c.execute("INSERT OR REPLACE INTO seen(key, source, seen_at) VALUES (?,?,?)",
                      (key, source, time.time() if now is None else now))

    def get(self, key: str, default: Any = None) -> Any:
        with closing(self._conn()) as c:
            row = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def put(self, key: str, value: Any) -> None:
        with closing(self._conn()) as c:
            if value is None:
                c.execute("DELETE FROM state WHERE key=?", (key,))
            else:
                c.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?,?)",
                          (key, json.dumps(value)))

    def prune(self, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - SEEN_RETENTION_S
        with closing(self._conn()) as c:
            return c.execute("DELETE FROM seen WHERE seen_at < ?", (cutoff,)).rowcount


# ── the Thunderbird client ──────────────────────────────────────────────

TbCall = Callable[[str, dict], Awaitable[tuple[bool, Any]]]


async def tb_call(bridge_name: str, args: dict, timeout: float = TB_TIMEOUT_S
                  ) -> tuple[bool, Any]:
    """One bridge tool, by its bridge name, with no model turn. (ok, data|error).

    Goes through `agent_mcp.thunderbird.call_tool` — the aggregator's own
    client, which spawns the bridge in this process on first use — so the bulk
    id cap and every other rule that module applies apply here too. A name the
    map does not carry rides the module's `tb_<name>` passthrough.
    """
    try:
        from agent_mcp import thunderbird as tb
        name = tb.TOOL_NAME_MAP.get(bridge_name) or f"tb_{bridge_name}"
        res = await asyncio.wait_for(tb.call_tool(name, dict(args or {})), timeout)
    except asyncio.TimeoutError:
        return False, f"{bridge_name}: no answer in {timeout:.0f} s"
    except Exception as exc:
        return False, f"{bridge_name}: {type(exc).__name__}: {exc}"
    text = "".join(getattr(c, "text", "") or "" for c in (res.content or []))
    try:
        data: Any = json.loads(text)
    except ValueError:
        data = text
    if getattr(res, "is_error", None) or getattr(res, "isError", None):
        return False, (data.get("error") if isinstance(data, dict) else text) or "error"
    if isinstance(data, dict) and data.get("error"):
        return False, str(data["error"])
    return True, data


async def shutdown() -> None:
    """Close the bridge session this process opened, if it opened one."""
    import sys
    tb = sys.modules.get("agent_mcp.thunderbird")
    if tb is not None:
        try:
            await tb.shutdown()
        except Exception:
            pass


# ── shared ──────────────────────────────────────────────────────────────

@dataclass
class Alert:
    key: str
    title: str
    body: str
    urgency: str = "normal"
    source: str = ""
    marks: list[str] = field(default_factory=list)  # extra seen keys to write


def _iso_to_dt(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _as_list(data: Any, *keys: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []


def _deliver(alert: Alert, deliver_fn: Callable | None) -> Any:
    if deliver_fn is None:
        from app.delivery import deliver as deliver_fn
    return deliver_fn(alert.title, alert.body, source=alert.source,
                      urgency=alert.urgency, key=alert.key, repeat_s=3 * 86400.0)


def note_outage(state: EventState, source: str, ok: bool, error: str, *,
                now: datetime, tz: ZoneInfo, window_h: float,
                deliver_fn: Callable | None = None) -> Alert | None:
    """Track how long a source has failed to reach Thunderbird; say so once a day.

    Blocking. Returns the alert it delivered, if any.
    """
    key = f"outage:{source}"
    if ok:
        state.put(key, None)
        return None
    first = state.get(key)
    if not first:
        state.put(key, {"since": now.timestamp(), "error": str(error)[:300]})
        return None
    since = float(first.get("since") or now.timestamp())
    if now.timestamp() - since < window_h * 3600:
        return None
    day = now.astimezone(tz).date().isoformat()
    alert = Alert(
        key=f"outage:{source}:{day}", source=source, urgency="low",
        title=f"{source}: cannot reach Thunderbird",
        body=(f"The {source} source has not reached Thunderbird since "
              f"{datetime.fromtimestamp(since, tz).strftime('%a %Y-%m-%d %H:%M %Z')} "
              f"({str(error)[:200]}). Nothing it watches is being reported until it can."))
    if state.seen(alert.key):
        return None
    _deliver(alert, deliver_fn)
    state.mark(alert.key, source, now.timestamp())
    return alert


# ── calendar_upcoming ───────────────────────────────────────────────────

def instance_key(ev: dict) -> str:
    occ = ev.get("recurrenceId") or ev.get("startDate") or ""
    return f"cal:{ev.get('calendarId', '')}:{ev.get('id', '')}:{occ}"


def skip_reason(ev: dict, cfg: dict) -> str:
    """Why this event is never announced, or "" when it may be."""
    if ev.get("recurrenceNotExpanded"):
        return "unexpanded-master"
    if str(ev.get("status") or "").lower() in ("cancelled", "canceled"):
        return "cancelled"
    if CANCEL_TITLE_RE.search(str(ev.get("title") or "")):
        return "cancelled-title"
    if str(ev.get("myParticipationStatus") or "").lower() == "declined":
        return "declined"
    for k in ("transparency", "transp", "freeBusy", "showAs"):
        if str(ev.get(k) or "").lower() in ("transparent", "free"):
            return "free"
    name = str(ev.get("calendarName") or "")
    include = [str(c).lower() for c in cfg.get("calendars") or []]
    exclude = [str(c).lower() for c in cfg.get("exclude_calendars") or []]
    if include and name.lower() not in include:
        return "calendar-not-included"
    if name.lower() in exclude:
        return "calendar-excluded"
    return ""


def _cancel_text(ev: dict) -> str:
    m = CANCEL_MARKER_RE.search(f"{ev.get('title') or ''}\n{ev.get('description') or ''}")
    return m.group(0) if m else ""


def _span(ev: dict) -> tuple[datetime | None, datetime | None]:
    start = _iso_to_dt(ev.get("startDate"))
    end = _iso_to_dt(ev.get("endDate")) or start
    return start, end


def cancellation_hint(ev: dict, events: list[dict]) -> str:
    """Why this event may be off: its own text, or an overlapping event's."""
    own = _cancel_text(ev)
    if own:
        return f"its own text says {own!r}"
    start, end = _span(ev)
    if start is None:
        return ""
    for other in events:
        if other is ev or other.get("calendarId") != ev.get("calendarId"):
            continue
        if other.get("allDay"):
            continue
        o_start, o_end = _span(other)
        if o_start is None:
            continue
        if o_start < (end or start) + timedelta(seconds=1) and (o_end or o_start) >= start:
            said = _cancel_text(other)
            if said:
                return f"{other.get('title') or 'an overlapping event'!s} says {said!r}"
    return ""


def plan_calendar(events: list[dict], now: datetime, cfg: dict, tz: ZoneInfo,
                  seen: Callable[[str], bool]) -> list[Alert]:
    """Pure: which timed events to announce on this poll."""
    lead = timedelta(minutes=_num(cfg, "lead_minutes", 1.0))
    grace = timedelta(minutes=2)
    out: list[Alert] = []
    for ev in events:
        if not isinstance(ev, dict) or ev.get("allDay"):
            continue
        start, end = _span(ev)
        if start is None or not (now - grace <= start <= now + lead):
            continue
        if skip_reason(ev, cfg):
            continue
        key = instance_key(ev)
        if seen(key):
            continue
        mins = int((start - now).total_seconds() // 60)
        title_txt = " ".join(str(ev.get("title") or "(untitled event)").split())
        when = start.astimezone(tz).strftime("%H:%M")
        lead_txt = "now" if mins <= 0 else f"in {mins} min"
        lines = [f"{title_txt} — {when} ({lead_txt})"]
        if ev.get("location"):
            lines.append(f"Where: {' '.join(str(ev['location']).split())[:200]}")
        if ev.get("onlineMeetingURL"):
            lines.append(f"Join: {ev['onlineMeetingURL']}")
        if ev.get("calendarName"):
            lines.append(f"Calendar: {ev['calendarName']}")
        hint = cancellation_hint(ev, events)
        if hint:
            out.append(Alert(key=key, source="calendar", urgency="low",
                             title=f"May be cancelled: {title_txt} at {when}",
                             body="\n".join(lines + [f"Not announced aloud: {hint}."])))
        else:
            out.append(Alert(key=key, source="calendar", urgency="normal",
                             title=(f"Now: {title_txt}" if mins <= 0
                                    else f"In {mins} min: {title_txt}"),
                             body="\n".join(lines)))
    return out


def _covers_day(ev: dict, day: str) -> bool:
    start = str(ev.get("startDate") or "")[:10]
    end = str(ev.get("endDate") or "")[:10] or start
    if not start:
        return False
    if end < start:
        end = start
    return start <= day <= end


def plan_all_day(events: list[dict], now: datetime, cfg: dict, tz: ZoneInfo) -> Alert | None:
    """Pure: the one morning summary of today's all-day events, or None."""
    day = now.astimezone(tz).date().isoformat()
    titles = []
    for ev in events:
        if not isinstance(ev, dict) or not ev.get("allDay") or skip_reason(ev, cfg):
            continue
        if _covers_day(ev, day):
            t = " ".join(str(ev.get("title") or "(untitled)").split())
            if _cancel_text(ev):
                t += " (may be cancelled)"
            if t not in titles:
                titles.append(t)
    if not titles:
        return None
    return Alert(key=f"calendar-allday:{day}", source="calendar", urgency="low",
                 title="Today: " + "; ".join(titles),
                 body="All-day today:\n" + "\n".join(f"- {t}" for t in titles))


def _summary_time(cfg: dict) -> tuple[int, int]:
    raw = str(cfg.get("all_day_summary_at") or "07:30")
    try:
        h, m = raw.split(":", 1)
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except ValueError:
        return 7, 30


async def poll_calendar(*, now: datetime | None = None, call: TbCall | None = None,
                        state: EventState | None = None,
                        deliver_fn: Callable | None = None) -> dict:
    """One calendar poll: announce what is about to start. Returns a report."""
    from app.reminders import local_tz
    call = call or tb_call
    state = state or EventState()
    now = now or datetime.now(timezone.utc)
    tz = local_tz()
    cfg = source_cfg("calendar_upcoming")
    lead = _num(cfg, "lead_minutes", 1.0)
    report: dict = {"source": "calendar_upcoming", "at": now.isoformat(), "delivered": []}

    ok, data = await call("listEvents", {
        "startDate": (now - timedelta(minutes=30)).isoformat(),
        "endDate": (now + timedelta(minutes=lead + 5)).isoformat(),
        "maxResults": 200,
    })
    report["ok"] = ok
    window_h = _num(cfg, "outage_hours", 1.0)
    if not ok:
        report["error"] = str(data)[:300]
        await asyncio.to_thread(note_outage, state, "calendar", False, str(data),
                                now=now, tz=tz, window_h=window_h, deliver_fn=deliver_fn)
        return report
    events = [e for e in _as_list(data, "events") if isinstance(e, dict)]
    report["events"] = len(events)

    def _apply() -> list[str]:
        note_outage(state, "calendar", True, "", now=now, tz=tz, window_h=window_h)
        sent = []
        for alert in plan_calendar(events, now, cfg, tz, state.seen):
            _deliver(alert, deliver_fn)
            state.mark(alert.key, "calendar", now.timestamp())
            sent.append(alert.title)
        return sent

    report["delivered"] = await asyncio.to_thread(_apply)

    # The all-day summary: once per local day, at or after the configured time.
    local = now.astimezone(tz)
    h, m = _summary_time(cfg)
    day = local.date().isoformat()
    if (local.hour, local.minute) >= (h, m):
        done_key = f"calendar-allday-done:{day}"
        if not await asyncio.to_thread(state.seen, done_key):
            midnight = datetime.combine(local.date(), datetime.min.time(), tzinfo=tz)
            ok2, data2 = await call("listEvents", {
                "startDate": midnight.astimezone(timezone.utc).isoformat(),
                "endDate": (midnight + timedelta(days=1) - timedelta(seconds=1)
                            ).astimezone(timezone.utc).isoformat(),
                "maxResults": 200,
            })
            if ok2:
                day_events = [e for e in _as_list(data2, "events") if isinstance(e, dict)]

                def _summary() -> str | None:
                    alert = plan_all_day(day_events, now, cfg, tz)
                    if alert is not None and not state.seen(alert.key):
                        _deliver(alert, deliver_fn)
                        state.mark(alert.key, "calendar", now.timestamp())
                    state.mark(done_key, "calendar", now.timestamp())
                    return alert.title if alert else None

                summary = await asyncio.to_thread(_summary)
                if summary:
                    report["delivered"].append(summary)
    return report


# ── mail_from_people ────────────────────────────────────────────────────

def sender_address(author: Any) -> tuple[str, str]:
    name, addr = parseaddr(str(author or ""))
    return (name or "").strip(), (addr or "").strip().lower()


def bulk_sender(addr: str) -> bool:
    local = addr.split("@", 1)[0] if "@" in addr else addr
    return bool(BULK_LOCAL_RE.match(local))


def raw_headers_say_list(raw: str) -> str:
    """The list marker in a raw RFC 2822 header block, or ""."""
    head = re.split(r"\r?\n\r?\n", str(raw or ""), maxsplit=1)[0]
    for line in re.split(r"\r?\n(?![ \t])", head):
        name, _, value = line.partition(":")
        n, v = name.strip().lower(), value.strip().lower()
        if n in ("list-id", "list-unsubscribe", "list-post"):
            return n
        if n == "precedence" and v in ("bulk", "list", "junk"):
            return f"precedence: {v}"
        if n == "auto-submitted" and v and v != "no":
            return f"auto-submitted: {v}"
    return ""


def _skip_folder(msg: dict) -> bool:
    name = f"{msg.get('folder') or ''} {msg.get('folderPath') or ''}".lower()
    return any(w in name for w in _SKIP_FOLDER_WORDS)


def _is_inbox(msg: dict) -> bool:
    return (str(msg.get("folder") or "").lower() == "inbox"
            or "/inbox" in str(msg.get("folderPath") or "").lower())


def newest_inbox_date(messages: list[dict]) -> datetime | None:
    dates = [_iso_to_dt(m.get("date")) for m in messages if isinstance(m, dict) and _is_inbox(m)]
    dates = [d for d in dates if d is not None]
    return max(dates) if dates else None


async def _list_marker(msg: dict, call: TbCall) -> tuple[str, bool]:
    """(marker, verified). verified=False when no probe could read the headers."""
    args = {"messageId": msg.get("id"), "folderPath": msg.get("folderPath")}
    ok, info = await call("getUnsubscribeInfo", args)
    if ok and isinstance(info, dict) and "hasUnsubscribe" in info:
        return ("list-unsubscribe" if info.get("hasUnsubscribe") else ""), True
    ok, raw = await call("getMessage", {**args, "rawSource": True})
    if ok:
        text = raw if isinstance(raw, str) else str(
            (raw or {}).get("rawSource") or (raw or {}).get("source") or (raw or {}).get("raw") or "")
        if text.strip():
            return raw_headers_say_list(text), True
    return "", False


async def _own_addresses(call: TbCall, state: EventState) -> set[str]:
    cached = await asyncio.to_thread(state.get, "mail:own-addresses")
    if cached:
        return set(cached)
    ok, data = await call("listAccounts", {})
    own: set[str] = set()
    if ok:
        for acct in _as_list(data, "accounts"):
            for ident in (acct or {}).get("identities") or []:
                if isinstance(ident, dict) and ident.get("email"):
                    own.add(str(ident["email"]).strip().lower())
        if own:
            await asyncio.to_thread(state.put, "mail:own-addresses", sorted(own))
    return own


async def _is_contact(addr: str, call: TbCall) -> bool:
    ok, data = await call("searchContacts", {"query": addr, "maxResults": 5})
    if not ok:
        return False
    rows = _as_list(data, "contacts", "results")
    blob = json.dumps(rows).lower()
    return addr in blob


async def poll_mail(*, now: datetime | None = None, call: TbCall | None = None,
                    state: EventState | None = None,
                    deliver_fn: Callable | None = None) -> dict:
    """One mail poll: stale-cache check, then unread mail from VIPs."""
    from app.reminders import local_tz
    call = call or tb_call
    state = state or EventState()
    now = now or datetime.now(timezone.utc)
    tz = local_tz()
    cfg = source_cfg("mail_from_people")
    stale_h = _num(cfg, "stale_hours", 1.0)
    report: dict = {"source": "mail_from_people", "at": now.isoformat(), "delivered": []}

    # 1. Is the cache alive? Silence from a dead cache is not "nothing new".
    ok, data = await call("getRecentMessages", {"daysBack": 30, "maxResults": 50})
    report["ok"] = ok
    if not ok:
        report["error"] = str(data)[:300]
        await asyncio.to_thread(note_outage, state, "mail", False, str(data),
                                now=now, tz=tz, window_h=stale_h, deliver_fn=deliver_fn)
        return report
    await asyncio.to_thread(note_outage, state, "mail", True, "", now=now, tz=tz,
                            window_h=stale_h)
    recent = [m for m in _as_list(data, "messages") if isinstance(m, dict)]
    newest = newest_inbox_date(recent)
    report["newest_inbox"] = newest.isoformat() if newest else None
    if newest is None or (now - newest) > timedelta(hours=stale_h):
        day = now.astimezone(tz).date().isoformat()
        since = (newest.astimezone(tz).strftime("%a %Y-%m-%d %H:%M %Z") if newest
                 else "more than 30 days")
        alert = Alert(
            key=f"mail-stale:{day}", source="mail", urgency="low",
            title=f"Mail cache looks stale since {since}",
            body=(f"The newest message in Thunderbird's inbox cache is from {since}"
                  + (f" ({int((now - newest).total_seconds() // 3600)} h ago)" if newest else "")
                  + ". New mail may not be arriving — Thunderbird may need a restart or "
                    "the account re-authenticated. Until then, no new mail is not news."))

        def _stale() -> bool:
            if state.seen(alert.key):
                return False
            _deliver(alert, deliver_fn)
            state.mark(alert.key, "mail", now.timestamp())
            return True

        if await asyncio.to_thread(_stale):
            report["delivered"].append(alert.title)
        report["stale"] = True

    # 2. Unread mail from the people Alan named.
    vip = {str(a).strip().lower() for a in cfg.get("vip") or [] if str(a).strip()}
    if not vip:
        report["vip"] = 0
        return report
    own = await _own_addresses(call, state)
    vip -= own
    lookback = timedelta(hours=_num(cfg, "lookback_hours", 1.0))
    days = max(1, int((lookback.total_seconds() + 86399) // 86400))
    ok, data = await call("getRecentMessages", {"daysBack": days, "unreadOnly": True,
                                                "maxResults": 100})
    if not ok:
        report["error"] = str(data)[:300]
        return report
    cap = int(_num(cfg, "max_per_poll", 1.0))
    alerts: list[Alert] = []
    overflow: list[str] = []
    for msg in _as_list(data, "messages"):
        if not isinstance(msg, dict) or not msg.get("id") or msg.get("read"):
            continue
        name, addr = sender_address(msg.get("author"))
        if not addr or addr not in vip or _skip_folder(msg):
            continue
        when = _iso_to_dt(msg.get("date"))
        if when is not None and now - when > lookback:
            continue
        key = f"mail:{msg['id']}"
        if await asyncio.to_thread(state.seen, key):
            continue
        if bulk_sender(addr):
            await asyncio.to_thread(state.mark, key, "mail", now.timestamp())
            continue
        if cfg.get("require_contact") and not await _is_contact(addr, call):
            await asyncio.to_thread(state.mark, key, "mail", now.timestamp())
            continue
        marker, verified = await _list_marker(msg, call)
        if marker:
            await asyncio.to_thread(state.mark, key, "mail", now.timestamp())
            continue
        subject = " ".join(str(msg.get("subject") or "(no subject)").split())[:120]
        who = name or addr
        if len(alerts) >= cap:
            overflow.append(key)
            continue
        alerts.append(Alert(
            key=key, source="mail", urgency="normal" if verified else "low",
            title=f"Mail from {who}: {subject}",
            body=(f"From: {who} <{addr}>\nSubject: {subject}"
                  + ("" if verified else "\n(Its list headers could not be read, so "
                     "this is a note rather than an announcement.)"))))

    def _send() -> list[str]:
        sent = []
        for alert in alerts:
            _deliver(alert, deliver_fn)
            state.mark(alert.key, "mail", now.timestamp())
            sent.append(alert.title)
        if overflow:
            more = Alert(key=f"mail-more:{now.timestamp():.0f}", source="mail", urgency="low",
                         title=f"…and {len(overflow)} more unread from people you named",
                         body="More unread mail from your VIP list than one poll announces.")
            _deliver(more, deliver_fn)
            for k in overflow:
                state.mark(k, "mail", now.timestamp())
            sent.append(more.title)
        return sent

    report["delivered"] += await asyncio.to_thread(_send)
    return report


# ── the registry ────────────────────────────────────────────────────────

#: source name -> the coroutine that runs one pass of it. The other half of the
#: single list this module owns: `DEFAULTS` says which sources exist and what they
#: default to, `SOURCES` says what running one means, and `assistant_loop` builds
#: its status rows, its dispatch and the canary's off-overlay off these names alone.
#: A name in `DEFAULTS` with nothing beside it here is a source the loop cannot run:
#: until #5058 that was a `KeyError` raised outside every `try`, in the one task that
#: carries every source, so the new name killed the old ones. The guard is
#: `test_every_registered_source_has_a_poll_function`.
SOURCES: dict[str, Callable[..., Awaitable[dict]]] = {
    "calendar_upcoming": poll_calendar,
    "mail_from_people": poll_mail,
}
