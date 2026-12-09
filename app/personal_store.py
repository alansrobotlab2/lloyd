"""The personal store: what Alan has promised, who the people in his life are,
and what he does on a schedule — the part of a model of Alan the assistant can
act on.

One SQLite file (`app.paths.PERSONAL_DB`, under the data root) and one writer:
this module. Everything else — the MCP tools (`agent_mcp/personal.py`), the
post-chat capture pass (`app/personal_capture.py`), the Thunderbird birthday
import (`app/personal_birthdays.py`) and the surfacing half
(`app/personal_surface.py`) — calls the functions below and never opens the
file itself. Three tables:

* ``commitments`` — a promise or a deadline, whoever owes it: ``owner`` is
  ``alan`` ("I'll send Dani the file Friday", "remind me to renew the domain"),
  ``lloyd`` ("Lloyd, follow up on the RMA next week") or ``other`` (Dani said she
  would send the quote). ``due_at`` is an aware instant stored as UTC ISO;
  ``due_has_time`` says whether a clock time was ever stated, because a date-only
  deadline ("Friday") is stored as the END of that local day — it is not overdue
  until the day is over. ``evidence`` is the verbatim quote it came from.
* ``people`` — name (unique, case-insensitive), aliases, relation, birthday
  (``MM-DD`` or ``YYYY-MM-DD``), notes, last contact.
* ``routines`` — recurring things ("dog bath every other week", "DPRG meeting
  Tuesdays"): a free-text ``cadence`` for people plus whichever machine-readable
  rule applies (``weekdays``, ``interval_days`` + ``anchor_date``, ``month_day``)
  so the digest can say what is due today.

Times: every stored instant is UTC. Every *day* question (due today? birthday
this week?) is asked in Alan's zone, `personal.timezone` (default
America/Los_Angeles), and a naive timestamp handed in is read in that zone —
which is how session messages store theirs.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

OWNERS = ("alan", "lloyd", "other")
STATUSES = ("open", "done", "dropped")
SOURCES = ("chat", "tool", "capture", "import")
ROUTINE_STATUSES = ("active", "paused")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_TZ = "America/Los_Angeles"
DB_ENV = "LLOYD_PERSONAL_DB"
SCHEMA_VERSION = 1

#: Two open commitments whose content-word sets overlap at least this much (and
#: whose counterparties do not disagree) are the same promise said twice.
DEDUPE_JACCARD = 0.6

_write_lock = threading.RLock()
_init_done: set[str] = set()


# ── config + clock ──────────────────────────────────────────────────────────

def _personal_cfg() -> dict:
    try:
        from app.config import CONFIG
        return dict(CONFIG.get("personal") or {})
    except Exception:  # noqa: BLE001
        return {}


def zone() -> ZoneInfo:
    """Alan's zone: `personal.timezone`, default America/Los_Angeles."""
    name = str(_personal_cfg().get("timezone") or DEFAULT_TZ)
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return ZoneInfo(DEFAULT_TZ)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime, tz: ZoneInfo | None = None) -> datetime:
    """A naive datetime is read in Alan's zone; an aware one is kept."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz or zone())
    return dt


def _iso(dt: datetime) -> str:
    return _aware(dt).astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_instant(value: Any, tz: ZoneInfo | None = None) -> Optional[datetime]:
    """An aware datetime from a datetime, a date, or an ISO string; None otherwise.

    A bare date is the END of that local day (23:59:59), the reading a date-only
    deadline needs. A naive string or datetime is read in Alan's zone.
    """
    tz = tz or zone()
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _aware(value, tz)
    if isinstance(value, date):
        return datetime.combine(value, dtime(23, 59, 59), tzinfo=tz)
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            d = date.fromisoformat(s)
        except ValueError:
            return None
        return datetime.combine(d, dtime(23, 59, 59), tzinfo=tz)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _aware(dt, tz)


def normalize_due(value: Any, tz: ZoneInfo | None = None) -> tuple[Optional[str], bool]:
    """`(due_at as UTC ISO, has_time)` for a due value; `(None, False)` for none.

    Raises ValueError on a value that is present but unreadable, so a tool call
    with a typo is told so instead of silently storing an undated commitment.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, False
    has_time = not (isinstance(value, date) and not isinstance(value, datetime)) and not (
        isinstance(value, str) and re.fullmatch(r"\s*\d{4}-\d{2}-\d{2}\s*", value))
    dt = parse_instant(value, tz)
    if dt is None:
        raise ValueError(f"unreadable due date {value!r}: use YYYY-MM-DD or an ISO datetime")
    return _iso(dt), has_time


def local_date(dt: datetime, tz: ZoneInfo | None = None) -> date:
    return _aware(dt, tz).astimezone(tz or zone()).date()


def render_due(due_at: Optional[str], has_time: bool, tz: ZoneInfo | None = None) -> str:
    """`Fri 12-12` or `Fri 12-12 15:00` in Alan's zone; "" when undated."""
    if not due_at:
        return ""
    dt = parse_instant(due_at)
    if dt is None:
        return ""
    loc = dt.astimezone(tz or zone())
    out = loc.strftime("%a %m-%d")
    if has_time:
        out += loc.strftime(" %H:%M")
    return out


# ── birthdays ───────────────────────────────────────────────────────────────

def normalize_birthday(value: Any) -> Optional[str]:
    """`MM-DD` or `YYYY-MM-DD`, validated against the calendar; None if empty.

    Accepts Thunderbird's `--MM-DD` (year unknown) too. Feb 29 is a valid
    `MM-DD`. Raises ValueError on anything else.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.startswith("--"):
        s = s[2:]
    m = re.fullmatch(r"(?:(\d{4})-)?(\d{1,2})-(\d{1,2})", s)
    if not m:
        raise ValueError(f"birthday {value!r} must be MM-DD or YYYY-MM-DD")
    year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
    try:
        date(int(year) if year else 2000, month, day)   # 2000 is a leap year
    except ValueError:
        raise ValueError(f"birthday {value!r} is not a calendar date") from None
    md = f"{month:02d}-{day:02d}"
    return f"{year}-{md}" if year else md


def next_birthday(birthday: str, today: date) -> Optional[tuple[date, Optional[int]]]:
    """`(next occurrence on/after today, age turned or None)` for a stored birthday."""
    try:
        bd = normalize_birthday(birthday)
    except ValueError:
        return None
    if not bd:
        return None
    parts = bd.split("-")
    year = int(parts[0]) if len(parts) == 3 else None
    month, day = int(parts[-2]), int(parts[-1])

    def _on(y: int) -> date:
        try:
            return date(y, month, day)
        except ValueError:       # Feb 29 outside a leap year
            return date(y, 2, 28)

    occ = _on(today.year)
    if occ < today:
        occ = _on(today.year + 1)
    age = occ.year - year if year else None
    return occ, age


# ── the connection ──────────────────────────────────────────────────────────

def db_path() -> Path:
    override = os.environ.get(DB_ENV, "").strip()
    if override:
        return Path(override)
    from app import paths
    return Path(paths.PERSONAL_DB)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    owner TEXT NOT NULL CHECK (owner IN ('alan','lloyd','other')),
    counterparty TEXT NOT NULL DEFAULT '',
    due_at TEXT,
    due_has_time INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done','dropped')),
    source TEXT NOT NULL CHECK (source IN ('chat','tool','capture','import')),
    source_session TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_surfaced_at TEXT
);
CREATE INDEX IF NOT EXISTS commitments_open_due ON commitments(status, due_at);
CREATE TABLE IF NOT EXISTS people (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    aliases TEXT NOT NULL DEFAULT '[]',
    relation TEXT NOT NULL DEFAULT '',
    birthday TEXT,
    notes TEXT NOT NULL DEFAULT '',
    last_contact_at TEXT,
    source TEXT NOT NULL DEFAULT 'tool',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_surfaced_at TEXT
);
CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    cadence TEXT NOT NULL DEFAULT '',
    weekdays TEXT NOT NULL DEFAULT '',
    interval_days INTEGER,
    anchor_date TEXT,
    month_day INTEGER,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused')),
    source TEXT NOT NULL DEFAULT 'tool',
    evidence TEXT NOT NULL DEFAULT '',
    last_done_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    key = str(p)
    if key not in _init_done:
        with _write_lock:
            if key not in _init_done:
                p.parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(str(p), timeout=5.0)
                try:
                    con.execute("PRAGMA journal_mode=WAL")
                    con.executescript(_SCHEMA)
                    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    con.commit()
                finally:
                    con.close()
                _init_done.add(key)
    con = sqlite3.connect(str(p), timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def _reader(path: Path | None = None):
    con = _connect(path)
    try:
        yield con
    finally:
        con.close()


@contextmanager
def _writer(path: Path | None = None):
    with _write_lock:
        con = _connect(path)
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def exists(path: Path | None = None) -> bool:
    """Whether the store has been created — a read path that finds no file has
    nothing to show and must not create one."""
    return (Path(path) if path else db_path()).exists()


# ── commitments ─────────────────────────────────────────────────────────────

_STOP = frozenset("""a an the to and or of for on in at by with i i'll ill ill' me my
you your we us it its is be will would should shall must need needs going gonna
remind reminder please lloyd alan about that this next week day today tomorrow""".split())


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower())
            if w not in _STOP and len(w) > 1}


def similarity(a: str, b: str) -> float:
    wa, wb = _content_words(a), _content_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _row(r: sqlite3.Row | None) -> Optional[dict]:
    if r is None:
        return None
    d = dict(r)
    if "due_has_time" in d:
        d["due_has_time"] = bool(d["due_has_time"])
    if "aliases" in d:
        try:
            d["aliases"] = json.loads(d["aliases"] or "[]")
        except ValueError:
            d["aliases"] = []
    return d


def find_duplicate(text: str, counterparty: str = "", *, path: Path | None = None,
                   threshold: float = DEDUPE_JACCARD) -> Optional[dict]:
    """The open commitment `text` restates, if any."""
    cp = (counterparty or "").strip().lower()
    best, best_s = None, 0.0
    for c in list_commitments(status="open", limit=500, path=path):
        other_cp = (c.get("counterparty") or "").strip().lower()
        if cp and other_cp and cp != other_cp:
            continue
        s = similarity(text, c["text"])
        if s >= threshold and s > best_s:
            best, best_s = c, s
    return best


def add_commitment(text: str, *, owner: str = "alan", counterparty: str = "",
                   due: Any = None, source: str = "tool", source_session: str = "",
                   evidence: str = "", now: datetime | None = None,
                   dedupe: bool = True, path: Path | None = None) -> dict:
    """Add one open commitment; returns it with `duplicate_of` set when an open
    one already says the same thing (nothing is written then)."""
    text = " ".join(str(text or "").split())
    if not text:
        raise ValueError("a commitment needs text")
    owner = (owner or "alan").strip().lower()
    if owner not in OWNERS:
        raise ValueError(f"owner must be one of {OWNERS}")
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    due_at, has_time = normalize_due(due)
    counterparty = " ".join(str(counterparty or "").split())
    if dedupe:
        dup = find_duplicate(text, counterparty, path=path)
        if dup is not None:
            return dict(dup, duplicate_of=dup["id"])
    stamp = _iso(now or utcnow())
    with _writer(path) as con:
        cur = con.execute(
            "INSERT INTO commitments (text, owner, counterparty, due_at, due_has_time, "
            "status, source, source_session, evidence, created_at, updated_at) "
            "VALUES (?,?,?,?,?, 'open', ?,?,?,?,?)",
            (text, owner, counterparty, due_at, int(has_time), source,
             str(source_session or ""), str(evidence or ""), stamp, stamp))
        cid = cur.lastrowid
    return get_commitment(cid, path=path)


def get_commitment(cid: int, *, path: Path | None = None) -> Optional[dict]:
    with _reader(path) as con:
        return _row(con.execute("SELECT * FROM commitments WHERE id=?", (int(cid),)).fetchone())


def list_commitments(*, status: str | None = "open", owner: str | None = None,
                     due_before: datetime | None = None, include_undated: bool = True,
                     limit: int = 50, path: Path | None = None) -> list[dict]:
    """Commitments, dated ones first by due date, then undated by age."""
    where, args = [], []
    if status and status != "all":
        where.append("status=?")
        args.append(status)
    if owner:
        where.append("owner=?")
        args.append(owner)
    if due_before is not None:
        clause = "(due_at IS NOT NULL AND due_at <= ?)"
        if include_undated:
            clause = f"({clause} OR due_at IS NULL)"
        where.append(clause)
        args.append(_iso(due_before))
    sql = "SELECT * FROM commitments"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY due_at IS NULL, due_at, created_at LIMIT ?"
    args.append(max(1, int(limit)))
    with _reader(path) as con:
        return [_row(r) for r in con.execute(sql, args).fetchall()]


_UPDATABLE = {"text", "owner", "counterparty", "due", "status", "evidence"}


def update_commitment(cid: int, *, now: datetime | None = None,
                      path: Path | None = None, **fields) -> dict:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"unknown field(s) {sorted(unknown)}")
    cur = get_commitment(cid, path=path)
    if cur is None:
        raise KeyError(f"no commitment #{cid}")
    sets, args = [], []
    if "text" in fields:
        t = " ".join(str(fields["text"] or "").split())
        if not t:
            raise ValueError("text cannot be empty")
        sets.append("text=?"); args.append(t)
    if "owner" in fields:
        o = str(fields["owner"] or "").strip().lower()
        if o not in OWNERS:
            raise ValueError(f"owner must be one of {OWNERS}")
        sets.append("owner=?"); args.append(o)
    if "counterparty" in fields:
        sets.append("counterparty=?"); args.append(" ".join(str(fields["counterparty"] or "").split()))
    if "due" in fields:
        due_at, has_time = normalize_due(fields["due"])
        sets += ["due_at=?", "due_has_time=?"]; args += [due_at, int(has_time)]
    if "status" in fields:
        s = str(fields["status"] or "").strip().lower()
        if s not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        sets.append("status=?"); args.append(s)
    if "evidence" in fields:
        sets.append("evidence=?"); args.append(str(fields["evidence"] or ""))
    if not sets:
        return cur
    sets.append("updated_at=?"); args.append(_iso(now or utcnow()))
    with _writer(path) as con:
        con.execute(f"UPDATE commitments SET {', '.join(sets)} WHERE id=?", (*args, int(cid)))
    return get_commitment(cid, path=path)


def complete_commitment(cid: int, *, dropped: bool = False, now: datetime | None = None,
                        path: Path | None = None) -> dict:
    return update_commitment(cid, status="dropped" if dropped else "done", now=now, path=path)


def mark_surfaced(commitment_ids: Iterable[int] = (), people: Iterable[str] = (), *,
                  now: datetime | None = None, path: Path | None = None) -> None:
    stamp = _iso(now or utcnow())
    cids, names = [int(c) for c in commitment_ids], [str(n) for n in people]
    if not cids and not names:
        return
    with _writer(path) as con:
        for c in cids:
            con.execute("UPDATE commitments SET last_surfaced_at=? WHERE id=?", (stamp, c))
        for n in names:
            con.execute("UPDATE people SET last_surfaced_at=? WHERE name=?", (stamp, n))


# ── people ──────────────────────────────────────────────────────────────────

def _norm_name(name: str) -> str:
    return " ".join(str(name or "").split())


def get_person(name: str, *, path: Path | None = None) -> Optional[dict]:
    """By name (case-insensitive), then by alias, then by a unique first name."""
    n = _norm_name(name)
    if not n:
        return None
    with _reader(path) as con:
        hit = con.execute("SELECT * FROM people WHERE name=?", (n,)).fetchone()
        if hit is not None:
            return _row(hit)
        rows = [_row(r) for r in con.execute("SELECT * FROM people").fetchall()]
    low = n.lower()
    for r in rows:
        if any(low == str(a).lower() for a in r.get("aliases") or []):
            return r
    firsts = [r for r in rows if r["name"].split()[0].lower() == low]
    return firsts[0] if len(firsts) == 1 else None


def list_people(*, path: Path | None = None) -> list[dict]:
    with _reader(path) as con:
        return [_row(r) for r in con.execute("SELECT * FROM people ORDER BY name").fetchall()]


def upsert_person(name: str, *, aliases: Iterable[str] | None = None, relation: str | None = None,
                  birthday: Any = None, notes: str | None = None, append_note: str | None = None,
                  last_contact: Any = None, source: str = "tool", overwrite: bool = True,
                  now: datetime | None = None, path: Path | None = None) -> dict:
    """Create or merge one person. Aliases are unioned; `append_note` adds a line
    to the notes rather than replacing them. With `overwrite=False` (the capture
    and import paths) a field that already holds a value is left alone, so a
    guess never replaces what Alan typed."""
    n = _norm_name(name)
    if not n:
        raise ValueError("a person needs a name")
    bday = normalize_birthday(birthday) if birthday not in (None, "") else None
    contact = parse_instant(last_contact) if last_contact not in (None, "") else None
    if last_contact not in (None, "") and contact is None:
        raise ValueError(f"unreadable last_contact {last_contact!r}")
    stamp = _iso(now or utcnow())
    existing = get_person(n, path=path)
    with _writer(path) as con:
        if existing is None:
            con.execute(
                "INSERT INTO people (name, aliases, relation, birthday, notes, last_contact_at, "
                "source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (n, json.dumps(sorted({_norm_name(a) for a in (aliases or []) if _norm_name(a)})),
                 _norm_name(relation or ""), bday,
                 "\n".join(x for x in ((notes or "").strip(), (append_note or "").strip()) if x),
                 _iso(contact) if contact else None, source, stamp, stamp))
            key = n
        else:
            key = existing["name"]
            al = sorted({*existing.get("aliases", []),
                         *(_norm_name(a) for a in (aliases or []) if _norm_name(a))} - {key})
            rel, bd, nt = existing["relation"], existing["birthday"], existing["notes"]
            if relation and (overwrite or not rel):
                rel = _norm_name(relation)
            if bday and (overwrite or not bd):
                bd = bday
            if notes is not None and (overwrite or not nt):
                nt = notes.strip()
            if append_note and append_note.strip() and append_note.strip() not in (nt or ""):
                nt = f"{nt}\n{append_note.strip()}" if nt else append_note.strip()
            lc = existing["last_contact_at"]
            if contact and (lc is None or _iso(contact) > lc):
                lc = _iso(contact)
            con.execute(
                "UPDATE people SET aliases=?, relation=?, birthday=?, notes=?, "
                "last_contact_at=?, updated_at=? WHERE name=?",
                (json.dumps(al), rel, bd, nt, lc, stamp, key))
    return get_person(key, path=path)


def upcoming_birthdays(today: date, days: int = 7, *, path: Path | None = None) -> list[dict]:
    """People whose birthday falls in [today, today+days), soonest first, each
    with `next_birthday` (date), `days_until` and `turns` (age, or None)."""
    out = []
    for p in list_people(path=path):
        if not p.get("birthday"):
            continue
        nb = next_birthday(p["birthday"], today)
        if nb is None:
            continue
        occ, age = nb
        delta = (occ - today).days
        if 0 <= delta < days:
            out.append(dict(p, next_birthday=occ, days_until=delta, turns=age))
    out.sort(key=lambda p: (p["days_until"], p["name"]))
    return out


# ── routines ────────────────────────────────────────────────────────────────

def _norm_weekdays(value: Any) -> str:
    if value in (None, ""):
        return ""
    items = value if isinstance(value, (list, tuple)) else re.split(r"[,\s/]+", str(value))
    out = []
    for it in items:
        k = str(it).strip().lower()[:3]
        if not k:
            continue
        if k not in WEEKDAYS:
            raise ValueError(f"weekday {it!r} is not one of {WEEKDAYS}")
        if k not in out:
            out.append(k)
    return ",".join(sorted(out, key=WEEKDAYS.index))


def add_routine(text: str, *, cadence: str = "", weekdays: Any = None,
                interval_days: int | None = None, anchor_date: Any = None,
                month_day: int | None = None, source: str = "tool", evidence: str = "",
                now: datetime | None = None, path: Path | None = None) -> dict:
    text = " ".join(str(text or "").split())
    if not text:
        raise ValueError("a routine needs text")
    wd = _norm_weekdays(weekdays)
    iv = int(interval_days) if interval_days not in (None, "", 0) else None
    if iv is not None and iv < 1:
        raise ValueError("interval_days must be >= 1")
    anchor = None
    if anchor_date not in (None, ""):
        try:
            anchor = date.fromisoformat(str(anchor_date)[:10]).isoformat()
        except ValueError:
            raise ValueError(f"anchor_date {anchor_date!r} must be YYYY-MM-DD") from None
    if iv is not None and anchor is None:
        anchor = local_date(now or utcnow()).isoformat()
    md = int(month_day) if month_day not in (None, "", 0) else None
    if md is not None and not 1 <= md <= 31:
        raise ValueError("month_day must be 1..31")
    stamp = _iso(now or utcnow())
    with _writer(path) as con:
        cur = con.execute(
            "INSERT INTO routines (text, cadence, weekdays, interval_days, anchor_date, month_day, "
            "status, source, evidence, created_at, updated_at) VALUES (?,?,?,?,?,?, 'active', ?,?,?,?)",
            (text, " ".join(str(cadence or "").split()), wd, iv, anchor, md, source,
             str(evidence or ""), stamp, stamp))
        rid = cur.lastrowid
    with _reader(path) as con:
        return _row(con.execute("SELECT * FROM routines WHERE id=?", (rid,)).fetchone())


def list_routines(*, status: str | None = "active", path: Path | None = None) -> list[dict]:
    sql, args = "SELECT * FROM routines", []
    if status and status != "all":
        sql += " WHERE status=?"
        args.append(status)
    with _reader(path) as con:
        return [_row(r) for r in con.execute(sql + " ORDER BY id", args).fetchall()]


def routine_due_on(r: dict, day: date) -> bool:
    """Whether a routine's machine-readable rule falls on `day`. A routine with
    no rule (only a free-text cadence) is never "due" — nothing to compute from."""
    if r.get("status", "active") != "active":
        return False
    if r.get("weekdays") and WEEKDAYS[day.weekday()] in r["weekdays"].split(","):
        if not r.get("interval_days"):
            return True
    if r.get("interval_days") and r.get("anchor_date"):
        try:
            anchor = date.fromisoformat(r["anchor_date"])
        except ValueError:
            return False
        delta = (day - anchor).days
        if delta >= 0 and delta % int(r["interval_days"]) == 0:
            return True
    if r.get("month_day") and day.day == int(r["month_day"]):
        return True
    return False
