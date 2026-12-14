"""The research topic registry: what to research, and what came of it.

This replaced `~/obsidian/lloyd/research-queue.md`, a markdown checklist that
had grown to 3,690 lines holding 2,839 checked items of which **314 were
unique** — a producer that no longer exists wrote the same 82 topics 390 times
under fabricated 2024 and 2025 dates. Reading that file "in full", as the
generator's skill instructed, cost 1.02 million tokens a night and timed the
task out until it auto-disabled itself.

Three things a checklist could not represent, and this exists to hold:

* **A lifecycle.** A checkbox cannot say researching, written, nothing found,
  or duplicate. It cannot say a turn tried twice and gave up. Everything
  downstream of "was it ticked" had to be guessed.
* **Dedup that survives a reword.** The box was ticked by a regex and deduped
  by eyeball over the whole history. `key` is UNIQUE and `similar()` answers
  the question the eyeball was for.
* **A feedback edge.** "Three searches found nothing" was an instruction to
  *log it* somewhere that did not exist. `nothing_found` is a recorded
  outcome, and `recent()` is what stops the generator proposing it again.

`architecture/research-pipeline.md` is the long version.

**Nothing outside this module opens the database.** Two processes write it —
the backend's `deep-research` worker and the aggregator's `research_*` MCP
tools — which is the same situation `workers.db` solves, so this copies
`workers/queue.py`: a short-lived connection per call under one lock, WAL, and
cross-process safety that comes from the SQL shape rather than from the lock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from app.paths import RESEARCH_DB, VAULT_ROOT

logger = logging.getLogger("lloyd-research")


STATUSES = ("queued", "researching", "written", "nothing_found",
            "duplicate", "archived", "rejected")
#: States a topic never leaves. `finish` refuses to move one of these.
TERMINAL = frozenset({"written", "nothing_found", "duplicate", "archived", "rejected"})
#: The two outcomes that mean a turn actually ran today. Used for the daily
#: budget, which must not count the 314 legacy rows imported as `archived`.
PRODUCTIVE = ("written", "nothing_found")

#: The status holding the legacy dedup corpus — the 314 rows `import_legacy`
#: folds in from the retired checklist, and the only thing `similar()` had to
#: match a reworded retired topic against. It is the one status `stats()` names
#: even at zero: `by_status` is a `GROUP BY`, so a status with no rows emitted
#: no key, and the corpus going missing read as a payload that never mentioned
#: it rather than as `archived: 0` — the shape that let the loss sit unreported
#: for four weeks (#3046). This is the reporting half (#3085); the restore
#: itself is an operator command, and §1 of `architecture/research-pipeline.md`
#: says which side is done. Only this key is injected — a zero-skeleton for
#: every status would make `by_status` a claim about all seven at once.
DEDUP_CORPUS_STATUS = "archived"

#: Refuse new proposals past this depth. A generator that proposes 8 a night
#: against a worker that researches 3 a day would otherwise pile up months of
#: work nobody asked for, and the oldest of it would be answering questions
#: that stopped mattering weeks ago.
MAX_QUEUED = 40

#: A `queued` topic older than this is stale enough to report. Not deleted —
#: reported by `stats()`, so the decision stays a human's.
STALE_QUEUED_DAYS = 60

#: A `queued` topic that has waited this long is claimed ahead of every topic
#: that has waited less, whatever its stored `priority` (#4274).
#:
#: The arithmetic is the cap over the drain. `MAX_QUEUED` is 40 topics and the
#: source's `daily_max` is 3 (`config.yaml` `sources.deep_research`, read by
#: `workers/sources/deep_research.py::enqueue_if_due`), so one full pass over a
#: full registry is 40 / 3 = 13.3 days. Fourteen is the first whole day past
#: that: a row still unclaimed at 14 days has waited longer than this queue's
#: own worst-case service time, which is the point at which "it is next in
#: band order" stops being an explanation. `tests/test_research_store.py` pins
#: the number to that division, so moving the cap or the drain moves it too.
#:
#: This is NOT a stricter `STALE_QUEUED_DAYS` and the two must not be merged.
#: That one is 60 days and asks whether a topic is too old to research at all,
#: which is a human decision (`stats()` reports `stale_queued` and deletes
#: nothing); this one is 14 days and asks whether the ORDERING has stopped
#: serving this row, which the store can answer from its own rows. At filing
#: the two disagreed about one queue in one read: `head_age_days: 50.0` beside
#: `stale_queued: 0`, with the row `oldest_queued_at` named sitting 8th in the
#: order `next()` used — behind seven topics proposed that same morning by one
#: generator run, against a drain of 3 a day.
STARVED_AFTER_DAYS = 14

#: The priority credit the `STARVED_AFTER_DAYS` gate above buys, and deliberately
#: a CONSTANT offset rather than a per-period ramp. Subtracting one number from every starved row
#: moves the whole cohort ahead of the fresh one while leaving that cohort's
#: internal `priority ASC` exactly as its author set it, and leaves every row
#: under the gate untouched — so band ordering among fresh topics is bit-for-bit
#: the ordering #1277 shipped, which clause 4 of #4274 requires.
#:
#: The rule cannot simply be copied from `workers/queue.py`
#: (`AGING_PERIOD_HOURS` 6 / `AGING_POINTS_PER_PERIOD` 15 / `AGING_FLOOR_PRIORITY`
#: 10, composed by `_effective_priority_sql`): that store's rows are re-enqueued
#: hourly and 15 points per six hours clamps almost anything to its floor within
#: two days, while this registry's entire spread is 50 against 55 — one period
#: of that ramp would flatten every distinction the column makes. A FLOOR cannot
#: carry the guarantee either: a caller may propose any number, so only an
#: offset larger than the range callers use puts a starved row ahead of a fresh
#: one "whatever the stored priority". 1000 is that offset —
#: `agent_mcp/research.py::research_propose` documents 0-100 and `propose`'s own
#: default is 50 — so a starved row sorts at `priority - 1000`, at most -900,
#: and a fresh row would have to be proposed below -900 to stay ahead of it.
STARVED_PRIORITY_CREDIT = 1000

#: How substantial a file must be before `finish` accepts it as the note a
#: `written` outcome points at (#1276). The retired markdown source left 90 of
#: its 142 notes with no body at all (architecture/research-pipeline.md §1),
#: and the worker has held this bar since the cutover as
#: `deep_research._MIN_NOTE_BYTES` — the same 400, deliberately repeated rather
#: than imported: the store must not import a worker module. `tests/
#: test_research_store.py` pins the worker's copy to this one so the two cannot
#: drift apart.
MIN_NOTE_BYTES = 400

#: Where a verified note is copied the moment `finish` settles it `written`
#: (#4272). A sibling directory of `research.db`, so it is under `DATA_ROOT` for
#: the same reason the registry is — a canary booting from a worktree writes
#: beside its own empty registry — and NOT inside the vault, which is the tree
#: that was losing the notes: `research_store stats` reported
#: `missing_artifacts.count: 11` on 2026-11-19 — re-measured at this change's base
#: as 11 of 171 `written` rows over 522 topics — one of them the registry's own
#: `last_written`, whose note had vanished within three minutes of settling.
#: The copy lives where the nightly vault commit
#: pass has no reach: that pass owns `~/obsidian`'s history and nothing here, so
#: a snapshot cannot be dropped by whatever dropped the working-tree file, and
#: nothing here runs `git add` against the vault.
NOTE_SNAPSHOT_DIRNAME = "research-note-snapshots"


def _extra_flag(raw: Any) -> Any:
    """The `note_durable` value recorded in a row's `extra`, or None.

    None means the row recorded nothing, which is the state of every `written` row
    settled before #4272 shipped — and a corrupt or non-JSON `extra` reads the same
    way, because a reader cannot distinguish "did not record" from "recorded
    something unreadable" and neither is a failed snapshot. Never raises: this runs
    inside `stats()`, which answers a health question and has no business failing
    over one malformed row."""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed.get("note_durable")


def artifact_on_disk(artifact_path: str) -> bool:
    """Whether a row's `artifact_path` still names a file that is there.

    The read-side twin of `_require_real_note`, and deliberately the weaker test:
    that one demands at least `MIN_NOTE_BYTES` at the moment a topic settles, this
    one only asks whether the bytes are present now. A row whose note was truncated
    in place afterwards is a different finding, and counting it as "missing" would
    send the reader hunting for a file that is sitting right there.

    Status-blind on purpose. `stats()` asks this of every row that names a path,
    the `archived` legacy corpus included: most of its 314 rows record no note at
    all, but the ones that do name a real file (20 of them on 2026-11-06) are rows
    like any other, and a status filter here would leave the corpus unable to
    report a note it had actually lost (architecture/research-pipeline.md §2).

    A path with no usable form — empty or None, a directory, unreadable, one no
    syscall accepts (an embedded NUL raises `ValueError`, not `False`) — is "not on
    disk", the same posture `_require_real_note` takes.
    """
    try:
        return bool(artifact_path) and Path(str(artifact_path).strip()).is_file()
    except (OSError, ValueError):
        # OSError: absent, a directory, unreadable. ValueError: a path no syscall
        # accepts (an embedded NUL), which is also "no note".
        return False


_SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  topic         TEXT NOT NULL,
  key           TEXT NOT NULL UNIQUE,
  domain        TEXT,
  status        TEXT NOT NULL DEFAULT 'queued',
  priority      INTEGER NOT NULL DEFAULT 50,
  proposed_by   TEXT,
  signal        TEXT,
  proposed_at   TEXT NOT NULL,
  started_at    TEXT,
  finished_at   TEXT,
  not_before    TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  queue_id      INTEGER,
  session_id    TEXT,
  artifact_path TEXT,
  outcome_note  TEXT,
  duplicate_of  INTEGER REFERENCES topics(id),
  extra         TEXT
);
CREATE INDEX IF NOT EXISTS idx_topics_ready
  ON topics(status, priority, proposed_at);
CREATE INDEX IF NOT EXISTS idx_topics_finished
  ON topics(status, finished_at);

CREATE TABLE IF NOT EXISTS events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  topic_id  INTEGER NOT NULL REFERENCES topics(id),
  at        TEXT NOT NULL,
  event     TEXT NOT NULL,
  detail    TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_topic ON events(topic_id, at);
"""


class StoreUnavailable(RuntimeError):
    """The registry exists but cannot be opened or read.

    Deliberately not "return an empty list": an unreadable registry must never
    look like an empty one, because the caller downstream of an empty read is
    a generator that would cheerfully propose everything again.
    """


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _claim_query(now: str, *,
                 limit: Optional[int] = None) -> "tuple[str, list]":
    """The SELECT that answers "what should be researched next", with its binds.

    One builder because two readers have to agree exactly (#4274). `next()`
    claims in this order, and `stats()` reports how deep the oldest queued topic
    sits IN it. Having two descriptions of the ordering is precisely how the
    payload came to say `head_age_days: 50.0` and `stale_queued: 0` about one
    queue in one read: `stats()` took `MIN(proposed_at)` over every queued row
    while `next()` ordered by the stored `priority`, so the field named "head"
    described a row the claim order was about to pass over for the eighth time
    that week, and no field between them could express that.

    Three ordering terms:

    * `priority - CASE WHEN <age in seconds> >= ? THEN ? ELSE 0 END` — the
      stored band, less `STARVED_PRIORITY_CREDIT` once the row has waited
      `STARVED_AFTER_DAYS`. The age is computed by SQLite from `proposed_at`
      against the SAME `now` the `not_before` comparison binds, so the wait that
      decides a claim cannot disagree with the `head_age_days` reported for the
      same row in the same call; a naive stamp would be read as UTC by both,
      which is the one-clock rule this store already follows. Both sides are
      `CAST(... AS INTEGER)`, so a stamp `strftime` cannot parse yields NULL,
      `CASE WHEN NULL` falls to `ELSE 0`, and an unparseable age buys nothing —
      the same rule `workers/queue.py` states for its own credit, and the reason
      the credit is inside a CASE rather than subtracted directly (a subtracted
      NULL would make the whole key NULL, and NULL sorts FIRST ascending, which
      would hand an unreadable row the head of the queue).
    * `proposed_at ASC` — FIFO inside a band. Untouched for a row under the gate,
      which is what keeps #1277's band ordering intact.
    * `id ASC` — the tie-break that makes "position N" a fact rather than a coin
      flip. `proposed_at` is a microsecond stamp and one generator run proposes
      seven topics inside four minutes, so a tie is rare but two rows written in
      the same microsecond would otherwise order arbitrarily, and a reported
      depth that changes between reads is not a health number. It costs nothing
      in behaviour: `id` increases with `proposed_at` for every row this store
      writes.

    The `ORDER BY` is an expression now, so `idx_topics_ready`
    (`status, priority, proposed_at`) no longer covers the sort. It still covers
    the `status='queued'` lookup, and the sort is over the queued population the
    cap bounds at `MAX_QUEUED` = 40 rows, which is why an expression evaluated
    per read is affordable here where `workers/queue.py` can hold thousands.
    """
    sql = ("SELECT * FROM topics WHERE status='queued' "
           "AND (not_before IS NULL OR not_before <= ?) "
           "ORDER BY priority - CASE WHEN "
           "CAST(strftime('%s', ?) AS INTEGER) "
           "- CAST(strftime('%s', proposed_at) AS INTEGER) >= ? "
           "THEN ? ELSE 0 END ASC, proposed_at ASC, id ASC")
    params: list = [now, now, STARVED_AFTER_DAYS * 86400, STARVED_PRIORITY_CREDIT]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, int(limit)))
    return sql, params


# ── Key normalisation ────────────────────────────────────────────────────────

#: Trailing provenance the legacy file accumulated in five different shapes.
_SUFFIX_RE = re.compile(
    r"\s*(?:[—–-]+\s*researched\b.*|\(\s*researched\b.*?\)|→.*)$",
    re.IGNORECASE,
)

#: Words that carry no discriminating power in this corpus, so two topics that
#: share only these are not similar. Kept small and domain-specific on purpose:
#: a big stoplist starts merging topics that differ only in a word it dropped.
_STOPWORDS = frozenset("""
a an and are as at be by for from in into is of on or the to via vs with
using based real time model models learning agent agents robot robotic robots
policy policies system systems approach approaches new current latest
""".split())


def normalize_key(topic: str) -> str:
    """The identity of a topic, for the UNIQUE constraint.

    Case, punctuation and the legacy provenance suffixes are noise; a comma
    with no space after it is noise too, because the whole legacy corpus is
    written that way ("Isaac Gym,ROS2,MuJoCo").

    **Never truncated.** The retired `domain-research` source keyed on a
    50-character slug, and in the real corpus that collides: "Multi-agent task
    decomposition — hierarchical planning for" and "…for complex robotic
    workflows" both cut to the same string, so the second was silently dropped
    as a duplicate of the first.
    """
    text = unicodedata.normalize("NFKC", str(topic or ""))
    text = _SUFFIX_RE.sub("", text)
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def _tokens(key: str) -> set[str]:
    return {t for t in key.split() if len(t) > 2 and t not in _STOPWORDS}


def _strip_suffix(topic: str) -> str:
    """The topic as a human would write it, without trailing provenance."""
    return _SUFFIX_RE.sub("", unicodedata.normalize("NFKC", str(topic or ""))).strip()


# ── Store ────────────────────────────────────────────────────────────────────


class ResearchStore:
    """Thread-safe SQLite registry of research topics.

    One instance per process; connections are short-lived and opened inside a
    lock for writes. Cross-process safety comes from the SQL — an
    `ON CONFLICT` insert and a guarded `UPDATE` — never from the lock, which
    only this process holds.
    """

    def __init__(self, db_path: str | Path, *,
                 note_store: Optional[str | Path] = None):
        """`note_store` is the root of the durability snapshots (#4272), and it is
        a parameter rather than a constant because a test that settles a `written`
        row must never copy anything into the live tree: it points at a temporary
        directory, and production gets the sibling of `research.db`. Passing
        nothing derives it from `db_path`, so a registry pointed elsewhere by
        `configure()` or by `LLOYD_RESEARCH_DB` carries its snapshots with it
        instead of writing beside the live registry."""
        self.path = Path(db_path).expanduser()
        self.note_store = (Path(note_store).expanduser() if note_store
                           else self.path.parent / NOTE_SNAPSHOT_DIRNAME)
        self._lock = threading.RLock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreUnavailable(f"cannot create {self.path.parent}: {exc}") from exc
        self._init_db()

    # -- plumbing ------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """A fresh connection. `busy_timeout` is deliberately 5s, not the 30s
        `workers.db` uses: every statement here touches one row, so a lock held
        longer than that is a human with `sqlite3` open in a write transaction.
        That should surface as an error, not stall the backend's event loop for
        half a minute."""
        try:
            conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot open {self.path}: {exc}") from exc

    def _init_db(self) -> None:
        try:
            with self._lock, self._connect() as conn:
                conn.executescript(_SCHEMA)
                # Additive migrations go here, `workers/queue.py:_init_db`
                # style: read PRAGMA table_info and ALTER what is missing.
                conn.commit()
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot initialise {self.path}: {exc}") from exc

    def _event(self, conn: sqlite3.Connection, topic_id: int,
               event: str, detail: str = "") -> None:
        conn.execute(
            "INSERT INTO events (topic_id, at, event, detail) VALUES (?,?,?,?)",
            (topic_id, _now(), event, (detail or "")[:2000]),
        )

    @staticmethod
    def _row(row: Optional[sqlite3.Row]) -> Optional[dict]:
        if row is None:
            return None
        out = dict(row)
        if out.get("extra"):
            try:
                out["extra"] = json.loads(out["extra"])
            except ValueError:
                out["extra"] = {"_unparsed": out["extra"]}
        else:
            out["extra"] = {}
        return out

    # -- propose -------------------------------------------------------------

    def propose(self, topic: str, *, domain: str = "", proposed_by: str = "",
                signal: str = "", priority: int = 50,
                extra: Optional[dict] = None) -> dict:
        """Register a topic. Returns `{id, created, status, topic, similar}`.

        The insert is `ON CONFLICT(key) DO NOTHING RETURNING id` rather than
        SELECT-then-INSERT, because two processes propose into this file: the
        nightly generator and whatever a chat turn asks for. The read-then-write
        shape (which `WorkQueue.enqueue` still uses) lets both see "not there"
        and the loser take an IntegrityError — which, on the generator, means a
        tool error inside a task that disables itself after three failures.
        """
        text = _strip_suffix(topic)
        if not text:
            raise ValueError("topic is empty")
        key = normalize_key(text)
        if not key:
            raise ValueError(f"topic normalises to nothing: {topic!r}")

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM topics WHERE key = ?", (key,)).fetchone()
            if existing is None:
                depth = conn.execute(
                    "SELECT COUNT(*) AS n FROM topics WHERE status='queued'"
                ).fetchone()["n"]
                if depth >= MAX_QUEUED:
                    return {
                        "id": None, "created": False, "status": None,
                        "topic": text, "similar": [],
                        "refused": (f"{depth} topics already queued (cap {MAX_QUEUED}); "
                                    f"research them before proposing more"),
                    }

            cur = conn.execute(
                """INSERT INTO topics
                   (topic, key, domain, status, priority, proposed_by, signal,
                    proposed_at, extra)
                   VALUES (?,?,?,'queued',?,?,?,?,?)
                   ON CONFLICT(key) DO NOTHING
                   RETURNING id""",
                (text, key, domain or None, int(priority), proposed_by or None,
                 signal or None, _now(),
                 json.dumps(extra, default=str) if extra else None),
            )
            row = cur.fetchone()
            if row is not None:
                topic_id = int(row["id"])
                self._event(conn, topic_id, "proposed",
                            f"by={proposed_by} signal={signal} domain={domain}")
                conn.commit()
                return {"id": topic_id, "created": True, "status": "queued",
                        "topic": text, "similar": self._similar(conn, key, exclude=topic_id)}

            current = conn.execute(
                "SELECT * FROM topics WHERE key = ?", (key,)).fetchone()
            if current is None:  # pragma: no cover - deleted between statements
                raise StoreUnavailable("topic vanished during propose")
            topic_id = int(current["id"])
            self._event(conn, topic_id, "reproposed", f"by={proposed_by} signal={signal}")
            conn.commit()
            return {"id": topic_id, "created": False, "status": current["status"],
                    "topic": current["topic"],
                    "similar": self._similar(conn, key, exclude=topic_id)}

    def similar(self, topic: str, *, limit: int = 5) -> list[dict]:
        """Topics that look like this one, most alike first."""
        with self._connect() as conn:
            return self._similar(conn, normalize_key(topic), limit=limit)

    def _similar(self, conn: sqlite3.Connection, key: str, *,
                 limit: int = 5, exclude: Optional[int] = None) -> list[dict]:
        """Token-overlap neighbours.

        Deliberately Python over every row rather than FTS5: the table holds a
        few hundred topics, the scan is sub-millisecond, and an FTS5
        external-content table needs three triggers to stay in sync — a
        migration story bought before there is a problem. `bm25` would also
        over-rank the domain words this corpus repeats endlessly ("sim-to-real",
        "VLA") without the stoplist doing the real work anyway. The signature
        is what matters; swapping the body for FTS5 later changes no caller.
        """
        want = _tokens(key)
        if not want:
            return []
        rows = conn.execute(
            "SELECT id, topic, key, status, finished_at, artifact_path FROM topics"
        ).fetchall()
        scored: list[tuple[float, int, dict]] = []
        for row in rows:
            if exclude is not None and row["id"] == exclude:
                continue
            have = _tokens(row["key"] or "")
            if not have:
                continue
            shared = want & have
            if not shared:
                continue
            jaccard = len(shared) / len(want | have)
            if jaccard < 0.4 and len(shared) < 4:
                continue
            scored.append((jaccard, len(shared), {
                "id": row["id"], "topic": row["topic"], "status": row["status"],
                "finished_at": row["finished_at"],
                "artifact_path": row["artifact_path"],
            }))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        return [s[2] for s in scored[:limit]]

    # -- claim / release / finish -------------------------------------------

    def next(self, n: int = 1) -> list[dict]:
        """The topics a worker should take, soonest first. Peek only.

        The stored `priority` band, then FIFO inside it — with one break, that a
        topic which has waited `STARVED_AFTER_DAYS` is offered ahead of anything
        younger whatever its band (#4274). Without that break the band was the
        whole answer: `propose`'s default is 50, the nightly generator proposes
        up to the cap, and at `daily_max: 3` one run's intake replaced the band
        ahead of a 55-weighted row faster than a day drained it, so the row at
        the head of the line by age waited 50 days and sat 8th in this order.
        `_claim_query` is the ordering, in one place, because `stats()` reports
        a row's depth in it and two copies of an `ORDER BY` is what let the two
        numbers disagree about one queue.
        """
        sql, params = _claim_query(_now(), limit=n)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row(r) for r in rows]

    def claim(self, topic_id: int, *, by: str, queue_id: Optional[int] = None) -> Optional[dict]:
        """Take a topic for research. Returns the row, or None if someone won.

        Guarded `UPDATE ... WHERE status='queued'` then a re-read, the shape
        `WorkQueue.claim_next` uses, because the aggregator and the worker are
        different processes and the lock above covers neither of them. Two
        turns researching one topic means two notes and two sets of facts.

        A re-claim of a topic this same queue item already holds succeeds: the
        pool can call `execute` again for one item after a raised failure, and
        the topic is legitimately still `researching` from the first attempt.
        """
        with self._lock, self._connect() as conn:
            # `RETURNING` on the UPDATE itself, so the answer to "did *I* claim
            # it" is the statement's own result. Updating and then re-reading
            # the row cannot tell a claim from someone else's: the re-read sees
            # `researching` either way, which handed the same topic to both
            # processes in the very first run of the concurrency test below.
            cur = conn.execute(
                "UPDATE topics SET status='researching', started_at=?, "
                "attempts=attempts+1, queue_id=?, not_before=NULL "
                "WHERE id=? AND (status='queued' "
                "                OR (status='researching' AND queue_id IS NOT NULL "
                "                    AND queue_id=?)) "
                "RETURNING *",
                (_now(), queue_id, int(topic_id), queue_id),
            )
            row = cur.fetchone()
            if row is None:
                conn.commit()
                return None
            self._event(conn, int(topic_id), "claimed", f"by={by} queue_id={queue_id}")
            conn.commit()
            return self._row(row)

    def release(self, topic_id: int, *, error: str = "",
                backoff_seconds: float = 0.0) -> Optional[dict]:
        """Put a topic back, optionally held off until the backoff expires.

        This is where a failed research turn goes, and the reason retries live
        here rather than in the work queue: `workers/pool.py` records an
        in-band `{"status": "failed"}` and then calls `mark_completed` on the
        item regardless. Only a *raised* exception reaches the queue's retry
        path. A source that returns `failed` and expects the queue to try again
        is simply not retried.
        """
        not_before = None
        if backoff_seconds and backoff_seconds > 0:
            not_before = (datetime.now(timezone.utc)
                          + timedelta(seconds=float(backoff_seconds))).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE topics SET status='queued', started_at=NULL, queue_id=NULL, "
                "not_before=?, last_error=? WHERE id=? AND status='researching'",
                (not_before, (error or "")[:2000], int(topic_id)),
            )
            self._event(conn, int(topic_id), "released", error[:500])
            conn.commit()
            return self.get(int(topic_id))

    # -- note durability -----------------------------------------------------

    def snapshot_path_for(self, artifact_path: str) -> Path:
        """Where this artifact's verified bytes live, whether or not they do.

        Keyed on the absolute artifact path plus its name, so `recover_note` finds
        the copy from the row's stored `artifact_path` alone — the file itself may
        be gone by then, which is the whole case this exists for. The digest is of
        the path string, not of `resolve()`: two topics settled on the same day
        under the same note name in different directories must not collide, and a
        name-only key would let one overwrite the other.
        """
        text = str(artifact_path or "").strip()
        absolute = os.path.abspath(os.path.expanduser(text or "(none)"))
        digest = hashlib.sha1(absolute.encode("utf-8")).hexdigest()[:16]
        name = Path(absolute).name or "(unnamed)"
        return self.note_store / f"{digest}-{name}"

    def _snapshot_note(self, artifact_path: str) -> tuple[bool, str]:
        """Copy a just-verified note into `self.note_store`. Returns
        `(durable, error)` and NEVER raises: the caller has a verified note and a
        row to settle, and a snapshot that cannot be written is a weaker fact than
        that. Written to a temporary file and `os.replace`d, so a reader either
        sees the whole note or nothing.

        The read is repeated here rather than passed in from `_require_real_note`
        so that the bytes copied are the bytes that cleared `MIN_NOTE_BYTES` at
        this moment, and the verify step stays a pure predicate with one job.
        """
        src = Path(str(artifact_path or "").strip())
        try:
            data = src.read_bytes()
        except (OSError, ValueError) as exc:
            # OSError: vanished in the gap since the verify, or unreadable.
            # ValueError: a path no syscall accepts.
            return False, f"read refused: {exc}"
        dst = self.snapshot_path_for(str(src))
        try:
            self.note_store.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        except (OSError, ValueError) as exc:
            return False, f"snapshot write refused: {exc}"
        return True, ""

    def recover_note(self, artifact_path: str) -> Optional[Path]:
        """The snapshot copy of a note, or None when nothing was snapshotted.

        The read side of #4272: after a working-tree note is deleted this is where
        its bytes still are, and it answers from the row's `artifact_path` with the
        file already gone. A caller that wants the old rule — at least
        `MIN_NOTE_BYTES` — applies it to the returned file exactly as
        `_require_real_note` applied it to the original.
        """
        path = self.snapshot_path_for(artifact_path)
        return path if path.is_file() else None

    def _require_real_note(self, status: str, artifact_path: str) -> None:
        """Gate the one terminal status that claims a file exists (#1276).

        `written` is a claim about disk, and before this it was a claim about a
        string: the MCP tool `research_complete` — reachable from any chat turn,
        and denied to the research worker's own turn — settled a topic from the
        caller's `artifact_path` with no stat at all, which re-creates the exact
        failure the registry replaced (architecture/research-pipeline.md §1: 90
        of the retired source's 142 notes had no body). A phantom `written` row
        also poisons the topic forever: `propose` keys on the topic line, so the
        next generator run is answered "already known as #N (written)" and the
        topic is never researched for real.

        Refusing raises rather than downgrading to `nothing_found`, because that
        would be the store inventing an outcome. The row stays `researching`, so
        `reclaim_stale` returns it to the queue and it gets researched again.
        """
        raw = str(artifact_path or "")
        if status != "written":
            # Only `written` claims a note, so only `written` can fail to have one.
            # nothing_found, duplicate and rejected assert nothing about disk, and
            # the `archived` legacy corpus mostly agrees: 294 of its 314 rows
            # (measured 2026-11-06) store no `artifact_path` at all, and the 20
            # that do name notes that are still on disk. Judging a stored path is
            # the read side's job — `stats()` judges every row that names one, at
            # any status — and none of these rows may start failing a write over a
            # file they never claimed.
            return
        given = raw.strip()
        size: Optional[int]
        try:
            # One read, and the same measurement `deep_research._note_is_real`
            # makes, so the two gates cannot disagree about a borderline note.
            size = len(Path(given).read_bytes()) if given else None
        except (OSError, ValueError):
            # OSError: absent, a directory, unreadable. ValueError: a path no
            # syscall accepts (an embedded NUL), which is also "no note".
            size = None
        if size is None or size < MIN_NOTE_BYTES:
            raise ValueError(
                f"status 'written' needs artifact_path naming a note of at least "
                f"{MIN_NOTE_BYTES} bytes, and {given!r} is not one"
                + (" — the file is not on disk" if size is None
                   else f" (it holds {size})"))

    def finish(self, topic_id: int, status: str, *, artifact_path: str = "",
               note: str = "", duplicate_of: Optional[int] = None,
               session_id: str = "", extra: Optional[dict] = None) -> dict:
        """Record a terminal outcome.

        `written` is checked against disk before the row moves (see
        `_require_real_note`); the other terminal statuses are path-free and
        stay that way.
        """
        if status not in TERMINAL:
            raise ValueError(f"{status!r} is not a terminal status ({sorted(TERMINAL)})")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM topics WHERE id=?", (int(topic_id),)).fetchone()
            if row is None:
                raise ValueError(f"no topic {topic_id}")
            if row["status"] in TERMINAL:
                raise ValueError(
                    f"topic {topic_id} is already {row['status']}; "
                    f"a settled outcome is not rewritten")
            # After the row guards, so a caller that re-settles a settled topic
            # hears why that is impossible before it hears that its path was
            # also not a note. Raising here leaves the UPDATE unrun: the row
            # stays wherever it was, so a refused `written` on a `researching`
            # topic is still reclaimable.
            self._require_real_note(status, artifact_path)
            # Inside the same verified moment, before the UPDATE: a `written` row
            # is a claim about disk, and until #4272 the bytes it claimed were
            # durable only as long as the vault's working tree kept them — eleven
            # rows on 2026-11-19 named a file that no longer existed, the newest
            # gone within three minutes of settling. Copying after the UPDATE would
            # leave a window in which the row is terminal and the copy is not yet
            # there. A refusal here NEVER reaches the caller: the settle is the
            # stronger claim, and what a failed snapshot costs is a row that says
            # so (`note_durable: False`, named by `stats()`).
            durable: Optional[bool] = None
            if status == "written":
                durable, snap_error = self._snapshot_note(artifact_path)
            merged = dict(self._row(row)["extra"])
            if extra:
                merged.update(extra)
            if durable is not None:
                merged["note_durable"] = durable
                if not durable:
                    merged["note_durable_error"] = snap_error[:300]
            conn.execute(
                "UPDATE topics SET status=?, finished_at=?, artifact_path=?, "
                "outcome_note=?, duplicate_of=?, session_id=?, extra=? WHERE id=?",
                (status, _now(), str(artifact_path or "") or None,
                 (note or "")[:2000] or None,
                 int(duplicate_of) if duplicate_of else None,
                 session_id or row["session_id"],
                 json.dumps(merged, default=str) if merged else None,
                 int(topic_id)),
            )
            self._event(conn, int(topic_id), status, note[:500])
            conn.commit()
            return self.get(int(topic_id))

    def exhaust(self, topic_id: int, note: str) -> dict:
        """Give up after too many failed attempts. Recorded, never silent."""
        return self.finish(topic_id, "nothing_found", note=note,
                           extra={"reason": "exhausted"})

    def reclaim_stale(self, older_than_seconds: float) -> int:
        """Return topics stuck in `researching` to the queue.

        A backend killed mid-turn leaves one behind; without this it is
        invisible forever, exactly the way a `claimed` queue row was before
        `recover_claimed` learned to sweep every worker id.
        """
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=float(older_than_seconds))).isoformat()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM topics WHERE status='researching' "
                "AND (started_at IS NULL OR started_at < ?)", (cutoff,)).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE topics SET status='queued', started_at=NULL, queue_id=NULL "
                    "WHERE id=?", (row["id"],))
                self._event(conn, row["id"], "reclaimed",
                            f"researching since before {cutoff}")
            conn.commit()
            if rows:
                logger.warning("research: reclaimed %d stale topic(s)", len(rows))
            return len(rows)

    # -- inspection ----------------------------------------------------------

    def get(self, topic_id: int) -> Optional[dict]:
        with self._connect() as conn:
            return self._row(conn.execute(
                "SELECT * FROM topics WHERE id=?", (int(topic_id),)).fetchone())

    def list(self, *, status: Optional[str] = None, domain: Optional[str] = None,
             since_days: Optional[int] = None, limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM topics WHERE 1=1"
        args: list[Any] = []
        if status:
            sql += " AND status=?"
            args.append(status)
        if domain:
            sql += " AND domain=?"
            args.append(domain)
        if since_days:
            cutoff = (datetime.now(timezone.utc)
                      - timedelta(days=int(since_days))).isoformat()
            sql += " AND COALESCE(finished_at, proposed_at) >= ?"
            args.append(cutoff)
        sql += " ORDER BY COALESCE(finished_at, proposed_at) DESC LIMIT ?"
        args.append(max(1, min(int(limit), 200)))
        with self._connect() as conn:
            return [self._row(r) for r in conn.execute(sql, args).fetchall()]

    def recent(self, days: int = 30, limit: int = 200) -> list[dict]:
        """What has been settled lately — the generator's "don't re-propose" list."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT topic, status, finished_at, artifact_path FROM topics "
                "WHERE finished_at >= ? AND status != 'archived' "
                "ORDER BY finished_at DESC LIMIT ?", (cutoff, int(limit))).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict:
        """Registry health, saturation included.

        `queued` alone cannot say whether the queue is full — `MAX_QUEUED` is
        a module constant the tool payload never carried — and `stale_queued`
        is gated at `STALE_QUEUED_DAYS`, loose enough that a head waiting two
        weeks of a three-a-day drain reads as 0 (#1277). So the payload also
        names the cap it is measured against (`max_queued`, `queued_fraction`,
        `at_cap`) and the head's wait in days (`head_age_days`), derived from
        the store's own state, so a proposer can stop before `propose` refuses
        it. `stale_queued` keeps its own meaning: an individually ancient topic
        reported for human retirement.

        `by_status` always carries `DEDUP_CORPUS_STATUS`, at zero included, so
        an empty dedup corpus is a number in the payload instead of an absent
        key. Every other status is silent when absent and `.get(..., 0)` is the
        caller's job; the corpus is the exception because its absence is the
        finding, and for four weeks the absence and the never-counted case were
        the same payload (#3046 → #3085).

        `missing_artifacts` is the read-side half of #3190. Before it, disk was
        consulted for a research note exactly once — at `finish`, by
        `_require_real_note` — and never again, so a `written` row whose note was
        deleted or moved afterwards stayed believed forever: this same method
        reported it as `last_written`, `list()` reported it as settled work, and
        the only other missing-artifact counting on the box (`import_legacy`'s
        `artifact_found`/`artifact_missing`) spoke only when someone ran the
        import. #3190's card had no row at all, so nothing ever looked; a card
        that DOES have a row and then loses its file now shows up here, in the
        payload `research_stats` returns verbatim.

        Which rows are judged is decided by the path a row carries, not by the
        status it holds: every row whose `artifact_path` names something is
        checked, plus every `written` row whether it names a path or not — a
        `written` row with no path is the phantom #1276 refuses at write time, so
        it is a finding rather than a quiet row. The old `WHERE status='written'`
        was a per-status stand-in for "has a path", and the `archived` legacy
        corpus is what disproves it: 294 of its 314 rows (measured 2026-11-06)
        record no note at all, which is what made skipping the status read as
        free, but the 20 that DO name a note were never judged, so a corpus note
        that went missing stayed unreported. Widening by path keeps those 294
        quiet — a row that names nothing claims nothing — and costs one `stat()`
        per row that names a path (158 on 2026-11-06: 138 `written` and the 20
        corpus rows). It adds no noise today for a structural reason, not a
        snapshot: only `finish` and `import_legacy` write this column, so an
        in-flight `queued` or `researching` row holds no path at all — the note
        path a worker is handed travels in its queue payload, never in the topic
        row — and there is no half-written artifact for this scan to flag.
        """
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        stale = (now - timedelta(days=STALE_QUEUED_DAYS)).isoformat()
        with self._connect() as conn:
            by_status = {r["status"]: r["n"] for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM topics GROUP BY status").fetchall()}
            by_status.setdefault(DEDUP_CORPUS_STATUS, 0)
            placeholders = ",".join("?" * len(PRODUCTIVE))
            done_today = conn.execute(
                f"SELECT COUNT(*) AS n FROM topics WHERE status IN ({placeholders}) "
                f"AND finished_at >= ?", (*PRODUCTIVE, today)).fetchone()["n"]
            oldest = conn.execute(
                "SELECT MIN(proposed_at) AS t FROM topics WHERE status='queued'"
            ).fetchone()["t"]
            stale_n = conn.execute(
                "SELECT COUNT(*) AS n FROM topics WHERE status='queued' "
                "AND proposed_at < ?", (stale,)).fetchone()["n"]
            # The drain side, which #1277 never had (#4274). `oldest` above is a
            # `MIN` over every queued row, so `head_age_days` describes the most
            # ANTIQUE topic while the order `next()` uses may be about to hand a
            # worker one that is hours old — and nothing in the payload said so.
            # These two are derived from the claim order itself, not from a
            # second opinion about it: `_claim_query` is the same SQL `next()`
            # runs, so a depth here is a depth in what actually gets claimed.
            head_row = conn.execute(
                "SELECT id FROM topics WHERE status='queued' "
                "ORDER BY proposed_at ASC, id ASC LIMIT 1").fetchone()
            claim_ids = [int(r["id"]) for r in conn.execute(
                *_claim_query(now.isoformat())).fetchall()]
            # How many topics that got researched were proposed AFTER the row now
            # called the head. Registry rows only — no clock, no counter kept
            # outside the table — because the claim being made is "this row has
            # been passed over", and the only evidence for that is rows that were
            # behind it and are now settled.
            passed_over = (0 if head_row is None else conn.execute(
                f"SELECT COUNT(*) AS n FROM topics "
                f"WHERE status IN ({placeholders}) AND proposed_at > ?",
                (*PRODUCTIVE, oldest)).fetchone()["n"])
            last_written = conn.execute(
                "SELECT topic, artifact_path, finished_at FROM topics "
                "WHERE status='written' ORDER BY finished_at DESC LIMIT 1").fetchone()
            # EVERY row that names an artifact, not only the newest `written` one
            # `last_written` names: a row that loses its file is a finding at any
            # age, and the newest note was simply the one row the old payload
            # happened to look at (#3190). Judged by PATH, not by status: the
            # `archived` corpus rows that do name a note are exactly what the old
            # `WHERE status='written'` skipped. `written` rows come along whole —
            # an empty path there is the phantom #1276 refuses at write time, not
            # a path-free row — while a row that names nothing at any other status
            # claims nothing and stays out of the count.
            artifact_paths = [r["artifact_path"] for r in conn.execute(
                "SELECT artifact_path FROM topics "
                "WHERE status='written' OR COALESCE(artifact_path, '') <> '' "
                "ORDER BY id").fetchall()]
            # #4272's own account of its failures: a `written` row that could not be
            # snapshotted records `note_durable: False`, and only that record is
            # judged here. A row with no flag is NOT counted — the 170 rows settled
            # before this mechanism shipped recorded nothing either way, and reading
            # their silence as "not durable" would report the whole registry as
            # broken the night this lands. `is False`, not falsy: a missing key and
            # a durable row are both answers, and neither is a failure.
            undurable = [r["id"] for r in conn.execute(
                "SELECT id, extra FROM topics "
                "WHERE status='written' AND COALESCE(extra, '') <> '' "
                "ORDER BY id").fetchall()
                if _extra_flag(r["extra"]) is False]
            top_domains = {r["domain"] or "(none)": r["n"] for r in conn.execute(
                "SELECT domain, COUNT(*) AS n FROM topics "
                "WHERE status NOT IN ('archived') GROUP BY domain "
                "ORDER BY n DESC LIMIT 10").fetchall()}
        # Outside the connection on purpose: these are filesystem `stat()`s, and
        # holding a read connection across them would make every other writer wait
        # on the disk instead of on the lock.
        missing_artifacts = [p for p in artifact_paths
                             if not artifact_on_disk(p)]
        queued = by_status.get("queued", 0)
        head_age_days = None
        if oldest:
            head = datetime.fromisoformat(oldest)
            if head.tzinfo is None:
                head = head.replace(tzinfo=timezone.utc)
            head_age_days = max(0.0, round((now - head).total_seconds() / 86400, 1))
        # 1-based depth of the row `oldest_queued_at` names inside the order
        # `next()` claims in — 1 when that row is what a worker would be handed
        # next, 8 when seven fresher topics stand in front of it, which is the
        # reading the live registry gave at filing. None has exactly two causes,
        # both visible from the fields beside it: `queued: 0`, or the oldest row
        # is held back by a `not_before` in the future (a `release` backoff, so
        # seconds-to-minutes), in which case it is not in an order `next()` can
        # use at all and "how deep is it" has no answer. It is never a third
        # state: every other queued row is in `claim_ids` by construction.
        head_claim_position = None
        if head_row is not None and int(head_row["id"]) in claim_ids:
            head_claim_position = claim_ids.index(int(head_row["id"])) + 1
        return {
            "by_status": by_status,
            "total": sum(by_status.values()),
            "queued": queued,
            "max_queued": MAX_QUEUED,
            "queued_fraction": round(queued / MAX_QUEUED, 3),
            "at_cap": queued >= MAX_QUEUED,
            "researching": by_status.get("researching", 0),
            "done_today": done_today,
            "oldest_queued_at": oldest,
            "head_age_days": head_age_days,
            # The drain side of the same queue (#4274). `head_age_days` says how
            # long the most ANTIQUE queued topic has waited and `stale_queued`
            # says whether anything has crossed 60 days; at filing those read
            # `50.0` and `0` about one registry in one call, because neither of
            # them looked at the order topics are actually claimed in. These two
            # do, and they are what makes "not draining" a number in the payload
            # rather than an inference a reader has to make about `next()`:
            # a position above 1 says the head is standing behind something, and
            # `head_passed_over` says how many topics that finished were proposed
            # after it. Both stay meaningful beside `stale_queued`, whose 60-day
            # question — is this topic too old to research at all — is a human's
            # and keeps its own field unchanged.
            "head_claim_position": head_claim_position,
            "head_passed_over": passed_over,
            "stale_queued": stale_n,
            "last_written": dict(last_written) if last_written else None,
            # Always a mapping with both keys, so "nothing is missing" is `count: 0`
            # and never an absent key — the #3085 rule, learned on the dedup corpus
            # whose disappearance read as a payload that never mentioned it.
            "missing_artifacts": {"count": len(missing_artifacts),
                                  "paths": missing_artifacts},
            # Always a mapping with both keys, same rule as `missing_artifacts`
            # (#3085): a registry whose snapshots all landed is `count: 0`, never an
            # absent field. Separate from `missing_artifacts` on purpose — that one
            # counts a note that is gone from the working tree, which is a finding
            # about the vault, while this one names a settle whose own copy failed
            # to land, which is a finding about this store. A row can appear in
            # neither, and an older row appears in neither whatever happened to its
            # note, because it recorded no flag.
            "undurable_notes": {"count": len(undurable), "ids": undurable},
            "domains": top_domains,
        }

    def daily_budget_spent(self) -> int:
        """How many topics were settled by a real turn today."""
        return int(self.stats()["done_today"])

    # -- legacy import -------------------------------------------------------

    def import_legacy(self, md_path: str | Path, *, dry_run: bool = False) -> dict:
        """Fold the retired markdown checklist in as `archived` rows.

        Everything lands `archived`, never `written`, for two reasons. The
        checkbox only ever meant "a turn ran", and 90 of the 142 notes that
        produced were empty — so the tick is not evidence the topic was
        answered. And a daily budget that counts `written` would be saturated
        forever by 314 rows dated 2024.

        Idempotent: the UNIQUE key means a second run inserts nothing, and a
        second run reports `inserted: 0, existing: <unique>`.

        A `dry_run` reports the same `existing` a real run would, measured
        against the rows that are in the store right now, and writes nothing.
        Before #3085 it could not: the loop bailed out at `if dry_run: continue`
        before the block that increments `existing`, so a dry run always printed
        `existing: 0` — including against a store that already held all 314 keys.
        The dry run is the only pre-flight there is before pointing this import
        at production `research.db`, so a constant in that field is an operator
        restoring rows that were never missing.
        """
        path = Path(md_path).expanduser()
        parsed = parse_legacy(path)
        result = {"parsed": parsed["parsed"], "unique": len(parsed["items"]),
                  "unchecked": parsed["unchecked"], "inserted": 0, "existing": 0,
                  "artifact_found": 0, "artifact_missing": 0,
                  "suspect_dates": parsed["suspect_dates"], "dry_run": dry_run}
        have: set[str] = set()
        if dry_run:
            # One read of a table that holds a few hundred rows, rather than 314
            # bound parameters — the same answer, no variable-count cliff if the
            # archive ever grows past SQLite's limit.
            with self._connect() as conn:
                have = {r["key"] for r in conn.execute(
                    "SELECT key FROM topics").fetchall()}
        for item in parsed["items"].values():
            if item["artifact_path"]:
                result["artifact_found"] += 1
            elif item["artifact_raw"]:
                result["artifact_missing"] += 1
            if dry_run:
                if item["key"] in have:
                    result["existing"] += 1
                continue
            with self._lock, self._connect() as conn:
                extra = {"legacy_occurrences": item["occurrences"]}
                if item["header_date_suspect"]:
                    extra["header_date_suspect"] = True
                cur = conn.execute(
                    """INSERT INTO topics
                       (topic, key, status, priority, proposed_by, signal,
                        proposed_at, finished_at, artifact_path, outcome_note, extra)
                       VALUES (?,?,'archived',90,'import','legacy-import',?,?,?,?,?)
                       ON CONFLICT(key) DO NOTHING RETURNING id""",
                    (item["topic"], item["key"], item["proposed_at"],
                     item["finished_at"], item["artifact_path"] or None,
                     item["artifact_raw"] or None, json.dumps(extra)),
                )
                row = cur.fetchone()
                if row is None:
                    result["existing"] += 1
                else:
                    self._event(conn, int(row["id"]), "imported",
                                f"from {path.name}; {item['occurrences']} occurrence(s)")
                    result["inserted"] += 1
                conn.commit()
        return result


# ── Legacy parsing (pure, so it can be tested without a database) ────────────

_ITEM_RE = re.compile(r"^\s*-\s+\[( |x|X)?\]\s+(.+?)\s*$")
_HEADER_RE = re.compile(r"^#{2,3}\s+Auto-queued\s+\(nightly\s+(\d{4}-\d{2}-\d{2})\)")
#: The note a legacy line claims to have produced, in every shape the file
#: actually used: a bare filename, a vault-relative path, either wrapped in
#: backticks, and the whole thing sometimes inside parentheses.
_ARTIFACT_RE = re.compile(r"→\s*[`(]?\s*([A-Za-z0-9._/-]+\.md)")
_RESEARCHED_RE = re.compile(r"researched\s+(\d{4}-\d{2}-\d{2})", re.IGNORECASE)

#: Task #65 was created on this date, so any nightly header older than it is
#: fabricated. 307 of the file's 420 sections are.
_GENERATOR_BORN = "2026-04-19"


def parse_legacy(md_path: str | Path) -> dict:
    """Parse the retired checklist into deduplicated items.

    Returns `{parsed, unchecked, suspect_dates, items}` where `items` maps the
    normalised key to one record. Duplicates collapse onto the first key seen,
    keeping the newest plausible header date and any artifact any copy named.
    """
    path = Path(md_path).expanduser()
    text = path.read_text(encoding="utf-8", errors="replace")

    items: dict[str, dict] = {}
    header_date: Optional[str] = None
    parsed = 0
    unchecked = 0
    suspect = 0

    for line in text.splitlines():
        head = _HEADER_RE.match(line)
        if head:
            header_date = head.group(1)
            continue
        match = _ITEM_RE.match(line)
        if not match:
            continue
        parsed += 1
        checked = (match.group(1) or " ").lower() == "x"
        if not checked:
            unchecked += 1
        raw = match.group(2)
        topic = _strip_suffix(raw)
        key = normalize_key(raw)
        if not key:
            continue

        artifact_raw = ""
        artifact_path = ""
        art = _ARTIFACT_RE.search(raw)
        if art:
            artifact_raw = art.group(1)
            artifact_path = _resolve_artifact(artifact_raw)
        researched = _RESEARCHED_RE.search(raw)
        finished_at = researched.group(1) if researched else header_date
        suspect_date = bool(header_date and header_date < _GENERATOR_BORN)
        if suspect_date:
            suspect += 1

        record = items.get(key)
        if record is None:
            items[key] = {
                "topic": topic, "key": key, "occurrences": 1,
                "proposed_at": header_date or "",
                "finished_at": finished_at or header_date or "",
                "artifact_raw": artifact_raw, "artifact_path": artifact_path,
                "header_date_suspect": suspect_date,
            }
            continue
        record["occurrences"] += 1
        # Keep the newest plausible date: the fabricated 2024/2025 headers are
        # the ones that would otherwise win a naive "latest" comparison.
        if header_date and header_date > (record["proposed_at"] or ""):
            record["proposed_at"] = header_date
            if not suspect_date:
                record["header_date_suspect"] = False
        if finished_at and finished_at > (record["finished_at"] or ""):
            record["finished_at"] = finished_at
        if artifact_path and not record["artifact_path"]:
            record["artifact_path"] = artifact_path
            record["artifact_raw"] = artifact_raw
        elif artifact_raw and not record["artifact_raw"]:
            record["artifact_raw"] = artifact_raw

    return {"parsed": parsed, "unchecked": unchecked,
            "suspect_dates": suspect, "items": items}


def _resolve_artifact(raw: str) -> str:
    """Absolute path of a claimed note, or "" when it is not on disk.

    A path is recorded only if the file is really there — the point of the
    field is that a later reader can open it.
    """
    candidates: Iterable[Path]
    text = raw.strip().strip("`")
    if "/" in text:
        candidates = (VAULT_ROOT / text, Path(text).expanduser())
    else:
        candidates = (VAULT_ROOT / "knowledge" / "research" / text,)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


# ── Process default ──────────────────────────────────────────────────────────

_default_lock = threading.Lock()
_default: Optional[ResearchStore] = None
_default_path: Path = RESEARCH_DB
#: Process-wide override for the durability snapshot root (#4272). None derives it
#: from `_default_path`, which is what makes the tests safe without touching this:
#: `tests/conftest.py::_isolate_research_store` redirects `_default_path` into a
#: temporary directory for every test, and the snapshots follow it. Set this only
#: when the notes must live apart from the registry.
_default_note_store: Optional[Path] = None


def store() -> ResearchStore:
    """The process-wide registry, opened lazily on first use.

    Lazily on purpose: a module-level instance would create the live
    `research.db` at import time, which under the self-modification gate means
    a canary boot writing into the production file.
    """
    global _default
    with _default_lock:
        # The snapshot root is compared too, not just the db: `configure()` may
        # point the registry at the same file with the snapshots moved elsewhere,
        # and handing back the cached instance would keep writing them to the old
        # root while reporting the new one.
        wanted = (_default_note_store if _default_note_store is not None
                  else Path(_default_path).expanduser().parent / NOTE_SNAPSHOT_DIRNAME)
        if _default is None or _default.path != Path(_default_path).expanduser() \
                or _default.note_store != wanted:
            _default = ResearchStore(_default_path, note_store=_default_note_store)
        return _default


def configure(path: Path | str, *,
              note_store: Optional[Path | str] = None) -> ResearchStore:
    """Point the process default at `path` (tests, rebuilds). Returns it.

    `note_store` places the #4272 durability snapshots; None derives them from
    `path`, which is why every existing caller that redirects the registry away
    from the live file is already keeping its snapshots out of the vault tree.
    """
    global _default_path, _default_note_store, _default
    with _default_lock:
        _default_path = Path(path)
        _default_note_store = Path(note_store) if note_store else None
        _default = None
    return store()


def reset() -> None:
    """Forget the default store (next `store()` reopens it)."""
    global _default, _default_note_store
    with _default_lock:
        _default = None
        _default_note_store = None


#: #5197: who may run the CLI restore, and what the answer is built from.
#:
#: On 2026-12-13 a day with zero human-authored sessions, an unattended lane read the
#: research-loss alert, ran `python -m app.research_store recover` three times and
#: restored three notes into the vault working tree, then committed them. The outcome was
#: right; the act was one this project's own records reserve to a person (#4723's
#: `human_clauses`: whether to restore, and so write into `~/obsidian`, "is a ruling no
#: round makes"; #4860 ruled the same and declined automatic recovery). Those
#: reservations live in CLOSED items, which bind nobody and which no acting lane reads at
#: act time — so the reservation was prose while the command in the alert was an
#: instruction, and an autonomous lane and a person received the identical sentence. This
#: makes the reservation mechanical at the command itself.
RECOVER_GUARD = "research_store_recover"

#: A caller with no Lloyd session at all. `classify_session` answers `ATTENDED` for an
#: empty id — deliberately, because no id is a session anyone can attribute privileges to
#: and every existing guard reads an empty id as "no guard applies" — so this gate does
#: not ask that question first, and refuses BACKGROUND and UNKNOWN instead. The polarity
#: is the opposite of `scripts/memory/link_stranded_entities.py`'s, and for one reason:
#: the empty case here is the operator at a plain terminal, which is exactly the reader
#: the alert names. A refusal that swallowed it would leave the command unrunnable by its
#: own addressee. A typable `--operator` flag was considered and rejected: the lane being
#: gated can type it.
NO_SESSION_ID = "no-session-id"

#: Distinct from `recover`'s own refusals (1: nothing to restore, or a note still on
#: disk) and from argparse's usage error (2). A wrapper can tell "you may not ask" from
#: "there is nothing there" without parsing prose.
RECOVER_REFUSAL_EXIT = 3


def recover_caller_class() -> str:
    """`ATTENDED`, `BACKGROUND`, `UNKNOWN` or `NO_SESSION_ID` for this process.

    The environment only — never the working directory, which a caller chooses and which
    `app/session_cwd.py` names after a sanitised, non-invertible projection of a session
    id. The variable is read through `rpc_policy.ENV_SESSION_ID`, the constant
    `agent_mcp/_rpc.py` stamps into every nested Bash child (independent of
    `harness.rpc.enabled`), so the name cannot drift from the stamper's and an autonomy
    or worker run arrives classified as `BACKGROUND` rather than blank. `guard=` names
    this gate in the classifier's miss record, so a systematic miss is attributable.
    """
    from app.harness.rpc_policy import ENV_SESSION_ID
    from app.harness.service_control import classify_session
    sid = str(os.environ.get(ENV_SESSION_ID) or "").strip()
    if not sid:
        return NO_SESSION_ID
    return classify_session(sid, guard=RECOVER_GUARD)


def recover_authority_refusal(klass: str) -> str:
    """Why a caller of class `klass` may not restore a note; "" when it may.

    The text is the point, not the exit code: the lane that ran the three restores on
    2026-12-13 deliberated in its own transcript about whether it was allowed and
    proceeded, because the thing that would have told it no was a sentence inside a
    closed backlog item it never opened. A refusal must therefore carry the reservation
    and say where the ruling lives — by item NUMBER, the identifier a lane can look up,
    not a `file:line` into someone's working tree — and name the class it wanted.
    """
    from app.harness.rpc_policy import ENV_SESSION_ID
    from app.harness.service_control import ATTENDED
    if klass in (ATTENDED, NO_SESSION_ID):
        return ""
    return (
        f"REFUSED recover: restoring a research note writes into `~/obsidian`, which "
        f"#4723 and #4860 reserve to a person — whether to restore at all is a ruling no "
        f"lane makes, and #5197 is the item that put this check here. The calling session "
        f"class is {klass}, not an attended chat turn, so nothing was written. A person "
        f"running this from their own terminal is allowed (there {ENV_SESSION_ID} is "
        f"unset, which is why no id is not a refusal); an unattended lane that reaches "
        f"this line must report the loss and stop, not restore it.")


def recover(artifact_path: str, *,
            registry: Optional[ResearchStore] = None) -> int:
    """Put a lost research note back from its #4272 snapshot copy. Returns an exit code.

    The write half that #4272 never had: `recover_note` located the copy and had no
    caller in production code at all — a scoped scan of `app/`, `agent_mcp/`, `scripts/`
    and `workers/` for a call site came back empty at #4723's base — so
    `fleet_watchdog`'s alarm could only tell a reader to "restore the note" with nothing
    to run (`memory/2026-11-28.md:44`, `memory/2026-11-29.md:18`). The key input is the
    artifact path the alarm already printed: `snapshot_path_for` digests the PATH, so no
    sha is typed by hand.

    Module-level and drivable directly because `_main` is `# pragma: no cover`: a
    process boundary is not a test fixture. `registry` is the injected seam a test (or
    a rebuild pointed at another file) uses; production calls this with one argument
    and gets `store()`.

    Two refusals, both non-zero and both naming the artifact path:

    * the artifact is STILL on disk (`1`): the snapshot holds the bytes that cleared
      `_require_real_note` at settle time, older than any edit made since, so writing
      it back would silently clobber a note somebody already fixed by hand;
    * no snapshot exists for that path (`1`): reported as a failure, never as an empty
      or invented note — that would re-create the phantom `written` claim
      `_require_real_note` refuses.

    An empty `artifact_path` is `2`: the argument is missing, which is a different
    mistake from having nothing to restore. On success the copy stays where it is, so a
    second loss of the same note is still recoverable, and the restored path is printed
    because the caller is often a shell.

    The authority question is NOT asked here. #5197 gates the ROUTE — `_main`, the arm
    the alert body tells a reader to run — via `recover_authority_refusal`, and this
    function stays the open seam it was built to be: the documented test seam
    (`registry=`), and the shape a future in-process caller would need. That is a real
    limit, stated plainly: a caller that imports this instead of running the module skips
    the gate, the same way #3768's session-class guard can be skipped by a caller that
    sets the variable. It is a routing control on the route the alert prints, not a wall
    against an adversary that reads this file, and arming the outcome-keyed arm that
    could (#4048, `harness.action_class_arm.enabled`) is a person's ruling, not this
    round's.
    """
    text = str(artifact_path or "").strip()
    if not text:
        print("recover: no artifact path given")
        return 2
    registry = registry if registry is not None else store()
    live = Path(text)
    if live.exists():
        print(f"recover: refusing — {live} is still on disk. The snapshot holds the "
              f"bytes verified when its row settled, which are older than whatever "
              f"that file holds now; move it away first if you want the copy back.")
        return 1
    snapshot = registry.recover_note(text)
    if snapshot is None:
        print(f"recover: no snapshot for {live} (looked in {registry.note_store}) — "
              f"nothing written back. Re-settle the topic, or recover the note from "
              f"the vault's history.")
        return 1
    tmp = live.with_name(live.name + ".recover-part")
    try:
        data = snapshot.read_bytes()
        live.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, live)
    except (OSError, ValueError) as exc:
        # A copy that vanished between the check and the read, or a directory that
        # cannot be made: reported, never half-written — `os.replace` is the only step
        # that puts a file at `live`, so an earlier failure leaves the tree as found.
        if tmp.exists():
            tmp.unlink()
        print(f"recover: writing {live} refused: {exc}")
        return 1
    print(f"restored {live} ({len(data)} bytes from {snapshot.name})")
    return 0


def _main(argv: list[str]) -> int:  # pragma: no cover - operator entry point
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.research_store")
    sub = ap.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import", help="fold the retired checklist in")
    imp.add_argument("path")
    imp.add_argument("--dry-run", action="store_true")
    sub.add_parser("stats", help="print registry stats")
    rec = sub.add_parser("recover",
                         help="write a note's snapshot copy back to its artifact path")
    rec.add_argument("artifact_path")
    args = ap.parse_args(argv)

    if args.cmd == "import":
        print(json.dumps(store().import_legacy(args.path, dry_run=args.dry_run), indent=2))
    elif args.cmd == "recover":
        # #5197: the alert body prints this command to a person, and printed it to an
        # unattended lane as well until the two of them were indistinguishable here.
        refusal = recover_authority_refusal(recover_caller_class())
        if refusal:
            print(refusal)
            return RECOVER_REFUSAL_EXIT
        return recover(args.artifact_path)
    else:
        print(json.dumps(store().stats(), indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys
    raise SystemExit(_main(sys.argv[1:]))
