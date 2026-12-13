"""SQLite-backed work queue for Lloyd.

See `architecture/workers.md`. WAL mode, so the backend (which owns the pool)
and the MCP aggregator (which enqueues autoresearch rounds) can share the file.
A claim is an `UPDATE ... WHERE state='queued'` guarded by a re-read, which is
what makes it safe across those two processes.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

logger = logging.getLogger("lloyd-workers.queue")


# Authority grants (#534) live in this DB, in this file, because this file owns
# the DB. `app/harness/policy.py` reads the DDL from here rather than keeping
# its own copy — two definitions of a table whose NOT-NULL column is the whole
# safety property is how one of them stops being true.
#
# `expires_at` is NOT NULL on purpose: a grant with no expiry is not a grant,
# and a schema that permits one will eventually contain one.
GRANT_DDL = """
CREATE TABLE IF NOT EXISTS authority_grants (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  scope          TEXT NOT NULL,
  tool_pattern   TEXT NOT NULL,
  arg_predicate  TEXT NOT NULL DEFAULT '',
  quota          INTEGER,
  consumed       INTEGER NOT NULL DEFAULT 0,
  issued_by      TEXT NOT NULL,
  minted_by      TEXT NOT NULL DEFAULT 'human',
  note           TEXT,
  issued_at      TEXT NOT NULL,
  expires_at     TEXT NOT NULL,
  revoked_at     TEXT,
  -- #628: the destination axis. NULL is NOT "any host" — it is "minted before
  -- destinations existed, or minted for the tool as a whole", and the egress
  -- guard refuses to read it as authorization for a host. A destination names
  -- one host and its subdomains, so a grant for `api.example.com` never pays
  -- for a fetch to `attacker.tld`.
  destination    TEXT
);
CREATE INDEX IF NOT EXISTS idx_grants_scope_expiry
  ON authority_grants(scope, expires_at) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS grant_dispatch (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  at        TEXT NOT NULL,
  scope     TEXT NOT NULL,
  tool      TEXT NOT NULL,
  grant_id  INTEGER,
  decision  TEXT NOT NULL,
  reason    TEXT
);

-- #4048: graded outcomes per unattended action class, read by the class arm in
-- the same `check_grants` the grants answer (`app/harness/action_outcomes.py`).
-- One row per graded automod-ledger event. `outcome` and `evidence_ref` are NOT
-- NULL because a row that cannot say what happened, or where that is written
-- down, is not evidence; `source_event_id` (sha256 of the ledger line) is
-- UNIQUE so re-reading a folded archive inserts nothing twice.
CREATE TABLE IF NOT EXISTS action_outcomes (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  action_class     TEXT NOT NULL,
  outcome          TEXT NOT NULL CHECK (outcome IN ('clean', 'bad', 'neutral')),
  source_event     TEXT NOT NULL,
  source_event_id  TEXT NOT NULL UNIQUE,
  ts               TEXT NOT NULL,
  evidence_ref     TEXT NOT NULL,
  subject          TEXT,
  recorded_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_outcomes_class_ts
  ON action_outcomes(action_class, ts);
"""


def apply_grant_ddl(conn: "sqlite3.Connection") -> None:
    """Bring `authority_grants` to the current shape, creating or migrating it.

    Both processes that touch the table go through here — the queue's own
    `_init_db` and `app.harness.policy.GrantStore`, which imports this DDL
    rather than restating it. `CREATE TABLE IF NOT EXISTS` alone is not a
    migration: on a database that already has the table it is a no-op, so a
    column added to the text above would exist on every fresh database and on
    no live one. The e2e test in `tests/test_egress_policy.py` runs the real
    chain against a pre-#628 database for exactly that reason.
    """
    conn.executescript(GRANT_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(authority_grants)")}
    if "destination" not in cols:
        conn.execute("ALTER TABLE authority_grants ADD COLUMN destination TEXT")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  source        TEXT NOT NULL,
  kind          TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 50,
  payload_json  TEXT NOT NULL,
  dedup_key     TEXT UNIQUE,
  state         TEXT NOT NULL DEFAULT 'queued',
  attempts      INTEGER NOT NULL DEFAULT 0,
  enqueued_at   TEXT NOT NULL,
  claimed_at    TEXT,
  claimed_by    TEXT,
  completed_at  TEXT,
  error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_queue_state_prio
  ON queue(state, priority, enqueued_at);

CREATE TABLE IF NOT EXISTS runs (
  run_id            TEXT PRIMARY KEY,
  queue_id          INTEGER,
  source            TEXT NOT NULL,
  task_id           TEXT,
  status            TEXT NOT NULL,
  started_at        TEXT NOT NULL,
  completed_at      TEXT NOT NULL,
  duration_seconds  REAL,
  summary           TEXT,
  artifact_path     TEXT,
  response_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_source_time
  ON runs(source, completed_at DESC);

CREATE TABLE IF NOT EXISTS watermarks (
  source      TEXT NOT NULL,
  key         TEXT NOT NULL,
  value       TEXT,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (source, key)
);

-- Every take and lift of the persisted operator hold, append-only (#2615).
-- `watermarks` cannot carry this history: its PRIMARY KEY is (source, key), so
-- `wm_set` can only overwrite the last flip, which is why three fleet holds on
-- 2026-10-11..12 left no count, no actor and no per-hold duration — the only
-- surviving record was the 95.6-minute hole in the hourly claim histogram. The two
-- (_pool, operator_paused / operator_pause_holder) rows stay exactly as they are:
-- they are the CURRENT state, and their `updated_at` is what the stall alarm reads
-- as the hold's duration and as a machine lease. This table is the history beside
-- them, and only `WorkQueue.pause_journal_append` writes it.
--   value        '1' for a take, '0' for a lift — the same spelling as the row.
--   holder_kind  the KIND that held: 'person' or 'machine' (#2498's distinction).
--                On a lift it is the kind that WAS holding, not the resume call's
--                own argument, which is what the stderr line gets wrong.
--   actor        the caller's own identifier when it named one, else
--                'unattributed' / 'startup-reconcile'. Never '0', never NULL.
--   hold_id      on a lift, the id of the take row this closes; NULL on a take (an
--                open hold) — so one hold is one pair of rows.
CREATE TABLE IF NOT EXISTS pause_journal (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  at           TEXT NOT NULL,
  value        TEXT NOT NULL,
  holder_kind  TEXT NOT NULL,
  actor        TEXT NOT NULL,
  hold_id      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_pause_journal_at ON pause_journal(at DESC);

-- Every engage and release of a CLAIM GATE — the round hold, the KV gate and the
-- primary reachability hold (#3713). This is NOT the pause journal above, and a
-- separate table is the point: `pause_journal` records a fleet that claims
-- NOTHING, while a gate holds named sources back and keeps claiming the rest, and
-- `pause_journal_holds` counts every `value='1'` row with no `holder_kind` filter,
-- so writing a gate's take there would inflate "how many times was the fleet held"
-- for every reader of that count (the queue-health skill's read, the retention
-- sweep, tests/test_workers_pool.py). The history this table exists for is the one
-- `server.err` could not keep: `pool.py` logs "Round hold engaged"/"KV gate
-- engaged" at INFO and the file rotates at 10 MB, so on 2026-11-02 the span on disk
-- was 41 minutes and a lane held for 8 h 53 m had no reconstructable engagement
-- history at all — every one of pause_journal's 36 rows was a machine pause.
--   gate          'round_hold' | 'kv_gate' | 'primary_hold', the three names
--                 `WorkerPool._claim_holds` unions.
--   value         'engage' or 'release' — a gate's own two transitions, matching
--                 the two `logger.info` lines it replaces as the record.
--   held_sources  JSON list of the source names the gate decided to hold: on an
--                 engage the set it took at that instant, on a release the set as it
--                 stood when it let go. Those two differ when the round hold's
--                 `exempt_bound` takes an exempt source back mid-engagement (see
--                 `_exempt_bound_held`), which is why an engage row is the record of
--                 ONE decision and this table does not try to journal every later
--                 change to the set. It is the list that made rows of those sources
--                 unclaimable, so it is what a later reader needs to tell a held lane
--                 from a starving one. NULL only when the gate held nothing.
--   detail        the gate's own reason, verbatim from the log line: 'kv 72% > 60%',
--                 'autocode', the probe's words. Attribution, never a restatement.
--   hold_id       on a release, the id of the engage row this closes; NULL on an
--                 engage, so one engagement is one pair of rows and an engage with
--                 no release is a gate that was still holding when the process died.
CREATE TABLE IF NOT EXISTS hold_journal (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  at            TEXT NOT NULL,
  gate          TEXT NOT NULL,
  value         TEXT NOT NULL,
  held_sources  TEXT,
  detail        TEXT,
  hold_id       INTEGER
);
CREATE INDEX IF NOT EXISTS idx_hold_journal_at ON hold_journal(at DESC);
""" + GRANT_DDL


# The retry ceiling this queue enforces when no caller has supplied one. The
# worker pool always supplies the configured `workers.max_attempts`; this
# constant exists so a bare `WorkQueue` — a test, a script, the maintenance
# sweep's own default — agrees with `mark_failed` instead of carrying a second
# copy of the number that can drift from the first.
DEFAULT_MAX_ATTEMPTS = 3

# How many lost claim races one `claim_next` call tolerates before it reports
# "nothing claimable". Counted separately from the cap sweep below: poisoning
# an exhausted row is progress, not a loss, and must not eat a race retry.
_CLAIM_RACE_RETRIES = 5

# Bound on rows one claim call will sweep past because they are at the cap.
# Every successful poison removes its row from the candidate set, so this only
# stops a pathological pile from spinning; rows left over are still capped at
# their next claim, they are not exempt.
_CLAIM_CAP_SCAN_LIMIT = 64

# ── The one number: how long a row may wait before it is news ─────────────
#: The maximum legitimate queue wait (6 h = 21 600 s) — the system's single opinion of
#: how long a claimable row may sit before the wait itself is the finding. Declared
#: here, by the surface that has to act on a long wait, and read by the surface that
#: pages a person, so the two cannot disagree about the same measured row (#4506).
#:
#: Before this line the two bounds were unrelated magnitudes. The claim path started
#: crediting age at 6 h, while `workers/fleet_watchdog.py` paged at three times the
#: `scheduled-task` block's `max_duration_seconds` — 3 × 3600 s = **180 min** on the
#: live config, and a reflection criterion invented a third figure, 240 min. Three
#: instruments, three answers to "is this wait news", and every analysis pass read one
#: of them and reported as though it held the whole: one named an 11 h 10 min wait
#: starvation from the page side, another called a 4 h wait a defect from a bound it had
#: just invented. Both were arithmetically correct against the number in hand, and the
#: divergence — not either value — was the defect.
#:
#: Why 6 h is the opinion and 180 min was not: 180 is the side with a measurement
#: against it. Two consecutive hold-free healthy days crossed it on ordinary traffic
#: (`owed-check` max daily waits 290.1 min on 2026-11-20 and 327.7 min on 2026-11-21,
#: no `pause_journal` span covering either — the newest row is id 74, value 0,
#: 2026-11-19T15:44:12Z). Nothing has been measured against 6 h, so the dead band's
#: value is untouched and only its definition moved: the page bound is what moved to
#: meet it. The page bound is therefore *equal to* the first aging credit, not below
#: it — a row is alarming and being compensated from the same instant, which is the
#: pair of facts this item ruled belong together.
#:
#: Both surfaces read this name. `workers/fleet_watchdog.py` imports it as the age its
#: starving clause pages at, and `AGING_PERIOD_HOURS` below is this number divided to
#: the unit the aging curve is written in. Re-point either file by the name, never by a
#: line number:
#:     grep -rn 'MAX_LEGITIMATE_QUEUE_WAIT_SECONDS' ~/lloyd/workers/
#:
#: Deliberately NOT folded in: `PENDING_WAIT_BOUND_SECONDS` below, the 60-min
#: row-counting bound of `/api/workers/health`. It counts rows for a panel rather than
#: paging a human, and whether it should read this number too is a scope ruling
#: owed-check holds, not one this round may make.
MAX_LEGITIMATE_QUEUE_WAIT_SECONDS = 6 * 3600

# ── Aging: how a long wait buys urgency ───────────────────────────────────
# The three numbers below are the whole rule, and setting `AGING_PERIOD_HOURS`
# above any wait a row can reach is the switch that turns aging off: the
# expression then evaluates to `priority` for every row, which is the order this
# file had until #2496. They are constants, not config, because nothing was
# tuning them while 31 rows sat at attempts=0.

#: Hours a row must wait before its age starts counting, and the unit of every
#: credit after that — a credit is earned per FULL period, never pro rata.
#:
#: Derived from `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS`, not written as a literal: the
#: other surface's number, in the other file, is **the same 6 h** — the watchdog pages
#: a person at exactly the instant this dead band ends — and the relationship is pinned
#: by `tests/test_fleet_watchdog.py::test_the_watchdog_pages_at_the_first_aging_credit`.
#: The value is 6, unchanged by #4506, and `tests/test_workers_queue.py` pins it
#: alongside the curve below, which quotes 6 h throughout.
#:
#: Six hours is longer than any legitimate wait for a slot on this box and shorter
#: than the starvation #2496 measured. The queue on 2026-10-10 held 31 rows at
#: attempts=0 with `not_before` NULL on every one, oldest `enqueued_at`
#: 2026-10-09T15:53:31Z — 23h37m — while the seven claims the pool made in the
#: twenty minutes after 15:20Z came only out of the priority-30 (`scheduled-task`)
#: and priority-55 (`autotriage`, claimed within 2 s of enqueue) bands. The starving
#: rows were 65/68/70/72/80: `owed-check`, `session-distill`, `board-steward`,
#: `bench-mine`, `frontend-probe-canary`. A continuous stream of fresh work at a
#: lower number therefore never once reached the head of the queue, and the loops
#: that settle owed clauses and distill transcripts were displaced indefinitely, not
#: merely late. `pending_wait_by_source` had been reporting that exact 11 h 10 min
#: shape since #1526 and nothing in the claim path read it.
AGING_PERIOD_HOURS = MAX_LEGITIMATE_QUEUE_WAIT_SECONDS // 3600

#: Priority points (a LOWER number) one full period buys: 15 per 6 h period, so a
#: priority-72 `owed-check` row is at effective 57 at 6 h, 42 at 12 h, 27 at 18 h, 12
#: at 24 h and 10 at 30 h, where the floor below stops the fall. 27 is what carries that
#: row past a fresh priority-30 `scheduled-task` row after 18 h (72 - 45 = 27 < 30) — the
#: crossover the live queue needed on 2026-10-10 and never got. The day is not a second
#: figure to remember: at 24 h this row is at 12, not the 57 one period buys, which is
#: the error #4504 corrects: the sentence here used to attach 57 to a day of waiting
#: rather than to one period, which understated a day's gain four times over, and
#: `backlog/2692` quoted that reading as "one point per 6 h, ~10 days" for a curve that
#: floors a starved row in 30 h. Each number above is evaluated by
#: `tests/test_workers_queue.py::test_the_aging_prose_quotes_the_numbers_the_shipped_expression_produces`
#: against this expression, so a constant move reddens a node rather than leaving this
#: sentence behind. The curve is owed-check's to re-rule once a day of
#: real traffic has been measured against it; the number is fixed here so a round can
#: land, not so it is final.
AGING_POINTS_PER_PERIOD = 15

#: The lowest effective priority aging may produce, so waiting cannot make an old
#: row outrank everything at once. It is also a ceiling on the boost: a row already
#: inside this band (`priority` <= 10) is untouched by its own age, because the
#: effective value is `MIN(priority, ...)`, never above the number the caller asked
#: for. The floor is present-tense, not hypothetical: `scheduled-task` maps a task's
#: `priority: high` to 20 (`workers/sources/scheduled_task.py::_PRIORITY_MAP`) and the
#: live `workers.db` held 115 priority-20 rows when #4504 read it on 2026-11-22, so a
#: whole band reaches this number after ONE period. What the `MIN` clamp itself guards is
#: a stored number strictly BELOW it, and the lowest band any source publishes is
#: `critical` = 10 — exactly the floor, never under it — so the clamp stays the
#: forward-looking guard it was: it is the reason a future 5 cannot be silently demoted
#: behind a fresh 8 by a rule that was only ever meant to help the old ones.
AGING_FLOOR_PRIORITY = 10


def _effective_priority_sql() -> "tuple[str, list]":
    """The `ORDER BY` term that makes a row's wait count, with its bind parameters.

    One expression, evaluated by SQLite at selection time, so no row is ever
    rewritten: aging a queue by UPDATE would make the stored `priority` column mean
    "whatever the queue's age was when someone last touched it", and every read that
    quotes it — the queue-depth panel, this file's own `enqueue` default of 50, the
    per-source `DEFAULT_PRIORITY` in `workers/sources/*` — would start lying. The
    number a caller passed stays the number that row carries until it is deleted.

    Shape, innermost first:

    * `CAST(strftime('%s', 'now') - CAST(strftime('%s', enqueued_at)` — elapsed
      whole seconds, both sides read by SQLite's own UTC clock. A naive stamp is
      read as UTC, the same convention `pending_wait_by_source` uses through
      `_iso_or_none` and `_iso_seconds_between` uses to bill GPU-hours, so the age
      that decides a claim cannot disagree with the wait the API reports for the
      same row.
    * `/ ?` with an INTEGER parameter — SQLite's integer division, which is what
      makes a credit per FULL period rather than per second.
    * `MAX(0, ...)` — a negative wait is not a wait, so a row stamped in the future
      (clock skew, or an NTP correction after a late boot) earns nothing at this term.
      Say what it does and does not do, because the two guards here are not equal: the
      `MIN(priority, ...)` below is what keeps a future-stamped row inside its own band.
      Measured twice on this round: with the clamp deleted from the expression,
      `tests/test_workers_queue.py tests/test_fleet_watchdog.py
      tests/test_backlog_unattended.py` stayed at 381 passed — no node in those files can
      remove it over a green suite — and the same expression evaluated without the MIN
      returns 147 for a stamp 30h ahead of `now`, which orders that row after a fresh
      priority-90 one. So while the MIN stands this clamp is redundant, and
      `tests/test_workers_queue.py::test_a_row_stamped_in_the_future_is_not_pushed_behind_its_own_band`
      reddens on the MIN, not on it. It stays because "a negative wait earns nothing" is
      a property of the credit and not of the cap, and it is all that stands between a
      future stamp and a 147 if the cap ever moves.
    * `COALESCE(..., 0)` — `strftime` returns NULL for a stamp it cannot parse, and
      NULL is the smallest value in an ascending `ORDER BY`: a hand-written or
      corrupt stamp would otherwise jump the whole queue. An unparseable age is no
      credit, exactly the rule `pending_wait_by_source` states for the same column.
    * `MIN(priority, MAX(priority - credit, ?))` — the boost, capped at the floor and
      never above the caller's own number.

    One reading to close before someone tries it: `AGING_PERIOD_HOURS = 0` is NOT
    maximum aging. SQLite returns NULL for a division by zero rather than raising, so
    a zero period lands on the `COALESCE` and buys every row nothing — the same
    inert order as an unreachable period, reached by a different route.

    **What it costs.** The `WHERE` still rides `idx_queue_state_prio`, but the
    ordering is now computed rather than index-supplied, so SQLite sorts the queued
    set before taking `LIMIT 1`. It is the queued set and not the table: 31 rows on
    the live queue at the time of writing, where the index-ordered claim was already
    doing a per-poll full scan of the same rows to apply the inflight `NOT IN`.
    """
    return (
        "MIN(priority, MAX(priority - COALESCE("
        "MAX(0, (CAST(strftime('%s', 'now') AS INTEGER)"
        " - CAST(strftime('%s', enqueued_at) AS INTEGER)) / ?) * ?, 0), ?))",
        [int(AGING_PERIOD_HOURS * 3600), AGING_POINTS_PER_PERIOD,
         AGING_FLOOR_PRIORITY],
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


#: #3992 — the one grammar for naming, in `runs.artifact_path`, what a run produced.
#:
#: The column was built for a filesystem path (`youtube-digest` writes the note path,
#: `scheduled-task` writes the artifact it generated, and
#: `scheduled_task._artifact_on_disk` stats the ones it owns), but most durable
#: effects in this pool are not paths: a triaged backlog item is an id, an autocode
#: run's effect is a round. So the four highest-volume sources left the column empty:
#: the 30-day census read 2,328 of 9,132 successes naming anything, and 6,797 of the
#: remainder were owed-check, autotriage, autocode and board-steward. Every
#: cross-source question of the form "did this run produce something" therefore
#: answered "no" about runs that plainly did.
#:
#: A reference is a token with a scheme prefix, and the scheme says what to open:
#:
#:   backlog#3992               a backlog item, by id
#:   round:SM_20261109_084155   an automod round
#:   /abs/path/note.md          a real file — what the sources that have one already write
#:   __none__                   NO_ARTIFACT: the run finished and named nothing it produced
#:
#: The empty string is deliberately NOT the no-artifact token. Empty means *unsaid*:
#: a source that never filled the field (most of them, and every run written before
#: this grammar) must stay distinguishable from a run that attests it produced
#: nothing. A yield census therefore counts
#: `artifact_path NOT IN ('', '__none__')` and can report the unsaid population
#: separately instead of folding it into "produced nothing".
#:
#: None of this is a filesystem consumer's problem: the two readers that stat the
#: column — `scheduled_task._artifact_on_disk` and `research_store.artifact_on_disk` —
#: each stat only their own source's rows, and `web/src` never reads it.
NO_ARTIFACT = "__none__"
BACKLOG_REF = "backlog#"
ROUND_REF = "round:"

#: What a reference may carry. Both patterns guard the same failure: a source
#: spelling some other number — a session id, a turn count — into the artifact
#: column, which would be the item's misinformation in a load-bearing shape.
_BACKLOG_ID_RE = re.compile(r"^[1-9][0-9]*$")
_ROUND_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def backlog_artifact(item_id: Any) -> str:
    """Render a backlog item as its artifact reference: `backlog#3992`.

    Raises on anything but a positive integer (as an int or as digits). A session id,
    a path or a title reaching here means the caller named the wrong thing, and
    `backlog#00b11c3f` would read to a census as a perfectly good reference. `None`
    raises rather than rendering: `str(None)` is `"None"`, which would survive a
    regex as an id-shaped word and count as an artifact.
    """
    if isinstance(item_id, bool) or not isinstance(item_id, (int, str)):
        raise ValueError(f"not a backlog item id: {item_id!r}")
    rendered = str(item_id).strip()
    if not _BACKLOG_ID_RE.match(rendered):
        raise ValueError(f"not a backlog item id: {item_id!r}")
    return f"{BACKLOG_REF}{rendered}"


def round_artifact(round_id: str) -> str:
    """Render an automod round as its artifact reference: `round:SM_20261109_084155`.

    Raises on an empty id or one carrying a separator (`:`, `/`, whitespace), which
    would put a second scheme prefix inside a value that is supposed to have one. A
    non-string is refused before it is stringified: `str(None)` is `"None"`, and
    `round:None` is a wrong number rendered into a real-looking reference — the one
    failure mode a census cannot see from the outside.
    """
    if isinstance(round_id, bool) or not isinstance(round_id, str):
        raise ValueError(f"not an automod round id: {round_id!r}")
    rendered = round_id.strip()
    if not _ROUND_ID_RE.match(rendered):
        raise ValueError(f"not an automod round id: {round_id!r}")
    return f"{ROUND_REF}{rendered}"


def _iso_or_none(raw: Any) -> Optional[datetime]:
    """Parse one of this module's ISO stamps, or say it cannot be parsed.

    Split out of `_iso_seconds_between` because the double-count guard has to
    ORDER two stamps, and `runs.started_at` is a plain TEXT column: a stamp this
    module did not write is any shape the writer chose. Comparing those as bytes
    compares their SPELLING, not the instants — SQLite's own `CURRENT_TIMESTAMP`
    renders `2026-09-20 09:00:05.123456`, and the space at position 10 (0x20)
    sorts it below every `2026-09-20T…` string no matter what time it names, so a
    run that genuinely recorded itself reads as predating the claim and gets
    billed a second time. Stamps with no offset are read as UTC, the same
    assumption `_iso_seconds_between` already makes about them.
    """
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


#: #2185: the fixed age past which a row still sitting in state 'queued' is
#: counted as waiting too long, by `pending_wait_by_source` and by
#: `/api/workers/health`'s per-source `pending_wait_over_bound_count`.
#:
#: Fixed and shared rather than per-source, and one order of magnitude above the
#: pool's own 1800 s `max_duration_seconds` fallback: the figure is a question
#: about the QUEUE, and a per-source knob would make a source's wait comparable
#: to nothing but its own history. 3600 s also sits above every per-day maximum
#: claim latency this box has recorded since 2026-09-26 (0.00-0.30 h), so a
#: non-zero count is therefore not the normal state of a healthy pool: on
#: `scheduled-task`, the source that row 515 was on, the per-day maximum claim
#: latency has read 0.00-0.30 h on every day since 2026-09-27 (the 11 h 10 min of
#: row 515 is 2026-09-25, and 09-26 was still 1.33 h — the tail of the same
#: outage). A count above zero is the exception speaking, not the pool breathing.
PENDING_WAIT_BOUND_SECONDS = 3600

#: How much `hold_journal` keeps, enforced by `WorkQueue.hold_journal_append` on
#: every write. Thirty days is the horizon the other three `workers.db` stores in
#: `scripts/groundskeeper/retention-sweep.py` already use (`runs`, `queue`,
#: `pause_journal`), so "what held this lane last month" answers the same way
#: whichever table a reader starts from — and it is more than four times the 7 days
#: #3713's clause asks a hold's history to be readable for.
HOLD_JOURNAL_MAX_AGE_DAYS = 30

#: Width of the `runs.summary` column's contract (#642 follow-up, #1606).
SUMMARY_MAX_CHARS = 500
#: What a summary that had to be shortened says about it. ASCII so the marker
#: is one byte per character in a TEXT column SQLite matched byte-wise by the
#: audit query (`length(summary)=500`), and never a word character, so a
#: truncated record is distinguishable from a complete one by its last byte.
SUMMARY_MARKER = "..."


def shorten_summary(text: str, limit: int = SUMMARY_MAX_CHARS) -> str:
    """Fit a run-record summary into `limit` characters, on a word boundary.

    A summary that already fits comes back byte-identical, with no marker: a
    record that says "..." when nothing was dropped teaches the reader to
    distrust the marker, and the point of the marker is that a summary ending
    in it is known-incomplete rather than suspicious.

    A summary that does not fit is cut at the last word boundary that fits
    inside `limit - len(SUMMARY_MARKER)`, and the marker is appended, so the
    result is always no longer than `limit` and always ends on a whole word.
    The blind `text[:500]` this replaces cut mid-token on a trailing partial
    word — 77 of board-steward's 154 rows in `runs` land exactly at 500
    characters and 63 of those end where the words ran out, not where a reader
    can tell the sentence stopped ("…remain under guardian observati").

    When the first word alone is longer than the room (a single 900-character
    token, a path, a base64 blob) there is no boundary to cut at, and the only
    honest options are a mid-word cut with a marker or an empty record. It
    takes the mid-word cut: the marker still says content followed, and a
    reader who sees 497 characters of a hash plus "..." is not misled.
    """
    if len(text) <= limit:
        return text
    room = max(1, limit - len(SUMMARY_MARKER))
    end = room
    # `text[end]` is the first character that does not fit. If it is not
    # whitespace, the word containing it is only partly inside the window, and
    # the window's last word is therefore a fragment — back off to the start of
    # it so what remains is a sequence of complete words.
    if not text[end].isspace():
        while end > 0 and not text[end - 1].isspace():
            end -= 1
    kept = text[:end].rstrip()
    if not kept:
        # No boundary in reach: keep the characters we have rather than an
        # empty record, which would read as "the run said nothing".
        kept = text[:room].rstrip()
        return kept + SUMMARY_MARKER if kept else text[:limit]
    return kept + SUMMARY_MARKER


# The one INSERT for the `runs` table. `record_run` and the crash-recovery sweep
# both write run rows, and the column list drifts (it gained `meta_json`, then
# `claims_json`, then `kind`, by ALTER TABLE): two copies of it is how one of them
# stops writing a column the other fills, and a row missing `completed_at` is
# invisible to every window query this table has. `kind` is in the list for the
# same reason the sweep carries `source`: a run row that cannot say which of its
# source's functions it was is only classifiable by joining back to `queue`, and
# #3526's whole point is that no instrument was going to do that join.
_RUN_INSERT_SQL = """INSERT INTO runs (run_id, queue_id, source, task_id, status,
                                     started_at, completed_at, duration_seconds,
                                     summary, artifact_path, response_json, meta_json,
                                     claims_json, kind)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""

#: The `by_kind` key for a run that has no kind to report (#3526). A run written
#: with `queue_id=NULL` — the poison sweep's own report — has no queue row to read
#: one from, and its rows have to be countable without being guessed at, or the
#: sum of the per-kind totals stops being the source's `total`. Not the string
#: `"null"`: that collides with a JSON `null` in every reader that walks the map,
#: and no `queue.kind` this pool enqueues is spelled with leading and trailing
#: underscores, so the no-kind bucket cannot be shadowed by a real kind.
NO_KIND = "__none__"


def _insert_run(conn: sqlite3.Connection, *, run_id: str, queue_id: Optional[int],
                source: str, status: str, started_at: str, completed_at: str,
                duration_seconds: float, summary: str = "", artifact_path: str = "",
                response_json: str = "", task_id: Optional[str] = None,
                meta_json: str = "", claims_json: str = "",
                kind: Optional[str] = None) -> None:
    """Insert one run row on `conn`, without committing.

    `summary` goes through `shorten_summary`, not a slice: this is the one place
    every run row's summary is written — `record_run`, the caller that already
    normalised through `pool.normalize_result`, and the crash-recovery sweep that
    never passed through it — so the column's shape (≤ 500 characters, and no
    word cut in half) is guaranteed here whatever a source or the pool hands in.
    A source that caps its own string first defeats that: a blind `[:500]`
    upstream arrives already 500 long and already split mid-word, and a cap that
    cannot see the difference stores it. Sources therefore hand back the whole
    sentence and let this insert own the length.

    No commit here on purpose: the crash-recovery sweep writes its rows inside
    the same transaction as the queue UPDATE that reclaims them, so a sweep
    cannot be half-applied — a run recorded while its queue row is still
    `running`, or a row reclaimed with no run behind it, are both the reading
    this item exists to prevent.

    `kind` is stored as handed in, with no default filled in. It is the claimed
    queue item's `kind`, and a run whose writer holds no queue row — the poison
    sweep records its own report under `queue_id=None` — has no kind to store, so
    it stays NULL and lands under the rollup's `NO_KIND` key rather than under a
    kind guessed from the source name. Guessing here would put a run inside a
    tally it is not evidence for, and would make the per-kind totals stop adding
    up to the source's `total` in exactly the rows nobody can re-derive.
    """
    conn.execute(
        _RUN_INSERT_SQL,
        (
            run_id, queue_id, source, task_id, status,
            started_at, completed_at, float(duration_seconds),
            shorten_summary(summary), artifact_path, response_json[:50000],
            meta_json[:20000] if meta_json else None,
            claims_json[:20000] if claims_json else None,
            kind,
        ),
    )


def _iso_seconds_between(start_iso: str, end_iso: str) -> float:
    """Elapsed seconds between two ISO timestamps, floored at 0.

    A wall-clock difference, not a monotonic one: the process that measured the
    run is gone, so the only two stamps left are the ones in the row. Timestamps
    that cannot be parsed return 0.0 rather than raising — a sweep that throws
    would leave every remaining row `running` and switch its source off for
    good, which is the #765 starvation bug wearing this fix's hat.
    """
    start = _iso_or_none(start_iso)
    end = _iso_or_none(end_iso)
    if start is None or end is None:
        return 0.0
    return max(0.0, (end - start).total_seconds())


#: #4035 — how long a row sat in the queue before a worker took it.
#:
#: A `scheduled-task` row is created for ONE cycle of its task's cadence, but
#: nothing retires it while it waits, so a row created for yesterday is claimed
#: exactly like a row created for this one. Measured on the live store: task #38's
#: row was enqueued 2026-11-10T06:00:54Z and claimed 2026-11-11T06:23:11Z —
#: 24 h 22 m, older than the task's own `frequency: daily` period — during the
#: 26 h `person` hold of 2026-11-10, and 4 of the 400 most recent claims in the 14
#: days to 2026-11-11 crossed their own period. The pool's aggregate age readers
#: (`pending_wait_by_source`, `fleet_watchdog._queue_starving`) already weigh
#: `enqueued_at`, but against a multiple of `max_duration` and never attached to
#: the run that a stale row went on to produce: the run record could not tell a
#: same-cycle run from a replay of a dead cycle.
#:
#: **The verdict is published, not acted on** — the row is neither dropped nor
#: re-stamped at claim. Dropping needs a frequency the queue cannot read
#: (`frequency` lives in the vault task front matter, and `claim_next` is shared by
#: every source, most of which has no period at all), and it is only safe once
#: someone has measured that `sources/scheduled_task.enqueue_if_due` re-enqueues a
#: dropped row whose task is still due — if it does not, a drop silently loses a
#: nightly, which is worse than a late run. Re-stamping is not on the table at all:
#: `enqueued_at` is the input to the priority-aging credit (`_effective_priority_sql`,
#: written for #2496's starved row) and to the starving-queue alarm, so rewriting it
#: at claim would erase the starvation evidence of the same hold that produced the
#: stale row and hand a day-old row the freshness of a new one.
#:
#: Whole seconds, floored at 0 for the same clock-skew reason
#: `_iso_seconds_between` floors, and **`None` when either stamp cannot be read** —
#: never 0. `0` is a claim that the row was claimed the instant it was enqueued,
#: which is the healthiest reading available, and an unreadable TEXT column must not
#: be allowed to earn it. An absent value and a zero stay two different answers all
#: the way into `runs.meta_json` and the run record's front matter.
def _queue_age_seconds(enqueued_at: Any, claimed_at: Any) -> Optional[int]:
    """Whole seconds between one row's `enqueued_at` and its `claimed_at`.

    `None` — not 0 — when either stamp is missing or unparseable. See the note
    above for why the absence is the point.
    """
    born = _iso_or_none(enqueued_at)
    claimed = _iso_or_none(claimed_at)
    if born is None or claimed is None:
        return None
    return max(0, int((claimed - born).total_seconds()))


def _loads_or_none(raw: Any) -> Optional[dict]:
    """Parse a JSON column, tolerating NULL and anything unparseable.

    A malformed triage blob must not make a queue row unreadable — the row is
    the work, the triage is a note about it.
    """
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass
class QueueItem:
    id: int
    source: str
    kind: str
    priority: int
    payload: dict
    dedup_key: Optional[str]
    state: str
    attempts: int
    enqueued_at: str
    claimed_at: Optional[str]
    claimed_by: Optional[str]
    completed_at: Optional[str]
    error: Optional[str]
    not_before: Optional[str] = None
    triaged_at: Optional[str] = None
    triage: Optional[dict] = None
    #: Derived, never a column: the row's own `enqueued_at` to its own
    #: `claimed_at`, as of whenever the row was last read. `None` until the row has
    #: a claimable pair of readable stamps — see `_queue_age_seconds` for why that
    #: is `None` and not 0, and why the number is published rather than enforced.
    queue_age_seconds: Optional[int] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "QueueItem":
        return cls(
            id=row["id"],
            source=row["source"],
            kind=row["kind"],
            priority=row["priority"],
            payload=json.loads(row["payload_json"]) if row["payload_json"] else {},
            dedup_key=row["dedup_key"],
            state=row["state"],
            attempts=row["attempts"],
            enqueued_at=row["enqueued_at"],
            claimed_at=row["claimed_at"],
            claimed_by=row["claimed_by"],
            completed_at=row["completed_at"],
            error=row["error"],
            not_before=(row["not_before"] if "not_before" in row.keys() else None),
            triaged_at=(row["triaged_at"] if "triaged_at" in row.keys() else None),
            triage=(_loads_or_none(row["triage_json"]) if "triage_json" in row.keys() else None),
            queue_age_seconds=_queue_age_seconds(row["enqueued_at"], row["claimed_at"]),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "kind": self.kind,
            "priority": self.priority,
            "payload": self.payload,
            "dedup_key": self.dedup_key,
            "state": self.state,
            "attempts": self.attempts,
            "enqueued_at": self.enqueued_at,
            "claimed_at": self.claimed_at,
            "claimed_by": self.claimed_by,
            "completed_at": self.completed_at,
            "error": self.error,
            "triaged_at": self.triaged_at,
            "triage": self.triage,
            "queue_age_seconds": self.queue_age_seconds,
        }


def queue_age_meta(item: QueueItem) -> dict:
    """The `runs.meta_json` keys that say how old `item` was when it was claimed.

    One key, minted beside the field it reads, because the pool writes a run row
    from THREE places — the success arm, the overrun arm and the exception arm —
    and a key spelled three times is a key one of those arms eventually drops. The
    same argument settled `session_ids` (#2087) and `kind` (#3526): the pool is the
    only writer holding a `QueueItem`, so the value has to come from here rather
    than from seventeen sources remembering to return it.

    Empty dict when there is no age to publish, so an unreadable stamp (or a row
    with no claim at all) leaves the key ABSENT rather than writing a 0 that reads
    as "claimed the instant it was enqueued" — the healthy bucket, and the one a
    22 h stale row must not be filed into.
    """
    if item.queue_age_seconds is None:
        return {}
    return {"queue_age_seconds": item.queue_age_seconds}


#: THE store-age statement, one spelling for the whole repo (#5180).
#: `WorkQueue.oldest_run_completed_at` and the module-level reader below are the only
#: two callers, and they differ in how they connect, never in what they ask: a second
#: `MIN()` over `started_at` or over the window-filtered rows would have the health
#: endpoint and the census instruments publish two different ages for one store.
OLDEST_RUN_SQL = "SELECT MIN(completed_at) FROM runs"


class WorkQueue:
    """Thread-safe SQLite-backed work queue.

    Use a single instance per process — connections are short-lived and
    opened inside a _lock for writes. Reads use fresh connections.

    **The queue owns the retry ceiling.** `max_attempts` is enforced at every
    path that can raise `attempts` — the claim itself and the crash-recovery
    sweep — not only inside `mark_failed`. That distinction is the whole
    point: the counter is bumped at claim time, so a path that hands a row
    back to `queued` without failing it (a process that died mid-run, which
    `recover_claimed` exists to mop up) used to climb past the cap without
    ever meeting the code that tested it. Row 3946 reached `attempts=9`
    against a cap of 3 that way, and `deep_research` reads that count as a
    topic's real retry budget.
    """

    def __init__(self, db_path: str | Path,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS):
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.max_attempts = self._valid_cap(max_attempts)
        self._init_db()

    # ── The retry ceiling ─────────────────────────────────────────────────

    @staticmethod
    def _valid_cap(max_attempts: int) -> int:
        """Coerce a supplied cap to something the enforcement can use.

        A cap below 1 is not honoured: it would mean "nothing is ever
        claimable", and the one caller that genuinely wants a row terminal
        without a run (`mark_failed(item, err, 0)` for an unknown source)
        states it at the call site, once, rather than setting the whole queue
        to zero at boot and disabling the pool.
        """
        try:
            cap = int(max_attempts)
        except (TypeError, ValueError):
            logger.warning("max_attempts %r is not a number — using %d",
                           max_attempts, DEFAULT_MAX_ATTEMPTS)
            return DEFAULT_MAX_ATTEMPTS
        if cap < 1:
            logger.warning("max_attempts=%d is below 1 — clamped to 1", cap)
            return 1
        return cap

    def set_max_attempts(self, max_attempts: int) -> int:
        """Adopt the ceiling a caller owns and return the effective value.

        The worker pool calls this from its constructor with the
        `workers.max_attempts` it was started with, so the configured number
        reaches enforcement without the queue having to read config — the
        queue is constructed by `get_queue()` long before the pool exists, and
        the aggregator process that also claims from this file never builds a
        pool at all.
        """
        self.max_attempts = self._valid_cap(max_attempts)
        return self.max_attempts

    @staticmethod
    def _cap_error(attempts: int, cap: int, action: str) -> str:
        """The `error` text recorded when the ceiling stops a row.

        Names the cap, because the row is the only record a person reading
        the Background tab will have of *why* this work stopped, and
        "max_attempts=3" is the thing they need to be able to grep.
        """
        return (f"max_attempts={cap} reached: {action} refused because the row "
                f"already carries {attempts} attempt(s), which is the cap on "
                f"claims. Poisoned instead of persisting attempts above the cap.")

    def _poison_at_cap(self, conn: sqlite3.Connection, row: sqlite3.Row,
                       cap: int, action: str) -> None:
        """Terminate a row whose attempt count has met the cap.

        Mirrors `mark_failed`'s terminal branch exactly — `completed_at`, the
        bounded error, and the released `dedup_key` — so a row stopped by the
        ceiling looks the same as one stopped by failure and the poison sweep
        triages it like any other poisoned item.
        """
        attempts = int(row["attempts"])
        conn.execute(
            "UPDATE queue SET state='poisoned', completed_at=?, error=?, dedup_key=NULL "
            "WHERE id=? AND state=?",
            (_now_iso(), self._cap_error(attempts, cap, action)[:2000],
             row["id"], row["state"]),
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Additive migration: retry-backoff support. `not_before` gates when a
            # requeued item becomes claimable again, so a failing item (e.g. during
            # a vLLM wedge) backs off instead of being re-claimed instantly.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(queue)").fetchall()}
            if "not_before" not in cols:
                conn.execute("ALTER TABLE queue ADD COLUMN not_before TEXT")
            # Additive migration: per-run structured metadata (stop_reason, usage,
            # num_turns, timeout/empty flags). Without it a run's outcome could only
            # be guessed from the free-text summary.
            run_cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "meta_json" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN meta_json TEXT")
            # Additive migration (#525): the run's claims, each with the check
            # that was run against disk and the status it came back. `summary` is
            # what the model said; this is what was verified about it. NULL means
            # no bundle was produced — a source outside the pilot, or a run that
            # never reached its claims — which the health view reports as
            # `runs_without_bundle` rather than as a clean sheet.
            if "claims_json" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN claims_json TEXT")
            # Additive migration (#3526): the claimed item's KIND, denormalised
            # onto the run row. `queue.kind` has always been NOT NULL, and a
            # source that runs two different functions — `youtube-digest` its
            # videos and its `paper` children — has always been able to separate
            # them with a JOIN. Nothing did: `/api/workers/health` reported the
            # source as one row, so a paper half that starts failing sits behind
            # the video half's rate and the reader has to hand-write the join to
            # know which half an alarm is about. `meta_json.kind` is not the
            # substitute: `workers/sources/youtube_digest.py` stamps it on paper
            # runs only, so 0 of that source's video rows carry the key at all,
            # and the rows missing it are the early failure paths — exactly the
            # population a fail-rate alarm is about.
            if "kind" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN kind TEXT")
                # Backfill the history once, from each row's own queue row. A
                # correlated subquery rather than `UPDATE ... FROM`, and the
                # predicate does the honesty: `queue_id IS NOT NULL` leaves the
                # rows that never had a queue item (the poison sweep writes its
                # own report that way) alone, and a run whose queue row has since
                # been deleted keeps NULL because the subquery yields NULL — the
                # kind is unknown, and filling it from `source` would be a guess
                # signed by the migration. `kind IS NULL` in the WHERE makes the
                # statement a no-op on any row that already carries one, so
                # re-running it can never overwrite a kind a writer stored.
                conn.execute(
                    "UPDATE runs SET kind = ("
                    "       SELECT q.kind FROM queue q WHERE q.id = runs.queue_id)"
                    " WHERE kind IS NULL AND queue_id IS NOT NULL")
            # The `run_id` the pool minted for the attempt now holding the row
            # (#1137). The log names it the moment the attempt starts; this is
            # what lets the recovery sweep write the interrupted row under the
            # SAME id, so a run the log says started is a run the table can be
            # queried for. NULL on rows predating the column and on rows never
            # marked running.
            if "current_run_id" not in cols:
                conn.execute("ALTER TABLE queue ADD COLUMN current_run_id TEXT")
            # Additive migration: poison-sweep bookkeeping. `triage_json` carries
            # the revive budget across a re-poisoning — mark_failed rewrites
            # state and error but leaves these alone, which is what stops a
            # revived-then-failed item from being revived forever.
            if "triaged_at" not in cols:
                conn.execute("ALTER TABLE queue ADD COLUMN triaged_at TEXT")
            if "triage_json" not in cols:
                conn.execute("ALTER TABLE queue ADD COLUMN triage_json TEXT")
            # `authority_grants` migrates too, here and not only in the grant
            # store: this is the module that owns the table, and a pool that
            # boots first must not hand the store a table a column behind.
            apply_grant_ddl(conn)
            conn.commit()
        logger.info("workers.db initialized at %s", self.db_path)

    # ── Enqueue ───────────────────────────────────────────────────────────

    def enqueue(
        self,
        source: str,
        kind: str,
        payload: dict | None = None,
        priority: int = 50,
        dedup_key: Optional[str] = None,
    ) -> Optional[int]:
        """Insert a new queued item. Returns id, or None if dedup collision.

        A dedup collision means an item with the same dedup_key already exists
        in state queued|claimed|running — the new enqueue is dropped (coalesced).
        If the existing item is completed/failed/poisoned, the new one supersedes
        it (old row keeps its dedup_key NULLed out).
        """
        payload_json = json.dumps(payload or {}, ensure_ascii=False, default=str)
        with self._lock, self._connect() as conn:
            if dedup_key:
                existing = conn.execute(
                    "SELECT id, state FROM queue WHERE dedup_key = ?",
                    (dedup_key,),
                ).fetchone()
                if existing:
                    if existing["state"] in ("queued", "claimed", "running"):
                        return None  # coalesce
                    # Old terminal row: null its dedup_key so the new one can own it.
                    conn.execute(
                        "UPDATE queue SET dedup_key = NULL WHERE id = ?",
                        (existing["id"],),
                    )

            cur = conn.execute(
                """INSERT INTO queue
                   (source, kind, priority, payload_json, dedup_key, state, enqueued_at)
                   VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
                (source, kind, priority, payload_json, dedup_key, _now_iso()),
            )
            conn.commit()
            return cur.lastrowid

    def has_live(self, dedup_key: str) -> bool:
        """Whether a row holding `dedup_key` is queued, claimed or running —
        exactly the rows an `enqueue` with that key would coalesce against."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM queue WHERE dedup_key = ? AND state IN ('queued','claimed','running')",
                (dedup_key,),
            ).fetchone()
            return row is not None

    # ── Claim (atomic) ────────────────────────────────────────────────────

    def claim_next(
        self,
        worker_id: str,
        max_inflight_per_source: dict[str, int] | None = None,
        exclude_sources: list[str] | None = None,
        exclude_tasks: list[str] | None = None,
    ) -> Optional[QueueItem]:
        """Claim the highest-priority claimable item. Atomic under the queue lock.

        If max_inflight_per_source is given, sources at or above their inflight
        quota (claimed + running) are excluded.

        `exclude_tasks` is the second, narrower list: task ids whose rows are held
        while their SOURCE stays open. The data-trip hold (#4359) needs it because
        the retention sweep dispatches under `scheduled-task`, the name every other
        autonomy task dispatches under, so a source-level hold for one bulk deleter
        would freeze the whole scheduled lane. It is the payload's `task_id` cast to
        text and compared against the pool's normalised form
        (`workers/pool.py:_task_id_of`'s `str(...)`), because `payload_json` carries
        whichever type the enquemer had; a row whose payload names no task is a
        member of no class and stays claimable. The predicate is `NOT json_valid
        (payload_json) OR ... NOT IN (...)` rather than a bare `json_extract` for the
        reason `:1871` records — over a non-JSON string `json_extract` raises
        `malformed JSON`, and here the query that would die is the CLAIM, so one
        corrupt row would stop every dispatch in the fleet. Like `exclude_sources`
        it is applied IN THE QUERY, not to a window of results: a held row that
        stays in the result set hides the claimable row behind it, which is the bug
        this method's own headline documents for the inflight quota.

        **The quota is applied in SQL, not to a window of results.** This used
        to `SELECT ... LIMIT 50` and then skip over-quota rows in Python, which
        is a different thing whenever the candidate set is larger than the
        window: fifty queued rows belonging to one saturated source, all at a
        lower priority number, fill the window completely and the loop returns
        None with claimable work sitting behind them. The pool then reads that
        as an empty queue and sleeps. Filtering the saturated sources out of
        the query means the ordering picks the first *claimable* row, whatever
        the depth of what it skipped, and `LIMIT 1` is then enough.

        `exclude_sources` is the worker pool's KV gate
        (`WorkerPool._kv_gate_held`): sources held back while the primary's
        KV cache is over budget. They join the same `NOT IN` as the saturated
        sources, for the same reason — a held source's queued rows must not
        hide a claimable row behind them.

        **Ordering is age-adjusted, and the stored number is not what is
        compared.** The row handed out is the lowest `priority` once the credit
        `_effective_priority_sql()` computes from `enqueued_at` has been taken off
        it. `priority ASC, enqueued_at ASC` alone made waiting a tiebreaker INSIDE
        one band and nowhere else, so a steady stream of fresh work at a lower
        number never once reached the head: a 23h37m `owed-check` row sat at
        attempts=0 on 2026-10-10 while the pool claimed seven priority-30 and
        priority-55 rows in twenty minutes (#2496). Below one `AGING_PERIOD_HOURS`
        nothing changes, and no row is rewritten to age it — the curve, the floor
        and the measurement behind both are on the constants.

        **The row comes out carrying how long it waited, and nothing here acts on
        it.** `QueueItem.queue_age_seconds` is `claimed_at - enqueued_at` in whole
        seconds, published so a run can be told apart from a replay of a cycle that
        already passed: a `person` hold of 2026-11-10 left task #38's row claimed
        24 h 22 m after it was enqueued, past that task's own daily period, with
        nothing on the run to say so. No predicate here reads that number. A
        frequency bound would need the task file, which lives in the vault and is
        invisible to a queue shared by sources that have no period at all, and
        dropping a late row is only safe once someone measures that
        `sources/scheduled_task.enqueue_if_due` re-enqueues one whose task is still
        due. Re-stamping `enqueued_at` is worse than either: it is the input to the
        aging credit above AND to `pending_wait_by_source`, so a rewrite at claim
        time deletes the starvation evidence of the very hold that made the row
        late. `_queue_age_seconds` and `queue_age_meta` carry the detail; the field
        reaches `runs.meta_json` and the run record's front matter through
        `workers/pool.py`.

        **A row already at the ceiling is not handed to a worker; it is
        poisoned, with the cap named in its `error`.** The claim is where the
        ceiling has to live because this method's own UPDATE is what raises
        `attempts`. `mark_failed` can only see rows that reached it through a
        failure, and the paths that do not — the crash-recovery sweep, or a
        revive parked one short of the cap that then dies again — used to
        inflate the count with nothing behind it. A row left `queued` but
        unclaimable would be the starvation bug this file already documents
        for the inflight quota, so the sweep terminates it and moves on.
        """
        max_inflight_per_source = max_inflight_per_source or {}
        with self._lock, self._connect() as conn:
            inflight_counts = {
                row["source"]: row["n"]
                for row in conn.execute(
                    "SELECT source, COUNT(*) AS n FROM queue "
                    "WHERE state IN ('claimed','running') GROUP BY source"
                ).fetchall()
            }
            saturated = [
                src for src, quota in max_inflight_per_source.items()
                if quota is not None and inflight_counts.get(src, 0) >= int(quota)
            ]
            sql = ("SELECT * FROM queue WHERE state='queued' "
                   "AND (not_before IS NULL OR not_before <= ?)")
            args: list[Any] = [_now_iso()]
            excluded = sorted(set(saturated) | set(exclude_sources or ()))
            if excluded:
                sql += f" AND source NOT IN ({','.join('?' * len(excluded))})"
                args.extend(excluded)
            # The narrower list, and the reason it is a second predicate rather than
            # more names in the one above: `scheduled-task` is the source of every
            # autonomy task, so holding it to stop the retention sweep would hold
            # the fleet's scheduled lane with it (#4359).
            held_tasks = sorted({str(t) for t in (exclude_tasks or ())})
            if held_tasks:
                sql += (" AND (NOT json_valid(payload_json)"
                        " OR COALESCE(CAST(json_extract(payload_json,"
                        " '$.task_id') AS TEXT), '')"
                        f" NOT IN ({','.join('?' * len(held_tasks))}))")
                args.extend(held_tasks)
            # Age-adjusted, then the two terms this ordering has always had. The
            # computed term is why `enqueued_at` survives as a SECOND tiebreak rather
            # than as the aging mechanism: inside one priority band it was already
            # oldest-first, and that is exactly the property aging has to extend ACROSS
            # bands. Both stay ahead of `LIMIT 1`, so the claim is still one row picked
            # in SQL — see the inflight-quota note above for why a Python-side sort of a
            # windowed result is not the same thing.
            order_expr, order_args = _effective_priority_sql()
            sql += (f" ORDER BY {order_expr} ASC, priority ASC, "
                    "enqueued_at ASC LIMIT 1")
            args.extend(order_args)

            cap = self.max_attempts
            # Re-read after the UPDATE rather than trusting rowcount: the lock
            # is per-process and the aggregator writes to the same file, so a
            # row can be claimed out from under this SELECT. A lost race is a
            # retry, not an empty queue — and it is counted apart from the cap
            # sweep below, because terminating an exhausted row is progress and
            # must not spend one of the race retries.
            losses = 0
            cap_sweeps = 0
            while losses < _CLAIM_RACE_RETRIES:
                row = conn.execute(sql, args).fetchone()
                if not row:
                    return None
                # The ceiling, enforced here rather than only in `mark_failed`,
                # because this UPDATE is what raises `attempts`: a row that got
                # back to `queued` without ever being failed — crash recovery,
                # or a revive that parked it one short of the cap and then died
                # again — would otherwise be handed out for attempt cap+1 and
                # every design that reads that number as a budget would be
                # reading a fiction. Terminate it and keep looking: leaving it
                # `queued` and unselectable is the starvation bug this file
                # already documents for the inflight quota.
                if int(row["attempts"]) >= cap:
                    if cap_sweeps >= _CLAIM_CAP_SCAN_LIMIT:
                        logger.warning(
                            "claim_next reached its %d-row cap-sweep bound; the rows "
                            "it passed are still refused at their next claim",
                            _CLAIM_CAP_SCAN_LIMIT)
                        return None
                    cap_sweeps += 1
                    self._poison_at_cap(conn, row, cap, "claim")
                    conn.commit()
                    continue
                # `current_run_id` is cleared here, not only by the sweep: the
                # column means "the attempt NOW holding this row", and a row
                # coming off a prior attempt still carries that attempt's id.
                # Nothing between this UPDATE and `mark_running` re-stamps it, so
                # a death in that window would leave the recovery sweep holding a
                # DEAD attempt's id — which already has a `runs` row, and
                # `runs.run_id` is a PRIMARY KEY: the sweep's INSERT would raise
                # and take the whole boot-time recovery with it. Minting the new
                # id at `mark_running` is the other half; this half makes the
                # gap between them carry no id at all, which is the truth.
                conn.execute(
                    "UPDATE queue SET state='claimed', claimed_at=?, claimed_by=?, attempts=attempts+1, "
                    "current_run_id=NULL "
                    "WHERE id=? AND state='queued'",
                    (_now_iso(), worker_id, row["id"]),
                )
                conn.commit()
                refreshed = conn.execute(
                    "SELECT * FROM queue WHERE id=?", (row["id"],)
                ).fetchone()
                if refreshed and refreshed["state"] == "claimed" \
                        and refreshed["claimed_by"] == worker_id:
                    return QueueItem.from_row(refreshed)
                losses += 1
        return None

    def mark_running(self, item_id: int, run_id: "str | None" = None) -> None:
        """Move the row to `running`, stamping the id this attempt was minted.

        `run_id` is optional so a caller with no id to record keeps working, but
        the pool always passes one: it is the only thing that survives an
        unhandled `CancelledError`, and therefore the only way the next boot's
        sweep can report the killed attempt under the id the log already names.

        A call with no id CLEARS the column rather than leaving whatever the
        previous attempt stamped. The column means "the attempt now holding this
        row", and the pool mints a fresh id per attempt, so a stale value is a
        lie: the sweep would write this death under an id that already has a
        recorded run, and the second attempt's wall clock would be billed to the
        first attempt's transcript.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE queue SET state='running', current_run_id=? "
                "WHERE id=? AND state='claimed'",
                (run_id, item_id),
            )
            conn.commit()

    def mark_completed(
        self,
        item_id: int,
        dedup_release: bool = True,
        not_before: Optional[str] = None,
    ) -> None:
        """Mark success. Clears `error` (prior retry errors become stale on success)
        and releases `dedup_key` so future enqueues of the same key succeed.
        `attempts` is preserved so 'recovered after N attempts' is still visible.

        `not_before` is the **deferral** (#1714): release the finished run but
        park the row until that timestamp, for a source whose run failed for a
        reason that is not the work's fault and wants the same row offered again
        later rather than a fresh one every tick. A deferred row goes back to
        `queued` with `completed_at` NULL and `attempts` kept, so it is neither
        terminal nor claimable until the stamp passes — and it KEEPS its
        `dedup_key`, which is the other half of the bound: releasing the key is
        exactly how the source's next tick slips a duplicate row past the
        `enqueue` coalesce, which is the churn the deferral exists to stop.
        `dedup_release` is therefore ignored while a deferral holds.

        A stamp that is unparseable or not strictly in the future is not a
        deferral, and the row completes normally instead. Honouring one of those
        would leave the row `queued` and instantly claimable — the tight failure
        loop `mark_failed`'s 30 s backoff exists to prevent — and losing a
        deferral quietly is why this one says so out loud.
        """
        deferred: Optional[str] = None
        if not_before is not None:
            when = _iso_or_none(not_before)
            if when is not None and when > datetime.now(timezone.utc):
                deferred = when.isoformat()
            else:
                logger.warning(
                    "mark_completed(%s): not_before=%r is not a future instant; "
                    "completing the row instead of deferring it", item_id, not_before)

        with self._lock, self._connect() as conn:
            if deferred is not None:
                conn.execute(
                    "UPDATE queue SET state='queued', claimed_at=NULL, claimed_by=NULL, "
                    "completed_at=NULL, error=NULL, not_before=? WHERE id=?",
                    (deferred, item_id),
                )
                conn.commit()
                return
            if dedup_release:
                conn.execute(
                    "UPDATE queue SET state='completed', completed_at=?, error=NULL, dedup_key=NULL WHERE id=?",
                    (_now_iso(), item_id),
                )
            else:
                conn.execute(
                    "UPDATE queue SET state='completed', completed_at=?, error=NULL WHERE id=?",
                    (_now_iso(), item_id),
                )
            conn.commit()

    def mark_failed(
        self,
        item_id: int,
        error: str,
        max_attempts: Optional[int] = None,
        charge_attempt: bool = True,
    ) -> str:
        """Mark failed. If attempts >= the cap, state=poisoned; else requeue.

        `max_attempts` defaults to the ceiling this queue already owns instead
        of a second literal 3, so the failure branch and the claim-time and
        recovery-time enforcement cannot drift apart. A caller that means
        something else says so at the call site: the pool passes its configured
        value, and the unknown-source path passes 0 to make a row terminal
        without ever running it.

        `charge_attempt=False` requeues the row WITHOUT the attempt its claim took
        (#5096). `claim_next` raises `attempts` as part of claiming, so a run that died
        before its work reached the engine had still spent an attempt it never used: on
        2026-12-10 three rows reached the cap and poisoned on `ConnectError` inside a
        `primary_hold` the pool had already journalled, and came back only through
        `revive` off the dead-letter pile. This is the queue's half of the ruling
        `app.autonomy._failure_kind_of` records for the autonomy lane — "an infra
        failure must not spend the retry budget so an outage can't disable the whole
        fleet" — and the CALLER grants it under a ceiling of its own
        (`_INFRA_REFUND_CEILING` in `workers/pool.py`), never off the error text. Two
        edges stay where they were: the cap is still tested on the POST-CLAIM count, so
        a row that has spent its attempts poisons whether or not the death looks like
        infrastructure; and the backoff is the rung the SURVIVING count is on, so a
        refund can never shorten the wait that keeps a row from re-claiming back into
        the outage it just died in.

        Returns the new state.
        """
        cap = self.max_attempts if max_attempts is None else int(max_attempts)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT attempts, dedup_key FROM queue WHERE id=?", (item_id,)
            ).fetchone()
            if not row:
                return "missing"
            attempts = row["attempts"]
            if attempts >= cap:
                conn.execute(
                    "UPDATE queue SET state='poisoned', completed_at=?, error=?, dedup_key=NULL WHERE id=?",
                    (_now_iso(), error[:2000], item_id),
                )
                new_state = "poisoned"
            else:
                # Exponential backoff before the item is claimable again, so a
                # failing item (esp. during a vLLM wedge) doesn't get re-claimed
                # instantly in a tight failure loop. 30s, 60s, 120s, ... capped 10m.
                # A refund requeues on the rung of the count it LEAVES BEHIND (a
                # surviving 0 sits on rung 0, the 30 s a charged count of 1 sits on),
                # so the refund never shortens the wait — and it writes `attempts`
                # because the claim had already raised it.
                surviving = attempts if charge_attempt else max(attempts - 1, 0)
                backoff = min(600, 30 * (2 ** max(0, surviving - 1)))
                not_before = (
                    datetime.now(timezone.utc) + timedelta(seconds=backoff)
                ).isoformat()
                conn.execute(
                    "UPDATE queue SET state='queued', attempts=?, claimed_at=NULL, claimed_by=NULL, "
                    "error=?, not_before=? WHERE id=?",
                    (surviving, error[:2000], not_before, item_id),
                )
                new_state = "queued"
            conn.commit()
            return new_state

    def uncharged_requeues(self, queue_id: int) -> int:
        """How many of this row's runs were requeued WITHOUT spending an attempt (#5096).

        The count is read off `runs.meta_json` rather than a counter the pool keeps in
        memory, for the reason the ceiling exists at all: an outage outlives a process,
        and a bound that resets when the backend restarts is not a bound. It is also why
        the refund writes its own key — the figure has to be readable AFTER the outage
        window closes, when the log line that announced it has rolled away.

        Rows whose `meta_json` is absent or unparseable are not counted: this answers
        "how many refunds did this row get", not "how many runs did it have".
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT meta_json FROM runs WHERE queue_id=?", (queue_id,)).fetchall()
        refunds = 0
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("attempt_charged") is False:
                refunds += 1
        return refunds

    def recover_claimed(self, worker_ids: list[str] | None = None) -> int:
        """Reset claimed|running items back to queued (called on startup).

        If worker_ids given, only reset items claimed by those workers
        (useful when a single worker dies but others keep running).

        **The pool calls this with no ids**, and the difference matters.
        Worker ids are positional (`worker-0` … `worker-{slots-1}`), so
        recovering only the current slot names strands every row claimed by a
        slot that no longer exists the moment `workers.slots` is reduced.
        Those rows sit in `running` forever, and because `claim_next` counts
        `claimed|running` toward the inflight quota, a source with
        `max_inflight: 1` is then silently switched off for good. Nothing is
        in flight when a pool starts, so the unfiltered sweep is the correct
        one; the filtered form stays for a caller that really is retiring one
        live worker among others.

        **This sweep enforces the same ceiling `claim_next` does, in both
        directions.** It is the path that produced the `attempts=9` against a
        cap of 3 recorded in backlog item #765: a process dies mid-run, the row
        comes back with its count intact, the next boot claims it and raises the
        count again, and no `mark_failed` call was ever involved — so nothing
        that tests the cap ever ran. A row that met the cap while in flight is
        terminated here rather than rejoined to the queue, and is not counted in
        the returned number. A row *below* the cap is recovered exactly as
        before: that is what a crash is for, and poisoning a first attempt
        because the machine was rebooted would turn an outage into lost work.

        **Every row this sweeps is recorded as an interrupted run.** A run that
        ends because the process died or the pool cancelled it passes through
        neither of `WorkerPool._run_item`'s two recording arms — `CancelledError`
        is a `BaseException`, and a `SIGKILL` records nothing either — so before
        this the only trace of a killed run was a line in a 10 MB rotating log,
        and every timeout and wasted-hours metric that reads `runs` reported a
        clean fleet while items were being re-queued from scratch (#1137). The
        sweep is the writer that survives every kind of death, so it is the
        writer: one `status='interrupted'` row per swept row, sharing the
        requeue's transaction. See `_record_interrupted_run` for the row's shape
        and for the one case where a run is already recorded and is skipped.

        Two interactions with the ceiling above that the tests pin, because they
        are where a second writer meets the first. **A row poisoned here is
        recorded as well as poisoned** — its attempt died in flight like any
        other and spent wall clock doing it — which means `return n` (the number
        *requeued*) can be smaller than the number of `runs` rows written; the
        log line reports both so the difference is visible rather than
        mysterious. And **every read precedes every write**: the SELECT above is
        the single snapshot that decides what gets recorded, and the poison
        UPDATE, the requeue and the INSERTs all follow it, so the recorded set
        cannot shift underneath the loop that writes it.
        """
        with self._lock, self._connect() as conn:
            owner_sql = ""
            owner_args: list[Any] = []
            if worker_ids:
                placeholders = ",".join("?" * len(worker_ids))
                owner_sql = f" AND claimed_by IN ({placeholders})"
                owner_args = list(worker_ids)
            cap = self.max_attempts

            # `kind` is in this list because it is read: the sweep is one of the
            # two writers of `runs`, and a snapshot that did not name it would
            # write every crash row with a NULL kind — leaving the interrupted
            # population, which is precisely the one an alarm gets raised on,
            # invisible to the per-kind tally (#3526).
            swept = conn.execute(
                f"SELECT id, state, attempts, source, kind, claimed_at, enqueued_at, "
                f"payload_json, current_run_id FROM queue "
                f"WHERE state IN ('claimed','running'){owner_sql}",
                owner_args,
            ).fetchall()
            exhausted = [r for r in swept if int(r["attempts"]) >= cap]
            for row in exhausted:
                self._poison_at_cap(conn, row, cap, "crash recovery")

            result = conn.execute(
                f"UPDATE queue SET state='queued', claimed_at=NULL, claimed_by=NULL, "
                f"current_run_id=NULL "
                f"WHERE state IN ('claimed','running') AND attempts < ?{owner_sql}",
                [cap, *owner_args],
            )
            swept_at = _now_iso()
            recorded = 0
            for row in swept:
                recorded += self._record_interrupted_run(conn, row, swept_at)
            conn.commit()
            n = result.rowcount or 0
            if recorded:
                logger.info(
                    "Recorded %d interrupted run(s) for runs with no live owner",
                    recorded)
            if exhausted:
                logger.warning(
                    "Recovered %d claimed/running item(s); %d at max_attempts=%d "
                    "were poisoned rather than requeued",
                    n, len(exhausted), cap)
            elif n:
                logger.info("Recovered %d claimed/running items to queued", n)
            return n

    #: Summary on a run row the sweep writes for a run that had no live owner.
    #: Matched by `autonomy.compute_health` only through `status`, never by
    #: text — a metric that reads a sentence can be broken by editing prose.
    INTERRUPTED_SUMMARY = "recovered: no live owner at pool start"

    def _record_interrupted_run(self, conn: sqlite3.Connection,
                                row: sqlite3.Row, swept_at: str) -> int:
        """Write the one `runs` row for a swept row, or skip it. Returns 0/1.

        The shape is fixed by what the row has to answer afterwards: "how much
        wall clock did the fleet burn on runs that never finished".

        - `queue_id` is the queue row's id, so `list_runs_joined` can still name
          the task through its LEFT JOIN and its payload.
        - `source` is the queue row's own, so the per-source rollup attributes
          the interruption instead of dropping it.
        - `kind` (#3526) is the queue row's own for the same reason. Crash rows
          are the population an alarm is most likely to be about, so a sweep that
          left the column NULL would put exactly the runs worth separating back
          behind their source's blended rate — which is what `queue.kind` has been
          unable to answer from the runs side until now.
        - `started_at` is the row's `claimed_at` — the instant the attempt began.
          A row left `claimed` with no stamp (a writer that died between the two
          UPDATEs) falls back to `enqueued_at`: `started_at` is NOT NULL, and a
          NULL would lose the run rather than date it early.
        - `completed_at` is the sweep instant, because `list_runs_joined` and
          `run_rollup_by_source` both window on it. A row carrying only
          `started_at` is invisible to the very health report this exists to
          correct.
        - `duration_seconds` is that span measured, not rounded up. A run that
          spans no measurable time is rare enough that reporting 0.0 for it is
          more truthful than inventing a floor.

        Skipped when the run already has a row: `record_run` happens BEFORE
        `mark_completed` in the pool, so a death in that gap leaves the queue row
        `running` with its run already recorded, and an unconditional sweep row
        would bill that run twice. The test is the pool's own `started_at`
        (taken just after the claim) against this row's `claimed_at`: any run
        this process could have recorded for this claim started at or after it,
        and a retry from an earlier boot always started before it, so a genuine
        second attempt still gets its row.

        That ordering is decided on parsed timestamps, deliberately not in SQL.
        `started_at` is an unconstrained TEXT column, so `started_at >= ?`
        compares a spelling rather than an instant and can rank a run that
        recorded itself BELOW the claim it belongs to — see `_iso_or_none`. A
        prior row whose stamp cannot be parsed is treated as not recorded: a
        corrupt legacy stamp must not silence a live one.
        """
        claimed_at = row["claimed_at"] or row["enqueued_at"]
        if not claimed_at:
            # No start at all: a row cannot be dated, and a fabricated timestamp
            # would put a duration into a metric that has to be believed.
            return 0
        claim = _iso_or_none(claimed_at)
        if claim is not None:
            prior = conn.execute(
                "SELECT started_at FROM runs WHERE queue_id=?", (row["id"],)
            ).fetchall()
            if any((st := _iso_or_none(r[0])) is not None and st >= claim
                   for r in prior):
                return 0
        payload = _loads_or_none(row["payload_json"]) or {}
        task_id = payload.get("task_id")
        stamped = row["current_run_id"]
        if stamped and conn.execute(
                "SELECT 1 FROM runs WHERE run_id=? LIMIT 1", (stamped,)
        ).fetchone():
            # A DEAD attempt's id left on the row — a build that predates the
            # claim-time clear, or a claim that died before `mark_running` after
            # an earlier attempt had already recorded itself. `runs.run_id` is a
            # PRIMARY KEY, so writing under it would raise IntegrityError inside
            # the sweep's transaction and abort boot-time recovery for EVERY
            # stranded row, not just this one. Minting instead costs the cross-
            # check one id it cannot resolve; failing the sweep costs the fleet
            # every run it was about to reclaim.
            stamped = None
        _insert_run(
            conn,
            # The id the pool minted and logged for this attempt when the row
            # carries one; a freshly minted one only when it does not — a row
            # stranded before `mark_running`, or one claimed by a build that
            # predates this column.
            run_id=stamped or new_run_id(str(row["source"])),
            queue_id=row["id"],
            source=str(row["source"]),
            # Read straight off the snapshot, with no `row.keys()` fallback: a
            # sweep whose SELECT stopped naming `kind` must raise here rather than
            # write a batch of NULLs and hand the crash rows back to the blind
            # spot #3526 closes. `queue.kind` is NOT NULL, so this is never NULL
            # for a row that was claimed — every swept row was.
            kind=row["kind"],
            task_id=None if task_id is None else str(task_id),
            status="interrupted",
            started_at=str(claimed_at),
            completed_at=swept_at,
            duration_seconds=_iso_seconds_between(str(claimed_at), swept_at),
            summary=self.INTERRUPTED_SUMMARY,
            meta_json=json.dumps({"interrupted": True}),
        )
        return 1

    # ── Poison triage (see workers/maintenance.py) ────────────────────────

    def revive(
        self,
        item_id: int,
        *,
        attempts: int,
        delay_seconds: float,
        triage: dict | None = None,
    ) -> bool:
        """Return a poisoned item to `queued` for a bounded retry.

        `attempts` is set explicitly rather than reset to 0: the sweep hands an
        item exactly one more claim, not a fresh budget of `max_attempts`. A
        job with a 600s cap given three fresh tries is half an hour of GPU
        spent on a guess about a failure nobody has diagnosed yet.

        The `dedup_key` is already gone (mark_failed NULLs it on poison) and
        cannot be restored, so a revive cannot coalesce against whatever the
        source enqueued in the meantime — callers must check `has_open_sibling`
        first or the sweep becomes a duplicate-work generator.
        """
        not_before = (
            datetime.now(timezone.utc) + timedelta(seconds=max(0.0, delay_seconds))
        ).isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE queue SET state='queued', attempts=?, claimed_at=NULL, "
                "claimed_by=NULL, completed_at=NULL, not_before=?, "
                "triaged_at=?, triage_json=? WHERE id=? AND state='poisoned'",
                (int(attempts), not_before, _now_iso(),
                 json.dumps(triage or {}, default=str), item_id),
            )
            conn.commit()
            return bool(cur.rowcount)

    def quarantine(self, item_id: int, triage: dict | None = None) -> bool:
        """Move a poisoned item to the terminal `quarantined` state.

        Quarantine is a distinct state rather than a flag on `poisoned` so that
        `poisoned` keeps meaning "needs attention". An alarm that also counts
        every row already looked at stops being an alarm.
        """
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE queue SET state='quarantined', "
                "completed_at=COALESCE(completed_at, ?), dedup_key=NULL, "
                "triaged_at=?, triage_json=? WHERE id=? AND state='poisoned'",
                (now, now, json.dumps(triage or {}, default=str), item_id),
            )
            conn.commit()
            return bool(cur.rowcount)

    def has_open_sibling(
        self, source: str, kind: str, payload: dict, exclude_id: int
    ) -> bool:
        """True if an equivalent item is already queued, claimed or running."""
        payload_json = json.dumps(payload or {}, ensure_ascii=False, default=str)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM queue WHERE source=? AND kind=? AND payload_json=? "
                "AND id<>? AND state IN ('queued','claimed','running') LIMIT 1",
                (source, kind, payload_json, exclude_id),
            ).fetchone()
            return row is not None

    # ── Inspection ────────────────────────────────────────────────────────

    def get(self, item_id: int) -> Optional[QueueItem]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM queue WHERE id=?", (item_id,)).fetchone()
            return QueueItem.from_row(row) if row else None

    def list_items(
        self,
        state: Optional[str] = None,
        source: Optional[str] = None,
        limit: int = 100,
    ) -> list[QueueItem]:
        q = "SELECT * FROM queue WHERE 1=1"
        args: list[Any] = []
        if state:
            q += " AND state=?"
            args.append(state)
        if source:
            q += " AND source=?"
            args.append(source)
        q += " ORDER BY enqueued_at DESC LIMIT ?"
        args.append(limit)
        with self._connect() as conn:
            rows = conn.execute(q, args).fetchall()
            return [QueueItem.from_row(r) for r in rows]

    def depth_by_source(self) -> dict[str, dict[str, int]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, state, COUNT(*) as n FROM queue GROUP BY source, state"
            ).fetchall()
            out: dict[str, dict[str, int]] = {}
            for r in rows:
                out.setdefault(r["source"], {})[r["state"]] = r["n"]
            return out

    def pending_wait_by_source(
        self,
        *,
        bound_seconds: int = PENDING_WAIT_BOUND_SECONDS,
        now: Optional[datetime] = None,
        held_sources: Optional[Iterable[str]] = None,
    ) -> dict[str, dict[str, float]]:
        """Per source: how long the oldest row still in state 'queued' has been
        waiting, and how many of those rows are past `bound_seconds`, split by
        whether a claim gate is holding that source back.

        This is the observation #1526's four-day outage lacked. Row 515 of the live
        queue sat from `enqueued_at` 2026-09-25T08:00:33Z to `claimed_at`
        19:10:40Z — 11 h 10 min on source `scheduled-task`, with no failure anywhere
        to point at, and autonomy #24 (`frequency: 6x-daily`) lost two slots the same
        way. `depth_by_source` answers how many rows wait and `run_rollup_by_source`
        how the last runs went; neither answers how long the oldest request has been
        standing, so a starved pool and an idle one look the same in the payload.

        Deliberate boundaries:

        * `state='queued'` only. A `claimed`/`running` row has a worker; its problem
          is duration, which the rollup already measures.
        * A row whose `not_before` is still in the future is EXCLUDED from both
          figures. That is `mark_failed`'s retry back-off parking the row until a
          later instant — waiting by design, not pool starvation — and counting it
          would let one failing item with a long back-off report the whole source as
          starving. Same rule `workers/fleet_watchdog.py::_queue_starving` applies to
          its own age read.
        * No `since` filter, unlike every other read here. The wait is the state of
          the queue NOW; a row that has waited 10 days is the finding, and windowing
          the read by `days` would drop precisely the row that matters.
        * A row whose `enqueued_at` cannot be parsed contributes no age, so a
          hand-written stamp this module did not write cannot invent a wait. It is
          invisible to this figure, which is why it is not a completeness check on
          the queue — `depth` beside it is.
        * Source is reported only for sources that HAVE a queued row. Absence means
          nothing is waiting; the caller renders that as zeros rather than null, so a
          dashboard reading a healthy pool never divides by a missing field.
        * `held_sources` — the names a claim gate is holding back right now, which
          `WorkerPool.held_source_names()` answers — splits each source's figures in
          two. A row whose source is in that set counts into
          `held_max_wait_seconds`/`held_over_bound_count`; every other row counts into
          `max_wait_seconds`/`over_bound_count`. With no names passed (or an empty
          set) nothing is held, the `held_*` pair is 0.0/0 on every source, and the
          unheld pair is exactly the figure this read returned before #3713 — so
          #1526's shape, rows past the bound with nothing holding them, still lands in
          `over_bound_count` and still reads as starvation.

          Why the split belongs HERE rather than at a call site: a hold removes a
          source from the claim query in SQL (`WorkerPool._claim_holds` ->
          `claim_next(exclude_sources=...)`), so a held lane can never be claimed and
          aging can never reach it, while this read excluded nothing about a hold and
          published a by-design hold as pool starvation. The read is the one place all
          three of its consumers meet — the health route, `fleet_watchdog`'s stall
          alarm, and `web/src/api.ts`'s panel — and #3713's own findings are that
          splitting it at one of those call sites leaves the other two posting the old
          number. Splitting here is also why a held lane still gets a key: its rows are
          real rows in `state='queued'`, and dropping the key would make "held" and
          "idle" the same payload again.
        """
        moment = now or datetime.now(timezone.utc)
        held = set(held_sources or ())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, enqueued_at, not_before FROM queue WHERE state='queued'"
            ).fetchall()
        out: dict[str, dict[str, float]] = {}
        for r in rows:
            source = str(r["source"])
            entry = out.setdefault(source, {"max_wait_seconds": 0.0,
                                            "over_bound_count": 0,
                                            "held_max_wait_seconds": 0.0,
                                            "held_over_bound_count": 0})
            # One source, one verdict: a gate holds a NAME, never a single row, so
            # every queued row of a held source is a held row. `held` therefore picks
            # which pair of the four figures below this row counts into, and never
            # splits one source's rows across both pairs.
            key = "held_" if source in held else ""
            enqueued = _iso_or_none(r["enqueued_at"])
            if enqueued is None:
                # The only exclusion that is not about the row's state. A stamp this
                # module did not write, in a shape it cannot parse, gives the row no
                # age: `datetime.fromisoformat` raising means there is no instant to
                # subtract, and inventing one would put hours of wait on the record
                # that no writer claimed. Note what is NOT excluded: a stamp with no
                # UTC offset is stamped UTC by `_iso_or_none`, the module's standing
                # assumption about naive stamps, shared with `_iso_seconds_between`
                # (which bills GPU-hours on it) and with the watchdog's own age read
                # (`fleet_watchdog._queue_starving` -> `autonomy._parse_iso`). This box
                # runs at UTC-7, so a foreign writer stamping naive LOCAL times would
                # inflate this figure by 7 h — a real exposure, and the same one every
                # other duration here already carries. Excluding naive stamps instead
                # would make the wait the one reading on this table that disagrees with
                # the GPU-hours beside it, so the convention is kept and named, and
                # pinned by test_a_naive_enqueued_at_is_read_as_utc_like_every_other.
                continue
            parked_until = _iso_or_none(r["not_before"])
            if parked_until is not None and parked_until > moment:
                continue
            wait = (moment - enqueued).total_seconds()
            if wait > entry[key + "max_wait_seconds"]:
                entry[key + "max_wait_seconds"] = round(wait, 3)
            if wait > bound_seconds:
                entry[key + "over_bound_count"] += 1
        return out

    def claims_by_source(
        self, since_iso: str, exclude_source: Optional[str] = None
    ) -> list[tuple[str, int]]:
        """How many rows each source had CLAIMED since `since_iso`, busiest first.

        Reads `queue.claimed_at`, which `claim_next` stamps on every claim — not
        `runs.started_at`, because a run row is written when a job FINISHES, so a fleet
        mid-flight on a hundred items answers zero there and reads as a stalled pool.
        `claimed_at` is also the column the watchdog's own lease findings
        (`stale_leases`) weigh, so this reads the trace the rest of the alert reads.

        NO state filter, deliberately, because filtering on state is what made the
        evidence disappear: a claim is a fact stamped once and never rewritten, while a
        row's state moves on. Measured on this box 2026-10-14 over the 12 h window that
        produced the five false posts — `select source, count(*) from queue where
        claimed_at >= '2026-10-13T04:00:00' and claimed_at < '2026-10-14T04:00:00'
        group by source` — 426 claims from 14 sources, and every one of those rows sits
        in `completed` now except a single quarantined one. A predicate restricted to
        `claimed`/`running` answers **zero** for that window, which would have handed
        the alarm back its false accusation the moment the outranking work finished; and
        `autotriage` runs in about a minute, so on a busy board in-flight rows are a
        handful at any instant. Terminal rows are not folded out on any cadence that
        would matter here: the oldest `completed` row in the store dates to
        2026-09-22.

        `ORDER BY n DESC, source ASC` is a total order, so a caller naming the top entry
        names the same source on every tick rather than whichever one SQLite returned
        first today.

        `exclude_source` drops one source from the count — for the watchdog's stall
        alarm, where the source whose OWN row is waiting is not evidence that someone
        else got ahead of it.
        """
        sql = "SELECT source, COUNT(*) AS n FROM queue WHERE claimed_at >= ?"
        args: list = [since_iso]
        if exclude_source is not None:
            sql += " AND source <> ?"
            args.append(exclude_source)
        sql += " GROUP BY source ORDER BY n DESC, source ASC"
        with self._connect() as conn:
            return [(r["source"], r["n"]) for r in conn.execute(sql, args)]

    # ── Runs ──────────────────────────────────────────────────────────────

    def record_run(
        self,
        run_id: str,
        queue_id: Optional[int],
        source: str,
        status: str,
        started_at: str,
        completed_at: str,
        duration_seconds: float,
        summary: str = "",
        artifact_path: str = "",
        response_json: str = "",
        task_id: Optional[str] = None,
        meta_json: str = "",
        claims_json: str = "",
        kind: Optional[str] = None,
    ) -> None:
        """Record one finished run.

        `kind` is the claimed item's kind (#3526), and the pool — the only caller
        that holds a `QueueItem` — passes `item.kind` on all three of its arms
        (success, timeout, exception), so a run is classifiable by function from
        its own row instead of by joining to `queue`. Left None by a caller that
        has no queue item to read one from, which the rollup publishes under
        `NO_KIND` rather than guessing.
        """
        with self._lock, self._connect() as conn:
            _insert_run(
                conn, run_id=run_id, queue_id=queue_id, source=source,
                status=status, started_at=started_at, completed_at=completed_at,
                duration_seconds=duration_seconds, summary=summary,
                artifact_path=artifact_path, response_json=response_json,
                task_id=task_id, meta_json=meta_json, claims_json=claims_json,
                kind=kind,
            )
            conn.commit()

    def list_runs(
        self,
        source: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict]:
        q = "SELECT * FROM runs WHERE 1=1"
        args: list[Any] = []
        if source:
            q += " AND source=?"
            args.append(source)
        if task_id:
            q += " AND task_id=?"
            args.append(task_id)
        q += " ORDER BY completed_at DESC LIMIT ?"
        args.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    def run_rollup_by_source(self, since_iso: str) -> dict[str, dict]:
        """Per-source run counts and durations since `since_iso`.

        The rollup `/api/workers/status` never had. That endpoint reports
        configuration (enabled, interval, max_inflight) and queue depth, which
        together say what a source is *allowed* to do and how much is waiting
        — and nothing at all about whether it works. A source failing every
        run looked exactly like a source succeeding at every run.

        Three counts of "nothing happened" have to stay apart, and this
        dashboard is where they get read. `skipped` is a POOL statement: the
        worker took the lease and returned the bare `{"skipped": reason}` the pool
        defines. `unfinished_matrix` and its two causes are a RUNTIME statement
        read out of the row's own `response_json`. `silent` (#3211) is a third,
        also a runtime statement, read out of `meta_json` — and for
        `scheduled-task` it is the ONLY no-op that exists: 1063 runs of that source
        in the store on 2026-10-23, `skipped` 0, `silent` 1 — the committed witness
        `backlog/data/2026-10-23.3211-lloyd-data-workers.db` re-derives all three —
        because that source's status is
        app.autonomy.run_task's and run_task never says `skipped` for a turn that
        looked and found nothing. The key is additive both ways: it is present and
        0 for every source whose adapter never writes `meta.silent`, and it leaves
        `total`, `ok`, `failed`, `skipped` and `fail_rate` exactly as they are —
        a silent run is a success, counted in `ok`, not a skipped one moved
        somewhere else.

        The six evidence keys (#3288) answer a question the rest of this dict
        cannot: `claims_verified` alone does not say how many runs it rests on,
        and `architecture/workers.md` §3 carried that denominator as prose until
        the prose went stale. They are the same six `app.autonomy.py` publishes
        per task and in `/api/autonomy/health`'s `fleet` block, decoded by the
        same two functions, and this route publishes no claim rate of its own —
        the rate with the unevaluable rule on it stays the autonomy route's.

        The two failure-age keys (#3527) answer where inside the window a rate's
        failures sit, which no count here could say. `last_failure` is the
        `completed_at` of this source's newest `failed`/`interrupted` run in the
        window and None when the window holds none; `consecutive_failures` is how
        many of its newest runs are failures before the first success, the same
        key `/api/autonomy/health` publishes per task and computed the same way —
        newest-first, an open streak closed by the first success, `skipped` rows
        outside it. They exist because `fail_rate` is a ratio over a window and a
        window has no shape: `total: 100, failed: 51, last_completed: <a success
        from an hour ago>` is exactly as consistent with "reverted four days ago"
        as with "failing right now", and #3523 was filed at `high` off that
        ambiguity over a burst the reader could only date by hand-running a
        `SELECT max(completed_at)` this payload should have carried. Neither key
        moves `total`, `ok`, `failed`, `skipped` or `fail_rate`.

        The `by_kind` map (#3526) answers a question a per-SOURCE row cannot:
        which of a source's two functions an alarm is about. `youtube-digest` is
        documented as two — the video digest and the `kind="paper"` child — and
        the split has always been real in `queue.kind` and invisible here: one
        row per source, so a paper half that starts failing sits behind the video
        half's rate and vice versa. Measured 2026-11-04 over the live 7-day
        window, that source published `total: 50, failed: 1, fail_rate: 0.02`
        while its paper half was 6 success and 1 failure — a 1-in-7 rate printed
        as 2 %, recoverable only by hand-writing `JOIN queue`, which no script in
        this repo does. `run.kind` is what makes it a column read instead of a
        join; `runs.meta_json.kind` is not, because `workers/sources/youtube_digest.py`
        stamps it on paper rows only (0 of that source's video rows carry the key,
        and the paper rows missing it are the early failure paths). One entry per
        kind with `total`, `failed` and `fail_rate` over the SAME window; runs
        with no kind land under `NO_KIND`. The partition is exact — every window
        row is in exactly one group — so the per-kind totals sum to this dict's
        `total`, and `failed` uses the identical status pair, so they sum to
        `failed` too. Nothing else here moves: `total`, `ok`, `failed`, `skipped`,
        `silent`, `unfinished_matrix`, `deadline_cut`, `matrix_shrunk`, the six
        evidence keys, `fail_rate`, `gpu_hours`, `last_completed`, `last_failure`
        and `consecutive_failures` are computed by the statements that computed
        them before this key existed.

        Aggregated in SQL rather than by walking rows in Python, because the
        Background tab polls this beside everything else and `runs` is the
        table that grows fastest. The one exception is deliberate and bounded:
        the rows SQL has just counted as carrying a `claims_json` are fetched and
        decoded in Python, because the bundle's verdicts are read by
        `app.autonomy`'s decoder and reimplementing it in `json_extract` would be
        a second parser of one column. That pass is bounded by the pilot's scope
        (202 bundled rows lifetime against 3,697 rows in the live 7-day window as
        measured 2026-10-25), not by `runs`, and the split it publishes is still
        the SQL count — the decoder only subtracts the rows it refuses.
        """
        # `interrupted` is billed as a failure here, not as a fourth bucket:
        # #1137's rows are runs whose process died, and a rollup that left them
        # outside ok/failed/skipped would report a source whose runs keep being
        # killed as though it never ran them at all — depressing `fail_rate`
        # exactly when the panel most needs it to rise.
        # `unfinished_matrix` (#1687) is a run's own verdict on whether it
        # measured anything, and it lives in `response_json`, not `status`: a
        # round that stopped before the end of its trial matrix returns cleanly,
        # so it is a `success`. autoresearch proved the reading wrong five runs
        # running — every completed round on 2026-09-27 carried
        # `"deadline_stopped": true` with 2-3 bench tasks never reached, which
        # `scripts/autoresearch/run_round.py` turns into `should=False` for every
        # variant, so `ok: 5, failed: 0, fail_rate: 0.0` described a source that
        # had been unable to promote anything since the cap fix.
        #
        # `unfinished` is the union of two causes that #1857 splits, because
        # since #1715 they mean opposite things. `deadline_cut` is the state
        # #1687 was filed for: `scripts/autoresearch/run_round.py:1428` sets
        # `deadline_stopped` from `tasks_not_reached`, so the round stopped
        # mid-matrix at its wall-clock deadline and every variant came back
        # `should=False`. `matrix_shrunk` is that fix working as designed:
        # `:1753` writes `matrix_dropped_tasks` out of the pre-trial cost
        # projection (#1605, with #1715's shrink fallback) and the round then
        # ran what was left to the end, writing its `round_summary`.
        #
        # Leaving them merged inverts the alarm rather than merely burying it.
        # Measured 2026-09-29 over the live 7-day window, autoresearch read
        # `unfinished_matrix: 16` = 7 deadline cuts + 9 projection shrinks, and
        # filtered to runs completed after 2026-09-28T08:00Z it is 0 cuts and 9
        # shrinks of 9 — every sampled round dropping the identical four
        # `bench_01x_audit_*` tasks, so the shrink is permanent and the union
        # would keep reading ~= `total` while the thing the count exists to
        # expose stays at zero. The union is still emitted, unchanged and still
        # exactly the sum of the two, because #1687's pins read it and so does
        # anything already consuming the key.
        #
        # `json_valid` is load-bearing, not hygiene: `response_json` defaults to
        # the empty string, and 1348 of the 1365 runs in the 7-day window as
        # measured on 2026-09-28 hold something sqlite cannot parse, so a bare
        # `json_extract` over this table raises `malformed JSON` — which `/api/workers/health` catches and
        # answers with `health: null` for every source, trading a working week
        # for no data at all. `json_extract` gives an array back as its own JSON
        # text, so `<> '[]'` is the non-empty test and a missing key is NULL,
        # which both `IS 1` and `IS NOT NULL` read as 0. The guard is on all
        # three expressions, not just the original: splitting one `SUM` into
        # three is exactly where an unguarded extract would ride back in.
        # `IS NOT 1` is what keeps the two disjoint — it is true for a JSON
        # `false` and for a missing key alike, so a round that was cut AND
        # shrunk lands in `deadline_cut` alone.
        q = """SELECT source,
                      COUNT(*)                                   AS total,
                      SUM(status = 'success')                     AS ok,
                      SUM(status IN ('failed','interrupted'))     AS failed,
                      SUM(status = 'skipped')                     AS skipped,
                      SUM(CASE WHEN json_valid(response_json) THEN
                              json_extract(response_json, '$.deadline_stopped') IS 1
                              OR (json_extract(response_json,
                                               '$.matrix_dropped_tasks') IS NOT NULL
                                  AND json_extract(response_json,
                                               '$.matrix_dropped_tasks') <> '[]')
                           ELSE 0 END)                            AS unfinished,
                      SUM(CASE WHEN json_valid(response_json) THEN
                              json_extract(response_json,
                                           '$.deadline_stopped') IS 1
                           ELSE 0 END)                            AS deadline_cut,
                      SUM(CASE WHEN json_valid(response_json) THEN
                              json_extract(response_json,
                                           '$.deadline_stopped') IS NOT 1
                              AND json_extract(response_json,
                                               '$.matrix_dropped_tasks') IS NOT NULL
                              AND json_extract(response_json,
                                               '$.matrix_dropped_tasks') <> '[]'
                           ELSE 0 END)                            AS matrix_shrunk,
                      -- #3211: the no-op an autonomy fire makes, which `skipped`
                      -- above cannot ever report for that source. Every other
                      -- source reports a bare {"skipped": reason} that the pool
                      -- turns into status='skipped'; the scheduled-task adapter
                      -- copies app.autonomy.run_task's status verbatim, and
                      -- run_task returns 'skipped' on exactly two routes (the task
                      -- is already in_progress; an unconfigured-model refusal) --
                      -- neither of which is "looked and found nothing". A turn that
                      -- surfaced nothing ends on the [SILENT] sentinel, is recorded
                      -- status='success', and leaves its verdict in meta_json as
                      -- $.silent, written by app/autonomy.py from the same
                      -- run_is_silent the Discord notify gates on. So it is read
                      -- here as its OWN count, and nothing above is reinterpreted.
                      -- Guarded for the same reason `response_json` is, with a
                      -- sharper edge: `json_extract` evaluates PER ROW, so one
                      -- unparseable `meta_json` raises through the whole SELECT and
                      -- the router's answer to a raising rollup is `health: null`
                      -- for EVERY source -- including the ones that never go
                      -- silent. Every row of every source parses on live data today
                      -- (measured 2026-10-23: `json_valid(meta_json)=0 AND
                      -- meta_json<>''` matches 0 rows across all 15 sources), which
                      -- is a fact about the rows that exist, not a property to lean
                      -- on: `meta_json` is written by adapters, and a future one may
                      -- write anything the pool's `out["meta"]` happened to hold.
                      SUM(CASE WHEN json_valid(meta_json)
                              THEN json_extract(meta_json, '$.silent')
                              ELSE 0 END)                         AS silent,
                      -- #3288: how many of this source's runs carry an evidence
                      -- bundle at all, which is the denominator every claim
                      -- tally on either health route is computed over. The five
                      -- counters lived only on /api/autonomy/health -- per task
                      -- and in its `fleet` block -- so the route this doc's
                      -- section 7 sends an operator to, and the one Mission
                      -- Control's Background view reads, published a source's
                      -- runs with no way to say how many of them were ever
                      -- checked. Same table, same window, one more SUM.
                      --
                      -- This is a SELECTION, not the verdict. `runs` held 15,150
                      -- rows at filing and the live 7-day window 3,697 of them,
                      -- against 202 bundled rows LIFETIME, so a Python pass over
                      -- every window row would put thousands of json.loads on
                      -- each Background poll -- the growth this method's
                      -- docstring says it aggregates in SQL to stay ahead of.
                      -- Counting candidates here and fetching only those bounds
                      -- the decode by the pilot's scope instead.
                      --
                      -- It cannot be the published number either, and `[1,2]` is
                      -- the shape that proves it: SQL calls a JSON array a
                      -- non-empty column, while _row_claims -- the one decoder,
                      -- shared with the autonomy route so one claim cannot be
                      -- counted two ways -- refuses anything that is not an
                      -- object, as it refuses `{not json`. So the figure printed
                      -- below is this count MINUS the rows the decoder refuses,
                      -- and `runs_without_bundle` is the remainder of `total`.
                      -- Deriving `with` from the decode pass alone would make the
                      -- two halves of the partition come from two statements,
                      -- which is the twice-computed denominator this file has
                      -- been burned on before (see app/autonomy.py's note on the
                      -- fleet block quoting the rollup instead of summing again).
                      SUM(claims_json IS NOT NULL
                          AND claims_json <> '')                  AS bundle_rows,
                      SUM(COALESCE(duration_seconds, 0))          AS seconds,
                      MAX(completed_at)                           AS last_completed,
                      -- #3527: the newest FAILURE in the window, beside the newest
                      -- run. `last_completed` alone is how a 51 % rate got filed as
                      -- a live defect (#3523): a source whose burst ended four days
                      -- ago and has succeeded since reports the same
                      -- `last_completed` shape as one failing right now, because
                      -- that field is a MAX over ALL rows and says nothing about
                      -- which rows were the failures. This is the same MAX taken
                      -- over the rows `failed` above counts -- the identical
                      -- status pair, so `last_failure` can only be non-null when
                      -- `failed` is non-zero -- and the same lexical-comparison
                      -- property `last_completed` already relies on, so the two
                      -- ages are comparable with each other. NULL, not 0 and not
                      -- the empty string, when the window holds no failed or
                      -- interrupted row: "no failures to date" is a fact about the
                      -- window, and an empty-string stand-in would sort before
                      -- every real stamp and read as an ancient failure.
                      MAX(CASE WHEN status IN ('failed','interrupted')
                               THEN completed_at END)             AS last_failure
               FROM runs WHERE completed_at >= ? GROUP BY source"""
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(q, (since_iso,)).fetchall()]
            # The bounded second read named by the `bundle_rows` comment above:
            # exactly the rows that SQL just counted as carrying something, and
            # nothing else from the window. 202 rows lifetime on the live store
            # against 3,697 rows in the live 7-day window, so what this loop
            # deserialises is bounded by the #525 pilot's scope and not by how
            # fast `runs` grows. It shares the window predicate with `q`, byte for
            # byte, because a second window edge would be a second denominator.
            bundled = [dict(r) for r in conn.execute(
                "SELECT source, claims_json FROM runs"
                " WHERE completed_at >= ?"
                "   AND claims_json IS NOT NULL AND claims_json <> ''",
                (since_iso,)).fetchall()]
            # #3527: the clean tail — how many of this source's newest runs are
            # still failures. `app/autonomy.py:5709-5721` computes exactly this as
            # `consecutive_failures` for the autonomy fleet by walking its rows
            # newest-first (`list_runs_joined`'s `ORDER BY completed_at DESC`) and
            # closing an open streak at the first success; this rollup is
            # aggregated in SQL instead, and the equivalent of that walk is "the
            # failed/interrupted rows that are NEWER than the source's newest
            # success in the window". Same key, same meaning, one less thing for a
            # reader to have to know differs between the two routes.
            #
            # It is one grouped statement, not a Python walk, for the reason this
            # method's docstring gives: `runs` is the fastest-growing table and
            # the Background tab polls this every few seconds. The window
            # predicate is the same `since_iso`, bound twice, because a second
            # window edge would be a second denominator — and the subquery shares
            # it so a success that fell out of the window cannot hold the streak
            # open: a source whose last success was 8 days ago and which has
            # failed four times since then has a streak of 4 here, which is the
            # reading `days=7` is asking for.
            #
            # `COALESCE(..., '')` is the no-success-in-window branch, and `''` is
            # the deliberate floor: every ISO stamp is lexically greater than it,
            # so when the window holds no success at all every failed row counts
            # and the streak is the whole failure count. That is not a filler, it
            # is the answer — a week of nothing but failures has a streak of its
            # whole week of failures.
            #
            # Two honest limits, both inherited from the newest-first walk this
            # mirrors rather than invented here: a row stamped at the exact
            # instant of the newest success is not counted (the walk would order
            # those two rows arbitrarily), and a `skipped` row neither extends nor
            # breaks the streak, because `compute_health` drops those rows with a
            # `continue` before the streak is touched at all.
            streak_rows = [dict(r) for r in conn.execute(
                "SELECT r.source                                              AS source,"
                "       SUM(r.completed_at > COALESCE(("
                "             SELECT MAX(s.completed_at) FROM runs s"
                "              WHERE s.source = r.source"
                "                AND s.status = 'success'"
                "                AND s.completed_at >= ?), ''))                AS consec"
                " FROM runs r"
                " WHERE r.completed_at >= ?"
                "   AND r.status IN ('failed','interrupted')"
                " GROUP BY r.source",
                (since_iso, since_iso)).fetchall()]
            streak = {str(r["source"]): int(r["consec"] or 0) for r in streak_rows}
            # #3526: the same window, split by the run's own `kind`. One grouped
            # statement beside the streak's, on the same connection and with the
            # same `since_iso`, because a second window edge would be a second
            # denominator — and `failed` here is the IDENTICAL status pair the
            # main SELECT counts, so the per-kind failures add up to the source's
            # `failed` by construction rather than by agreement between two
            # spellings. A `GROUP BY source, kind` also cannot invent a row: every
            # window row lands in exactly one group, NULL included, which is what
            # makes the per-kind totals sum to `total`.
            kind_rows = [dict(r) for r in conn.execute(
                "SELECT source                                  AS source,"
                "       kind                                    AS kind,"
                "       COUNT(*)                                AS total,"
                "       SUM(status IN ('failed','interrupted'))  AS failed"
                " FROM runs WHERE completed_at >= ?"
                " GROUP BY source, kind",
                (since_iso,)).fetchall()]

        # #3526: one entry per (source, kind) group, keyed by the kind's own
        # spelling so a reader greps the payload for `paper` and finds the paper
        # half. A NULL `kind` — a run written with no queue row to read one from,
        # or one whose queue row predates the column — goes under `NO_KIND`, which
        # keeps the partition total instead of dropping the rows that are hardest
        # to attribute. `fail_rate` divides by that kind's OWN total: the source's
        # rate is the blend this exists to look through, and quoting it per kind
        # would put the masked figure back in the field that unmasks it.
        by_kind: dict[str, dict[str, dict]] = {}
        for r in kind_rows:
            src = str(r["source"])
            key = NO_KIND if r["kind"] is None else str(r["kind"])
            kind_total = int(r["total"] or 0)
            kind_failed = int(r["failed"] or 0)
            by_kind.setdefault(src, {})[key] = {
                "total": kind_total,
                "failed": kind_failed,
                # A group only exists because a row fell into it, so the
                # denominator is never 0; the guard is the same shape as the
                # source-level one above rather than a second opinion on it.
                "fail_rate": (kind_failed / kind_total) if kind_total else None,
            }

        def _tally_zero() -> dict:
            """The four claim counts at zero. Written once, used by both passes."""
            return {"claims_checked": 0, "claims_verified": 0,
                    "claims_refuted": 0, "claims_insufficient": 0}

        claims_by_source = {str(r["source"]): _tally_zero() for r in rows}
        refused: dict[str, int] = {}
        if bundled:
            # THE decoder, not a second one. `_row_claims` decides what counts as
            # a bundle and `_claim_status` which verdicts are countable, and both
            # are the functions `/api/autonomy/health` tallies with — so the two
            # routes' denominators can only disagree if one of them stops calling
            # them, which is the same reason `app/routers/workers.py` imports
            # `_health_window_fields` out of `app.autonomy` rather than
            # re-deriving the clamp. Function-local because `app.autonomy` is the
            # fleet's top module and reaches this file from inside its own
            # functions; a module-level import would put that cycle on every
            # `workers.pool` boot for one call site.
            from app.autonomy import _claim_status, _row_claims, _tally_add

            for row in bundled:
                src = str(row["source"])
                bundle = _row_claims(row)
                if bundle is None:
                    # Absent is not the same as empty, and neither is a clean
                    # check: `{not json` and `[1,2]` both land here, and each is
                    # subtracted from the SQL count below so the row reads as a
                    # run WITHOUT a bundle rather than as a run that verified
                    # nothing. Counting it as a bundle would inflate the
                    # denominator a verified rate rests on, which is the
                    # reads-its-own-missing-input-as-zero defect #525 exists to
                    # retire.
                    refused[src] = refused.get(src, 0) + 1
                    continue
                tally = claims_by_source.setdefault(src, _tally_zero())
                for claim in bundle.get("claims") or []:
                    # A status outside `_ROLLUP_STATUSES` answers "" and is
                    # counted by none of the four — including `claims_checked`,
                    # which `_tally_add` moves with the verdict rather than
                    # letting this file decide.
                    status = _claim_status(claim)
                    if status:
                        _tally_add(tally, status)

        out: dict[str, dict] = {}
        for r in rows:
            total = int(r["total"] or 0)
            failed = int(r["failed"] or 0)
            src = str(r["source"])
            # See the `bundle_rows` comment: the SQL count is the figure, and the
            # decoder only ever subtracts from it, so the split partitions `total`
            # from one statement's arithmetic.
            with_bundle = int(r["bundle_rows"] or 0) - refused.get(src, 0)
            ev = claims_by_source.get(src) or _tally_zero()
            out[src] = {
                "total": total,
                "ok": int(r["ok"] or 0),
                "failed": failed,
                "skipped": int(r["skipped"] or 0),
                # #3211, additive on purpose. `skipped` is the POOL's verdict, and
                # it stays 0 for `scheduled-task` however many turns found nothing,
                # because that source's status comes from run_task rather than from
                # a `{"skipped": reason}` result. This is the count of turns that
                # ran, succeeded, and surfaced nothing — the number #3207's "is
                # polling costing us?" decision needs, which until now existed only
                # in runs.meta_json and had to be derived by hand with SQL. It reads
                # the same source of truth the Discord gate trusts
                # (app/autonomy.py's run_is_silent -> meta["silent"]), so the two
                # cannot drift. Read it with `total` beside it: 1 of 1062 and 1 of 2
                # are opposite readings of one integer, as `unfinished_matrix` says
                # of itself above. A silent run IS an ok run, so this count sits
                # inside `ok` and outside `skipped` — never a subtraction from
                # either.
                "silent": int(r["silent"] or 0),
                # Emitted beside `total` on purpose: the same integer is the
                # opposite reading at 2 of 40 and at 2 of 2, and a source with no
                # run in the window gets no dict at all from this method rather
                # than a 0 that reads as "looked, nothing incomplete".
                "unfinished_matrix": int(r["unfinished"] or 0),
                # #1857: the two causes of that union, beside it rather than
                # instead of it. `deadline_cut` alone is the failure #1687 was
                # built to surface; `matrix_shrunk` is #1605/#1715's projection
                # doing its job and is now every autoresearch round there is.
                # Both need `total` beside them to mean anything, for the same
                # reason the union above does.
                "deadline_cut": int(r["deadline_cut"] or 0),
                "matrix_shrunk": int(r["matrix_shrunk"] or 0),
                # #3288: the evidence pilot's coverage, per source. The six keys
                # are `app.autonomy`'s — same names, same decoder, so a figure
                # read here and one read off `/api/autonomy/health` are the same
                # measurement of the same rows. They are the DENOMINATOR, not a
                # rate: `claims_verified` printed alone is the number that made
                # the pilot unreadable, because it does not say how many runs it
                # rests on, and `architecture/workers.md` §3 carried that
                # sentence as prose until it stopped being true. This route
                # deliberately gains no claim RATE of its own — the
                # unknown-not-zero rule and the unevaluable rule (a window whose
                # runs mostly carry no bundle reports no rate at all) belong to
                # `refuted_or_insufficient_rate` on the autonomy route, and a
                # second rate here would be a second place to get that wrong.
                # Present-and-zero is the shape for a source outside the pilot:
                # `runs_with_bundle` of 0 says "every run in the window was
                # unchecked", which is a reading, where a missing key is a gap
                # (the #3211 argument, applied one column over).
                "runs_with_bundle": with_bundle,
                "runs_without_bundle": total - with_bundle,
                "claims_checked": int(ev["claims_checked"]),
                "claims_verified": int(ev["claims_verified"]),
                "claims_refuted": int(ev["claims_refuted"]),
                "claims_insufficient": int(ev["claims_insufficient"]),
                # A rate over zero runs is not 0.0, it is unknown — and
                # rendering "0% failing" for a source that has never run is
                # the reading this panel exists to prevent.
                "fail_rate": (failed / total) if total else None,
                "gpu_hours": round(float(r["seconds"] or 0) / 3600.0, 2),
                "last_completed": r["last_completed"],
                # #3527: the two fields that make a rate readable as a rate rather
                # than as a property. `fail_rate` is a ratio over a window and says
                # nothing about WHERE inside that window its numerator sits, which
                # is how a burst that a landed commit had already reverted read as
                # a standing 51 % defect: `last_completed` was a fresh SUCCESS and
                # `total` was 100, so the block had no field that was not
                # consistent with "still failing". Read these three together and
                # the shape is unmistakable — `last_failure` older than
                # `last_completed` with `consecutive_failures: 0` means the tail is
                # clean and the rate is history; `consecutive_failures` equal to
                # `failed` means the window has been nothing but failures.
                #
                # Both are additive on purpose, like `silent` and the evidence six
                # above: neither moves `total`, `ok`, `failed`, `skipped` or
                # `fail_rate`, so every reader that already divides `failed` by
                # `total` divides the same two numbers. A source with no run in the
                # window still gets no dict at all from this method, so `None` here
                # means only "ran, and nothing failed".
                "last_failure": r["last_failure"],
                "consecutive_failures": streak.get(src, 0),
                # #3526: the source's outcomes split by the run's own `kind`, and
                # additive in exactly the way `silent` and the evidence six are —
                # every key above is computed by the same unchanged statement, so
                # a reader that divides `failed` by `total` still divides the same
                # two numbers. Its absence would be the whole defect: on the live
                # store the day this landed, `youtube-digest` reported one row
                # whose single failure belonged to the `paper` half, and the only
                # way to see that was a hand-written JOIN no script in the repo
                # does. Present for every source, `{}` is not a gap — a source
                # whose runs all carry no kind still gets the `NO_KIND` key.
                "by_kind": by_kind.get(src, {}),
            }
        return out

    def oldest_run_completed_at(self, source: Optional[str] = None) -> Optional[str]:
        """The oldest `completed_at` the store holds, unfiltered.

        `/api/autonomy/health` needs it to say how old its own verdict is
        (#1401), and it cannot get that from the window-filtered read: with
        every row predating the window that read returns nothing at all, and
        "no data" is precisely the shape the clamp exists to tell apart from a
        clean bill of health. So this queries the store, not the window — no
        `completed_at >= ?` predicate, deliberately.

        `source=None` drops the source predicate too and returns the age of the
        whole `runs` table, which is what `/api/workers/health` needs for its
        top-level clamp (#2127): that endpoint answers for every source at once,
        and picking one source's age to stand for all of them would be a verdict
        about a source nobody asked about. One call, one `MIN()`, rather than a
        connection per source (15 on the live box) reduced in Python.
        """
        with self._connect() as conn:
            if source is None:
                row = conn.execute(OLDEST_RUN_SQL).fetchone()
            else:
                row = conn.execute(
                    OLDEST_RUN_SQL + " WHERE source=?", (source,)).fetchone()
        return row[0] if row and row[0] else None

    def list_runs_joined(self, source: str, since_iso: str,
                         limit: int = 20000) -> list[dict]:
        """Runs since `since_iso`, joined to their queue row.

        The join recovers the task_id for historical rows written before the
        pool passed one through (237 such rows / 73.6 GPU-hours were otherwise
        unattributable): the payload always carried it.
        """
        q = """SELECT r.*, q.payload_json AS queue_payload_json
               FROM runs r LEFT JOIN queue q ON q.id = r.queue_id
               WHERE r.source = ? AND r.completed_at >= ?
               ORDER BY r.completed_at DESC LIMIT ?"""
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(q, (source, since_iso, limit)).fetchall()]

    # ── Watermarks ────────────────────────────────────────────────────────

    def wm_get(self, source: str, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM watermarks WHERE source=? AND key=?",
                (source, key),
            ).fetchone()
            return row["value"] if row else None

    def wm_updated_at(self, source: str, key: str) -> Optional[str]:
        """When a watermark row was last written, or None if it does not exist.

        `wm_get` answers WHAT is remembered and cannot answer SINCE WHEN: it
        selects `value`, and `updated_at` — which `wm_set` stamps on every write —
        is read by nothing. That gap is #1550. The instant an operator paused the
        worker pool lives ONLY in this column, so the held duration, the one thing
        an alert or the Mission Control panel needed to say about a 16.5 h hold on
        2026-09-24/25, was obtainable no other way than raw SQL against
        `workers.db`.

        It is the row's own timestamp rather than an instant the writer stores
        alongside its value on purpose: a second copy of the clock can disagree
        with the row it describes, and one accessor both sides read is what keeps
        an alert and a panel quoting the same duration for one hold.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT updated_at FROM watermarks WHERE source=? AND key=?",
                (source, key),
            ).fetchone()
            return row["updated_at"] if row else None

    def wm_keys(self, source: str) -> list[str]:
        """Every watermark key this source has recorded.

        Sources that must remember a *set* — session-distill's "already
        distilled" markers — read it in one query rather than one `wm_get`
        per candidate.
        """
        with self._connect() as conn:
            return [
                r["key"] for r in conn.execute(
                    "SELECT key FROM watermarks WHERE source=?", (source,)
                ).fetchall()
            ]

    def wm_all(self, source: str) -> dict[str, str]:
        """Every watermark under one source. Used by the poison sweep to walk
        and prune its per-signature tallies."""
        with self._connect() as conn:
            return {
                r["key"]: r["value"]
                for r in conn.execute(
                    "SELECT key, value FROM watermarks WHERE source=?", (source,)
                ).fetchall()
            }

    def wm_delete(self, source: str, key: str) -> None:
        """Drop one watermark. Used to retire a cursor a source has outgrown,
        and by the poison sweep to prune a tally."""
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM watermarks WHERE source=? AND key=?",
                         (source, key))
            conn.commit()

    def wm_set(self, source: str, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO watermarks (source, key, value, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(source, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (source, key, value, _now_iso()),
            )
            conn.commit()

    # — operator-hold history (#2615) --------------------------------------

    def pause_journal_append(self, *, value: str, holder_kind: str, actor: str,
                             at: str | None = None) -> int:
        """Append one operator-hold transition; return the new row's id.

        Append-only: no UPDATE and no DELETE here, because the whole of #2615 is
        that the flip which overwrote the last one left no countable record. A
        lift carries `hold_id` — the id of the open take row it closes — so one
        hold is one pair of rows and a duration is a subtraction, not a guess.

        `BEGIN IMMEDIATE` for the pairing read and the INSERT together: reading
        "which take is still open" outside the write transaction would let two
        lifts closing at once both name the same take, which is a history that
        double-counts a hold — the failure this store exists to remove.
        """
        stamp = at or _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            hold_id = None
            if value == "0":
                # The take this lift closes: the newest one no lift points at yet.
                # Pairing lives only on the lift row, so a take row is written once
                # and never revisited — "which hold is open" stays a read.
                row = conn.execute(
                    "SELECT id FROM pause_journal "
                    "WHERE value = '1' "
                    "  AND id NOT IN (SELECT hold_id FROM pause_journal "
                    "                 WHERE hold_id IS NOT NULL) "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
                hold_id = row["id"] if row else None
            cur = conn.execute(
                "INSERT INTO pause_journal (at, value, holder_kind, actor, hold_id) "
                "VALUES (?,?,?,?,?)",
                (stamp, value, holder_kind, actor, hold_id),
            )
            conn.commit()
            return int(cur.lastrowid)

    def pause_journal_holds(self, *, after: str | None = None,
                            before: str | None = None) -> list[dict]:
        """Every hold taken in the window, with its end, duration, kind and actor.

        One SELECT answers "how many times was the fleet held, and for how long,
        and who by" — the question the two watermark rows can never answer because
        each flip overwrote the last. `after`/`before` are ISO stamps compared
        against the take's own instant (both ends inclusive-ish: text ISO compare,
        same convention as every other `at`/`completed_at` window in this file).
        An open hold has `ended_at` and `duration_s` None, which is the honest
        answer for a hold that has not been lifted rather than a zero.
        """
        sql = ("SELECT t.id AS hold_id, t.at AS started_at, l.at AS ended_at, "
               "       t.holder_kind AS holder_kind, t.actor AS actor "
               "FROM pause_journal t "
               "LEFT JOIN pause_journal l ON l.hold_id = t.id AND l.value = '0' "
               "WHERE t.value = '1'")
        params: list[str] = []
        if after is not None:
            sql += " AND t.at >= ?"
            params.append(after)
        if before is not None:
            sql += " AND t.at <= ?"
            params.append(before)
        sql += " ORDER BY t.id"
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            started = _iso_or_none(row["started_at"])
            ended = _iso_or_none(row["ended_at"])
            out.append({
                "hold_id": row["hold_id"],
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
                "duration_s": ((ended - started).total_seconds()
                               if started and ended else None),
                "holder_kind": row["holder_kind"],
                "actor": row["actor"],
            })
        return out

    def hold_journal_append(self, *, gate: str, value: str,
                            held_sources: Optional[Sequence[str]] = None,
                            detail: str = "",
                            at: str | None = None) -> int:
        """Append one gate engage/release row, and prune the window on the way past.

        Exactly one row per gate transition — the same event `workers/pool.py` logs
        at INFO — so an engagement is a pair of rows and a duration is a subtraction.
        A release names the engage it closes in `hold_id`, the newest engage for THAT
        gate with no release pointing at it; pairing is per gate, because two gates
        can be engaged at once and a release from one must not close the other's
        open row and leave both looking ended.

        **The prune is what bounds this store, and it is in the writer on purpose.**
        `scripts/groundskeeper/retention-sweep.py` bounds the other growing stores of
        this database, including `pause_journal`, and a store missing from its table
        is a store nothing bounds. This one is not: a gate's transitions are a
        handful of rows a day at the most (the round hold engaged 3 times on
        2026-11-02), so the writer keeping HOLD_JOURNAL_MAX_AGE_DAYS of history is
        the whole rule, and a sweep would be a second reader of a horizon that only
        ever needs one. Rows older than the window are deleted in the same
        transaction as the insert, so a process that appends forever cannot grow
        this table without limit; a process that stops appending leaves at most the
        window it last wrote.
        """
        stamp = at or _now_iso()
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=HOLD_JOURNAL_MAX_AGE_DAYS)).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            hold_id = None
            if value == "release":
                # The newest engage of THIS gate that no release points at yet. An
                # engage row's own `hold_id` is always NULL — the key lives on the
                # release, one direction only — so "open" cannot be read off the
                # engage's columns and must be asked as a NOT EXISTS over the releases.
                # Selecting on `hold_id IS NULL` here instead would pair a second
                # release with the first engagement it already closed and leave the
                # real open one open forever.
                row = conn.execute(
                    "SELECT e.id FROM hold_journal e "
                    "WHERE e.gate = ? AND e.value = 'engage' "
                    "  AND NOT EXISTS (SELECT 1 FROM hold_journal r "
                    "                  WHERE r.hold_id = e.id) "
                    "ORDER BY e.id DESC LIMIT 1",
                    (gate,),
                ).fetchone()
                hold_id = row["id"] if row else None
            cur = conn.execute(
                "INSERT INTO hold_journal (at, gate, value, held_sources, detail, "
                " hold_id) VALUES (?,?,?,?,?,?)",
                (stamp, gate, value,
                 json.dumps(list(held_sources)) if held_sources is not None else None,
                 detail or None, hold_id),
            )
            conn.execute("DELETE FROM hold_journal WHERE at < ?", (cutoff,))
            conn.commit()
            return int(cur.lastrowid)

    def hold_journal_window(self, *, since: str,
                            gate: Optional[str] = None) -> list[dict]:
        """Every gate transition at or after `since`, oldest first.

        The read that answers "what held this lane, when did it engage, and is it
        still holding" for a window `server.err` cannot cover — the file rotates at
        10 MB and spanned 41 minutes on 2026-11-02, while a round hold had a lane
        waiting 8 h 53 m. `held_sources` is decoded back to a list (an engage
        carrying `[]` means a gate that was engaged over nothing, which is a
        different fact from `None` on a release). `open` says this engage has no
        release yet, which is how a reader tells a gate that is still holding from
        one that released and pruned nothing.
        """
        sql = ("SELECT id, at, gate, value, held_sources, detail, hold_id, "
               "  (SELECT COUNT(*) FROM hold_journal r WHERE r.hold_id = h.id) "
               "  AS closed "
               "FROM hold_journal h WHERE h.at >= ?")
        params: list[str] = [since]
        if gate is not None:
            sql += " AND h.gate = ?"
            params.append(gate)
        sql += " ORDER BY h.id"
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            raw = row["held_sources"]
            out.append({
                "id": int(row["id"]),
                "at": row["at"],
                "gate": row["gate"],
                "value": row["value"],
                "held_sources": (json.loads(raw) if raw is not None else None),
                "detail": row["detail"],
                "hold_id": row["hold_id"],
                # An engage is open while nothing points at it. Read as a count over
                # the releases rather than off this row's own `hold_id`, which is NULL
                # on every engage — a version that tested THAT would report every past
                # engagement as still holding, which is the opposite of the question.
                "open": (row["value"] == "engage" and not row["closed"]),
            })
        return out


# ── Module-level singleton ────────────────────────────────────────────────

_queue_instance: Optional[WorkQueue] = None


def configured_db_path() -> Path:
    """The `workers.db_path` the live config names, expanded.

    This lives here rather than in each caller because **the aggregator is a
    different process from the backend**. Only the backend runs
    `start_worker_pool`, so nothing initialises the singleton on the
    aggregator side and a bare `get_queue()` there raises — which is how the
    `autoresearch_run` MCP tool came to answer "work queue not available" for
    its entire life. Not one queue row in `workers.db` carries the `targets`
    payload that tool sends, because not one of its enqueues ever reached the
    database. A process that wants the shared queue asks for the configured
    path instead of inventing one, and WAL makes the sharing safe.
    """
    from app import paths
    from app.config import CONFIG
    raw = (CONFIG.get("workers") or {}).get("db_path") or str(paths.WORKERS_DB)
    return Path(str(raw).replace("${LLOYD_DATA}", str(paths.DATA_ROOT))).expanduser()


def oldest_run_completed_at(db_path: str | Path,
                            source: Optional[str] = None) -> Optional[str]:
    """`WorkQueue.oldest_run_completed_at` for a process that does not own the store.

    The instruments that report over `workers.db` — `scripts/automod/landed_outcomes.py`,
    `scripts/util/bench_drop_watch.py`, `scripts/reasoning_by_job_class.py` — open it read
    only and refuse to create it, and they must keep doing that: `WorkQueue(db_path)` runs
    `_init_db()` and `PRAGMA journal_mode=WAL`, so booting one to ask a question would
    write to the production queue from a census. This asks the same question — the one
    `OLDEST_RUN_SQL`, not a second `MIN()` over some other column — over a `mode=ro`
    connection, so the health endpoint's `oldest_input` and an instrument's are the same
    measurement of the same store (#5180).

    A missing or unopenable file is a `None`, which is the store saying it holds nothing
    reachable, and is how a caller distinguishes "no rows" from "no store". A store whose
    `runs` table lacks `completed_at` (a hand-made fixture, or a pre-migration file)
    raises `sqlite3.OperationalError` like any other bad query: a wrong schema is an
    error, not an empty answer.
    """
    path = Path(db_path).expanduser()
    if not path.is_file():
        return None
    uri = f"file:{path}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        row = (con.execute(OLDEST_RUN_SQL).fetchone() if source is None else
               con.execute(OLDEST_RUN_SQL + " WHERE source=?", (source,)).fetchone())
    finally:
        con.close()
    return row[0] if row and row[0] else None


def configured_max_attempts() -> int:
    """The `workers.max_attempts` the live config names, defaulting as the code always did.

    The ceiling arrives at the queue by two routes and both are needed. The
    backend's `WorkerPool.__init__` calls `set_max_attempts` with the value
    `start_worker_pool` was handed; this covers every *other* process, because
    the aggregator never builds a pool — the same reason `configured_db_path`
    exists. Without it the aggregator enforces this module's default while the
    backend enforces the config, on one shared file, which is the two-numbers
    problem #765 is about.
    """
    try:
        from app.config import CONFIG
        raw = (CONFIG.get("workers") or {}).get("max_attempts")
    except (ImportError, AttributeError, TypeError, ValueError):
        # A cap that cannot be read must not make the shared queue
        # unconstructible. The default is a ceiling, not a licence.
        return DEFAULT_MAX_ATTEMPTS
    return DEFAULT_MAX_ATTEMPTS if raw is None else max(1, int(raw))


def get_queue(db_path: str | Path | None = None) -> WorkQueue:
    """Get or create the process-wide WorkQueue singleton.

    Raising when no path has ever been supplied is deliberate and load-bearing:
    the routers use it to tell "workers are switched off" from "workers are
    running and empty", and auto-creating the database here would make a
    disabled pool report itself initialised. Callers outside the backend pass
    `configured_db_path()`.

    The singleton takes the configured ceiling with it. In the backend the pool
    overwrites it a moment later with the same number; in the aggregator, which
    never builds a pool and only ever reaches the queue this way, this is the
    only thing that makes its enforcement match the backend's on the shared
    file. See `configured_max_attempts`.
    """
    global _queue_instance
    if _queue_instance is None:
        if db_path is None:
            raise RuntimeError("First call to get_queue() must pass db_path")
        _queue_instance = WorkQueue(db_path, max_attempts=configured_max_attempts())
    return _queue_instance


def new_run_id(source: str) -> str:
    """Generate a run_id matching the existing `run_<source>_<ts>_<hex>` shape."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"run_{source}_{ts}_{uuid.uuid4().hex[:6]}"
