"""Topic watches: short-lived recurring checks Alan asks for in one sentence.

"Keep an eye on GR00T N2", "check daily for news about Qwen4 Flash", "let me know
if this page changes". A watch is recurring like an autonomy task, but it has an
expiry and is created from chat, so it is not one: autonomy tasks are
recurring-only vault files Alan arms by hand, and a watch that needed a vault
file and an arming step would not be "one sentence". This module is the
lightweight registry instead — one SQLite file under the data root
(`app.paths.WATCHES_DB`), and **this module is its only writer**: the chat tools
(`agent_mcp/watches.py`), the worker source (`workers/sources/watch.py`) and the
CLI (`python -m app.watches`) all call the functions below.

The split the rest of the fleet learned the hard way (`domain-research`: 142 notes
written from memory, 90 empty, 5 citing any URL) is kept here:

* **The model judges, Python does the plumbing.** A `topic` watch runs one real,
  visible session (`run_prompt_in_session`, Inner Voice on) that searches and
  reads; it returns `{new_items, summary, searched}` through the harness
  finalizer. Everything after that — dedupe against what was already reported,
  the URL-grounding check, the vault note, the delivery — is deterministic code
  here, never reproduced by the model.
* **Every reported item carries a URL the session actually saw.**
  `grounded_urls()` reads the session's own transcript (inline tool results and
  the spilled `<persisted-output>` files) and collects every URL an
  `http_search` result named or an `http_fetch` call fetched or returned.
  `filter_items()` drops any item whose normalised URL is not in that set, and
  records why — an item the model remembered rather than found is not news.
* **"New" is a set, not a judgement.** Each reported item is remembered as
  `u:<normalised url>` and, for a title long enough to be distinctive,
  `t:<title hash>`; an item matching either is dropped as `seen`.

A `page` watch is the monitor-mode shape (#5029, `app/autonomy_monitor.py`): the
page is fetched through the same egress-judged bounded GET, reduced to text, and
hashed; only a moved hash opens a session, to say what changed.

Times are stored as UTC ISO strings. `run_at` is a local wall-clock time
(default 06:30, so a daily digest is waiting in the morning); `until` defaults
to 30 days out and is clamped to `max_days` (180).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from app import paths

logger = logging.getLogger("lloyd.watches")

KINDS = ("topic", "page")
STATUSES = ("active", "paused", "expired", "stopped")
#: `notify` → the `app.delivery` urgency. `note` is the default: a digest that
#: never makes a sound (delivery's `low` is note-only).
NOTIFY_URGENCY = {"note": "low", "desk": "normal", "phone": "high"}
SOURCE = "watch"

DEFAULTS: dict[str, Any] = {
    "max_active": 20,            # active + paused watches at once
    "daily_max_runs": 24,        # model sessions per local day, all watches together
    "default_days": 30,          # `until` when none is given
    "max_days": 180,             # `until` is clamped to this
    "run_at": "06:30",           # local time a daily/weekly watch runs
    "max_turns": 40,
    "seen_in_prompt": 40,        # how many already-reported items the turn is shown
    "max_items_per_run": 12,     # kept items per run, after filtering
    "retry_backoff_seconds": 3600,
    "max_failures": 3,           # consecutive failures before the cycle is forfeited
    "notes_dir": "knowledge/watches",
    "first_run_lookback_days": 14,
    "page_max_bytes": 262_144,
    "page_timeout_seconds": 30,
    "page_max_chars": 20_000,    # extracted page text kept for the next diff
}

MAX_QUERIES = 6
MAX_URLS = 6
_TOPIC_MAX = 120
_BRIEF_MAX = 1000
_QUERY_MAX = 200


class WatchError(ValueError):
    """A request this registry refuses, worded for the person who asked."""


def config() -> dict:
    """`DEFAULTS` overlaid with `workers.sources.watch`. Never raises."""
    out = dict(DEFAULTS)
    try:
        from app.config import CONFIG
        raw = (((CONFIG.get("workers") or {}).get("sources") or {}).get(SOURCE)) or {}
    except Exception:  # noqa: BLE001 — an unreadable config is the defaults
        raw = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in DEFAULTS and value is not None:
                out[key] = value
    return out


# ── time ─────────────────────────────────────────────────────────────────────

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _local_tz(tz: Optional[tzinfo]) -> tzinfo:
    return tz or datetime.now().astimezone().tzinfo or timezone.utc


def parse_run_at(value: Any) -> str:
    """`"6:30"`, `"06:30"`, `"7"`, `"7am"`, `"18:05"` → `"HH:MM"`."""
    text = str(value or "").strip().lower().replace(".", ":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text)
    if not m:
        raise WatchError(f"run_at {value!r} is not a time of day like 06:30")
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "pm" and hour < 12:
        hour += 12
    if m.group(3) == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise WatchError(f"run_at {value!r} is not a time of day like 06:30")
    return f"{hour:02d}:{minute:02d}"


def parse_cadence(value: Any) -> tuple[str, int]:
    """`(canonical, hours)`. `daily`, `weekly`, `hourly`, `every 6h`, `12h`, `every 3 hours`.

    `daily` and `weekly` run at the watch's `run_at`; an hourly cadence runs that
    many hours after the last run. Hours are clamped to 1..168.
    """
    text = " ".join(str(value or "daily").strip().lower().split())
    if text in ("", "daily", "day", "every day", "once a day", "24h", "every 24h"):
        return "daily", 24
    if text in ("weekly", "week", "every week", "once a week"):
        return "weekly", 168
    if text in ("hourly", "every hour"):
        return "every 1h", 1
    m = re.fullmatch(r"(?:every\s+)?(\d{1,3})\s*(?:h|hr|hrs|hour|hours)", text)
    if not m:
        raise WatchError(f"cadence {value!r}: use daily, weekly, or every N hours "
                         "(e.g. 'every 6h')")
    hours = max(1, min(int(m.group(1)), 168))
    if hours == 24:
        return "daily", 24
    return f"every {hours}h", hours


def parse_until(value: Any, *, now: Optional[datetime] = None,
                tz: Optional[tzinfo] = None, cfg: Optional[dict] = None) -> datetime:
    """The expiry instant. A date (`2027-01-15`, end of that local day), an ISO
    instant, or a span from now (`30d`, `+2w`, `3 months`, `in 10 days`).
    Clamped to `max_days` from now; never in the past."""
    cfg = cfg or config()
    now = now or utcnow()
    tz = _local_tz(tz)
    ceiling = now + timedelta(days=int(cfg["max_days"]))
    if value in (None, ""):
        out = now + timedelta(days=int(cfg["default_days"]))
    else:
        text = " ".join(str(value).strip().lower().split()).lstrip("+")
        text = re.sub(r"^(in|for)\s+", "", text)
        m = re.fullmatch(r"(\d{1,4})\s*(d|day|days|w|wk|week|weeks|m|mo|month|months)",
                         text)
        if m:
            n, unit = int(m.group(1)), m.group(2)
            days = n * (7 if unit.startswith("w") else 30 if unit.startswith("m") else 1)
            out = now + timedelta(days=days)
        else:
            try:
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                    day = datetime.fromisoformat(text)
                    out = day.replace(hour=23, minute=59, second=0, tzinfo=tz)
                else:
                    out = datetime.fromisoformat(str(value).strip())
                    out = out if out.tzinfo else out.replace(tzinfo=tz)
            except ValueError:
                raise WatchError(f"until {value!r}: give a date (2027-01-15) or a "
                                 "span (30d, 2w, 3 months)") from None
    if out <= now:
        raise WatchError(f"until {value!r} is already past")
    return min(out, ceiling).astimezone(timezone.utc)


# ── text normalisation ───────────────────────────────────────────────────────

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60] or "watch"


_TRACKING_PARAMS = re.compile(r"^(utm_.*|fbclid|gclid|mc_cid|mc_eid|ref|ref_src|"
                              r"source|si|igshid|cmpid|_hsenc|_hsmi)$", re.I)


def normalize_url(url: Any) -> str:
    """Scheme-less, `www.`-less, tracking-param-less, fragment-less, no trailing `/`.

    `""` for anything that is not an http(s) URL. Two spellings of one page —
    `https://www.x.com/a/?utm_source=y#top` and `http://x.com/a` — map to one key.
    """
    s = str(url or "").strip().strip("<>").rstrip(".,;:!?'\"")
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parts.port
    except ValueError:
        return ""
    if port and port not in (80, 443):
        host = f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path or "").rstrip("/")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                             if not _TRACKING_PARAMS.match(k)))
    return host + path + (f"?{query}" if query else "")


def title_key(title: Any) -> str:
    """A hash of the title's words, or `""` when the title is too generic to dedupe on.

    "Release notes" on two different repos is two items; a title of four words
    or twenty characters is distinctive enough that the same story syndicated at
    a second URL is caught.
    """
    words = re.findall(r"[a-z0-9]+", str(title or "").lower())
    norm = " ".join(words)
    if len(words) < 4 and len(norm) < 20:
        return ""
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def item_keys(item: dict) -> list[str]:
    keys = []
    u = normalize_url(item.get("url"))
    if u:
        keys.append(f"u:{u}")
    t = title_key(item.get("title"))
    if t:
        keys.append(f"t:{t}")
    return keys


def _one_line(value: Any, cap: int) -> str:
    return " ".join(str(value or "").split())[:cap]


def derive_queries(topic: str) -> list[str]:
    """Default search strings for a topic given none: the name, quoted, plus two
    news-shaped variants. DuckDuckGo honours quotes, so the first one keeps a
    two-word model name from matching either word alone."""
    t = _one_line(topic, _TOPIC_MAX)
    return [f'"{t}"', f"{t} news", f"{t} release announcement"]


def default_brief(topic: str) -> str:
    return (f"Concrete new developments about {topic}: releases, papers, model or "
            "code drops, benchmarks, official announcements, credible reporting. "
            "Ignore rehashes of older news, listicles, SEO pages, and speculation "
            "with no source.")


# ── the store ────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    topic TEXT NOT NULL,
    brief TEXT NOT NULL DEFAULT '',
    queries_json TEXT NOT NULL DEFAULT '[]',
    urls_json TEXT NOT NULL DEFAULT '[]',
    kind TEXT NOT NULL DEFAULT 'topic',
    cadence TEXT NOT NULL DEFAULT 'daily',
    run_at TEXT NOT NULL DEFAULT '06:30',
    until TEXT NOT NULL,
    notify TEXT NOT NULL DEFAULT 'note',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    last_run_at TEXT,
    last_attempt_at TEXT,
    failures INTEGER NOT NULL DEFAULT 0,
    run_requested_at TEXT,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS seen (
    watch_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (watch_id, key)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,
    n_new INTEGER NOT NULL DEFAULT 0,
    n_dropped INTEGER NOT NULL DEFAULT 0,
    used_session INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    items_json TEXT NOT NULL DEFAULT '[]',
    dropped_json TEXT NOT NULL DEFAULT '[]',
    searched_json TEXT NOT NULL DEFAULT '[]',
    note_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pages (
    watch_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    hash TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (watch_id, url)
);
CREATE INDEX IF NOT EXISTS runs_by_watch ON runs (watch_id, id);
CREATE INDEX IF NOT EXISTS runs_by_start ON runs (started_at);
"""

_LIVE = ("active", "paused")


def _row(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    out = dict(row)
    for key in ("queries", "urls"):
        try:
            out[key] = json.loads(out.pop(f"{key}_json") or "[]")
        except ValueError:
            out[key] = []
    return out


class WatchStore:
    """The registry. Two processes write it (backend worker, aggregator tools),
    both through this class: WAL, a short busy timeout, one row per statement."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else paths.WATCHES_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    # ── reads ────────────────────────────────────────────────────────────────

    def get(self, ref: Any) -> Optional[dict]:
        """By id (int or digit string) or slug; a slug names the newest such watch."""
        with self._connect() as conn:
            text = str(ref or "").strip().lstrip("#")
            if text.isdigit():
                row = conn.execute("SELECT * FROM watches WHERE id = ?", (int(text),)).fetchone()
            else:
                row = conn.execute("SELECT * FROM watches WHERE slug = ? ORDER BY id DESC",
                                   (slugify(text),)).fetchone()
        return _row(row)

    def require(self, ref: Any) -> dict:
        w = self.get(ref)
        if w is None:
            raise WatchError(f"no watch {ref!r}; watch_list shows the ids")
        return w

    def list(self, statuses: Optional[Iterable[str]] = None) -> list[dict]:
        with self._connect() as conn:
            if statuses:
                st = list(statuses)
                rows = conn.execute(
                    f"SELECT * FROM watches WHERE status IN ({','.join('?' * len(st))}) "
                    "ORDER BY id", st).fetchall()
            else:
                rows = conn.execute("SELECT * FROM watches ORDER BY id").fetchall()
        return [_row(r) for r in rows]

    def seen_keys(self, watch_id: int) -> set[str]:
        with self._connect() as conn:
            return {r["key"] for r in conn.execute(
                "SELECT key FROM seen WHERE watch_id = ?", (watch_id,))}

    def recent_seen(self, watch_id: int, limit: int = 40) -> list[dict]:
        """Newest reported items, one row per URL, for the prompt's do-not-repeat list."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT title, url, first_seen_at FROM seen WHERE watch_id = ? "
                "AND key LIKE 'u:%' ORDER BY first_seen_at DESC, rowid DESC LIMIT ?",
                (watch_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def runs(self, watch_id: int, limit: int = 5) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs WHERE watch_id = ? ORDER BY id DESC "
                                "LIMIT ?", (watch_id, int(limit))).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for key in ("items", "dropped", "searched"):
                try:
                    d[key] = json.loads(d.pop(f"{key}_json") or "[]")
                except ValueError:
                    d[key] = []
            out.append(d)
        return out

    def session_runs_since(self, since: datetime) -> int:
        with self._connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM runs WHERE used_session = 1 AND started_at >= ?",
                (iso(since),)).fetchone()[0])

    def page_state(self, watch_id: int, url: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pages WHERE watch_id = ? AND url = ?",
                               (watch_id, url)).fetchone()
        return dict(row) if row else None

    # ── writes ───────────────────────────────────────────────────────────────

    def create(self, topic: str, *, brief: str = "", queries: Optional[list] = None,
               urls: Optional[list] = None, kind: str = "", cadence: Any = "daily",
               run_at: Any = None, until: Any = None, notify: str = "note",
               created_by: str = "", now: Optional[datetime] = None,
               tz: Optional[tzinfo] = None) -> dict:
        cfg = config()
        now = now or utcnow()
        topic = _one_line(topic, _TOPIC_MAX)
        if not topic:
            raise WatchError("a watch needs a topic")
        urls = _clean_urls(urls)
        kind = (kind or "topic").strip().lower()
        if kind not in KINDS:
            raise WatchError(f"kind {kind!r}: one of {', '.join(KINDS)}")
        if kind == "page" and not urls:
            raise WatchError("a page watch needs at least one url")
        notify = (notify or "note").strip().lower()
        if notify not in NOTIFY_URGENCY:
            raise WatchError(f"notify {notify!r}: one of {', '.join(NOTIFY_URGENCY)}")
        cadence_c, _ = parse_cadence(cadence)
        run_at_c = parse_run_at(run_at or cfg["run_at"])
        until_dt = parse_until(until, now=now, tz=tz, cfg=cfg)
        queries = _clean_queries(queries) or (derive_queries(topic) if kind == "topic" else [])
        brief = _one_line(brief, _BRIEF_MAX) or (default_brief(topic) if kind == "topic" else "")
        slug = slugify(topic)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                live = conn.execute(
                    "SELECT id, topic, status FROM watches WHERE status IN ('active','paused')"
                ).fetchall()
                for row in live:
                    if slugify(row["topic"]) == slug:
                        raise WatchError(
                            f"watch #{row['id']} already covers {row['topic']!r} "
                            f"({row['status']}); update or extend it instead")
                if len(live) >= int(cfg["max_active"]):
                    raise WatchError(
                        f"{len(live)} watches are already live (max_active "
                        f"{cfg['max_active']}); stop one first")
                cur = conn.execute(
                    "INSERT INTO watches (slug, topic, brief, queries_json, urls_json, kind, "
                    "cadence, run_at, until, notify, status, created_at, updated_at, "
                    "created_by) VALUES (?,?,?,?,?,?,?,?,?,?, 'active', ?, ?, ?)",
                    (slug, topic, brief, json.dumps(queries), json.dumps(urls), kind,
                     cadence_c, run_at_c, iso(until_dt), notify, iso(now), iso(now),
                     _one_line(created_by, 80)))
                new_id = cur.lastrowid
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self.require(new_id)

    def update(self, ref: Any, *, now: Optional[datetime] = None,
               tz: Optional[tzinfo] = None, **changes: Any) -> dict:
        """Change any of brief, queries, urls, cadence, run_at, until, notify, status.

        A new `until` on an expired watch re-activates it: "extend" is the same
        verb whether or not the watch has lapsed yet.
        """
        cfg = config()
        now = now or utcnow()
        w = self.require(ref)
        cols: dict[str, Any] = {}
        if changes.get("brief") is not None:
            cols["brief"] = _one_line(changes["brief"], _BRIEF_MAX)
        if changes.get("queries") is not None:
            cols["queries_json"] = json.dumps(_clean_queries(changes["queries"]))
        if changes.get("urls") is not None:
            cols["urls_json"] = json.dumps(_clean_urls(changes["urls"]))
        if changes.get("cadence") is not None:
            cols["cadence"] = parse_cadence(changes["cadence"])[0]
        if changes.get("run_at") is not None:
            cols["run_at"] = parse_run_at(changes["run_at"])
        if changes.get("notify") is not None:
            notify = str(changes["notify"]).strip().lower()
            if notify not in NOTIFY_URGENCY:
                raise WatchError(f"notify {notify!r}: one of {', '.join(NOTIFY_URGENCY)}")
            cols["notify"] = notify
        status = changes.get("status")
        if changes.get("until") is not None:
            cols["until"] = iso(parse_until(changes["until"], now=now, tz=tz, cfg=cfg))
            if w["status"] == "expired" and status is None:
                status = "active"
        if status is not None:
            status = str(status).strip().lower()
            if status not in STATUSES:
                raise WatchError(f"status {status!r}: one of {', '.join(STATUSES)}")
            if status in ("active", "paused") and w["status"] not in _LIVE:
                live = len(self.list(_LIVE))
                if live >= int(cfg["max_active"]):
                    raise WatchError(f"{live} watches are already live; stop one first")
                if "until" not in cols and (parse_iso(w["until"]) or now) <= now:
                    raise WatchError("that watch has ended; give a new `until` to extend it")
            cols["status"] = status
            if status in ("expired", "stopped"):
                cols["ended_at"] = iso(now)
            elif w["status"] not in _LIVE:
                cols["ended_at"] = None
        if not cols:
            raise WatchError("nothing to change")
        if cols.get("urls_json") == "[]" and w["kind"] == "page":
            raise WatchError("a page watch needs at least one url")
        cols["updated_at"] = iso(now)
        with self._connect() as conn:
            conn.execute(f"UPDATE watches SET {', '.join(f'{k} = ?' for k in cols)} "
                         "WHERE id = ?", (*cols.values(), w["id"]))
        return self.require(w["id"])

    def stop(self, ref: Any, *, now: Optional[datetime] = None) -> dict:
        return self.update(ref, status="stopped", now=now)

    def request_run(self, ref: Any, *, now: Optional[datetime] = None) -> dict:
        """Ask the source to run this watch on its next tick (no wait for the slot)."""
        now = now or utcnow()
        w = self.require(ref)
        if w["status"] != "active":
            raise WatchError(f"watch #{w['id']} is {w['status']}, not active")
        with self._connect() as conn:
            conn.execute("UPDATE watches SET run_requested_at = ?, failures = 0, "
                         "last_attempt_at = NULL, updated_at = ? WHERE id = ?",
                         (iso(now), iso(now), w["id"]))
        return self.require(w["id"])

    def expire_due(self, *, now: Optional[datetime] = None) -> list[dict]:
        """Mark every live watch past its `until` expired; return those it marked."""
        now = now or utcnow()
        out = []
        for w in self.list(_LIVE):
            until = parse_iso(w["until"])
            if until and until <= now:
                with self._connect() as conn:
                    cur = conn.execute(
                        "UPDATE watches SET status = 'expired', ended_at = ?, updated_at = ? "
                        "WHERE id = ? AND status IN ('active','paused')",
                        (iso(now), iso(now), w["id"]))
                if cur.rowcount:
                    out.append(self.require(w["id"]))
        return out

    def record_run(self, watch_id: int, *, started_at: datetime, status: str,
                   kept: Optional[list] = None, dropped: Optional[list] = None,
                   summary: str = "", session_id: str = "", searched: Optional[list] = None,
                   note_path: str = "", error: str = "", used_session: bool = False,
                   now: Optional[datetime] = None) -> int:
        """One run row; on a non-failure, the kept items join `seen` and the watch's
        clock advances. A failure backs off and, after `max_failures`, forfeits
        this cycle so a broken watch cannot retry every tick forever."""
        cfg = config()
        now = now or utcnow()
        kept = kept or []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "INSERT INTO runs (watch_id, started_at, finished_at, status, n_new, "
                    "n_dropped, used_session, session_id, summary, items_json, dropped_json, "
                    "searched_json, note_path, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (watch_id, iso(started_at), iso(now), status, len(kept),
                     len(dropped or []), int(bool(used_session)), session_id or "",
                     _one_line(summary, 1000), json.dumps(kept, ensure_ascii=False),
                     json.dumps(dropped or [], ensure_ascii=False),
                     json.dumps(searched or [], ensure_ascii=False), note_path or "",
                     _one_line(error, 500)))
                run_id = cur.lastrowid
                if status == "failed":
                    row = conn.execute("SELECT failures FROM watches WHERE id = ?",
                                       (watch_id,)).fetchone()
                    failures = int(row["failures"] if row else 0) + 1
                    if failures >= int(cfg["max_failures"]):
                        conn.execute(
                            "UPDATE watches SET failures = 0, last_attempt_at = ?, "
                            "last_run_at = ?, run_requested_at = NULL, updated_at = ? "
                            "WHERE id = ?", (iso(now), iso(now), iso(now), watch_id))
                    else:
                        conn.execute(
                            "UPDATE watches SET failures = ?, last_attempt_at = ?, "
                            "updated_at = ? WHERE id = ?",
                            (failures, iso(now), iso(now), watch_id))
                else:
                    for item in kept:
                        for key in item_keys(item):
                            conn.execute(
                                "INSERT OR IGNORE INTO seen (watch_id, key, title, url, "
                                "first_seen_at) VALUES (?,?,?,?,?)",
                                (watch_id, key, _one_line(item.get("title"), 300),
                                 str(item.get("url") or "")[:1000], iso(now)))
                    conn.execute(
                        "UPDATE watches SET last_run_at = ?, last_attempt_at = ?, "
                        "failures = 0, run_requested_at = NULL, updated_at = ? WHERE id = ?",
                        (iso(now), iso(now), iso(now), watch_id))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return int(run_id)

    def save_page(self, watch_id: int, url: str, digest: str, text: str, *,
                  changed: bool, now: Optional[datetime] = None) -> None:
        now = now or utcnow()
        prev = self.page_state(watch_id, url)
        changed_at = iso(now) if (changed or prev is None) else prev["changed_at"]
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO pages (watch_id, url, hash, text, observed_at, changed_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(watch_id, url) DO UPDATE SET "
                "hash = excluded.hash, text = excluded.text, "
                "observed_at = excluded.observed_at, changed_at = excluded.changed_at",
                (watch_id, url, digest, text, iso(now), changed_at))


def _clean_queries(queries: Any) -> list[str]:
    if isinstance(queries, str):
        queries = [q for q in re.split(r"[\n;]", queries)]
    out: list[str] = []
    for q in queries or []:
        q = _one_line(q, _QUERY_MAX)
        if q and q not in out:
            out.append(q)
    return out[:MAX_QUERIES]


def _clean_urls(urls: Any) -> list[str]:
    if isinstance(urls, str):
        urls = re.split(r"[\s,]+", urls)
    out: list[str] = []
    for u in urls or []:
        u = str(u or "").strip()
        if not u:
            continue
        if not normalize_url(u):
            raise WatchError(f"{u!r} is not an http(s) URL")
        if u not in out:
            out.append(u)
    return out[:MAX_URLS]


_STORE: Optional[WatchStore] = None


def store() -> WatchStore:
    """The process-wide registry, opened lazily (a module-level instance would
    create the live file at import, which a test must never do)."""
    global _STORE
    if _STORE is None or _STORE.path != paths.WATCHES_DB:
        _STORE = WatchStore()
    return _STORE


# ── scheduling ───────────────────────────────────────────────────────────────

def _slot(now: datetime, run_at: str, tz: tzinfo) -> datetime:
    """The most recent local `run_at` at or before `now`."""
    hour, minute = (int(p) for p in run_at.split(":"))
    local = now.astimezone(tz)
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > local:
        slot -= timedelta(days=1)
    return slot


def next_due_at(w: dict, *, now: Optional[datetime] = None,
                tz: Optional[tzinfo] = None) -> Optional[datetime]:
    """When this watch next becomes due (`now` when it already is), or None."""
    now = now or utcnow()
    tz = _local_tz(tz)
    if w.get("status") != "active":
        return None
    until = parse_iso(w.get("until"))
    if until and until <= now:
        return None
    if w.get("run_requested_at") or not w.get("last_run_at"):
        due = now
    else:
        last = parse_iso(w["last_run_at"]) or now
        kind, hours = parse_cadence(w.get("cadence"))
        if kind.startswith("every"):
            due = last + timedelta(hours=hours)
        else:
            slot = _slot(now, w.get("run_at") or "06:30", tz)
            due = slot if last < slot else slot + timedelta(days=1)
            if kind == "weekly":
                while due - last < timedelta(days=6, hours=12):
                    due += timedelta(days=1)
    if int(w.get("failures") or 0) > 0 and w.get("last_attempt_at"):
        attempt = parse_iso(w["last_attempt_at"]) or now
        retry = attempt + timedelta(seconds=int(config()["retry_backoff_seconds"])
                                    * int(w["failures"]))
        due = max(due, retry)
    if until and due >= until:
        return None
    return max(due, now) if due <= now else due


def is_due(w: dict, *, now: Optional[datetime] = None, tz: Optional[tzinfo] = None) -> bool:
    now = now or utcnow()
    due = next_due_at(w, now=now, tz=tz)
    return due is not None and due <= now


def due_watches(st: WatchStore, *, now: Optional[datetime] = None,
                tz: Optional[tzinfo] = None) -> list[dict]:
    now = now or utcnow()
    return [w for w in st.list(("active",)) if is_due(w, now=now, tz=tz)]


def day_start(now: datetime, tz: Optional[tzinfo] = None) -> datetime:
    local = now.astimezone(_local_tz(tz))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


# ── grounding: which URLs did the session actually see ─────────────────────

_URL_RE = re.compile(r"https?://[^\s\"'<>\\\[\](){}`|^]+")
#: The tools whose results are evidence that a URL exists and was seen. A URL
#: the model typed into its own final answer is not on this list on purpose.
GROUNDING_TOOLS = frozenset({"http_search", "http_fetch"})
_SPILL_CAP = 4_000_000


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _bare_tool(name: Any) -> str:
    return str(name or "").split("__")[-1]


def _spilled_text(msg: dict, text: str, sessions_dir: Path) -> str:
    """The full result a `<persisted-output>` pointer names, when it lives under
    the sessions directory; the inline text otherwise."""
    stats = msg.get("stats") if isinstance(msg.get("stats"), dict) else {}
    path = str(stats.get("persisted_path") or "")
    if not path:
        try:
            from app.transcript_entries import persisted_path_of
            path = persisted_path_of(text)
        except Exception:  # noqa: BLE001
            path = ""
    if not path:
        return text
    try:
        p = Path(path).resolve()
        if not p.is_relative_to(sessions_dir.resolve()) or not p.is_file():
            return text
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            return text + "\n" + fh.read(_SPILL_CAP)
    except OSError:
        return text


def _result_is_error(msg: dict, text: str) -> bool:
    stats = msg.get("stats") if isinstance(msg.get("stats"), dict) else {}
    if stats.get("is_error"):
        return True
    head = text.lstrip()[:200]
    return head.startswith('{"error"')


def grounded_urls(session_id: str, sessions_dir: Optional[Path] = None) -> set[str]:
    """Normalised URLs this session's search and fetch results put in front of it.

    Read from the transcript the chat path persisted (tool pairs are appended as
    they complete, before `done`), including the spill file of any result too
    large to sit inline. An errored result contributes nothing: a 404 page's URL
    was not seen. An `http_fetch` that answered counts its requested URL as well
    as every URL in what it returned (`final_url`, the page's own links).
    """
    sessions_dir = Path(sessions_dir) if sessions_dir else paths.SESSIONS_DIR
    path = sessions_dir / f"{session_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return set()
    calls: dict[str, tuple[str, dict]] = {}
    found: set[str] = set()
    for msg in data.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                tid = str(tc.get("id") or tc.get("call_id") or "")
                calls[tid] = (_bare_tool(fn.get("name") or tc.get("name")),
                              args if isinstance(args, dict) else {})
        elif msg.get("role") == "tool":
            name, args = calls.get(str(msg.get("tool_call_id") or ""), ("", {}))
            if name not in GROUNDING_TOOLS:
                continue
            text = _text_of(msg.get("content"))
            if _result_is_error(msg, text):
                continue
            text = _spilled_text(msg, text, sessions_dir)
            if name == "http_fetch" and args.get("url"):
                found.add(str(args["url"]))
            found.update(_URL_RE.findall(text))
    return {u for u in (normalize_url(x) for x in found) if u}


def filter_items(items: Iterable[dict], *, seen: set[str], grounded: Optional[set[str]],
                 limit: int = 12) -> tuple[list[dict], list[dict]]:
    """`(kept, dropped)`. Each dropped item carries `reason`: `no_url`, `ungrounded`,
    `seen`, `duplicate` (twice in this batch), `instruction_shaped`, `over_limit`.

    `grounded=None` skips the grounding check (a page watch, whose URL Python
    fetched itself); an empty set grounds nothing.
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    batch: set[str] = set()
    try:
        from agent_mcp import _vault_write_scan as scan
    except Exception:  # noqa: BLE001 — the scan is a filter, never a precondition
        scan = None
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        item = {
            "title": _one_line(raw.get("title"), 200),
            "url": str(raw.get("url") or "").strip()[:1000],
            "date": _one_line(raw.get("date"), 40),
            "source": _one_line(raw.get("source"), 80),
            "why_it_matters": _one_line(raw.get("why_it_matters"), 400),
        }
        url_key = normalize_url(item["url"])
        keys = item_keys(item)
        reason = ""
        if not url_key:
            reason = "no_url"
        elif grounded is not None and url_key not in grounded:
            reason = "ungrounded"
        elif any(k in seen for k in keys):
            reason = "seen"
        elif any(k in batch for k in keys):
            reason = "duplicate"
        elif scan is not None and scan.findings(
                " ".join((item["title"], item["source"], item["why_it_matters"]))):
            reason = "instruction_shaped"
        elif len(kept) >= limit:
            reason = "over_limit"
        if reason:
            dropped.append({**item, "reason": reason})
            continue
        batch.update(keys)
        kept.append(item)
    return kept, dropped


# ── the vault note ───────────────────────────────────────────────────────────

def note_rel_path(w: dict, cfg: Optional[dict] = None) -> str:
    cfg = cfg or config()
    return f"{str(cfg['notes_dir']).strip('/')}/{w['slug']}.md"


def _md_text(text: str) -> str:
    return text.replace("[", "(").replace("]", ")").replace("\n", " ")


def note_header(w: dict, *, now: Optional[datetime] = None) -> str:
    now = now or utcnow()
    topic = w["topic"].replace('"', "'")
    brief = f"> {_md_text(w['brief'])}\n\n" if w.get("brief") else ""
    return (
        "---\n"
        "type: notes\n"
        "segment: knowledge\n"
        "tags:\n- watch\n"
        f"watch_id: {w['id']}\n"
        f'topic: "{topic}"\n'
        f"created: '{iso(now)}'\n"
        "---\n"
        f"# Watch: {w['topic']}\n\n"
        f"{brief}"
        "One dated section per run that found something new. Written by Lloyd's "
        f"topic watch #{w['id']} (`app/watches.py`); every item links a page the run "
        "actually found in search or fetched.\n"
    )


def render_section(w: dict, day: str, items: list[dict], *, summary: str = "",
                   searched: Optional[list] = None, heading_note: str = "") -> str:
    lines = [f"\n## {day}{(' — ' + heading_note) if heading_note else ''}\n"]
    if summary:
        lines.append(f"{_md_text(summary)}\n")
    for it in items:
        meta = ", ".join(x for x in (it.get("source"), it.get("date")) if x)
        why = f" {_md_text(it['why_it_matters'])}" if it.get("why_it_matters") else ""
        lines.append(f"- [{_md_text(it['title']) or it['url']}]({it['url']})"
                     f"{' — ' + _md_text(meta) if meta else ''}.{why}")
    if searched:
        lines.append("\n_Searched: " + "; ".join(_md_text(str(q)) for q in searched[:8]) + "_")
    return "\n".join(lines) + "\n"


def write_note_section(w: dict, section: str, *, now: Optional[datetime] = None) -> dict:
    """Append one run's section to the watch's vault note through `vault_write`'s
    own handler — the lane every guard sits on (protected paths, the OKF type
    guard, the change ledger, the audit log) — creating the note on first use.
    Returns that handler's result dict. Blocking: call off the event loop."""
    from agent_mcp import vault as V
    rel = note_rel_path(w)
    target = Path(V.VAULT) / rel
    if target.exists():
        params = {"path": rel, "content": section, "mode": "append"}
    else:
        params = {"path": rel, "content": note_header(w, now=now) + section}
    try:
        return V._vault_write(params)
    except Exception as exc:  # noqa: BLE001 — a note that failed is recorded, not raised
        return {"error": f"{type(exc).__name__}: {exc}"}


# ── delivery ─────────────────────────────────────────────────────────────────

def delivery_for(w: dict, items: list[dict], day: str) -> dict:
    """The `deliver()` arguments for a run that found `items` (pure; tested)."""
    bullets = []
    for it in items[:8]:
        meta = ", ".join(x for x in (it.get("source"), it.get("date")) if x)
        bullets.append(f"• {it['title'] or it['url']}{f' ({meta})' if meta else ''}\n  {it['url']}")
    if len(items) > 8:
        bullets.append(f"… and {len(items) - 8} more in the watch note")
    n = len(items)
    return {"title": f"{w['topic']}: {n} new",
            "body": "\n".join(bullets),
            "source": SOURCE,
            "urgency": NOTIFY_URGENCY.get(w.get("notify") or "note", "low"),
            "key": f"watch:{w['id']}:{day}"}


def ended_delivery(w: dict) -> dict:
    return {"title": f"Watch '{w['topic']}' ended",
            "body": (f"Watch #{w['id']} reached its end date. Say 'extend' (e.g. "
                     f"'extend the {w['topic']} watch by 30 days') to keep it."),
            "source": SOURCE, "urgency": "low", "key": f"watch:{w['id']}:ended"}


# ── views for the tools and the CLI ──────────────────────────────────────────

def summarize(w: dict, st: Optional[WatchStore] = None, *, now: Optional[datetime] = None
              ) -> dict:
    st = st or store()
    now = now or utcnow()
    last = st.runs(w["id"], 1)
    due = next_due_at(w, now=now)
    return {
        "id": w["id"], "topic": w["topic"], "kind": w["kind"], "status": w["status"],
        "cadence": w["cadence"], "run_at": w["run_at"], "until": w["until"],
        "notify": w["notify"], "queries": w["queries"], "urls": w["urls"],
        "brief": w["brief"], "last_run_at": w["last_run_at"],
        "next_due_at": iso(due),
        "last_run": ({"status": last[0]["status"], "n_new": last[0]["n_new"],
                      "finished_at": last[0]["finished_at"]} if last else None),
        "note": note_rel_path(w),
    }


# ── CLI ──────────────────────────────────────────────────────────────────────

def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.watches",
                                 description="Topic watches: create, list, stop, run now.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _fields(p: argparse.ArgumentParser) -> None:
        p.add_argument("--brief", help="what counts as news, and what to ignore")
        p.add_argument("--query", action="append", dest="queries",
                       help="a search string (repeatable)")
        p.add_argument("--url", action="append", dest="urls",
                       help="a page to check (repeatable)")
        p.add_argument("--cadence", help="daily (default), weekly, or 'every 6h'")
        p.add_argument("--run-at", help="local time for daily/weekly runs (06:30)")
        p.add_argument("--until", help="end date or span: 2027-01-15, 30d, 2w, 3 months")
        p.add_argument("--notify", choices=sorted(NOTIFY_URGENCY),
                       help="note (default, silent), desk, phone")

    p_add = sub.add_parser("add", help="create a watch")
    p_add.add_argument("topic")
    p_add.add_argument("--kind", choices=KINDS)
    _fields(p_add)
    p_list = sub.add_parser("list", help="list watches")
    p_list.add_argument("--all", action="store_true", help="include ended watches")
    p_upd = sub.add_parser("update", help="change or extend a watch")
    p_upd.add_argument("ref")
    p_upd.add_argument("--status", choices=STATUSES)
    _fields(p_upd)
    for name, helptext in (("stop", "stop a watch"), ("run-now", "run on the next tick"),
                           ("report", "a watch's recent runs")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("ref")
        if name == "report":
            p.add_argument("--last", type=int, default=3)

    args = ap.parse_args(argv)
    st = store()
    try:
        if args.cmd == "add":
            w = st.create(args.topic, brief=args.brief or "", queries=args.queries,
                          urls=args.urls, kind=args.kind or "",
                          cadence=args.cadence or "daily", run_at=args.run_at,
                          until=args.until, notify=args.notify or "note",
                          created_by="cli")
            _print(summarize(w, st))
        elif args.cmd == "list":
            rows = st.list(None if args.all else _LIVE)
            _print([summarize(w, st) for w in rows])
        elif args.cmd == "update":
            fields = {k: getattr(args, k) for k in ("brief", "queries", "urls", "cadence",
                                                    "run_at", "until", "notify", "status")}
            _print(summarize(st.update(args.ref, **fields), st))
        elif args.cmd == "stop":
            _print(summarize(st.stop(args.ref), st))
        elif args.cmd == "run-now":
            _print(summarize(st.request_run(args.ref), st))
        elif args.cmd == "report":
            w = st.require(args.ref)
            _print({"watch": summarize(w, st), "runs": st.runs(w["id"], args.last)})
    except WatchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
