r"""The failure-issue ledger: recurring failures as named, dated, countable issues.

#611 wanted this and its round `SM_20260919_145031` died at a 503 grader with no
ref, no stash and no worktree, so this is a rewrite rather than a re-land
(#2079). `git log --all -S'failure_issues'` and `-S'failure_events'` both return
0 commits over every ref (`git for-each-ref | wc -l` is 161 at this base,
`86ab880d`), and `git grep -l
"failure_issue" -- '*.py'` returns 0 files — the two positive controls that make
those zeros mean something are `58cca994` for `normalize_message` and
`agent-services/guardian/detect.py:1` for `def normalize_message`.

**The problem it solves.** A failure that repeats is currently only visible as
prose. The guardian's `Service down, but no promotion to revert` alert fired 18
times between 2026-09-06T18:34:06Z and 2026-09-29T23:14:16Z (measured over
`promotions-archive-202609.jsonl.gz` + `promotions.jsonl`) and no store could
answer "when did it start" or "how often per day". Onset and prevalence are the
two things that make a standing nuisance investigable, and neither exists until
something is a row.

# The one signature, borrowed

Every signature here comes from the guardian's own normalizer,
`agent-services/guardian/detect.py::signature`/`normalize_message`, loaded by
path for the same reason `app/daily_note.py` loads the daily-note builder by
path: `agent-services` has a hyphen in the directory name so it is not a
package. There is deliberately **no second normalizer and no extension of the
first**: `signature()` is what the guardian's error-rate rollback counts on
(`guardian.py:521`, `logtail.py:136,141`), so widening its regexes to suit a
report would silently change what the guardian considers a novel error. The two
guardian suites, `tests/test_guardian_logtail.py` and
`tests/test_guardian_predicates.py`, are the purpose check on that restraint and
pass untouched.

What this module decides is only **which text** to hand the normalizer:

* a promotions-ledger alert is keyed on its `title`, because the title IS the
  family and the body names the instance. Measured on the 18 real rows, keying
  on `title + body` splits that one family into **three** signatures (12 / 5 / 1)
  — `health probe failed <n> consecutive times`, `STOPPED without an intentional
  stop`, and `FATAL: can't find command '<path>'` — which is three issues where
  the operator saw one, and would break the 18-occurrence count the guardian
  family is supposed to carry. The body is preserved in `sample_summary`.
* any other record (a worker run's failure text, a hypothesis dump) is keyed on
  the message itself.

# What the borrowed normalizer actually collapses, measured

`normalize_message` applies `_PATH`=`(/[\w.\-]+){2,}`, then `_DUR`,
`_HEX`=`\b[0-9a-f]{7,}\b`, then `_NUM`=`\d+`. Measured against candidate message
shapes at this base commit:

* `… --fetch rc=2: usage: /home/…/bundle.py: can't fetch https://youtu.be/pAnLpiAG6Es`
  and the same line with `50IgNjRtwNE` → **one** signature, because `_PATH` eats
  `/youtu.be/<id>`.
* `run_30_20261002_211240` vs `run_77_20261005_091500` → **one** signature, via
  `_NUM`, so a run id and a `YYYYMMDD` need no new regex either.
* An alphanumeric id that sits bare in the message — `ai-engineer pAnLpiAG6Es:
  fetch crashed: --fetch=pAnLpiAG6Es rc=-15:`, the shape `workers/sources/
  youtube_digest.py:738` writes today — → **two** signatures. Chasing that with
  a wider `_NUM`/`_HEX` is the change this module refuses to make; it is recorded
  as a finding on #2079 instead.

# The store

`<DATA_ROOT>/failure-ledger.db` (`app.paths.FAILURE_LEDGER_DB`), which is
`/home/alansrobotlab/lloyd-data/failure-ledger.db` in production and a scratch
root inside a round or the suite — the rule that keeps a database out of the
code tree (`architecture/data-home.md`). Three derived tables over one
insert-only event log:

* `failure_events(signature, ts, run_id, source)` — append-only. `sweep()` never
  UPDATEs or DELETEs it; the UNIQUE index exists so re-ingesting the same file
  cannot double-count, which is the only way the sweep can be run twice.
* `failure_issues(…)` — what `sweep()` derives FROM those events. `first_seen` is
  written as `MIN(stored, derived)`, so onset can only ever move earlier: a
  pruned event can never rewrite the ledger's own baseline. `sample_summary` and
  `status` are set at first insert and never rewritten by a sweep.
* `failure_findings(id, …)` + `failure_dispatches(day, …)` — the detectors'
  output as rows rather than prose, and the one-dispatch-per-day cap as a store
  property instead of a caller's promise.

# Denominators, and what a week of this has to prove

`workers.db` `runs.status` is the denominator for "what did the ledger do?". Not
`queue.state`. The dashboard prints `failed` for both: `by_state` and
`depth_by_source` come from the `queue` table and are labelled queue DEPTH by
`app/routers/dashboard.py` itself, while `runs`/`run_outcomes` is the per-attempt
outcome table, and tests/test_dashboard_sections.py:491 pins that
`by_state["failed"] == 1` is a queue row. One dispatch that fails twice and is
then poisoned is ONE `runs` row and ONE dead queue row; a dispatch killed before
any run row was minted is a dead queue row with no run row at all. `reconcile()`
returns both counts side by side, so a report cannot quote one without naming
which store it came from.

Per #543's discipline this sweep carries its own delete-or-keep review: after
FOUR WEEKS of dispatching, at least one investigation it sent must have fixed a
real bug, or a person disables it. It is a real threat — a ledger that files named
issues nobody acted on is a noise generator with a schema — and it is now code
rather than somebody else's list: `review_state()` computes every input to it from
THIS store, and `REVIEW_AFTER_DAYS` is the four weeks.

The clock starts at the first day this ledger SENT an investigation, which is
2026-10-30 — the `failure_dispatches` row for that day, whose run completed
2026-10-30T07:29:24Z — and so the review became judgeable on 2026-11-27. The date
comes from this module's own table because the worker store cannot be trusted with
it: as at 2026-12-03 the oldest of the 11,093 retained `runs` rows begins
2026-11-03T05:35:17Z and `min(queue.id)` is 19183 against that dispatch's 17658, so
a deadline recomputed from `runs` had already slid 18 days late (#4831). Nothing
that retention can age out may hold a review's anchor, for the same reason
`first_seen` is written as `MIN(stored, derived)`: a quantity the ledger owns moves
only in the direction the ledger permits. A bounded re-ask spends a seat and counts
as an investigation; it cannot move the anchor, because it is not the earliest row.

The keep criterion is satisfied ONLY by a named landed fix. `runs.status ==
'success'` does not satisfy it and `review_state()` reports it as unmet on green
runs alone, because a report concluding 'nothing to fix' also exits 0.

What "working" means is measured on the two surfaces an operator actually reads:
the daily note, and the `[guardian]` board. NOT the morning brief, which is
parked. The claim to test after a real week is that identical unanswered
operational notices on those two surfaces fell by at least half while named,
dated open issues rose — and it needs a human ruling on what counts as "the same
notice", which no detector here can supply.

# What this module does NOT do

It does not run itself. Nothing here is scheduled, and `failure-ledger` is not
registered in `workers.sources.SOURCE_REGISTRY`, so a pool that claims one of
these rows does not leave it queued waiting: `workers/pool.py:1276-1255` looks the
row's `source` up in that registry, misses, logs `Unknown source … — marking
poisoned` and calls `mark_failed(item.id, "unknown source failure-ledger", 0)`.
Registering the source and writing its handler is the next round's, and is
recorded on #2079; until then the queue row is a written-down finding with no
reader, which is the honest state and is what the row's own `error` field says.
Nor does this module ingest anything in production: `ingest_promotions` and
`record_failure` are the primitives a caller must invoke, and the one caller that
does — a scheduled sweep over the live promotions ledger — is not wired here. It
also does not suppress anything the guardian files; that is #2080.
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app import paths

logger = logging.getLogger("lloyd-failure-ledger")

# ---------------------------------------------------------------------------
# The guardian's normalizer, loaded by path (see `app/daily_note.py`)
# ---------------------------------------------------------------------------

_GUARDIAN_DIR = paths.LLOYD_HOME / "agent-services" / "guardian"
_DETECT_PATH = _GUARDIAN_DIR / "detect.py"

_spec = importlib.util.spec_from_file_location("lloyd_guardian_detect", _DETECT_PATH)
if _spec is None or _spec.loader is None:  # pragma: no cover - a missing file is louder
    raise ImportError(f"cannot load the guardian's normalizer from {_DETECT_PATH}")
detect = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detect)

#: The logger name alert titles are keyed under. `signature()` hashes
#: `logger|normalized`, so this prefix is what keeps an alert family separate
#: from a log line that happens to read the same.
ALERT_LOGGER = "guardian.alert"

#: Feed names, stored in `source` on both tables. A row's provenance is part of
#: its reading: 18 alerts from the automod ledger are not 18 worker runs.
SOURCE_LEDGER = "automod-ledger"
SOURCE_RECORD = "record"


#: The guardian's own function objects, BOUND and not wrapped (#1887's rule, and
#: the reason these are assignments rather than `def`s): `fl.signature is
#: detect.signature` is what makes "does the ledger agree with the guardian's
#: error-rate rollback?" a one-line answer instead of a diff review, and
#: `tests/test_failure_ledger.py::test_the_ledger_owns_no_normalizer_of_its_own`
#: asserts exactly that identity. A wrapper here would be the second normalizer
#: this item forbids, because it could drift without changing any call site.
normalize_message = detect.normalize_message
signature = detect.signature


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def parse_ts(value: str) -> datetime:
    """Parse both timestamp spellings the live stores carry.

    `promotions.jsonl` writes `2026-09-06T18:34:06Z`; `workers.db` writes
    `2026-09-30T15:09:11.330523+00:00`. The second is TEXT ISO, not epoch, so
    `datetime(completed_at,'unixepoch')` in sqlite returns NULL for every row —
    the reason the age arithmetic lives here and not in SQL.
    """
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iso_utc(dt: datetime) -> str:
    """One canonical spelling, so `first_seen` comparisons are string-safe."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS failure_events (
  signature TEXT NOT NULL,
  ts        TEXT NOT NULL,
  run_id    TEXT NOT NULL DEFAULT '',
  source    TEXT NOT NULL,
  -- Insert-only. This index is not a place to update anything: it exists so
  -- that ingesting the same ledger twice cannot count the same alert twice,
  -- which is the precondition for a sweep that can be run twice at all.
  UNIQUE (signature, ts, run_id, source)
);

CREATE TABLE IF NOT EXISTS failure_issues (
  signature      TEXT PRIMARY KEY,
  source         TEXT NOT NULL,
  first_seen     TEXT NOT NULL,
  last_seen      TEXT NOT NULL,
  occurrences    INTEGER NOT NULL,
  per_day        TEXT NOT NULL,
  sample_summary TEXT NOT NULL,
  status         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS failure_findings (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  signature       TEXT NOT NULL,
  kind            TEXT NOT NULL,
  detected_on     TEXT NOT NULL,
  occurrences     INTEGER NOT NULL,
  dispatched      INTEGER NOT NULL DEFAULT 0,
  queue_id        INTEGER,
  deferred_reason TEXT,
  -- #4661. `dispatched` is written the instant the queue row is inserted and is
  -- never rewritten, so all it can ever mean is "a run was ASKED FOR": the live
  -- ledger holds a finding with `dispatched = 1` whose only run came back `failed`,
  -- and that day's single seat was spent on it. These two columns are the other
  -- fact. `run_status` is the terminal `runs.status` of the run this row's dispatch
  -- produced, written only by `record_run_outcomes` (NULL = no terminal run seen,
  -- which is "outcome unknown", not "did not answer"); `investigations` counts the
  -- investigations this row has anchored, which is what bounds a retry at
  -- `MAX_INVESTIGATIONS`. A store written before both existed gains them in
  -- `connect` — see `FINDINGS_ADDED_COLUMNS`.
  run_status      TEXT,
  investigations  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS failure_dispatches (
  day         TEXT PRIMARY KEY,
  queue_id    INTEGER NOT NULL,
  finding_ids TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_signature ON failure_events (signature, ts);
CREATE INDEX IF NOT EXISTS idx_findings_day ON failure_findings (detected_on, dispatched);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open the ledger and make sure the schema exists. Idempotent."""
    path = Path(db_path) if db_path is not None else paths.FAILURE_LEDGER_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    # `Row`, not the default tuple, and it belongs on the connection rather than
    # at each call site: `_strongest`, `_latest_finding` and the dispatch source all
    # read columns BY NAME, so with the default factory `dispatch_findings` raises
    # `TypeError: tuple indices must be integers` on the first finding — on a fresh
    # store, in production, with every test green because every test set the factory
    # itself. Caught only when tests/test_failure_ledger_dispatch.py started driving
    # the module through the pool's path instead of the fixture's.
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    # `CREATE TABLE IF NOT EXISTS` skips an existing table WHOLE, so it cannot add a
    # column to one: the live ledger was written before the two outcome columns
    # existed, and every new SELECT that names one would raise `no such column` on the
    # first sweep against it. Hence the migration runs HERE — `connect` is the route
    # every caller opens the store by, so no caller has to know the store changed
    # shape. It returns nothing: a caller that wants to SEE the store change calls
    # `migrate_findings_schema` itself, which is the same code with a report.
    migrate_findings_schema(conn)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Ingestion — insert-only
# ---------------------------------------------------------------------------


def record_event(conn: sqlite3.Connection, *, sig: str, ts: str, run_id: str,
                 source: str, sample: str | None = None) -> bool:
    """Append one failure event. Returns False when the row was already there.

    `sample` is written to the issue row only when this signature is brand new
    (`sweep` never overwrites it), so the ledger keeps the FIRST example it ever
    saw rather than the most recent one.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO failure_events (signature, ts, run_id, source) "
        "VALUES (?, ?, ?, ?)",
        (sig, ts, run_id or "", source),
    )
    if cur.rowcount:
        if sample is not None:
            conn.execute(
                "INSERT OR IGNORE INTO failure_issues "
                "(signature, source, first_seen, last_seen, occurrences, per_day, "
                " sample_summary, status) VALUES (?, ?, ?, ?, 0, '{}', ?, 'open')",
                (sig, source, ts, ts, sample[:400]),
            )
        return True
    return False


def record_failure(conn: sqlite3.Connection, *, logger_name: str, message: str,
                   ts: str, run_id: str = "", source: str = SOURCE_RECORD) -> str:
    """Record one free-text failure (a run's error, a dumped parser message).

    The public primitive for the feed `workers.db` would supply: `run_id` is
    where a worker run's identity belongs, so a ledger row can be walked back to
    the run that produced it.
    """
    sig = signature(logger_name, message)
    record_event(conn, sig=sig, ts=iso_utc(parse_ts(ts)), run_id=run_id,
                 source=source, sample=f"{logger_name}: {message}"[:400])
    return sig


def iter_jsonl(path: Path | str) -> Iterable[dict[str, Any]]:
    """Read one promotions ledger, rotated (`.jsonl.gz`) or live (`.jsonl`)."""
    p = Path(path)
    opener = gzip.open if p.suffix == ".gz" else open
    with opener(p, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


#: Only these alert levels are failures — a warn is the guardian thinking out
#: loud, and counting it would inflate every prevalence number. Measured at this
#: base over the two corpora the reader has to keep apart: the LIVE
#: `promotions.jsonl` holds 57 `alert` rows (55 `error`, 1 `warn`, 1 `critical`)
#: and with `promotions-archive-202609.jsonl.gz` the pair is 86 (79 `error`,
#: 5 `warn`, 2 `critical`). 5 of 86 and 1 of 57 are warns this filter drops.
ALERT_LEVELS = frozenset({"error", "critical"})


def ingest_promotions(conn: sqlite3.Connection, *, live: Path | str,
                      archives: Iterable[Path | str] = ()) -> dict[str, int]:
    """Ingest the automod/guardian promotions ledger: rotated archives AND live.

    Both, always. The live `promotions.jsonl` holds 2 rows of the guardian's
    `Service down, but no promotion to revert` family and the rotated
    `promotions-archive-202609.jsonl.gz` holds the other 16, so a reader that
    opens the live file alone reports that family as 2 occurrences starting
    2026-09-24 — a fabricated onset for a fault that began 2026-09-06. Rotation
    is the reason the archive argument is not optional.

    Keyed on `title` (see the module docstring), with `title: body` kept as the
    sample. Aged on `created_at`, not `ts`: `ts` is an epoch float and a JSONL
    date filter over it selects 0 rows and reads as "nothing happened".
    """
    inserted = 0
    considered = 0
    for path in [Path(live), *[Path(a) for a in archives]]:
        if not path.exists():
            logger.warning("failure-ledger: promotions ledger %s absent", path)
            continue
        for row in iter_jsonl(path):
            if row.get("event") != "alert" or row.get("level") not in ALERT_LEVELS:
                continue
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            considered += 1
            created = str(row.get("created_at") or "").strip()
            if not created:
                continue
            body = str(row.get("body") or "")
            if record_event(
                conn,
                sig=signature(ALERT_LOGGER, title),
                ts=iso_utc(parse_ts(created)),
                run_id=str(row.get("round_id") or ""),
                source=SOURCE_LEDGER,
                sample=f"{title}: {body}"[:400],
            ):
                inserted += 1
    conn.commit()
    return {"considered": considered, "inserted": inserted}


# ---------------------------------------------------------------------------
# The sweep — derive issues from events, never rewrite the baseline
# ---------------------------------------------------------------------------


def sweep(conn: sqlite3.Connection) -> dict[str, int]:
    """Re-derive every `failure_issues` row from `failure_events`.

    Pure in the events and monotone in the baseline, which is what makes it
    idempotent: running it twice over one event set leaves every `first_seen` and
    `occurrences` byte-identical, and deleting the earliest event of a signature
    and re-sweeping leaves `first_seen` where it was — onset can only move
    earlier, because a ledger that forgets its own onset has stopped being a
    ledger. `sample_summary` and a human's `status` are never rewritten.
    """
    agg: dict[str, dict[str, Any]] = {}
    for sig, source, ts, run_id in conn.execute(
        "SELECT signature, source, ts, run_id FROM failure_events "
        "ORDER BY ts, run_id"
    ).fetchall():
        a = agg.get(sig)
        if a is None:
            a = agg[sig] = {"source": source, "first": ts, "last": ts,
                            "n": 0, "per_day": {}}
        a["n"] += 1
        a["last"] = max(a["last"], ts)
        a["first"] = min(a["first"], ts)
        day = ts[:10]
        a["per_day"][day] = a["per_day"].get(day, 0) + 1

    for sig, a in agg.items():
        existing = conn.execute(
            "SELECT first_seen FROM failure_issues WHERE signature = ?", (sig,)
        ).fetchone()
        first_seen = min(existing[0], a["first"]) if existing else a["first"]
        conn.execute(
            "INSERT INTO failure_issues (signature, source, first_seen, last_seen, "
            " occurrences, per_day, sample_summary, status) "
            "VALUES (?, ?, ?, ?, ?, ?, '', 'open') "
            "ON CONFLICT(signature) DO UPDATE SET "
            "  source = excluded.source, "
            "  first_seen = excluded.first_seen, "
            "  last_seen = excluded.last_seen, "
            "  occurrences = excluded.occurrences, "
            "  per_day = excluded.per_day",
            (sig, a["source"], first_seen, a["last"], a["n"],
             json.dumps(a["per_day"], sort_keys=True, separators=(",", ":"))),
        )
    conn.commit()
    return {"signatures": len(agg),
            "events": sum(a["n"] for a in agg.values())}


def get_issue(conn: sqlite3.Connection, sig: str) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM failure_issues WHERE signature = ?",
                            (sig,)).fetchone()
    finally:
        conn.row_factory = None


# ---------------------------------------------------------------------------
# Detectors — findings are rows, never prose
# ---------------------------------------------------------------------------

#: A signature is new-onset inside this window, and needs this many occurrences
#: before it is worth a run rather than one bad minute.
NEW_ONSET_MAX_AGE_H = 24.0
NEW_ONSET_MIN_OCCURRENCES = 3

#: Growth has two arms, and which one applies is decided by whether the trailing
#: 7-day window holds a rate at all.
#:
#: * A window that recorded events: 2x `median_active` — the median over the days
#:   that actually had an event. Including zero-days in that median is the bug: an
#:   intermittent family's median over `[0,0,0,2,0,3,0]` is 0.0, which either trips
#:   on nothing or, guarded by `median > 0`, can never trip at all. Only the active
#:   days carry a rate, so `median_active` is the honest denominator.
#: * A window that recorded NO event, where `median_active` is None: `GROWTH_MIN_COUNT`
#:   on its own, no comparison. This is the burst-from-silence arm (#3281). A family
#:   that goes from nothing to `GROWTH_MIN_COUNT` events in one day has no rate to
#:   compare against, and discarding it meant the detector said nothing on exactly the
#:   days the fault was newest. Measured over the ledger copy on 2026-10-25: of the 9
#:   signature-days that reached `GROWTH_MIN_COUNT` across 25 event days, 3 were this
#:   shape (`04f90c87b03a` 09-25 n=23 and 10-21 n=8, `a1afbe2e3b04` 09-06 n=6), and
#:   the one day that cleared the 2x bar (`9cd285a288f7` 09-29 n=3 vs median 1.0) is a
#:   day no D-1 pass can ever review.
#:
#: The arms are separate tests, never `median or 0`: that coercion reads "no rate at
#: all" as a rate of zero, which would trip every family on every day it reaches 3.
GROWTH_MEDIAN_MULTIPLE = 2.0
GROWTH_MIN_COUNT = 3
GROWTH_WINDOW_DAYS = 7

#: How far behind the pass's own clock growth counts. The scheduled pass wakes
#: around 02:00 UTC (`interval_seconds: 3600` in `config.yaml` plus
#: `min_interval_seconds: 86400` in the source, so one sweep a day), which means the
#: day its own clock names contains only the ~2 h before it woke up. Measured over
#: the live ledger on 2026-10-17: of the 8 signature-days that reached
#: `GROWTH_MIN_COUNT` across 22 event days, 6 had ZERO events inside that slice
#: (2026-09-06 n=6, 09-09 n=3, 09-14 n=3, 09-29 n=3, 09-30 n=11, 10-02 n=8), so
#: `failure_findings`, `failure_dispatches` and every queue row for
#: `source='failure-ledger'` sat at 0 and no burst had ever been reported (#2893).
#:
#: D-1 whole is chosen over "since the previous pass" deliberately. The instant of
#: the last pass is the pool's watermark, which lives in `workers.db` — and this
#: module's header rule is that nothing here reads that store, so the ledger can be
#: queried with plain SQL on its own. Copying the stamp in would give the ledger a
#: second answer to "when did I last run", and the two disagreeing is exactly the
#: silent skip this constant exists to end. D-1 is also a CLOSED day: it gains no
#: more events, so a finding made for it cannot be overtaken by late arrivals the
#: way a rolling window from an unverifiable start time would be.
GROWTH_REVIEW_LAG_DAYS = 1


def growth_review_day(day: str) -> str:
    """The day growth counts, given the day the pass is running. Pure arithmetic."""
    return (datetime.strptime(day, "%Y-%m-%d")
            - timedelta(days=GROWTH_REVIEW_LAG_DAYS)).strftime("%Y-%m-%d")


def trailing_counts(conn: sqlite3.Connection, sig: str, day: str,
                    window: int = GROWTH_WINDOW_DAYS) -> dict[str, int]:
    """Counts per day for the `window` days BEFORE `day` (not including it)."""
    start = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=window)).strftime("%Y-%m-%d")
    out: dict[str, int] = {}
    for sig_, ts in conn.execute(
        "SELECT signature, ts FROM failure_events WHERE signature = ?", (sig,)
    ).fetchall():
        d = ts[:10]
        if start <= d < day:
            out[d] = out.get(d, 0) + 1
    return out


def median_active(counts: dict[str, int]) -> float | None:
    """Median over the days that recorded at least one event. None if none did.

    Returns None rather than 0.0 on purpose: 0.0 is a real median reading ("it
    was quiet on the days it was open") while None means the window holds no rate
    at all, and the caller must not turn that absence into a threshold of zero.
    None is not a reason to drop the signature either: `detect_growth` treats it as
    its own arm, where `GROWTH_MIN_COUNT` events on the reviewed day are the whole
    bar (#3281).
    """
    values = sorted(v for v in counts.values() if v > 0)
    if not values:
        return None
    mid = len(values) // 2
    if len(values) % 2:
        return float(values[mid])
    return (values[mid - 1] + values[mid]) / 2.0


def _emit_finding(conn: sqlite3.Connection, *, sig: str, kind: str, day: str,
                  occurrences: int) -> int:
    """One finding per (signature, kind, day): a re-sweep is not a new finding."""
    existing = conn.execute(
        "SELECT id FROM failure_findings WHERE signature = ? AND kind = ? "
        "AND detected_on = ?", (sig, kind, day)).fetchone()
    if existing:
        return int(existing[0])
    cur = conn.execute(
        "INSERT INTO failure_findings (signature, kind, detected_on, occurrences) "
        "VALUES (?, ?, ?, ?)", (sig, kind, day, occurrences))
    return int(cur.lastrowid)


def detect_new_onset(conn: sqlite3.Connection, *, now: datetime,
                     day: str | None = None) -> list[int]:
    """Signatures whose `first_seen` is inside 24 h with >=3 occurrences."""
    day = day or day_of(now)
    cutoff = iso_utc(now - timedelta(hours=NEW_ONSET_MAX_AGE_H))
    ids: list[int] = []
    for sig, first_seen, occ in conn.execute(
        "SELECT signature, first_seen, occurrences FROM failure_issues "
        "WHERE first_seen >= ? AND occurrences >= ? ORDER BY first_seen",
        (cutoff, NEW_ONSET_MIN_OCCURRENCES),
    ).fetchall():
        ids.append(_emit_finding(conn, sig=sig, kind="new_onset", day=day,
                                 occurrences=int(occ)))
    conn.commit()
    return ids


def detect_growth(conn: sqlite3.Connection, *, day: str,
                  detected_on: str | None = None) -> list[int]:
    """Signatures whose count on `day` is >=2x their trailing-7-day active median.

    `day` is the day COUNTED and keeps its old meaning exactly; the caller decides
    which day that is, and the scheduled source passes `growth_review_day(its day)`
    because a pass awake at 02:10 has no whole day of its own to count (#2893).

    `detected_on` is the day the finding is STAMPED, and it defaults to `day`. The
    two must be separable: `dispatch_findings(conn, D, ...)` selects
    `WHERE detected_on = ?` on the day it is called with, so a finding stamped for
    the day it describes instead of the day that is dispatching is never picked up —
    it is written, `dispatched` stays 0, `derive_diagnosis` returns `""`, the pass
    logs "no diagnosis — nothing dispatched", and nothing anywhere fails (#2893
    CHECK 2). A store holding >=3 same-signature events dated only the day before
    the pass therefore yields a finding AND a queue row; the pass calls this with
    `day=growth_review_day(day), detected_on=day`.

    Two arms decide the finding, and the difference between them is the whole of
    #3281. Where the trailing-7-day window recorded events, the bar is
    `GROWTH_MEDIAN_MULTIPLE` x `median_active` and nothing else changed. Where it
    recorded NONE — `median_active` is None — the bar is `GROWTH_MIN_COUNT`, already
    satisfied by the gate below, and the burst is reported rather than thrown away:
    that is the only burst shape the live ledger produces, and the pass that discarded
    it logged "0 finding(s), 8 event(s) new, investigation queue_id=None" over a family
    with 8 events the previous evening. An onsetting burst also trips
    `detect_new_onset`, and the one-run-a-day cap in `dispatch_findings` is what keeps
    two findings from costing two investigations.
    """
    stamp = detected_on or day
    ids: list[int] = []
    counts: dict[str, int] = {}
    for sig, ts in conn.execute("SELECT signature, ts FROM failure_events").fetchall():
        if ts[:10] == day:
            counts[sig] = counts.get(sig, 0) + 1
    for sig, count in sorted(counts.items()):
        if count < GROWTH_MIN_COUNT:
            continue
        median = median_active(trailing_counts(conn, sig, day))
        if median is None:
            # Silent-baseline arm: no rate behind the burst at all, so the count gate
            # above IS the bar (#3281). Deliberately not `median or 0`, which would
            # report a family with no history as a family whose history is zero.
            ids.append(_emit_finding(conn, sig=sig, kind="growth", day=stamp,
                                     occurrences=count))
        elif count >= GROWTH_MEDIAN_MULTIPLE * median:
            ids.append(_emit_finding(conn, sig=sig, kind="growth", day=stamp,
                                     occurrences=count))
    conn.commit()
    return ids


# ---------------------------------------------------------------------------
# Dispatch — at most one investigation run per day
# ---------------------------------------------------------------------------

SOURCE = "failure-ledger"
KIND = "failure-investigation"

#: The investigation's bounded prompt. #611's own framing: the run reads the
#: ledger row, pulls at most this many raw records, and writes a diagnosis — so
#: the cap is what keeps a detector that fires on noise from becoming a run that
#: reads the whole store.
#: One day's investigation goes in at this priority. The number used to live only
#: in `architecture/workers-jobs.md` §1 and in the worker source module's
#: `DEFAULT_PRIORITY`, while `dispatch_findings` passed nothing and the queue wrote
#: its own default of 50 — nine places ABOVE owed-check and bench-mine, which is the
#: opposite of what the roster promised. It lives here because this is the function
#: that writes the row; `workers/sources/failure_ledger.py` reads it back for the
#: scheduler, so the number in the doc, in the scheduler and on the row cannot be
#: three different things. Lower runs sooner: behind every stream that does work for
#: someone (autocode 40, research 70, owed-check 72), ahead of the instrument checks
#: (bench-mine and the frontend-probe canary, both 80).
DISPATCH_PRIORITY = 75

DISPATCH_MAX_RECORDS = 20

#: How far around `first_seen` to look for the change that caused it. Onset is
#: only useful as a question about a window, which is the whole point of dating
#: an issue in the first place.
DISPATCH_WINDOW_DAYS = 3


#: The queue states that mean "a worker ran this and the engine gave up", and the
#: ones that mean "an attempt is happening or is owed". In `workers/queue.py` the two
#: are written apart: `mark_failed()` sets `poisoned` once `attempts >= max_attempts`
#: with no verdict, `quarantine()` moves a poisoned row to terminal `quarantined` so
#: `poisoned` keeps meaning "needs attention". `app/routers/dashboard.py` prints both
#: as queue DEPTH under `by_state`/`depth_by_source`, and says `failed` for the queue
#: and for the per-attempt `runs` table alike — the ambiguity this list exists to split.
QUEUE_UNRECOVERED_STATES = ("poisoned", "quarantined")
QUEUE_OPEN_STATES = ("queued", "claimed", "running")


def reconcile(queue: Any) -> dict[str, int]:
    """Investigation counts from the three places a reader might look.

    The dashboard can print `failed: 2` (queue rows whose attempts ran out) beside
    `run outcomes failed: 1` for the SAME batch: one dispatch that failed twice and
    was then poisoned is one `runs` row and one dead queue row, and a dispatch
    killed before any run row was written is a dead queue row with NO run row at
    all. Returning the numbers together is the point — a report that quotes one of
    them alone is quoting a denominator it has not named, which is the ambiguity
    #611's README clause exists to kill. The denominator for "how much did the
    ledger actually do?" is `runs_total`: a queue row is an intention, a run row is
    a thing that happened.

    `queue` is anything with `depth_by_source()` and a `_connect()` that reaches a
    `runs` table, so a test can hand it a `WorkQueue` over a temp file.
    """
    depth = queue.depth_by_source().get(SOURCE, {})
    unrecovered = sum(int(depth.get(state, 0)) for state in QUEUE_UNRECOVERED_STATES)
    open_rows = sum(int(depth.get(state, 0)) for state in QUEUE_OPEN_STATES)
    finished = open_rows + unrecovered + int(depth.get("completed", 0))
    with queue._connect() as conn:
        runs: dict[str, int] = {}
        for status, n in conn.execute(
            "SELECT status, COUNT(*) FROM runs WHERE source = ? GROUP BY status",
            (SOURCE,),
        ).fetchall():
            runs[str(status)] = int(n)
    return {
        "queue_total": sum(int(v) for v in depth.values()),
        "queue_unrecovered": unrecovered,
        "queue_open": open_rows,
        "runs_total": sum(runs.values()),
        "runs_failed": runs.get("failed", 0),
        "reconcilable": finished,
    }


def window_around(first_seen: str, days: int = DISPATCH_WINDOW_DAYS) -> dict[str, str]:
    """`first_seen` +/- `days`, as dates, so the prompt names a real window."""
    centre = parse_ts(first_seen)
    return {
        "from": (centre - timedelta(days=days)).strftime("%Y-%m-%d"),
        "to": (centre + timedelta(days=days)).strftime("%Y-%m-%d"),
        "centre": iso_utc(centre),
    }


def build_investigation_prompt(*, day: str, records: list[dict[str, Any]],
                              diagnosis: str, window: dict[str, str]) -> str:
    """The bounded prompt for one investigation run.

    Carries the concrete record ids and the ±3-day window around `first_seen`.
    Never a list of the whole day's findings: 20 findings get one run whose
    prompt names at most `DISPATCH_MAX_RECORDS` of them.
    """
    ids = [str(r["finding_id"]) for r in records]
    lines = [
        f"Failure-issue ledger investigation for {day}.",
        "",
        f"Diagnosis to establish: {diagnosis}",
        "",
        f"Onset window: {window['from']} to {window['to']} "
        f"(first_seen {window['centre']}, +/-{DISPATCH_WINDOW_DAYS} days).",
        f"Findings to read ({len(ids)}): {', '.join(ids)}",
        "",
        "Read the ledger rows for these finding ids, pull at most "
        f"{DISPATCH_MAX_RECORDS} matching raw records, count commits in the onset "
        "window, and write a diagnosis naming what changed near first_seen.",
    ]
    return "\n".join(lines)


def dispatch_findings(conn: sqlite3.Connection, day: str, *, queue,
                      diagnosis: str, now: datetime | None = None,
                      priority: int = DISPATCH_PRIORITY) -> int | None:
    """Enqueue ONE investigation run for `day`; return its queue id or None.

    The cap is a row in `failure_dispatches`, not a variable: a second call for
    the same day returns None and writes nothing, whatever the detector found in
    between. The findings that did not anchor the run are recorded as
    undispatched (`dispatched = 0` with a reason) rather than dropped, so the
    ledger can say how much it deliberately left uninvestigated — which is the
    number that tells a person whether the cap is set in the right place.

    An empty `diagnosis` is rejected before anything is enqueued: a run whose
    prompt does not name what it is there to establish is a run that reads the
    store and reports the weather, and the 1/day cap would have been spent on it.

    Which findings are eligible is `candidate_findings`' answer, not a query here:
    the day's own undispatched findings, or — on a day that has none — the ONE
    finding whose dispatched run came back `failed` and which has not yet used its
    re-ask (#4661). The cap refuses either kind the same way: a day with a
    `failure_dispatches` row has already spent its seat, however the candidate got
    there.
    """
    if not str(diagnosis).strip():
        raise ValueError(
            "failure-ledger: an investigation needs a non-empty diagnosis — "
            "what changed near first_seen that the run is being asked to confirm")

    row = conn.execute("SELECT queue_id FROM failure_dispatches WHERE day = ?",
                       (day,)).fetchone()
    if row:
        return None

    # One selector, read by the two functions that must never disagree about which
    # finding a day's single run is for: this one, and `derive_diagnosis` in the
    # worker source. Inline here is how they drifted (#4661).
    findings = candidate_findings(conn, day)
    if not findings:
        return None

    chosen = findings[:DISPATCH_MAX_RECORDS]
    anchor_sig = str(chosen[0][1])
    issue = conn.execute("SELECT first_seen FROM failure_issues WHERE signature = ?",
                         (anchor_sig,)).fetchone()
    if issue is None:  # pragma: no cover - a finding without an issue row
        raise ValueError(f"failure-ledger: finding {chosen[0][0]} has no issue row")
    window = window_around(str(issue[0]))

    records = [{"finding_id": int(f[0]), "signature": str(f[1]), "kind": str(f[2]),
                "occurrences": int(f[3])} for f in chosen]
    prompt = build_investigation_prompt(day=day, records=records,
                                        diagnosis=diagnosis, window=window)

    dedup_key = f"{SOURCE}:{day}"
    queue_id = queue.enqueue(
        source=SOURCE, kind=KIND,
        payload={
            "day": day,
            "finding_ids": [r["finding_id"] for r in records],
            "signatures": [r["signature"] for r in records],
            "window": window,
            "diagnosis": diagnosis,
            "max_records": DISPATCH_MAX_RECORDS,
            "prompt": prompt,
        },
        # The parameter, not an omission: `WorkQueue.enqueue`'s own default is 50,
        # and with no argument here every row this ledger wrote sat nine places ABOVE
        # owed-check and bench-mine while the roster page and the source module both
        # said 75. The library is what writes the row, so the number it passes is the
        # only one that reaches the pool.
        priority=priority,
        dedup_key=dedup_key,
    )
    if queue_id is None:
        # A live queue row already owns this dedup key. That is only possible
        # when the ledger's own cap row is gone — the queue remembers a day this
        # store does not — so the honest repair is to adopt the row that exists,
        # named by the id the queue actually gave it, rather than invent a
        # sentinel that reads as a row and never resolves.
        existing = [item.id for item in queue.list_items(source=SOURCE, limit=200)
                    if item.dedup_key == dedup_key
                    and item.state in ("queued", "claimed", "running")]
        if not existing:
            raise RuntimeError(
                f"failure-ledger: enqueue coalesced {dedup_key} into a live row "
                "but no live row with that dedup_key is readable — the cap cannot "
                "be recorded without the row it defers to")
        logger.info("failure-ledger: %s already queued for %s as row %d",
                    SOURCE, day, existing[0])
        queue_id = int(existing[0])

    conn.execute(
        "INSERT OR REPLACE INTO failure_dispatches (day, queue_id, finding_ids) "
        "VALUES (?, ?, ?)",
        (day, int(queue_id), json.dumps([r["finding_id"] for r in records])))
    # `dispatched = 1` keeps its narrow meaning — a run was asked for — and stays
    # exactly as it was written. The two columns beside it are the new facts (#4661):
    # `investigations` is what the retry arm bounds itself against, so it counts the
    # dispatches this row anchored, and `run_status` goes back to NULL because the
    # value it held describes the run of the PREVIOUS queue row — leaving it would let
    # a finding that failed its first investigation read as failed its second, and the
    # bound would be enforced against a stale outcome.
    #
    # `deferred_reason` is deliberately NOT touched here. It is the only surviving
    # answer to "why was this one left for tomorrow", and the carry test reads it off
    # the anchor after a capped dispatch. It is also the field that comes to hold the
    # exhausted wording, which is why it is written by `record_run_outcomes` and not
    # cleared by a send.
    conn.execute(
        "UPDATE failure_findings SET dispatched = 1, queue_id = ?, "
        "investigations = investigations + 1, run_status = NULL WHERE id = ?",
        (int(queue_id), records[0]["finding_id"]))
    for rec in records[1:]:
        conn.execute(
            "UPDATE failure_findings SET dispatched = 0, queue_id = NULL, "
            " deferred_reason = ? WHERE id = ?",
            (f"dispatch-cap: 1/day, carried in queue row {int(queue_id)}",
             rec["finding_id"]))
    conn.commit()
    return int(queue_id)


#: The watermark key `workers/sources/failure_ledger.py` stamped for its sweep
#: until #3607 renamed it to `last_sweep`. The interval gate still READS it and
#: nothing writes it any more: a deployment that has already swept holds that one
#: real stamp under this name, and a read that knew only the new key would find
#: "never swept" on the first poll after the rename and spend an off-schedule
#: re-ingest of the 27 MB promotions ledger. Tests pin both halves — the honoured
#: fallback and the untouched row — in `tests/test_failure_ledger_dispatch.py`.
#:
#: Two reasons put the literal here rather than beside the live key it retired, and
#: a future editor should not have to rediscover either. The source module lists
#: only the keys it stamps, which is what makes
#: `git grep -n last_enqueued -- workers/` find only the frontend-probe canary's
#: own, unrelated `WM_LAST_ENQUEUED` (#3607's scoped check); and every line number
#: above this one in this module is cited by `architecture/workers-jobs.md` §6 and
#: pinned by `tests/test_workers_doc_claims.py`, so a constant inserted anywhere
#: but at the bottom re-points those citations.
LEGACY_SWEEP_WATERMARK_KEY = "last_enqueued"


# ---------------------------------------------------------------------------
# What an investigation cost, and the one re-ask a failed one earns  (#4661)
# ---------------------------------------------------------------------------
#
# Everything in this section sits below `LEGACY_SWEEP_WATERMARK_KEY` on purpose: the
# note above it records that every line number higher in this module is cited by
# `architecture/workers-jobs.md` §6 and pinned by `tests/test_workers_doc_claims.py`,
# so the two functions the sweep calls from here are resolved at call time and no
# citation has to move.

#: The `runs.status` that earns a re-ask. Only this one: `skipped`, `cancelled` and
#: `interrupted` say the investigation never got to answer, and re-asking on those
#: would spend a seat on a state this ledger did not fail to diagnose. `running` is
#: excluded by construction — the stamp only reads a run row with a `completed_at`.
RUN_OUTCOME_RETRYABLE = "failed"

#: Investigations allowed per finding row: the first, plus ONE re-ask after a run that
#: ended `failed`. Two and not more, because a family that defeats a second
#: investigation is not defeated by a third, and every re-ask spends the day's single
#: seat — an unbounded retry hands one stubborn signature the whole cap (#4661).
MAX_INVESTIGATIONS = 2

#: Both candidate arms select these columns in this order, because `dispatch_findings`
#: and `derive_diagnosis` must read the SAME row and cannot be allowed to disagree
#: about which finding a day's run is for. `retry` is the arm, so the diagnosis can
#: say "re-ask" without re-deriving it, and `first_seen` rides along because the
#: diagnosis needs the onset the prompt's window is built around.
_FINDING_CANDIDATE_COLUMNS = """
        f.id, f.signature, f.kind, f.occurrences, f.dispatched, f.run_status,
        f.investigations, i.first_seen,
        CASE WHEN f.dispatched = 0 THEN 0 ELSE 1 END AS retry
    FROM failure_findings f
    LEFT JOIN failure_issues i ON i.signature = f.signature
"""

#: The day the detectors spoke: everything they filed for it that nobody has been
#: sent for yet.
_FRESH_FINDINGS_SQL = (
    "SELECT" + _FINDING_CANDIDATE_COLUMNS +
    "   WHERE f.detected_on = ? AND f.dispatched = 0"
    "   ORDER BY f.occurrences DESC, f.id")

#: The quiet-day arm (#4661): a dispatched finding whose run came back `failed` and
#: which has not used its re-ask. `LIMIT 1` is not a perf choice — the anchor is the
#: row whose `queue_id` and outcome get recorded, and a second retry left in the
#: records tail would be written back `dispatched = 0` with its `queue_id` cleared,
#: cutting it off from the very failed run it was being re-asked about.
_RETRY_FINDINGS_SQL = (
    "SELECT" + _FINDING_CANDIDATE_COLUMNS +
    "   WHERE f.dispatched = 1 AND f.run_status = ? AND f.investigations < ?"
    "   ORDER BY f.occurrences DESC, f.id LIMIT 1")


def candidate_findings(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    """The findings this pass may spend its one run on, strongest first.

    Two arms, tried in this order, and only one of them is ever returned:

    * the day's own undispatched findings — `detected_on = day AND dispatched = 0`,
      which is what the cap has always spent the seat on; else, on a day that has
      none,
    * the ONE finding whose dispatched run came back `failed` and which has not yet
      used its re-ask (`investigations < MAX_INVESTIGATIONS`) — #4661.

    The second arm waits for a quiet day deliberately, not lazily. One run a day, and
    a question nobody has ever asked outranks a question asked once and answered
    badly; and a shared run would record only the anchor, writing the tail back
    `dispatched = 0` with its `queue_id` cleared — which for a retry is the loss this
    function exists to prevent, not a detail of bookkeeping.

    Empty means this pass owes nothing, and `derive_diagnosis` returns "" on the same
    reading: no candidate, no question, no run.
    """
    fresh = conn.execute(_FRESH_FINDINGS_SQL, (day,)).fetchall()
    if fresh:
        return list(fresh)
    return list(conn.execute(_RETRY_FINDINGS_SQL,
                             (RUN_OUTCOME_RETRYABLE, MAX_INVESTIGATIONS)))


#: The columns `failure_findings` gained after the store first shipped, each with its
#: `ADD COLUMN` declaration. The live ledger is a store written before them: 8
#: columns, 4 findings, 3 dispatched.
FINDINGS_ADDED_COLUMNS = (
    ("run_status", "TEXT"),
    ("investigations", "INTEGER NOT NULL DEFAULT 0"),
)


def migrate_findings_schema(conn: sqlite3.Connection) -> list[str]:
    """Add the outcome columns to a `failure_findings` written without them.

    Returns the columns it added, so a caller — and a test — sees the store change
    rather than being asked to trust that it did. Idempotent: a store that already
    has both adds nothing and rewrites no row, and a row is never duplicated or
    dropped: `ALTER TABLE ... ADD COLUMN` touches the shape, not the contents.

    The one value a migration may legitimately know is backfilled. A row already
    holding `dispatched = 1` anchored exactly one investigation — that flag has
    exactly one writer, the anchor UPDATE in `dispatch_findings` — so its
    `investigations` is 1, not the 0 that `ADD COLUMN ... DEFAULT 0` leaves behind.
    Left at 0, the live store's finding 3 would be owed TWO re-asks and the bound the
    retry exists to hold would be one investigation looser than `MAX_INVESTIGATIONS`
    says it is.
    """
    have = {str(r[1]) for r in conn.execute(
        "PRAGMA table_info(failure_findings)").fetchall()}
    added: list[str] = []
    for name, declaration in FINDINGS_ADDED_COLUMNS:
        if name in have:
            continue
        conn.execute(f"ALTER TABLE failure_findings ADD COLUMN {name} {declaration}")
        added.append(name)
    if "investigations" in added:
        conn.execute("UPDATE failure_findings SET investigations = 1 "
                     "WHERE dispatched = 1")
    return added


def retry_exhausted_reason(investigations: int, status: str) -> str:
    """Why no further run is coming for a finding that has used its one re-ask."""
    return (f"retry-exhausted: {investigations} investigation(s), the last ended "
            f"{status}, the bound is MAX_INVESTIGATIONS={MAX_INVESTIGATIONS}")


def record_run_outcomes(conn: sqlite3.Connection, *, queue) -> dict[str, int]:
    """Stamp every dispatched finding with how the run it asked for actually ended.

    `dispatched` is written at insert time and never rewritten, so it answers "was a
    run asked for" and nothing else. #4661's live evidence is finding 3 of the ledger:
    `dispatched = 1`, `queue_id` 24021, and the run on that row —
    `run_failure-ledger_20261119_014638_9bca13` — has status `failed`. Nothing in the
    store could say so, which is why the column's own comment could still be read as
    "investigated", and why the day's seat looked spent on an investigation. This is
    the other half of the record: `run_status` becomes that run's terminal status, and
    the retry arm of `candidate_findings` reads it.

    The join is `runs.queue_id = failure_findings.queue_id`, never
    `queue.current_run_id`: `workers/queue.py` nulls that column when a row comes off
    an attempt, so a finding read through it loses its run exactly when a retry is
    what's at stake. A queue row with several completed run rows — the pool's own
    attempts — takes the newest, because that is the attempt that ended the row's
    luck. A queue row with no completed run row keeps `run_status = NULL`, which is
    "outcome unknown" and is NOT a reason to re-ask: this function re-derives from
    `runs` on every pass, so a late run row is picked up rather than waited for by a
    second, competing rule.

    `deferred_reason` on a stamped row is reserved for the exhausted wording once
    `MAX_INVESTIGATIONS` investigations have come back `failed`, and NULL otherwise,
    so a row never claims both that something is waiting and that it was answered.

    `queue` is anything with a `_connect()` onto the pool's `runs` table — the same
    shape `reconcile` asks for — so this module still never opens `workers.db` itself
    and the ledger stays queryable with plain SQL on its own.
    """
    pending = conn.execute(
        "SELECT id, queue_id, investigations FROM failure_findings "
        "WHERE dispatched = 1 AND queue_id IS NOT NULL").fetchall()
    out = {"stamped": 0, "failed": 0, "exhausted": 0}
    if not pending:
        return out
    with queue._connect() as qconn:
        finished: dict[int, str] = {}
        # No `state` predicate: this ledger does not own the queue's lifecycle, and a
        # row the pool parked for an unrelated reason would otherwise strand its own
        # finding with `run_status = NULL` forever — and a NULL outcome is not
        # retry-eligible, so a terminal run that DID answer would be unanswerable.
        # `runs` is the store of record for "this run finished, with this status", and
        # a queue row's fate is #4661's deliberately un-taken pool scope.
        for queue_id, status in qconn.execute(
            "SELECT queue_id, status FROM runs "
            "  WHERE source = ? AND queue_id IS NOT NULL "
            "    AND completed_at IS NOT NULL "
            "  ORDER BY completed_at", (SOURCE,)).fetchall():
            # Ascending, so the last write for a queue row is its newest attempt.
            finished[int(queue_id)] = str(status)
    for row in pending:
        status = finished.get(int(row["queue_id"]))
        if status is None:
            continue
        gave_up = (status == RUN_OUTCOME_RETRYABLE
                   and int(row["investigations"]) >= MAX_INVESTIGATIONS)
        if gave_up:
            conn.execute(
                "UPDATE failure_findings SET run_status = ?, deferred_reason = ? "
                "WHERE id = ?",
                (status, retry_exhausted_reason(int(row["investigations"]), status),
                 int(row["id"])))
        else:
            # `deferred_reason` is left exactly as it was. It is the only field that
            # answers "why was this one left for tomorrow", `dispatch_findings` writes
            # it to the anchor of a capped dispatch and nothing else clears it, and a
            # stamp that blanked it would destroy the carry-over evidence on its way
            # past to writing the exhausted wording.
            conn.execute("UPDATE failure_findings SET run_status = ? WHERE id = ?",
                         (status, int(row["id"])))
        out["stamped"] += 1
        out["failed"] += int(status == RUN_OUTCOME_RETRYABLE)
        out["exhausted"] += int(gave_up)
    conn.commit()
    return out


# ---------------------------------------------------------------------------
# #543's delete-or-keep review, made computable (#4831)

#: Weeks of dispatching the review waits for, per #543's discipline: after FOUR WEEKS
#: of dispatching, at least one investigation this sweep sent must have fixed a real
#: bug, or a person disables it. Twenty-eight days, not "a month": the review's whole
#: authority is that its deadline is arithmetic nobody can re-litigate.
REVIEW_AFTER_DAYS = 28

#: The only state in which the keep criterion can be satisfied. A dispatched run that
#: finished successfully is NOT it — the item's ruling is explicit that `runs.success`
#: alone does not satisfy the clause, because a report that says "nothing to fix" also
#: exits 0, and a review that counted green runs as fixed bugs could never answer
#: `delete`, which is the half of the threat the sweep is actually exposed to.
KEEP_MET = "met"
KEEP_UNMET = "unmet"


def review_state(store: "Path | str | None" = None, *,
                 today: "str | date | None" = None,
                 fix_commit: str = "") -> dict:
    """Every input to the delete-or-keep review, read from THIS store and nowhere else.

    Why the store alone: the review's clock was previously judgeable only against
    `workers.db`, and retention ate the anchor. The first sent investigation completed
    2026-10-30T07:29:24Z, but as at 2026-12-03 the oldest of the 11,093 retained `runs`
    rows starts 2026-11-03T05:35:17Z and `min(queue.id)` is 19183 against that
    dispatch's 17658 — both worker tables had aged the anchor out. Anyone recomputing
    the deadline from `runs` landed on 2026-11-19T01:46:38Z and a 2026-12-17 due date,
    18 days late, and #4831's own text is the worked example. `failure_dispatches` is
    this module's own table and keeps the day: the anchor here cannot rot, for the same
    reason `first_seen` is written as `MIN(stored, derived)` above — a quantity the
    ledger owns moves only in the direction the ledger permits.

    Returns the four numbers the review is priced on, plus the clock and the criterion:

    * ``anchor_day`` — the first day this ledger SENT an investigation, taken as
      ``MIN(day)`` over `failure_dispatches`. A re-dispatch of an already-dispatched
      finding (the bounded re-ask) inserts a later day row and so cannot move it.
    * ``investigations_sent`` — ``SUM(investigations)`` over dispatched findings, so a
      finding that was re-asked counts twice. Live: 4, across 3 dispatched findings.
    * ``day_seats`` — rows in `failure_dispatches`: one seat per day an investigation
      was sent, which is the spend the four weeks bought. Live: 4.
    * ``run_success`` — dispatched findings whose run came back `success`. Live: 3.
      Reported, never credited: see ``keep_criterion``.
    * ``judgeable_on`` — ``anchor_day + REVIEW_AFTER_DAYS``, and ``pending`` /
      ``verdict_allowed`` say whether a verdict may be given on `today` at all. Live:
      2026-11-27, so the review has been judgeable since then.
    * ``keep_criterion`` — ``met`` only when `fix_commit` names a landed fix; ``unmet``
      with no anchor (nothing was ever dispatched — the divide-by-zero state that closed
      #2079 as `nothing exists to keep or to disable`) and with an anchor and no fix,
      however green the runs were.

    Opens the ledger READ-ONLY (URI `mode=ro`, falling back to `connect()` only if that
    refuses — e.g. a WAL store whose `-shm` file is missing), and never opens
    `workers.db`: taking a connection to the worker queue would make the review's
    deadline a function of a retention policy owned by another job, which is the exact
    failure that moved this deadline 18 days.
    """
    path = Path(store) if store else paths.FAILURE_LEDGER_DB
    anchor_day: str | None = None
    investigations_sent = 0
    day_seats = 0
    run_success = 0

    with _review_conn(path) as conn:
        anchor_day = conn.execute(
            "SELECT min(day) FROM failure_dispatches").fetchone()[0]
        day_seats = conn.execute(
            "SELECT count(*) FROM failure_dispatches").fetchone()[0]
        investigations_sent, run_success = conn.execute(
            "SELECT coalesce(sum(investigations), 0),"
            " coalesce(sum(run_status = 'success'), 0)"
            " FROM failure_findings WHERE dispatched = 1").fetchone()

    now = _coerce_date(today)
    judgeable_on: str | None = None
    pending = True
    if anchor_day:
        judgeable_on = (_parse_iso_day(anchor_day)
                        + timedelta(days=REVIEW_AFTER_DAYS)).isoformat()
        pending = now < _parse_iso_day(judgeable_on)

    named = (fix_commit or "").strip()
    if named:
        keep, reason = KEEP_MET, (
            f"one dispatched investigation's report led to landed fix {named}")
    elif not anchor_day:
        keep, reason = KEEP_UNMET, (
            "no investigation has ever been sent from this ledger, so there is no "
            "window to judge and nothing to keep or disable")
    else:
        keep, reason = KEEP_UNMET, (
            f"{run_success} dispatched run(s) finished success and no landed fix is "
            "named: a success status is a report that arrived, not a bug that was fixed")

    return {
        "store": str(path),
        "anchor_day": anchor_day,
        "investigations_sent": int(investigations_sent),
        "day_seats": int(day_seats),
        "run_success": int(run_success),
        "review_after_days": REVIEW_AFTER_DAYS,
        "judgeable_on": judgeable_on,
        "pending": pending,
        "verdict_allowed": not pending,
        "keep_criterion": keep,
        "keep_reason": reason,
        "fix_commit": named or None,
    }


def _review_conn(path: Path) -> sqlite3.Connection:
    """A connection that cannot write the ledger: the review measures, it never edits.

    `connect()` is the module's writer opener — it mkdirs the parent, sets WAL and runs
    the DDL — so a review that used it would mutate the store it is supposed to be
    reading, on a machine where a sweep may be writing it concurrently.
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        # A read-only open of a WAL database needs the shared-memory file; if that is
        # unavailable, take the normal opener but issue no write statements.
        return connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_iso_day(value: str) -> "date":
    """A `YYYY-MM-DD` prefix into a date, tolerating a full ISO timestamp."""
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _coerce_date(value: "str | date | None") -> "date":
    if value is None:
        return datetime.now(timezone.utc).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return _parse_iso_day(str(value))
