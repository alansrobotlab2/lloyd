"""#2079 — the seam where the ledger's queue row meets the worker pool.

`app/failure_ledger.py` + `tests/test_failure_ledger.py` prove the ledger can
enqueue an investigation. They stop at the library's own edge, which is exactly
where the previous round's review rung put its finger: `dispatch_findings` writes
a row with `source='failure-ledger'`, and `workers/pool.py` answers a claim with
`SOURCE_REGISTRY.get(item.source)`; when that misses it logs
`Unknown source … — marking poisoned` and calls `mark_failed(item.id, "unknown
source failure-ledger", 0)`. `attempts = 0` makes it terminal, so nothing retried
and nothing investigated, and every test in the suite stayed green because no unit
test claims a row off a live queue. A module docstring warning about it is not a
fix — the fix is a registered source, and the proof is a test that resolves the
row through the same registry the pool reads.

Registered ≠ scheduled: `WorkerPool._scheduler_pass` skips a source whose config
block is absent or `enabled: false`, and `config.yaml` is outside what the
self-modification loop may write. So these nodes pin the half that is code (a
claimed row resolves and executes) and one node states the remaining half in its
failure message rather than in prose nobody reads.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from app import failure_ledger as fl  # noqa: E402
from app import paths  # noqa: E402
from workers.queue import WorkQueue  # noqa: E402
from workers.sources import SOURCE_REGISTRY  # noqa: E402
from workers.sources import _common, failure_ledger  # noqa: E402

NOW = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
DAY = fl.day_of(NOW)

#: `record_failure` collapses digits into `<n>`, so families are named by WORDS,
#: not by numbers — three `probe alpha` messages are one signature, and a second
#: word is a second family that cannot merge into the first.
WORDS = ("alpha", "beta", "gamma", "delta")

#: The clock the real scheduled pass runs on (#2893). `interval_seconds: 3600` with
#: `min_interval_seconds: 86400` lets exactly one sweep through per day, and the
#: sweep watermark says when the last one was: when this fixture was written
#: `workers.db` held `2026-10-17T02:38:29.088606+00:00` for this source under
#: `last_enqueued`, the name that was live then and that #3607 retired afterwards.
#: That rename landed 2026-11-02T04:18Z, more than two weeks after the stamp, so the
#: value reaches the interval gate through the fallback read on the retired key and
#: was never held under `last_sweep`. #2893's triage read the three logged pass
#: instants off the worker log as 01:51:42, 02:03:27 and 02:38:29 UTC, the last
#: matching that stamp to the second. So the pass that owns day D is awake for
#: about the first two hours of D and never again. `NOW` above is midday — the one
#: clock shape that cannot see the bug this section exists for.
EARLY_PASS = datetime(2026, 10, 3, 2, 10, tzinfo=timezone.utc)
#: The day that pass has to review. Named by arithmetic on the pass's own day, not
#: by a typed literal, so the node and the library can never disagree about it.
YESTERDAY = fl.day_of(EARLY_PASS - timedelta(days=1))


@pytest.fixture(autouse=True)
def frozen_ledger_clock(monkeypatch):
    """Pin the ledger's one clock to `NOW` for every node in this file.

    The cap that decides whether a day gets an investigation is keyed on the day the
    pass derives from `app.failure_ledger.now_utc`, and every node here seeds its
    findings dated `NOW`. Unpatched, the pass takes its day from the machine instead:
    seeded on 2026-10-03, `test_a_finding_that_arrives_after_the_days_run_was_sent_
    stays_queued` was really asking "did the cap refuse a second run TODAY", which is
    true only while the wall clock agrees with the fixture. It passed the day it
    landed and failed at the next UTC midnight — the cap had not moved, the calendar
    had. Freezing the single function the ledger reads turns each node back into a
    statement about the cap and the seam rather than about the date it runs on.
    """
    monkeypatch.setattr(fl, "now_utc", lambda: NOW)


def seed_fresh_failures(conn, families: int = 1, occurrences: int = 3,
                        offset: int = 0) -> list[int]:
    """Emit `families` x `occurrences` failures inside the new-onset window.

    Timestamped 5 minutes before `NOW`, which is what makes `detect_new_onset`
    fire without anyone moving a detector's threshold to make a test pass.
    `offset` walks the word list so a second call seeds a DIFFERENT signature —
    without it a repeat call re-seeds the same family, which `_emit_finding`
    correctly refuses to double-count, and a test asking "what arrives after the
    cap?" would silently be asking "what re-arrives".
    """
    ts = fl.iso_utc(NOW - timedelta(minutes=5))
    for i in range(families):
        for n in range(occurrences):
            fl.record_failure(
                conn, logger_name="lloyd-worker",
                message=f"probe {WORDS[(offset + i) % len(WORDS)]} blew up in {n} ms",
                ts=ts, run_id=f"run-{offset}-{i}-{n}")
    fl.sweep(conn)
    onset = fl.detect_new_onset(conn, now=NOW, day=DAY)
    growth = fl.detect_growth(conn, day=DAY)
    return list(dict.fromkeys([*onset, *growth]))


def fixture_cfg(tmp_path) -> dict:
    """Config pointing at BOTH ledger fixtures, as the clause-3 reader needs them."""
    fixtures = Path(__file__).resolve().parent / "fixtures" / "failure_ledger"
    return {"promotions_ledger": str(fixtures / "promotions_live_rows.jsonl"),
            "promotions_archives": [str(fixtures / "promotions_archive_rows.jsonl")]}


def make_queue(tmp_path: Path) -> WorkQueue:
    return WorkQueue(tmp_path / "workers.db")


# --------------------------------------------------------------------- registry --

def test_the_name_the_library_writes_is_a_registered_source():
    """The pool resolves `item.source` in `SOURCE_REGISTRY`; this is that lookup.

    `NAME` is imported from `app.failure_ledger` rather than spelled in either
    place, so the assertion below cannot be satisfied by two literals that happen
    to look alike today and drift tomorrow.
    """
    assert fl.SOURCE in SOURCE_REGISTRY, (
        f"pool would mark every {fl.SOURCE} row poisoned: "
        f"unknown source {fl.SOURCE}")
    assert SOURCE_REGISTRY[fl.SOURCE] is failure_ledger
    assert failure_ledger.NAME == fl.SOURCE
    assert failure_ledger.KIND == fl.KIND


def test_a_row_the_library_enqueued_resolves_through_the_pools_own_lookup(
        tmp_path, monkeypatch):
    """Enqueue with the LIBRARY, then do to the row what `_worker_loop` does.

    Ends with the negative control: with the registration pulled, the same lookup
    on the same row misses — which is the state the base commit was in, and the
    proof that the assert above is a check and not a tautology.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    findings = seed_fresh_failures(conn)
    assert findings, "the fixture must produce a finding, or this proves nothing"
    queue = make_queue(tmp_path)
    qid = fl.dispatch_findings(
        conn, DAY, queue=queue,
        diagnosis="Establish whether the probe alpha onset lines up with a deploy.")
    conn.close()
    assert qid is not None

    item = next(it for it in queue.list_items(source=fl.SOURCE) if it.id == qid)
    assert item.state == "queued"
    assert item.kind == fl.KIND
    # workers/pool.py: a claim with no registry entry is poisoned at attempts=0.
    assert SOURCE_REGISTRY.get(item.source) is failure_ledger
    # The row carries the source's declared priority, not `WorkQueue.enqueue`'s
    # own default of 50 — a module that says 75 and lands at 50 outranks every
    # interactive source while claiming not to.
    assert item.priority == failure_ledger.DEFAULT_PRIORITY

    monkeypatch.delitem(SOURCE_REGISTRY, fl.SOURCE)
    assert SOURCE_REGISTRY.get(item.source) is None, \
        "the poison branch is reachable, so the assert above means something"


# ------------------------------------------------------------------- scheduling --

def test_the_scheduled_pass_enqueues_exactly_one_investigation(tmp_path, monkeypatch):
    """`enqueue_if_due` IS the enqueue: findings exist → exactly one queue row.

    Both ledger halves go in as fixtures, so the scheduled path is shown reading
    the rotated archive and the live file, not just the live one — the failure
    mode clause 3 exists for.
    """
    fixtures = Path(__file__).resolve().parent / "fixtures" / "failure_ledger"
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    seed_fresh_failures(conn)
    conn.close()
    # `enqueue_if_due` opens the store at `paths.FAILURE_LEDGER_DB` — the one
    # production path, which is what the seam needs — so this node has to move that
    # name the way the handler nodes do. Without it the scheduled pass reads an empty
    # store and "enqueues nothing" for a reason that has nothing to do with the code.
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    queue = make_queue(tmp_path)
    cfg = {"enabled": True, "interval_seconds": 86400,
           "promotions_ledger": str(fixtures / "promotions_live_rows.jsonl"),
           "promotions_archives": [str(fixtures / "promotions_archive_rows.jsonl")]}

    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))
    rows = queue.list_items(source=fl.SOURCE)
    assert len(rows) == 1, "one day, one investigation row"
    row = rows[0]
    assert row.kind == fl.KIND
    assert str(row.payload.get("diagnosis", "")).strip(), \
        "the derived diagnosis must be non-empty: dispatch_findings rejects a " \
        "blank one, so an empty string here would mean the sweep skipped dispatch"
    assert "Findings to read" in row.payload["prompt"]
    assert row.payload["window"]["from"] and row.payload["window"]["to"]

    # A second pass on the same day adds nothing: the pool's own interval
    # watermark, then the ledger's cap row, then the queue's dedup key.
    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))
    assert len(queue.list_items(source=fl.SOURCE)) == 1


def test_the_scheduled_pass_reads_only_the_ledger_clock(tmp_path, monkeypatch):
    """ONE clock, so freezing the ledger's freezes the whole pass.

    The scheduled pass reads the time in two places: `sweep_and_dispatch` takes its
    `when` (and therefore the day the cap is keyed on) from `fl.now_utc`, and
    `enqueue_if_due` stamps the interval watermark that decides when it is next due.
    Both must answer to the clock this file sets. A hand-rolled `datetime.now(...)`
    left in either one shows up here as a reading that is not `NOW` — on every
    calendar day, not only the one the fixture was written for, which is the whole
    difference between this node and the test whose date-dependence it retires.
    """
    assert fl.now_utc() == NOW, "the autouse fixture is the clock this file runs on"
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert seed_fresh_failures(conn)
    conn.close()
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    queue = make_queue(tmp_path)

    asyncio.run(failure_ledger.enqueue_if_due(
        queue, {"enabled": True, **fixture_cfg(tmp_path)}))

    rows = queue.list_items(source=fl.SOURCE)
    assert len(rows) == 1, "one day, one investigation row"
    assert rows[0].payload["day"] == DAY, (
        "the cap is keyed on the day the pass derived, so a row dated anything but "
        f"{DAY} means the sweep read a clock this file did not set")
    stamp = queue.wm_get(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP)
    assert stamp == NOW.isoformat(), (
        f"watermark stamped {stamp!r} instead of the frozen {NOW.isoformat()!r}: the "
        "interval gate would be measuring with a second clock, and a node that pins "
        "the sweep's day could not pin the interval with it")


# ---------------------------------------------------------------- watermark keys --
#
# #3607 renamed the sweep's watermark `last_enqueued` → `last_sweep`, because the key
# is stamped after every sweep whether or not anything dispatched and reads as a record
# of an enqueue. The name is free to change; the row a live deployment already holds is
# the only record of its last real sweep, so the rename had to read the old name
# (`workers/sources/failure_ledger.py`'s `WATERMARK_LEGACY_SWEEP`) without ever
# writing it. These four nodes are those two halves split across both names — the new
# key read, the retired key read, and the write that lands on the new name only — plus
# the edge case that decides whether the fallback is a migration or a trap.


def _spy_sweep(monkeypatch) -> list[dict]:
    """Record whether the interval gate ran the sweep at all, then let it run.

    `enqueue_if_due` returns None on every path by design, so the one call the due
    branch makes is the only observable the gate offers. Delegating to the real
    `sweep_and_dispatch` keeps the foil assertions below reading the real ledger and
    the real queue rather than a stub's word for what would have happened.
    """
    real = failure_ledger.sweep_and_dispatch
    seen: list[dict] = []

    def spy(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(failure_ledger, "sweep_and_dispatch", spy)
    return seen


def test_a_stamp_under_last_sweep_keeps_the_source_not_due(tmp_path, monkeypatch):
    """#3607 clause 1's first half, and the node that is red before the rename.

    The gate must consult the NEW key, and the way to prove a read moved is to feed
    the key it moved to: a queue holding only `last_sweep` at a fresh stamp is due by
    the retired key and not due by the new one, so on the pre-rename source — whose
    read names only `last_enqueued` — this pass sweeps and files a row. Red before,
    green after, for exactly the reason the item names. The deleted-key foil is here
    for the same reason as below: without it, a gate that sweeps nothing would pass.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert seed_fresh_failures(conn)
    conn.close()
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    queue = make_queue(tmp_path)
    cfg = {"enabled": True, "min_interval_seconds": 86400, **fixture_cfg(tmp_path)}
    sweeps = _spy_sweep(monkeypatch)
    queue.wm_set(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP,
                 NOW.isoformat())

    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

    assert sweeps == [], (
        "the gate swept although `last_sweep` holds this very instant: the interval "
        "read is still naming the retired key, which is the half of the rename that "
        "makes the stamp mean what it is called")
    assert queue.list_items(source=fl.SOURCE) == [], (
        "a sweep that was refused must not have spent the day's run either")

    queue.wm_delete(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP)
    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

    assert len(sweeps) == 1, (
        f"with `last_sweep` deleted the same pass ran {len(sweeps)} sweep(s), so the "
        "stamp above — not the cap, not the fixture — is what held the sweep off")
    assert len(queue.list_items(source=fl.SOURCE)) == 1, (
        "and the sweep it owed arrives, as the day's one investigation row")


def test_a_stamp_under_the_legacy_key_keeps_the_source_not_due(tmp_path, monkeypatch):
    """#3607 clause 1: renaming the key must not cost a deployment its sweep.

    The live `workers.db` holds this source's last sweep under the retired name. A
    gate that knows only `last_sweep` finds no row, concludes "never swept", and
    re-opens the 27 MB promotions ledger on the next hourly poll — off-schedule, on
    the one source whose interval gate exists to stop exactly that. So the retired
    row IS the gate: a queue seeded with nothing but that key at a fresh stamp must
    not sweep. The second half is what makes the first mean anything — a gate that
    never ran anything also "enqueued nothing" — so the same pass, that row deleted,
    must run the sweep and file the day's one investigation.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert seed_fresh_failures(conn)
    conn.close()
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    queue = make_queue(tmp_path)
    cfg = {"enabled": True, "min_interval_seconds": 86400, **fixture_cfg(tmp_path)}
    sweeps = _spy_sweep(monkeypatch)
    queue.wm_set(failure_ledger.NAME, failure_ledger.WATERMARK_LEGACY_SWEEP,
                 NOW.isoformat())

    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

    assert sweeps == [], (
        "the gate swept with a fresh stamp sitting under the retired key: the rename "
        "reset every live deployment's interval, which is the off-schedule re-read of "
        "the promotions ledger the fallback exists to prevent")
    assert queue.list_items(source=fl.SOURCE) == [], (
        "a sweep that was refused must not have spent the day's run either")

    queue.wm_delete(failure_ledger.NAME, failure_ledger.WATERMARK_LEGACY_SWEEP)
    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

    assert len(sweeps) == 1, (
        f"with the retired row deleted the same pass ran {len(sweeps)} sweep(s): the "
        "seeded stamp, not the fixture and not the daily cap, is what held the first "
        "one off")
    assert len(queue.list_items(source=fl.SOURCE)) == 1, (
        "and the sweep it owed still arrives, as the day's one investigation row")


def test_a_sweep_stamps_last_sweep_and_never_the_retired_key(tmp_path, monkeypatch):
    """#3607 clause 2: the stamp moves to the new key, and only to the new key.

    A quiet store on purpose, so nothing dispatches and the only thing this node can
    be measuring is the stamp. The retired row is seeded with a stamp old enough to
    be DUE, which is the sole way to watch a pass read it, sweep, and leave it alone;
    every `wm_set` the pass makes is recorded, so "writes nothing to the retired key"
    is an observation about the pass rather than an absence the test cannot see.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    conn.close()  # sweep_and_dispatch opens its own handle on the same store
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    queue = make_queue(tmp_path)
    cfg = {"enabled": True, "min_interval_seconds": 86400, **fixture_cfg(tmp_path)}
    retired = (NOW - timedelta(days=2)).isoformat()
    queue.wm_set(failure_ledger.NAME, failure_ledger.WATERMARK_LEGACY_SWEEP, retired)
    written: list[tuple[str, str]] = []
    real_set = queue.wm_set

    def spy_set(source, key, value):
        written.append((source, key))
        return real_set(source, key, value)

    monkeypatch.setattr(queue, "wm_set", spy_set)

    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

    assert queue.list_items(source=fl.SOURCE) == [], (
        "these fixtures file no finding, so this node is reading a stamp; a queue row "
        "here means it is reading a dispatch instead and proves nothing about the key")
    assert written == [(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP)], (
        f"the pass wrote {written}: from the rename onward the retired key has to stop "
        "being written, or two stamps advance and only one is ever read back")
    assert queue.wm_get(failure_ledger.NAME,
                        failure_ledger.WATERMARK_LAST_SWEEP) == NOW.isoformat(), (
        "the sweep did not stamp the new key with the ledger's own clock "
        f"({NOW.isoformat()!r}), which is the clock the day's cap is keyed on")
    assert queue.wm_get(failure_ledger.NAME,
                        failure_ledger.WATERMARK_LEGACY_SWEEP) == retired, (
        "the retired row's value moved, so something wrote a key this source no "
        "longer owns")


def test_a_stale_or_absent_sweep_stamp_still_earns_the_days_run(tmp_path, monkeypatch):
    """#3607 clause 3: the fallback must not make the source permanently not-due.

    Honouring the retired row is half of a rename. The half that turns it into a mute
    scheduler is the stale case: a stamp older than `min_interval_seconds`, and a
    store holding neither key, must both still sweep and file the day's one row. Each
    case gets its own pair of stores because the daily cap is exactly the thing that
    would let the second case pass for the wrong reason.
    """
    for label, seed_key in (("stale-stamp", failure_ledger.WATERMARK_LAST_SWEEP),
                            ("neither-key", None)):
        root = tmp_path / label
        root.mkdir()
        db = root / "failure_issues.sqlite"
        conn = fl.connect(db)
        assert seed_fresh_failures(conn), f"{label}: the fixture filed no finding"
        conn.close()
        monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", db)
        queue = WorkQueue(root / "workers.db")
        if seed_key:
            queue.wm_set(failure_ledger.NAME, seed_key,
                         (NOW - timedelta(days=2)).isoformat())
        cfg = {"enabled": True, "min_interval_seconds": 86400,
               **fixture_cfg(tmp_path)}

        asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))

        rows = queue.list_items(source=fl.SOURCE)
        assert len(rows) == 1, (
            f"{label}: a watermark that is old, or missing under both the new key and "
            "the retired one, must not hold the sweep off — a source that can only "
            "ever be not-due is a source that never sweeps")
        assert queue.wm_get(failure_ledger.NAME,
                            failure_ledger.WATERMARK_LAST_SWEEP) == NOW.isoformat(), (
            f"{label}: the sweep ran and stamped a clock other than the ledger's, or "
            "stamped the retired key")
        assert queue.wm_get(failure_ledger.NAME,
                            failure_ledger.WATERMARK_LEGACY_SWEEP) is None, (
            f"{label}: the pass wrote the retired key, which is what clause 2 forbids")


def test_a_quiet_day_enqueues_nothing_and_says_so(tmp_path):
    """No findings → no queue row, and the report says zero rather than lying."""
    fixtures = Path(__file__).resolve().parent / "fixtures" / "failure_ledger"
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    conn.close()  # sweep_and_dispatch opens its own handle on the same store
    queue = make_queue(tmp_path)
    report = failure_ledger.sweep_and_dispatch(
        queue=queue, conn=fl.connect(tmp_path / "failure_issues.sqlite"),
        now=NOW, day=DAY,
        live=fixtures / "promotions_live_rows.jsonl",
        archives=[fixtures / "promotions_archive_rows.jsonl"])
    assert report["considered"] == 18, (
        "both fixtures are alert rows of one family: 16 in the archive, 2 in the "
        "live file. 2 would mean the reader opened the live ledger alone")
    assert report["findings"] == []
    assert report["queue_id"] is None
    assert queue.list_items(source=fl.SOURCE) == []


# ------------------------------------------------- the retired key's literal --
#
# The four watermark nodes honour the retired name through a constant, never through
# the string a live `workers.db` carries: `WATERMARK_LEGACY_SWEEP` IS
# `fl.LEGACY_SWEEP_WATERMARK_KEY`, read once at import, so the gate's fallback read and
# those nodes' seeds are the same name and can only move together. The node below
# compares that name to the spelling on the row, which is the only way to see it move
# alone (#3826).


def test_the_retired_sweep_key_still_spells_last_enqueued():
    """The row a deployment holds is named by this string, not by a constant.

    Before this node the retired key's SPELLING was unpinned: measured at this round's
    base commit, with `app/failure_ledger.py:859` set to `last_enqueued_MUTATED`,
    `pytest -q tests/test_failure_ledger_dispatch.py -k "stamp or sweep or
    stale_or_absent"` returned `4 passed, 15 deselected`. The fallback still appeared
    to work because the pass and the seeds had moved to the new spelling together.

    What that edit does in production is what the equality below is for: a deployment
    whose last real sweep is recorded under `last_enqueued` reads as never swept, and
    the next poll re-reads the 27 MB promotions ledger off-schedule — #3607's failure
    mode, arriving by rename instead of by deletion. Whole-string equality, because a
    key that merely CONTAINS the old name is as orphaned as one that dropped it.
    """
    assert fl.LEGACY_SWEEP_WATERMARK_KEY == "last_enqueued", (
        f"the library's retired sweep key now spells "
        f"{fl.LEGACY_SWEEP_WATERMARK_KEY!r}, while the row a deployment holds from "
        "before #3607 is keyed `last_enqueued`: the interval gate would look for a row "
        "that is not there and call a swept deployment never swept")
    assert failure_ledger.WATERMARK_LEGACY_SWEEP == fl.LEGACY_SWEEP_WATERMARK_KEY, (
        f"the scheduled pass reads {failure_ledger.WATERMARK_LEGACY_SWEEP!r} while the "
        f"library pins {fl.LEGACY_SWEEP_WATERMARK_KEY!r}: the fallback read and the "
        "literal above are naming different strings, and the first would stop seeing "
        "the row the second describes")


# ---------------------------------------------------------------------- handler --

class StubTurn:
    """Stands in for `TurnResult`; only `.ok`, `.text` and the counters are read."""

    def __init__(self, text="", stop_reason=None, num_turns=3):
        self.text = text
        self.stop_reason = stop_reason
        self.num_turns = num_turns
        self.usage = {}
        self.run_state = None
        self.session_id = "stub-session"

    @property
    def ok(self) -> bool:
        return bool(self.text.strip())

    def failure_summary(self) -> str:
        return f"empty response (stop_reason={self.stop_reason})"


def dispatched_item(tmp_path, monkeypatch):
    """A real queue row for today, produced the way production produces one."""
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert seed_fresh_failures(conn)
    queue = make_queue(tmp_path)
    qid = fl.dispatch_findings(
        conn, DAY, queue=queue,
        diagnosis="Establish what changed near the probe alpha onset.")
    item = next(it for it in queue.list_items(source=fl.SOURCE) if it.id == qid)
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    return conn, item


def test_execute_hands_the_run_the_ledger_rows_behind_its_own_ids(tmp_path,
                                                                  monkeypatch):
    """The prompt names finding ids; a run cannot open sqlite, so `execute` must.

    The stubbed turn records the prompt it was GIVEN — that string is the
    boundary. It must carry the ledger's own sample text, which appears nowhere in
    the queue payload, so a handler that forwarded `payload["prompt"]` unchanged
    fails here instead of returning a confident guess about rows it never read.
    """
    conn, item = dispatched_item(tmp_path, monkeypatch)
    seen: dict[str, str] = {}

    async def fake_run(prompt, max_turns=20, *, source="worker", title="",
                       extra_disallowed=()):
        seen["prompt"] = prompt
        seen["source"] = source
        return StubTurn(text="Diagnosis: the onset lines up with commit abc1234.")

    monkeypatch.setattr(_common, "run_prompt_on_primary", fake_run)
    result = asyncio.run(failure_ledger.execute(item))
    conn.close()

    assert result["status"] == "success"
    assert seen["source"] == fl.SOURCE
    assert "probe alpha blew up" in seen["prompt"], \
        "the ledger's sample_summary must reach the prompt"
    assert "first_seen" in seen["prompt"]
    for fid in item.payload["finding_ids"]:
        assert str(fid) in seen["prompt"]
    assert item.payload["prompt"] in seen["prompt"], \
        "the library's bounded prompt is kept, not replaced"


def test_a_turn_that_said_nothing_is_a_failed_run_not_an_empty_success(
        tmp_path, monkeypatch):
    """`session-distill` shipped 135 `(no response)` notes before this rule; the
    ledger's run row must not be a 136th."""
    conn, item = dispatched_item(tmp_path, monkeypatch)

    async def dead_turn(prompt, max_turns=20, *, source="worker", title="",
                        extra_disallowed=()):
        return StubTurn(text="", stop_reason="max_turns", num_turns=12)

    monkeypatch.setattr(_common, "run_prompt_on_primary", dead_turn)
    result = asyncio.run(failure_ledger.execute(item))
    conn.close()
    assert result["status"] == "failed"
    assert "max_turns" in result["summary"]


def test_a_payload_with_no_prompt_fails_without_waking_the_model(tmp_path,
                                                                 monkeypatch):
    """A hand-edited queue row must not spend a primary turn on no instruction."""
    calls: list[str] = []

    async def should_not_run(prompt, max_turns=20, *, source="worker", title="",
                             extra_disallowed=()):
        calls.append(prompt)
        return StubTurn(text="should not have run")

    monkeypatch.setattr(_common, "run_prompt_on_primary", should_not_run)
    item = type("I", (), {"payload": {"day": DAY, "finding_ids": [1]},
                          "id": 1, "source": fl.SOURCE, "kind": fl.KIND})()
    result = asyncio.run(failure_ledger.execute(item))
    assert result["status"] == "failed"
    assert calls == []


# -------------------------------------------------------------------- diagnosis --

def test_derived_diagnosis_names_the_finding_and_its_window(tmp_path):
    """A hard-coded question would satisfy the non-empty check and defeat it."""
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert seed_fresh_failures(conn)
    text = failure_ledger.derive_diagnosis(conn, DAY)
    conn.close()
    assert text.strip()
    assert "new onset" in text.lower(), text
    assert "3 occurrence" in text, text
    assert DAY in text, "the diagnosis must say which onset it is asking about"
    assert not any(tok in text for tok in ("TODO", "placeholder")), text


def undispatched(conn, day: str) -> list[tuple[int, str, int]]:
    """`(id, signature, occurrences)` for findings the cap has not sent anyone for.

    Plain SQL against `failure_findings.dispatched`, not a library accessor, so
    what this file calls "left uninvestigated" is the same column the cap writes
    and not a second definition of it.
    """
    return [(int(r["id"]), str(r["signature"]), int(r["occurrences"]))
            for r in conn.execute(
                "SELECT id, signature, occurrences FROM failure_findings "
                "WHERE detected_on = ? AND dispatched = 0 ORDER BY id", (day,))]


def dispatched(conn, day: str) -> list[tuple[int, str, int]]:
    """The same rows with `dispatched = 1`, for the difference between the two."""
    return [(int(r["id"]), str(r["signature"]), int(r["occurrences"]))
            for r in conn.execute(
                "SELECT id, signature, occurrences FROM failure_findings "
                "WHERE detected_on = ? AND dispatched = 1 ORDER BY id", (day,))]


def test_a_finding_that_arrives_after_the_days_run_was_sent_stays_queued(
        tmp_path, monkeypatch):
    """The cap is a store property, and the residue it leaves is on the record.

    The real sequence: the morning pass dispatches, and later the same day a second
    family crosses the new-onset bar. `enqueue_if_due` must then send NOTHING — the
    cap is one dispatch per day, not one per finding — and the new findings must
    still be sitting there with `dispatched = 0`, which is the number that says how
    much the ledger deliberately left uninvestigated.

    Since #3281 every onsetting family files TWO findings — a new onset AND growth
    from silence — so the counts below are findings, not families. That is the point
    of the node sharpened rather than blurred: the cap spends one run a day however
    many rows the detectors wrote.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    alpha = seed_fresh_failures(conn, families=1)
    assert len(alpha) == 2, \
        f"one onsetting family is one finding per detector (#3281), got {alpha}"
    queue = make_queue(tmp_path)
    assert fl.dispatch_findings(conn, DAY, queue=queue,
                                diagnosis="Establish what changed near the onset.")
    assert len(dispatched(conn, DAY)) == 1, "the day is spent on one run"
    assert len(undispatched(conn, DAY)) == 1, \
        "the same family's other finding is held back, not dropped — two findings, " \
        "one investigation"

    seed_fresh_failures(conn, families=1, occurrences=5, offset=1)
    sent = {sig for _, sig, _ in dispatched(conn, DAY)}
    held = {sig for _, sig, _ in undispatched(conn, DAY)}
    assert held - sent, (
        "the fresh family must be held as a DIFFERENT signature from the one already "
        "sent. Held ∩ sent is allowed and is not what this proves: a family the "
        "growth detector picks up later the same day reappears undispatched, and the "
        "cap is what stops a second run, not the finding table")

    queue.wm_set(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP, "")
    assert not asyncio.run(failure_ledger.enqueue_if_due(
        queue, {"enabled": True, **fixture_cfg(tmp_path)})), \
        "watermark cleared, so this is the CAP refusing, not the interval"
    assert len(queue.list_items(source=fl.SOURCE)) == 1, "still exactly one row today"
    assert len(undispatched(conn, DAY)) == 3, \
        "alpha's undispatched sibling plus beta's pair: three findings held, one run " \
        "spent, every one of them still on the ledger"
    conn.close()


def test_derived_diagnosis_is_empty_once_the_days_findings_are_dispatched(tmp_path):
    """Post-dispatch is the state that asks for nothing.

    Reached through `dispatch_findings` rather than by hand-inserting a
    `failure_dispatches` row: the cap row's real columns are
    `(day, queue_id, finding_ids)`, and a test that invented a `reason` column
    would be describing a schema the store does not have.

    The store is `seed_yesterdays_burst` rather than `seed_fresh_failures` because
    #3281 made a fresh family file two findings and the cap sends one run a day: with
    two rows there is always an undispatched finding left, so this node would be
    asserting a residue instead of the emptiness it is named for. The spike in an OLD
    family files exactly one growth finding, and dispatching it is what empties the
    day.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    seed_yesterdays_burst(conn)
    assert fl.detect_growth(conn, day=YESTERDAY, detected_on=DAY)
    assert conn.execute(
        "SELECT COUNT(*) FROM failure_findings WHERE detected_on = ?",
        (DAY,)).fetchone()[0] == 1, "one finding, so dispatching it really is 'all done'"
    assert failure_ledger.derive_diagnosis(conn, DAY).strip()
    fl.dispatch_findings(conn, DAY, queue=make_queue(tmp_path),
                         diagnosis="Establish what changed near the onset.")
    assert failure_ledger.derive_diagnosis(conn, DAY) == "", \
        "nothing left undispatched, so the sweep must invent a question to dispatch"
    conn.close()


# ------------------------------------------------------------- growth's day --


def seed_yesterdays_burst(conn) -> str:
    """One OLD family, five events yesterday, nothing on the pass's own day.

    The shape #2893 measured over the live ledger: a burst in a family that
    already existed. Two events on 2026-09-27 and two on 2026-09-29 make the
    reviewed day's trailing-7-day active median 2.0, so the 2x bar is 4.0; the
    five on 2026-10-02 clear `GROWTH_MIN_COUNT` (3) and that bar.

    `first_seen` is 2026-09-27, more than 24 h before either test clock here, so
    `detect_new_onset` cannot fire: a spike in a family the ledger already knows
    has exactly one detector, and these nodes are about whether it can ever see
    one. Every event is written with the same message, so `signature`'s digit
    collapse and all of it is one signature.
    """
    stamps = [datetime(2026, 9, 27, 9, 0, tzinfo=timezone.utc),
              datetime(2026, 9, 27, 10, 0, tzinfo=timezone.utc),
              datetime(2026, 9, 29, 9, 0, tzinfo=timezone.utc),
              datetime(2026, 9, 29, 10, 0, tzinfo=timezone.utc)]
    stamps += [datetime(2026, 10, 2, h, 0, tzinfo=timezone.utc)
               for h in (18, 19, 20, 21, 22)]
    sig = ""
    for stamp in stamps:
        sig = fl.record_failure(conn, logger_name="lloyd-worker",
                                message="voice worker dropped a turn: asr timeout",
                                ts=fl.iso_utc(stamp), run_id=stamp.isoformat())
    fl.sweep(conn)
    return sig


def seed_yesterdays_burst_from_silence(conn) -> str:
    """One family that did not exist before yesterday: 4 events, no trailing rate.

    `seed_yesterdays_burst` is a spike inside a family the ledger already knows, so
    its window carries a median. This is the other shape, and the one the live store
    actually produces: measured over the ledger copy on 2026-10-25, 3 of the 9
    signature-days that reached `GROWTH_MIN_COUNT` (3) had an EMPTY trailing-7-day
    window, and the single day that cleared the 2x bar is one a D-1 pass can never
    review. The pass that saw 8 events of this shape logged `0 finding(s) …
    queue_id=None`.

    Every event is dated 2026-10-02 between 00:30Z and 01:20Z — inside the reviewed
    day, and more than 24 h before the 02:10Z pass on 10-03 — so `first_seen` falls
    outside the new-onset window and growth is the only detector that can fire. That
    is deliberate: a node whose finding could have come from either detector does not
    say which one worked.
    """
    stamps = [datetime(2026, 10, 2, h, m, tzinfo=timezone.utc)
              for h, m in ((0, 30), (0, 45), (1, 5), (1, 20))]
    sig = ""
    for stamp in stamps:
        sig = fl.record_failure(conn, logger_name="lloyd-worker",
                                message="voice pipeline lost the microphone: device busy",
                                ts=fl.iso_utc(stamp), run_id=stamp.isoformat())
    fl.sweep(conn)
    return sig


def test_a_burst_from_silence_reaches_the_queue_as_one_growth_finding(
        tmp_path, monkeypatch):
    """#3281 clause 4: the silent-baseline arm crosses the pool boundary too.

    Frozen 02:10 UTC on day D, over a store whose only >=3-event same-signature burst
    is dated D-1 with no event in the 7 days before it: exactly one `growth` finding
    stamped D, exactly one `failure-ledger` queue row carrying that signature, and
    exactly one `failure_dispatches` row for D. On the base the same store produced
    none of the three — the finding was discarded at `median is None`, so there was
    nothing for the cap to spend and the queue row nobody writes looks exactly like a
    quiet day.
    """
    assert (YESTERDAY, DAY) == ("2026-10-02", "2026-10-03"), \
        "the burst's day must be the day before the pass's, or this proves nothing"
    monkeypatch.setattr(fl, "now_utc", lambda: EARLY_PASS)
    db = tmp_path / "failure_issues.sqlite"
    conn = fl.connect(db)
    sig = seed_yesterdays_burst_from_silence(conn)
    assert fl.median_active(fl.trailing_counts(conn, sig, YESTERDAY)) is None, \
        "an empty trailing window is what makes this the silent arm and not the other node"
    assert fl.detect_new_onset(conn, now=EARLY_PASS, day=DAY) == [], \
        "the family is >24 h old at pass time, so growth is the only detector in play"
    conn.close()
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", db)
    queue = make_queue(tmp_path)

    asyncio.run(failure_ledger.enqueue_if_due(
        queue, {"enabled": True, **fixture_cfg(tmp_path)}))

    store = fl.connect(db)
    rows = store.execute(
        "SELECT signature, kind, detected_on, occurrences FROM failure_findings "
        "WHERE kind = 'growth'").fetchall()
    assert len(rows) == 1, f"one silent burst is one growth finding, got {tuple(rows)!r}"
    assert tuple(rows[0]) == (sig, "growth", DAY, 4), \
        "the burst is growth, stamped the day the pass ran, with all four events counted"

    qrows = queue.list_items(source=fl.SOURCE)
    assert len(qrows) == 1, f"one burst is the day's one investigation, got {len(qrows)}"
    assert qrows[0].payload["signatures"] == [sig] and qrows[0].payload["day"] == DAY
    assert store.execute(
        "SELECT COUNT(*) FROM failure_dispatches WHERE day = ?", (DAY,)).fetchone()[0] == 1
    assert undispatched(store, DAY) == [], \
        "dispatched=0 here would be the silent detected_on mismatch, not a fix"
    store.close()


def early_morning_pass(tmp_path, monkeypatch):
    """Freeze the ledger's clock to the real pass's instant and hand back the pool
    queue and the store path that pass will open by default."""
    monkeypatch.setattr(fl, "now_utc", lambda: EARLY_PASS)
    db = tmp_path / "failure_issues.sqlite"
    conn = fl.connect(db)
    sig = seed_yesterdays_burst(conn)
    conn.close()
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", db)
    return sig, db, make_queue(tmp_path)


def test_the_morning_pass_finds_a_burst_dated_yesterday_as_one_growth_finding(
        tmp_path, monkeypatch):
    """The clause #2893 exists for, driven through the pool's own entry point.

    A pass frozen a few hours into day D (02:10 UTC, the shape of every real
    sweep) over a store whose >=3-event same-signature burst is dated the previous
    UTC day must find it as exactly one `growth` finding. Before #2893 the same
    store produced zero findings on this clock — the detector counted `ts[:10] ==
    day_of(now)`, so the only part of any day it ever saw was the slice before
    ~02:40, and the control at the end of this node is that fact still holding for
    a review aimed at the pass's own day.
    """
    assert (YESTERDAY, DAY) == ("2026-10-02", "2026-10-03"), \
        "the burst's day must be the day before the pass's, or this proves nothing"
    sig, db, queue = early_morning_pass(tmp_path, monkeypatch)

    asyncio.run(failure_ledger.enqueue_if_due(
        queue, {"enabled": True, **fixture_cfg(tmp_path)}))

    store = fl.connect(db)
    rows = store.execute(
        "SELECT signature, kind, detected_on, occurrences FROM failure_findings"
    ).fetchall()
    assert len(rows) == 1, f"one burst is one finding, got {tuple(rows)!r}"
    assert tuple(rows[0]) == (sig, "growth", DAY, 5), \
        "the burst is growth, stamped the day the pass ran (dispatch reads that " \
        "day), with all five of yesterday's events counted"

    # new_onset is silent on this store, so growth is the only detector in play…
    assert fl.detect_new_onset(store, now=EARLY_PASS, day=DAY) == [], \
        "the family is 6 days old: an onset finding here would hide which detector worked"
    # …and a review aimed at the pass's own day still finds nothing, which is the
    # exact shape that made 6 of the live ledger's 8 burst-days invisible.
    own_day = store.execute(
        "SELECT COUNT(*) FROM failure_events WHERE ts LIKE ?", (f"{DAY}T%",)).fetchone()[0]
    assert own_day == 0 and fl.detect_growth(store, day=DAY) == []
    store.close()


def test_yesterdays_burst_reaches_the_queue_instead_of_sitting_undispatched(
        tmp_path, monkeypatch):
    """A finding nothing enqueued is a row, not an investigation.

    The trap #2893 names in CHECK (2): `_emit_finding` stamps `detected_on` and
    `dispatch_findings` selects `WHERE detected_on = ?` on the pass's day. Review
    an earlier day without stamping the finding for the day that is dispatching,
    and the finding is written, `dispatched` stays 0, `derive_diagnosis` goes empty,
    the pass logs `no diagnosis — nothing dispatched`, and nothing fails.
    """
    sig, db, queue = early_morning_pass(tmp_path, monkeypatch)

    asyncio.run(failure_ledger.enqueue_if_due(
        queue, {"enabled": True, **fixture_cfg(tmp_path)}))

    rows = queue.list_items(source=fl.SOURCE)
    assert len(rows) == 1, f"yesterday's burst is today's one investigation, got {len(rows)}"
    row = rows[0]
    assert row.dedup_key == f"failure-ledger:{DAY}", \
        "the dedup key stays the pass's own day — the cap is one run per day"
    assert row.kind == fl.KIND and row.priority == 75
    assert row.payload["day"] == DAY and row.payload["signatures"] == [sig], \
        "the row is this pass's day and carries the burst's own family"
    assert "Growth" in row.payload["diagnosis"] and "2026-09-27" in row.payload["diagnosis"], \
        "the derived diagnosis names the kind and the family's onset, so the run is " \
        "asked about a growth burst rather than a generic failure"

    store = fl.connect(db)
    assert undispatched(store, DAY) == [], \
        "the finding was recorded AND dispatched: dispatched=0 here is the silent " \
        "detected_on mismatch, not a fix"
    assert [s for _, s, _ in dispatched(store, DAY)] == [sig]
    assert store.execute(
        "SELECT COUNT(*) FROM failure_dispatches WHERE day = ?", (DAY,)).fetchone()[0] == 1
    store.close()


def test_two_morning_passes_on_one_day_still_spend_one_run_on_the_burst(
        tmp_path, monkeypatch):
    """The fix must not double-spend the day it reviews.

    Same store, same frozen clock (`enqueue_if_due` returns None on every path by
    design, so the queue and the ledger are the evidence, not the return value). The
    interval watermark is cleared between the sweeps so the second pass is not waved
    off by the 86400-second wait: it runs the whole sweep, re-detects the same burst,
    finds every finding already dispatched, so `derive_diagnosis` returns "" and it
    enqueues nothing. And `dispatch_findings` called directly WITH a question to ask
    still returns None, because its first statement is
    `SELECT queue_id FROM failure_dispatches WHERE day = ?` — one burst buys one run
    however many times the pool polls.
    """
    _, db, queue = early_morning_pass(tmp_path, monkeypatch)
    cfg = {"enabled": True, **fixture_cfg(tmp_path)}

    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))
    first = queue.list_items(source=fl.SOURCE)
    assert len(first) == 1, "the first pass enqueues the day's one investigation"

    # The interval watermark is the POOL's (`workers.db`), not the ledger's, so it is
    # cleared on the queue — which is also the proof that a second sweep, not a
    # skipped one, is what the assertions below are reading.
    queue.wm_set(failure_ledger.NAME, failure_ledger.WATERMARK_LAST_SWEEP, "")
    asyncio.run(failure_ledger.enqueue_if_due(queue, cfg))
    store = fl.connect(db)
    assert fl.dispatch_findings(store, DAY, queue=queue,
                                diagnosis="Establish what changed near the burst.") is None, \
        "the daily cap row, not the interval, is what refuses a second run"
    rows = queue.list_items(source=fl.SOURCE)
    assert len(rows) == 1 and rows[0].id == first[0].id, \
        f"two passes on one day must not spend two runs, got {len(rows)}"
    assert store.execute("SELECT COUNT(*) FROM failure_dispatches").fetchone()[0] == 1
    assert store.execute("SELECT COUNT(*) FROM failure_findings").fetchone()[0] == 1, \
        "re-reviewing the same burst day re-uses the one (signature, kind, " \
        "detected_on) finding rather than appending a second"
    store.close()



# ------------------------------------------------- outcome and re-ask (#4661) --
#
# `dispatched = 1` is written the instant the queue row is inserted and nothing ever
# reads the run back. The live ledger is the proof: finding 3, signature
# `0b7685cb820e`, kind `growth`, `detected_on` 2026-11-18, `dispatched = 1`, `queue_id`
# 24021 — and the run on that queue row, `run_failure-ledger_20261119_014638_9bca13`,
# has status `failed`, while `failure_dispatches` shows that day's single seat as spent.
# Three retained runs and nine days later, that diagnosis was never written and the
# store could not say so. These nodes pin the second stored fact (`run_status`), the one
# re-ask a failed run earns through the source's own pass, and the bound after which no
# later day asks again.

#: Finding 3 of the live store, quoted rather than invented: signature, kind, the day
#: the detector stamped it, occurrences, and the queue row its dispatch produced.
LIVE_FINDING_3 = ("0b7685cb820e", "growth", "2026-11-18", 4, 24021)

#: Two days on from the fixture clock, and the day the re-ask is owed. Measured in the
#: store this section builds: at this pass day `detect_new_onset` answers 0 (the seeded
#: events are two days old against a 48-hour window) and `detect_growth` answers 0 for
#: the review day it looks at — so a pass here has exactly one thing it could be sent
#: for, which is what makes it a retry day rather than a quiet one by accident.
LATER_DAY = fl.day_of(NOW + timedelta(days=2))


def record_ledger_run(queue, queue_id: int, status: str) -> str:
    """A terminal run row for a dispatched queue row, written by the pool's own writer.

    `WorkQueue.record_run` is what the pool calls when a handler returns, so the row the
    outcome pass reads has the shape a real run leaves behind — including the
    `completed_at` that makes it terminal, which besides `queue_id` is the only thing
    the pass filters on. The status is an argument because WHICH one it was is the fact
    `run_status` exists to record.
    """
    run_id = f"run_{fl.SOURCE}_fixture_{queue_id}"
    queue.record_run(run_id, queue_id, fl.SOURCE, status,
                     "2026-11-19T01:46:38+00:00", "2026-11-19T01:49:59+00:00", 201.0,
                     summary=f"stub investigation that ended {status}")
    return run_id


def seed_a_dispatched_investigation(tmp_path, monkeypatch):
    """One finding dispatched into a real queue row, the way production dispatches it.

    Returns `(conn, queue, queue_id)`. `dispatch_findings` writes the row rather than a
    hand-written INSERT, so it carries the flag, the queue id and the investigation
    count a real pass leaves behind. No run is recorded here: each node decides whether
    that run came back `success` or `failed`, which is the half the store was silent
    about. The `paths` patch is what lets the source's own pass reach THIS store.
    """
    conn = fl.connect(tmp_path / "failure_issues.sqlite")
    assert len(seed_fresh_failures(conn)) == 2, "the fixture seeds two families"
    queue = make_queue(tmp_path)
    queue_id = fl.dispatch_findings(
        conn, DAY, queue=queue,
        diagnosis="Establish what changed near the probe alpha onset.")
    assert queue_id is not None, "the fixture must really have spent the day's seat"
    monkeypatch.setattr(paths, "FAILURE_LEDGER_DB", tmp_path / "failure_issues.sqlite")
    return conn, queue, queue_id


def outcome_row(conn, finding_id: int = 1) -> dict:
    """One finding row as the outcome pass leaves it, addressed by column name."""
    return dict(conn.execute(
        "SELECT dispatched, queue_id, run_status, investigations, deferred_reason "
        "FROM failure_findings WHERE id = ?", (finding_id,)).fetchone())


def test_the_outcome_pass_stamps_the_status_of_the_run_the_finding_asked_for(tmp_path,
                                                                            monkeypatch):
    """`dispatched` says a run was asked for; `run_status` says how that run ended.

    Both outcomes in one pass, because the difference between them is the change: one
    queue row whose run returned `success`, one whose returned `failed`, each finding
    stamped from ITS run row. The join is `runs.queue_id`, so the pointer the queue does
    keep is set to a run id that exists in no table — `WorkQueue.claim` writes
    `current_run_id`, and `workers/queue.py` nulls it again when a row comes off an
    attempt, so anything read through it is either stale or missing exactly when a retry
    is what is at stake. The queue rows are parked `cancelled` on the way past, since a
    ledger that waited on queue state would strand its finding at `run_status = NULL`
    forever, and NULL is not retry-eligible.
    """
    conn, queue, asked = seed_a_dispatched_investigation(tmp_path, monkeypatch)
    record_ledger_run(queue, asked, "success")
    # The second queue row stands for one an EARLIER pass dispatched, which the day cap
    # means one store cannot produce twice. The queue row and the run row are both the
    # pool's own writes; only the pairing to a finding id is set by hand, alongside the
    # pointer and the state this pass is required to ignore.
    earlier = queue.enqueue(
        dedup_key=f"{fl.SOURCE}:{LATER_DAY}:earlier-pass", kind=fl.KIND,
        payload={"day": LATER_DAY, "record_ids": [], "signatures": [],
                 "prompt": "Establish what changed.", "diagnosis": "Establish it."},
        source=fl.SOURCE)
    record_ledger_run(queue, earlier, "failed")
    conn.execute(
        "INSERT INTO failure_findings (id, signature, kind, detected_on, occurrences, "
        "dispatched, queue_id, run_status, investigations) "
        "VALUES (99, ?, ?, ?, ?, 1, ?, NULL, 1)",
        (*LIVE_FINDING_3[:4], earlier))
    conn.commit()
    with queue._connect() as qc:
        qc.execute("UPDATE queue SET current_run_id = 'run_that_never_happened', "
                   "state = 'cancelled' WHERE id IN (?, ?)", (asked, earlier))
        qc.commit()
        assert [tuple(r) for r in qc.execute(
            "SELECT state, current_run_id FROM queue WHERE id IN (?, ?)",
            (asked, earlier))] == [("cancelled", "run_that_never_happened")] * 2, \
            "the two fields this join must not read are both set to mislead it"

    out = fl.record_run_outcomes(conn, queue=queue)
    assert out == {"stamped": 2, "failed": 1, "exhausted": 0}, out
    assert outcome_row(conn)["run_status"] == "success", \
        "the finding whose run returned success must read success"
    lost = outcome_row(conn, 99)
    assert lost["run_status"] == "failed", \
        "finding 3's exact shape — dispatched=1 over a failed run — now stored as that"
    assert lost["deferred_reason"] is None, \
        ("one failed investigation is not an exhausted one: the row is owed its re-ask, "
         "and a row already reading 'no more' would close the question twice")
    conn.close()


def an_eight_column_store(path) -> None:
    """Build a ledger exactly as the shipped code would have written it BEFORE #4661.

    The 8-column shape is produced by stripping the two outcome columns and the note
    that explains them out of the shipped DDL, because `CREATE TABLE IF NOT EXISTS`
    skips an existing table WHOLE: a store that already has the columns can never
    witness a migration running, and `fl.connect` adds them before a node could look.
    The row is finding 3 of the live store, values quoted, not invented.
    """
    old_ddl, stripped = re.subn(
        r",\n  -- #4661.*?run_status\s+TEXT,\n  investigations\s+INTEGER[^)]*\n\);",
        "\n);", fl.DDL, count=1, flags=re.S)
    assert stripped == 1, \
        ("the findings DDL no longer holds the two columns, and the note above them, in "
         "the shape stripped here — so the store built below is not the one being named")
    old = sqlite3.connect(path)
    old.executescript(old_ddl)
    old.execute("INSERT INTO failure_issues VALUES (?, 'autonomy', ?, ?, 4, '{}', "
                "'voice worker dropped a turn', 'open')",
                (LIVE_FINDING_3[0], "2026-11-14T10:00:00+00:00",
                 "2026-11-18T20:00:00+00:00"))
    old.execute("INSERT INTO failure_findings (id, signature, kind, detected_on, "
                "occurrences, dispatched, queue_id, deferred_reason) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, 'dispatch-cap: 1/day, carried')",
                (3, *LIVE_FINDING_3))
    old.commit()
    assert [r[1] for r in old.execute("PRAGMA table_info(failure_findings)")] == [
        "id", "signature", "kind", "detected_on", "occurrences", "dispatched",
        "queue_id", "deferred_reason"], \
        "what was built here is not the 8 columns the live store was measured at"
    old.close()


#: The live row, in the column order the migrated store reads it back.
MIGRATED_FINDING_3 = (*LIVE_FINDING_3[:4], 1, LIVE_FINDING_3[4],
                      "dispatch-cap: 1/day, carried")


def test_a_ledger_written_before_the_columns_existed_keeps_its_dispatched_row(tmp_path):
    """The live store is 8 columns and 4 findings, and the sweep reaches it through
    `fl.connect` alone: opening it must add the outcome field without losing the
    dispatched row, inventing a result for it, or renumbering what it already did (#4661).

    Both halves are read, because they are two different claims. Opening the store is
    the route every caller takes and the one that decides whether the next sweep raises
    `no such column`; the report from `migrate_findings_schema` is what lets a caller —
    and this node — SEE the shape change rather than trust that it did.
    """
    opened = tmp_path / "opened-by-the-sweep.db"
    an_eight_column_store(opened)
    conn = fl.connect(opened)
    assert [r[1] for r in conn.execute("PRAGMA table_info(failure_findings)")] == [
        "id", "signature", "kind", "detected_on", "occurrences", "dispatched",
        "queue_id", "deferred_reason", "run_status", "investigations"], \
        "the store the sweep opens is not the migrated shape"
    assert tuple(conn.execute(
        "SELECT signature, kind, detected_on, occurrences, dispatched, queue_id, "
        "deferred_reason, run_status, investigations FROM failure_findings "
        "WHERE id = 3").fetchone()) == (*MIGRATED_FINDING_3, None, 1), \
        ("the dispatched row survived the opening with its own values, plus the two "
         "facts that were never recorded for it")
    assert conn.execute("SELECT COUNT(*) FROM failure_findings").fetchone()[0] == 1, \
        "a migration reshapes a row; it does not duplicate or drop one"
    assert conn.execute("SELECT COUNT(*) FROM failure_issues").fetchone()[0] == 1, \
        "the table the migration does not touch is the table it must not touch"
    conn.close()
    assert fl.connect(opened).execute(
        "SELECT investigations FROM failure_findings WHERE id = 3").fetchone()[0] == 1, \
        "reopening a migrated store must leave the backfilled count where it was"

    reported = tmp_path / "reported.db"
    an_eight_column_store(reported)
    raw = sqlite3.connect(reported)
    assert fl.migrate_findings_schema(raw) == ["run_status", "investigations"], \
        ("the function that `connect` runs must report the two columns it added, or a "
         "caller has only this node's word that the store changed")
    assert tuple(raw.execute(
        "SELECT signature, kind, detected_on, occurrences, dispatched, queue_id, "
        "deferred_reason, run_status, investigations FROM failure_findings "
        "WHERE id = 3").fetchone()) == (*MIGRATED_FINDING_3, None, 1)
    assert fl.migrate_findings_schema(raw) == [], "the second pass must add nothing"
    raw.close()


def test_a_quiet_day_re_asks_the_failed_investigation_through_the_sweep(tmp_path,
                                                                       monkeypatch):
    """The source's own pass, not the library call alone: a failed run and a day with
    nothing new still produce exactly one run, and it spends that day's seat (#4661).

    It has to arrive through `sweep_and_dispatch`, because that is where the diagnosis
    is derived and the cap is spent — a node that called `dispatch_findings` with its
    own diagnosis string would stay green while the scheduled pass still answered
    "nothing to ask", which is the nine-day silence the live store is sitting in.
    """
    conn, queue, asked = seed_a_dispatched_investigation(tmp_path, monkeypatch)
    record_ledger_run(queue, asked, "failed")
    assert fl.record_run_outcomes(conn, queue=queue) == \
        {"stamped": 1, "failed": 1, "exhausted": 0}
    before = len(queue.list_items(source=fl.SOURCE))
    assert before == 1, "the first pass's investigation is still on the queue"
    # The premise, read before the pass runs: the dispatched row carries `failed` and
    # one investigation, and the row the cap carried on day one is still undispatched
    # with `detected_on` of that first day — so the fresh arm cannot reach it here and
    # this pass has one candidate, not two.
    assert [tuple(r) for r in conn.execute(
        "SELECT id, kind, detected_on, dispatched, run_status, investigations "
        "FROM failure_findings ORDER BY id")] == [
        (1, "new_onset", DAY, 1, "failed", 1),
        (2, "growth", DAY, 0, None, 0)], "the retry arm's shape before the pass"

    report = failure_ledger.sweep_and_dispatch(
        queue=queue, conn=conn, day=LATER_DAY, now=NOW + timedelta(days=2),
        live=Path("does-not-exist.jsonl"), archives=[])
    assert report["findings"] == [], "this fixture day is quiet, by measurement above"
    assert report["queue_id"] is not None, \
        "a quiet day is the re-ask's turn — live, the seat has gone unspent 9 days"
    assert report["outcomes"] == {"stamped": 1, "failed": 1, "exhausted": 0}, \
        report["outcomes"]
    rows = queue.list_items(source=fl.SOURCE)
    assert len(rows) == before + 1 == 2, f"exactly one re-ask, got {len(rows)} rows"
    # Addressed by the id the pass reported, not by position: `list_items` is not
    # ordered by age, and reading the wrong row here would read the FIRST pass's
    # diagnosis and call it the re-ask's.
    diagnosis = next(it for it in rows if it.id == report["queue_id"]).payload["diagnosis"]
    assert diagnosis.startswith("Re-ask after a failed investigation."), diagnosis
    assert conn.execute("SELECT finding_ids FROM failure_dispatches WHERE day = ?",
                        (LATER_DAY,)).fetchone()[0] == "[1]", \
        "the re-ask spent the day's seat, so no second pass today may spend it again"
    after = outcome_row(conn)
    assert (after["dispatched"], after["investigations"], after["run_status"]) == \
        (1, 2, None), \
        ("the retry is anchored on the same row — second investigation counted — and the "
         "previous queue row's `failed` must not describe the run that has not started")
    conn.close()


def test_a_day_that_already_spent_its_seat_never_spends_it_on_a_re_ask(tmp_path,
                                                                      monkeypatch):
    """The cap is keyed on the day, not on the kind of candidate: with a
    `failure_dispatches` row already present, a retry-eligible finding waits (#4661).

    Eligibility is re-read AFTER the refusal, then the seat is removed and the same pass
    re-run, so the refusal can only be the cap. Asserting "no queue row" alone would
    also pass if the retry arm had simply stopped matching.
    """
    conn, queue, asked = seed_a_dispatched_investigation(tmp_path, monkeypatch)
    record_ledger_run(queue, asked, "failed")
    fl.record_run_outcomes(conn, queue=queue)
    spent = queue.enqueue(
        dedup_key=f"{fl.SOURCE}:{LATER_DAY}:spent-earlier", kind=fl.KIND,
        payload={"day": LATER_DAY, "record_ids": [], "signatures": [],
                 "prompt": "Establish what changed.", "diagnosis": "Establish it."},
        source=fl.SOURCE)
    conn.execute("INSERT INTO failure_dispatches (day, queue_id, finding_ids) "
                 "VALUES (?, ?, '[7]')", (LATER_DAY, spent))
    conn.commit()
    before = len(queue.list_items(source=fl.SOURCE))

    report = failure_ledger.sweep_and_dispatch(
        queue=queue, conn=conn, day=LATER_DAY, now=NOW + timedelta(days=2),
        live=Path("does-not-exist.jsonl"), archives=[])
    assert report["queue_id"] is None, "the seat is gone; a re-ask cannot buy another"
    assert len(queue.list_items(source=fl.SOURCE)) == before, \
        "a refusal must not leave a row sitting in the queue"
    refused = outcome_row(conn)
    assert (refused["run_status"], refused["investigations"]) == ("failed", 1), refused
    assert [int(r[0]) for r in fl.candidate_findings(conn, LATER_DAY)] == [1], \
        ("still the one retry-eligible finding, so the refusal above is evidence about "
         "the cap; had this been empty it would only be evidence about the selector")

    conn.execute("DELETE FROM failure_dispatches WHERE day = ?", (LATER_DAY,))
    conn.commit()
    again = failure_ledger.sweep_and_dispatch(
        queue=queue, conn=conn, day=LATER_DAY, now=NOW + timedelta(days=2),
        live=Path("does-not-exist.jsonl"), archives=[])
    assert again["queue_id"] is not None, \
        "with a seat free the same state dispatches: the wait was the cap and nothing else"
    conn.close()


def test_a_retry_that_also_failed_is_never_offered_again_and_says_so(tmp_path,
                                                                    monkeypatch):
    """Two investigations per finding, then the door closes and the row says why (#4661).

    Two later days are swept rather than one: the bound is on ANY later pass, and a
    selector that merely forgot for a day would pass a single-day node.
    """
    conn, queue, asked = seed_a_dispatched_investigation(tmp_path, monkeypatch)
    record_ledger_run(queue, asked, "failed")
    fl.record_run_outcomes(conn, queue=queue)
    reask = failure_ledger.sweep_and_dispatch(
        queue=queue, conn=conn, day=LATER_DAY, now=NOW + timedelta(days=2),
        live=Path("does-not-exist.jsonl"), archives=[])
    assert reask["queue_id"] is not None, "the fixture owes one re-ask before this point"
    record_ledger_run(queue, reask["queue_id"], "failed")
    assert fl.record_run_outcomes(conn, queue=queue)["exhausted"] == 1, \
        "the pass that sees the retry's failed run is the pass that closes the finding"

    for offset in (3, 4):
        day = fl.day_of(NOW + timedelta(days=offset))
        report = failure_ledger.sweep_and_dispatch(
            queue=queue, conn=conn, day=day, now=NOW + timedelta(days=offset),
            live=Path("does-not-exist.jsonl"), archives=[])
        assert report["queue_id"] is None, f"a third investigation was offered on {day}"
    assert len(queue.list_items(source=fl.SOURCE)) == 2, \
        "the first pass, the one re-ask, and nothing after them"
    row = outcome_row(conn)
    assert (row["dispatched"], row["run_status"], row["investigations"]) == \
        (1, "failed", 2), row
    reason = str(row["deferred_reason"])
    assert reason.startswith("retry-exhausted: 2 investigation(s), the last ended failed"), \
        reason
    assert f"MAX_INVESTIGATIONS={fl.MAX_INVESTIGATIONS}" in reason, reason
    assert fl.candidate_findings(conn, LATER_DAY) == [], \
        "neither arm of the selector may offer an exhausted finding"
    conn.close()
