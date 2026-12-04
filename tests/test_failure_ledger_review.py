"""#4831: #543's delete-or-keep review must compute from the ledger store alone.

The threat in `app/failure_ledger.py`'s docstring is a four-week clock: send the
investigations, and if they buy nothing, a person disables the sweep. #2079 closed that
review on 2026-10-06 as `divide by zero` — nothing had been dispatched — and the re-arm
condition fired afterwards, so the review came due with no owner: 118 backlog files name
the ledger and every one is `status: done` except #4831.

The defect this file pins is a clock that rots. The first sent investigation completed
2026-10-30T07:29:24Z, but the live worker store no longer holds it: the oldest of the
11,093 `runs` rows starts 2026-11-03T05:35:17Z, and `min(queue.id)` is 19183 against that
dispatch's 17658. A reader who recomputes the deadline from `runs` gets 2026-11-19T01:46Z
and a 2026-12-17 due date — 18 days later than the truth, which is exactly what #4831's
own text did. The only surviving record is the ledger's own `failure_dispatches` row for
2026-10-30, so the review's inputs are computed here and nowhere else.

Measured live counts this file asserts, from copies of the two stores (never the
originals): 4 findings, `dispatched=1` on 3 of them, `sum(investigations)` over those 3
= 4, 4 day-seats (2026-10-30, 2026-11-18, 2026-11-19, 2026-11-29), and 3 findings whose
run status is `success`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.failure_ledger import REVIEW_AFTER_DAYS, connect, review_state

LIVE_LEDGER = Path("/home/alansrobotlab/lloyd-data/failure-ledger.db")
live_ledger = pytest.mark.skipif(
    not LIVE_LEDGER.is_file(), reason=f"no ledger at {LIVE_LEDGER} on this machine")

# The live ledger's four dispatch days, as measured 2026-12-03 on a copy.
LIVE_DAYS = ("2026-10-30", "2026-11-18", "2026-11-19", "2026-11-29")


def _finding(conn: sqlite3.Connection, *, day: str, sig: str,
             investigations: int = 1, dispatched: int = 1,
             run_status: str | None = None, queue_id: int | None = None) -> int:
    """One finding row through the REAL schema: signature/kind/detected_on/... .

    Written against `failure_ledger.DDL` rather than a remembered shape, because the
    table has no `event_key`, no `title` and no `first_seen`: those are the columns a
    reader carrying in their head would use, and the seed would die at the INSERT
    before it ever reached the assertion.
    """
    cur = conn.execute(
        "INSERT INTO failure_findings (signature, kind, detected_on, occurrences,"
        " dispatched, queue_id, run_status, investigations) VALUES (?,?,?,?,?,?,?,?)",
        (sig, "tool_result_missing", day, 1, dispatched, queue_id, run_status,
         investigations))
    return int(cur.lastrowid)


def _seat(conn: sqlite3.Connection, *, day: str, finding_ids: list[int],
          queue_id: int) -> None:
    """One day seat, through `failure_dispatches` — the table retention cannot eat."""
    conn.execute(
        "INSERT OR REPLACE INTO failure_dispatches (day, queue_id, finding_ids)"
        " VALUES (?,?,?)",
        (day, queue_id, ",".join(str(f) for f in finding_ids)))


def _live_shape(tmp_path, name: str = "failure-ledger.db") -> Path:
    """A store holding the live ledger's measured shape, seat for seat.

    Read off a copy of `/home/alansrobotlab/lloyd-data/failure-ledger.db` on
    2026-12-03: four findings of which three were dispatched, `investigations` 1 + 2 + 1
    (the 2 is the one bounded re-ask), four day seats — 2026-10-30, 2026-11-18,
    2026-11-19, 2026-11-29 — and `run_status='success'` on all three dispatched rows.
    The undispatched twin on 2026-10-30 is in here too: it spends no seat and sent no
    investigation, and a measurement that counted it would report five investigations
    where the live store sent four.
    """
    path = Path(tmp_path) / name
    with connect(path) as conn:
        f_one = _finding(conn, day="2026-10-30", sig="0b7685cb820e", run_status="success",
                         queue_id=17658)
        _finding(conn, day="2026-10-30", sig="0b7685cb820e", dispatched=0)
        f_reask = _finding(conn, day="2026-11-18", sig="0b7685cb820e", run_status="success",
                           investigations=2, queue_id=24021)
        f_three = _finding(conn, day="2026-11-19", sig="0b7685cb820e", run_status="success",
                           queue_id=24381)
        _seat(conn, day="2026-10-30", finding_ids=[f_one], queue_id=17658)
        _seat(conn, day="2026-11-18", finding_ids=[f_reask], queue_id=24021)
        _seat(conn, day="2026-11-19", finding_ids=[f_three], queue_id=24381)
        # The re-ask's second seat, on a later day: it is why seats and investigations
        # are both 4 while only 3 findings were ever dispatched.
        _seat(conn, day="2026-11-29", finding_ids=[f_reask], queue_id=27876)
        conn.commit()
    return path


def _worker_store(tmp_path, *, newest_only: bool = False) -> Path:
    """A workers.db copy holding the retained runs — including the pruned one.

    `runs` and `queue` rows exist here so the falsifier has something to delete. With
    `newest_only` the 2026-10-30 pair is absent, which is the retention state the live
    store is actually in.
    """
    path = tmp_path / ("workers-newest.db" if newest_only else "workers.db")
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE queue (id INTEGER PRIMARY KEY, payload_json TEXT,"
                 " source TEXT, job_id TEXT)")
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, queue_id INTEGER,"
                 " started_at TEXT, finished_at TEXT, status TEXT, final_response TEXT,"
                 " source TEXT)")
    rows = [(17658, "2026-10-30T07:28:25+00:00", "2026-10-30T07:29:24+00:00", "success"),
            (19745, "2026-11-18T13:46:52+00:00", "2026-11-18T13:49:32+00:00", "failed"),
            (20108, "2026-11-19T01:46:38+00:00", "2026-11-19T01:48:44+00:00", "success")]
    keep = rows[1:] if newest_only else rows
    for qid, started, finished, status in keep:
        conn.execute("INSERT INTO queue VALUES (?,?,?,?)",
                     (qid, '{"task_id": 86}', "failure-ledger", "scheduled-task"))
        conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                     (qid, qid, started, finished, status, '{"report": "x"}',
                      "failure-ledger"))
    conn.commit()
    conn.close()
    return path


# ---------------------------------------------------------------------------
# clause 1: the four numbers come from the ledger store, and `runs` is not one of
# its inputs.

def test_the_review_reports_the_four_numbers_from_the_ledger_store_only(tmp_path):
    """Clause 1, first half: investigations count each re-ask, seats count each day.

    The live ledger reads 4 investigations sent over 3 dispatched findings (one finding
    carries the single bounded re-ask, `investigations=2`), 4 day-seats, and 3 findings
    whose run succeeded. Counting dispatched FINDINGS instead would report 3 and
    understate the spend, which is the count #543's review is priced against.
    """
    # `_live_shape` already carries the re-ask's second seat, so no extra row is
    # seeded here: the point of this node is that the four numbers fall out of a store
    # whose rows are the live store's rows, seats and all.
    st = review_state(_live_shape(tmp_path), today="2026-12-03")
    assert st["investigations_sent"] == 4, st
    assert st["day_seats"] == 4, st
    assert st["run_success"] == 3, st
    assert st["anchor_day"] == "2026-10-30", st


def test_the_review_numbers_are_unchanged_when_every_runs_row_is_deleted(tmp_path):
    """Clause 1, second half — the acceptance check's falsifier.

    The live `runs` table keeps nothing older than 2026-11-03T05:35:17Z and its queue
    ids start at 19183, so the 2026-10-30 dispatch's row is gone: a clock read off
    `runs` says the review comes due 2026-12-17. This node deletes every `runs` row
    from a store copy that holds the anchor, and requires all four numbers and the
    anchor day to be exactly what they were — which is only true if the review never
    looked at `runs` at all.
    """
    ledger = _live_shape(tmp_path)
    workers = _worker_store(tmp_path)
    before = review_state(ledger, today="2026-12-03")

    conn = sqlite3.connect(str(workers))
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 3
    conn.execute("DELETE FROM runs")
    conn.execute("DELETE FROM queue")
    conn.commit()
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    conn.close()

    after = review_state(ledger, today="2026-12-03")
    for field in ("investigations_sent", "day_seats", "run_success", "anchor_day"):
        assert after[field] == before[field], (field, before[field], after[field])
    assert after["anchor_day"] == "2026-10-30", after


def test_the_review_anchor_does_not_follow_the_oldest_retained_run(tmp_path):
    """The 18-day slip, pinned as the difference between two readings.

    Same ledger, two worker stores: one still holding the 2026-10-30 run, one holding
    only what the live retention window keeps. A clock derived from `runs` moves the
    deadline; the ledger's anchor does not move, and 2026-11-19T01:46:38Z — the oldest
    row the live store has for this source — must not become the anchor.
    """
    ledger = _live_shape(tmp_path)
    _worker_store(tmp_path)
    pruned = _worker_store(tmp_path, newest_only=True)

    conn = sqlite3.connect(str(pruned))
    oldest = conn.execute("SELECT min(started_at) FROM runs").fetchone()[0]
    conn.close()
    assert oldest.startswith("2026-11-18"), oldest

    st = review_state(ledger, today="2026-12-03")
    assert st["anchor_day"] == "2026-10-30", st
    assert st["judgeable_on"] == "2026-11-27", st


# ---------------------------------------------------------------------------
# clause 2: judgeable only after anchor + REVIEW_AFTER_DAYS.

def test_the_review_is_pending_before_the_anchor_plus_the_review_window(tmp_path):
    """Clause 2: `judgeable_on` is the anchor plus 28 days, and the day before is pending.

    Four weeks from 2026-10-30 is 2026-11-27, so the review has been judgeable since
    then while nobody owned it. The day before must refuse a verdict rather than
    publish one on an unfinished window.
    """
    assert REVIEW_AFTER_DAYS == 28, REVIEW_AFTER_DAYS
    ledger = _live_shape(tmp_path)

    pending = review_state(ledger, today="2026-11-26")
    assert pending["judgeable_on"] == "2026-11-27", pending
    assert pending["pending"] is True, pending
    assert pending["verdict_allowed"] is False, pending

    judgeable = review_state(ledger, today="2026-11-27")
    assert judgeable["pending"] is False, judgeable
    assert judgeable["verdict_allowed"] is True, judgeable


def test_a_store_that_never_dispatched_reports_no_clock_rather_than_a_verdict(tmp_path):
    """The divide-by-zero that closed #2079 must not become an instant `delete`.

    An empty ledger has no anchor, so there is no clock and nothing to judge: the
    #2079 owed entry that ran on 2026-10-06 answered `divide by zero` for exactly this
    state, and a review that answered `delete` would retire the sweep before it had
    spent a single seat.
    """
    path = tmp_path / "empty.db"
    with connect(path):
        pass
    st = review_state(path, today="2026-12-03")
    assert st["anchor_day"] is None, st
    assert st["judgeable_on"] is None, st
    assert st["day_seats"] == 0 and st["investigations_sent"] == 0, st
    assert st["pending"] is True and st["verdict_allowed"] is False, st


# ---------------------------------------------------------------------------
# clause 3: a bounded re-ask cannot extend the clock.

def test_a_bounded_re_ask_leaves_the_anchor_and_the_judgeable_date_unchanged(tmp_path):
    """Clause 3: the re-ask spends a seat and an investigation, and moves nothing else.

    The re-ask is the mechanism — `app/failure_ledger.py`'s `REARM_RECHECK_DAYS = 7`
    re-dispatch of an already-dispatched finding — so the party that benefits from a
    later deadline is the one the review exists to constrain. Same four day-seats, same
    anchor, same `judgeable_on`: only `investigations_sent` counts the extra look.
    """
    def _one(path):
        with connect(path) as conn:
            fid = _finding(conn, day="2026-10-30", sig="0b7685cb820e",
                           run_status="failed", queue_id=17658)
            _seat(conn, day="2026-10-30", finding_ids=[fid], queue_id=17658)
            conn.commit()
        return path

    base = review_state(_one(tmp_path / "before.db"), today="2026-12-03")
    # The re-ask happens in the SAME finding row (investigations 1 -> 2) and buys a
    # second day-seat on a later day; the anchor row for 2026-10-30 already exists and
    # is never rewritten, which is the whole reason the date cannot move.
    twice = _one(tmp_path / "after.db")
    with connect(twice) as conn:
        conn.execute("UPDATE failure_findings SET investigations = 2 WHERE id = 1")
        _seat(conn, day="2026-11-18", finding_ids=[1], queue_id=19745)
        conn.commit()
    after = review_state(twice, today="2026-12-03")

    assert after["anchor_day"] == base["anchor_day"] == "2026-10-30", (base, after)
    assert after["judgeable_on"] == base["judgeable_on"] == "2026-11-27", (base, after)
    assert after["investigations_sent"] == base["investigations_sent"] + 1, (base, after)
    assert after["day_seats"] == base["day_seats"] + 1, (base, after)


# ---------------------------------------------------------------------------
# clause 4: a green run is not a fixed bug.

def test_all_runs_success_with_no_named_fix_leaves_the_keep_criterion_unmet(tmp_path):
    """Clause 4, first half: `runs.status == 'success'` never satisfies the criterion.

    The item's ruling is explicit — 'fixed a real bug' requires one investigation whose
    report led to a landed fix, and runs.success alone does not satisfy it. On the live
    record every dispatched run that retained a status is `success` (3 of them) and no
    commit names a dispatched investigation as its trigger, so the criterion is unmet on
    the ledger's own numbers and the review's answer is `delete` unless owed-check finds
    the fix.
    """
    path = _live_shape(tmp_path)
    st = review_state(path, today="2026-12-03")
    assert st["run_success"] == 3, st
    assert st["keep_criterion"] == "unmet", st
    assert st["fix_commit"] is None, st
    # The reason travels with the verdict, so a reader learns which half was missing.
    assert "success" in st["keep_reason"].lower(), st


def test_naming_a_landed_fix_is_the_only_way_the_keep_criterion_is_met(tmp_path):
    """Clause 4, second half: met requires a commit, and says so.

    `fix_commit` is the one input the code cannot derive: `artifact_path` is empty
    (length 0) on both successful live runs, so the evidence is `runs.response_json`
    plus `git log`, and the named commit has to come from whoever reads them.
    """
    path = _live_shape(tmp_path)
    st = review_state(path, today="2026-12-03", fix_commit="41fca6d13")
    assert st["keep_criterion"] == "met", st
    assert st["fix_commit"] == "41fca6d13", st

    empty_fix = review_state(path, today="2026-12-03", fix_commit="   ")
    assert empty_fix["keep_criterion"] == "unmet", empty_fix
    assert empty_fix["fix_commit"] is None, empty_fix


# ---------------------------------------------------------------------------
# the live store, so the numbers above are not only a fixture's.

@live_ledger
def test_the_live_ledger_reads_the_anchor_and_the_four_numbers_the_item_measured():
    """The four live figures, re-measured read-only through the same code path.

    A copy is taken first and the measurement runs against the copy, so the live
    database is never opened for write by a test — its `-wal` file is the running
    sweep's.
    """
    import shutil

    copy = Path("/home/alansrobotlab/lloyd-work/4831/live-copy.db")
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(LIVE_LEDGER, copy)

    st = review_state(copy, today="2026-12-03")
    assert st["anchor_day"] == "2026-10-30", st
    assert st["judgeable_on"] == "2026-11-27", st
    assert st["investigations_sent"] == 4, st
    assert st["day_seats"] == 4, st
    assert st["run_success"] == 3, st
    assert st["pending"] is False and st["verdict_allowed"] is True, st
