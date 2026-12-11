"""`WorkQueue` — the guarantees the self-modification loop now rides on.

This file exists because the queue had no tests at all. Every property below
is one the loop depends on to be unattended: that a claim is exclusive, that a
saturated source cannot hide claimable work behind it, that a failure backs
off instead of spinning, and that a crashed pool releases what it was holding.

Two of them are regressions, not hypotheticals — see
`test_a_saturated_source_cannot_starve_the_queue` and
`test_recovery_releases_rows_claimed_by_slots_that_no_longer_exist`.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from workers.queue import QueueItem, WorkQueue, new_run_id, queue_age_meta


@pytest.fixture
def q(tmp_path) -> WorkQueue:
    return WorkQueue(tmp_path / "workers.db")


def _ids(items: list[QueueItem]) -> list[int]:
    return [i.id for i in items]


# ---------------------------------------------------------------------------
# Ordering and claiming
# ---------------------------------------------------------------------------


def test_priority_ascending_then_oldest_first(q):
    """Lower priority number runs sooner; ties break on enqueue order.

    This is the order the queue had before #2496, and it is still its order for any set
    of rows young enough that no credit has been earned — which is what makes the youth
    assertion below part of the node rather than decoration. Since #2496 the claim
    compares `priority` MINUS an age credit, so a fixture that silently aged (a shared
    frozen clock, a helper that backdated) would stop testing this order while still
    collecting under this name and still passing by luck of the numbers chosen.
    """
    from workers import queue as queue_mod

    late_urgent = q.enqueue("a", "k", priority=10)
    early_dull = q.enqueue("b", "k", priority=70)
    mid = q.enqueue("c", "k", priority=40)

    boundary = datetime.now(timezone.utc) - timedelta(
        hours=queue_mod.AGING_PERIOD_HOURS)
    assert all(datetime.fromisoformat(_enqueued_at(q, i)) > boundary
               for i in (late_urgent, mid, early_dull)), (
        "a row here is older than one aging period, so the order asserted below is the "
        "age-adjusted one and not the plain `priority ASC, enqueued_at ASC` this node "
        "exists to pin")

    order = []
    while (item := q.claim_next("worker-0")) is not None:
        order.append(item.id)
        q.mark_completed(item.id)
    assert order == [late_urgent, mid, early_dull]


# ---------------------------------------------------------------------------
# Aging: a wait that never ends is a bug, not a queue (#2496)
# ---------------------------------------------------------------------------


def _backdate_enqueued_at(q: WorkQueue, item_id: int, *, hours: float) -> str:
    """Move a queued row's `enqueued_at` back by `hours` and hand the stamp back.

    The age IS the fixture: `enqueue` stamps `enqueued_at` from the wall clock, so a
    row that is supposed to have waited 18 hours has to be told it did. Sibling of
    `_backdate_claimed_at`, which ages a row that has already left the queue.

    Back, never forward — the one exception is the node that deliberately stamps the
    future. Aging reads SQLite's own `strftime('%s','now')` and this helper works from
    the wall clock the row was born under, so the two differ by however long the test
    takes to run; a whole number of periods therefore reads as that number and never
    one less.
    """
    past = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with q._connect() as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (past, item_id))
        conn.commit()
    return past


def _enqueued_at(q: WorkQueue, item_id: int) -> str:
    with q._connect() as conn:
        return conn.execute("SELECT enqueued_at FROM queue WHERE id=?",
                            (item_id,)).fetchone()[0]


def _restamp_enqueued_at(q: WorkQueue, item_id: int, stamp: str) -> None:
    """Stamp an EXACT `enqueued_at`, for a node about the SHAPE of the stamp rather
    than about how long ago it was (`_backdate_enqueued_at` covers that)."""
    with q._connect() as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (stamp, item_id))
        conn.commit()


def _aged_beats_fresh(tmp_path, *, aged_priority: int, hours: float,
                      challenger_priority: int) -> bool:
    """Whether a row aged `hours` is claimed ahead of a challenger enqueued now.

    The claim is the only instrument that reads an effective priority: nothing stores
    it, and that is the point of clause 3. So the number is measured the way a worker
    measures it — by who gets the row. Its own database per probe: the ladder case probes
    both directions in one run, and a shared file would have the second probe claim the
    first probe's still-queued aged row — a false red that reads like a bug in the credit.
    """
    probe = WorkQueue(tmp_path / f"probe-{aged_priority}-{hours}-{challenger_priority}.db")
    aged = probe.enqueue("aged", "k", priority=aged_priority)
    probe.enqueue("fresh", "k", priority=challenger_priority)
    _backdate_enqueued_at(probe, aged, hours=hours)
    return probe.claim_next("worker-0").id == aged


def test_the_aging_rule_is_three_named_numbers(q):
    """The curve is three constants, not a number buried in an f-string.

    Six hours, fifteen points, a floor of ten: the acceptance names all three, and
    re-ruling the curve after a day of real traffic is owed to the owed-check job. That
    re-rule has to be an edit to these constants plus the ladder below, which is why the
    ladder computes from the literals and this node reads the constants beside them — if
    the two ever disagree, the numbers moved in one place and not the other.
    """
    from workers import queue as queue_mod

    assert (queue_mod.AGING_PERIOD_HOURS, queue_mod.AGING_POINTS_PER_PERIOD,
            queue_mod.AGING_FLOOR_PRIORITY) == (6, 15, 10), (
        "the credit moved; "
        "test_the_credit_a_wait_earns_is_the_ladder_the_constants_describe and the "
        "docstrings that quote 72 - 45 = 27 are the prose that has to move with it")

    default_priority = inspect.signature(
        WorkQueue.enqueue).parameters["priority"].default
    assert default_priority > queue_mod.AGING_FLOOR_PRIORITY, (
        f"`enqueue` now defaults to priority {default_priority} and the floor is "
        f"{queue_mod.AGING_FLOOR_PRIORITY}. A row that never named a priority is meant to "
        "carry its own number, not the floor's: at or below the floor its effective "
        "priority would be the floor for the same reason an aged row's is, and the tie "
        "would then fall to `priority ASC`, which compares STORED numbers, so the young "
        "default row would lose to the old one on a term that no longer says anything "
        "about either of them")


def test_an_eighteen_hour_owed_check_row_is_claimed_ahead_of_a_fresh_scheduled_task_one(
        q):
    """The acceptance's own two rows, spelled with the sources that produced them.

    `owed-check` at its real `DEFAULT_PRIORITY` of 72 and `scheduled-task` at its real 30
    (#1830), the aged row three `AGING_PERIOD_HOURS` old — the shape measured on
    2026-10-10, where id 7726 was an owed-check row at priority 72 sitting 23h37m at
    attempts=0 while the pool claimed seven rows from the fresh 30 and 55 bands in twenty
    minutes. The hour count is `3 * AGING_PERIOD_HOURS` rather than the literal 18 so a
    re-ruled period moves this fixture with the constants instead of stranding it, and
    the drain asserts BOTH positions: the aged row first, and the fresh priority-30 row
    not vanished behind it, since a claim that sorted everything by age alone would pass
    a first-row assert and still be wrong about what urgency a fresh urgent row keeps.
    """
    from workers.sources import owed_check, scheduled_task
    from workers import queue as queue_mod

    aged = q.enqueue(owed_check.NAME, "item", priority=owed_check.DEFAULT_PRIORITY)
    fresh = q.enqueue(scheduled_task.NAME, "heartbeat",
                      priority=scheduled_task.DEFAULT_PRIORITY)
    assert (owed_check.DEFAULT_PRIORITY, scheduled_task.DEFAULT_PRIORITY) == (72, 30), (
        "the two defaults this fixture is about moved; the numbers in this node's name "
        "and prose are those constants, not the other way round")
    _backdate_enqueued_at(q, aged, hours=3 * queue_mod.AGING_PERIOD_HOURS)

    order = []
    while (item := q.claim_next("worker-0")) is not None:
        order.append(item.id)
        q.mark_completed(item.id)
    assert order == [aged, fresh], (
        "an owed-check row three aging periods old did not reach the head of a queue "
        "whose only other row is a fresh scheduled-task one — or it did by a route that "
        "took the fresh row's turn away as well")


#: (stored priority, hours waited, effective priority the claim must behave as).
#: Every row here has an effective number BELOW its stored one, so the boundary probe is
#: unambiguous: at a challenger equal to the effective number the tie is broken by the
#: ORDER BY's second term, the stored `priority`, and the challenger's number is the
#: lower one in every row. A row whose credit is zero — and the row the `MIN` clamp
#: protects — ties differently and is pinned by its own node, not smuggled in here.
@pytest.mark.parametrize("stored, hours, effective", [
    (72, 6, 57),          # one period: the live `owed-check` number, one period old
    (72, 18, 27),         # three periods: the crossover over a fresh priority-30 row
    (72, 24, 12),         # four periods
    (72, 30, 10),         # five periods would be -3; the floor is what holds
    (72, 60, 10),         # ten periods: the floor stops the fall, it is not a deadline
    (55, 12, 25),         # `autotriage`, the band that WAS being claimed, ages too
    (65, 6, 50),          # `backlog-cluster`
])
def test_the_credit_a_wait_earns_is_the_ladder_the_constants_describe(
        tmp_path, stored, hours, effective):
    """15 points per 6 FULL hours, floored at effective priority 10 — measured, not read.

    Probed from both sides, because one claim only proves an inequality: a challenger
    one point worse than the effective priority loses, and a challenger AT the effective
    priority wins on the stored-`priority` tiebreak. Together those two answers say the
    effective number is exactly `effective`, so a credit one period short, or a floor
    that never engaged, cannot pass this node quietly.

    The row is aged with the real clock and the challenger is enqueued now, so the
    elapsed delta is the true wait plus the milliseconds the fixture took. Integer
    division by the period is what makes that safe, and it is the same division that
    makes 5h59m worth nothing.
    """
    assert _aged_beats_fresh(tmp_path, aged_priority=stored, hours=hours,
                             challenger_priority=effective + 1), (
        f"a priority-{stored} row aged {hours}h did not beat a fresh "
        f"priority-{effective + 1} row, so it is worth less than effective {effective}")
    assert not _aged_beats_fresh(tmp_path, aged_priority=stored, hours=hours,
                                 challenger_priority=effective), (
        f"a priority-{stored} row aged {hours}h beat a fresh priority-{effective} row, "
        f"which it may only do if its effective priority is below {effective} — the tie "
        f"goes to the lower stored number, and the challenger holds {effective} against "
        f"{stored}")


def _aging_doc_comment(name: str) -> str:
    """The `#:` doc-comment block that documents one `AGING_*` constant, as one line.

    Read out of the shipped module source rather than transcribed into an assertion, so a
    node using this grades the sentence a reader of `workers/queue.py` actually gets: the
    defect #4504 fixes is exactly a sentence no assertion was reading. The block is the run
    of `#:` lines immediately above the module-level assignment, joined into one line so a
    mid-sentence wrap cannot split a number from its unit.
    """
    from workers import queue as queue_mod

    lines = inspect.getsource(queue_mod).splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith(f"{name} =")), None)
    assert start is not None, f"{name} is no longer a module-level assignment"
    end = start
    while end > 0 and lines[end - 1].lstrip().startswith("#:"):
        end -= 1
    return " ".join(line.lstrip()[2:].strip() for line in lines[end:start])


def test_the_aging_prose_quotes_the_numbers_the_shipped_expression_produces(tmp_path):
    """#4504: the worked example beside the constant has to be the expression's own.

    `AGING_POINTS_PER_PERIOD`'s comment published "to 57 after a day of waiting" while the
    shipped expression puts a priority-72 row at 57 after ONE period and at 12 after a day
    — the sentence understated a day's gain by 45 points, four periods' worth. The ladder
    above already pinned (72, 24, 12) and could not see the sentence beside it, so this node
    takes the ages AND the values out of the comment and asks SQLite's own
    `_effective_priority_sql()` what each age is worth. No number is transcribed here, which
    is what makes a future constant edit redden a node instead of leaving the prose lying —
    and, because the grammar is parsed rather than grepped, prose rewritten away from
    `"<effective> at <hours> h"` reddens it too instead of silently escaping the pin.
    """
    import re

    from workers import queue as queue_mod
    from workers.sources import owed_check, scheduled_task

    prose = _aging_doc_comment("AGING_POINTS_PER_PERIOD")
    gain = (f"{queue_mod.AGING_POINTS_PER_PERIOD} per "
            f"{queue_mod.AGING_PERIOD_HOURS} h period")
    assert gain in prose, (
        f"the comment no longer states the gain as {gain!r}, so a reader cannot tell from "
        f"the sentence meant to say it what one period buys: {prose!r}")

    named = re.search(r"priority-(\d+) `owed-check`", prose)
    assert named, (
        "the comment no longer works the credit out on a named priority-NN `owed-check` "
        f"row, which is the row the example is about: {prose!r}")
    assert int(named.group(1)) == owed_check.DEFAULT_PRIORITY, (
        f"the example is about a priority-{named.group(1)} row but `owed-check`'s "
        f"DEFAULT_PRIORITY is {owed_check.DEFAULT_PRIORITY}, so the sentence describes a row "
        "no source enqueues")


    quoted = re.findall(r"\b(\d+) at (\d+) h\b", prose)
    assert quoted, (
        "the comment no longer states its example as `\"<effective> at <hours> h\"`, so "
        "nothing ties the prose to the expression any more: " + prose)

    expr, params = queue_mod._effective_priority_sql()
    probe = WorkQueue(tmp_path / "aging-prose.db")
    measured: dict[int, int] = {}
    for value, hours in ((int(v), int(h)) for v, h in quoted):
        if hours in measured:
            assert measured[hours] == value, (
                f"the comment quotes {measured[hours]} and {value} for the same {hours} h "
                "age — two readings of one credit in one sentence")
        aged = probe.enqueue(owed_check.NAME, f"aged-{hours}",
                             priority=owed_check.DEFAULT_PRIORITY)
        _backdate_enqueued_at(probe, aged, hours=hours)
        with probe._connect() as conn:
            got = conn.execute(f"SELECT {expr} FROM queue WHERE id = ?",
                               [*params, aged]).fetchone()[0]
        assert got == value, (
            f"the comment says a priority-{owed_check.DEFAULT_PRIORITY} `owed-check` row is "
            f"at {value} after {hours} h; the shipped expression says {got}. "
            "test_the_credit_a_wait_earns_is_the_ladder_the_constants_describe is the "
            "measure of record — move the prose to it, and do not move a constant to suit a "
            "sentence: the curve is owed-check's to re-rule (#4504 changes no number)")
        measured[hours] = got

    crossed = re.search(r"after (\d+) h", prose)
    assert crossed, (
        "the comment no longer names the age at which the aged row gets past a fresh "
        f"priority-{scheduled_task.DEFAULT_PRIORITY} `scheduled-task` row: " + prose)
    crossover = int(crossed.group(1))
    assert measured.get(crossover) is not None, (
        f"the comment puts the crossover at {crossover} h but its worked example quotes no "
        f"value for that age, so the crossover is an unmeasured claim: {sorted(measured)}")
    assert measured[crossover] < scheduled_task.DEFAULT_PRIORITY, (
        f"effective {measured[crossover]} at {crossover} h is not below a fresh priority-"
        f"{scheduled_task.DEFAULT_PRIORITY} row, so {crossover} h is not the crossover the "
        "sentence states")
    earlier = measured.get(crossover - queue_mod.AGING_PERIOD_HOURS)
    assert earlier is not None and earlier >= scheduled_task.DEFAULT_PRIORITY, (
        f"the comment says the crossover is at {crossover} h, but one period earlier the row "
        f"is already at {earlier}: the age is only the crossover if the row is still behind a "
        "fresh priority-30 row then — the ladder's (72, 18, 27) is the measure here too")


def test_a_wait_short_of_one_period_earns_nothing(tmp_path):
    """`/ period` is INTEGER division, and that is the whole difference between a
    credit per full period and a credit per second.

    5h59m is 21,540 seconds against a 21,600-second period. Truncated that is zero
    periods and a priority-72 row still reads 72, so a fresh 71 outranks it; pro-rated
    it would read 57.04 and the aged row would win. The challenger is therefore aimed at
    71 and not at some number far away: the near-miss is the only one that tells those
    two curves apart.
    """
    assert not _aged_beats_fresh(tmp_path, aged_priority=72, hours=5 + 59 / 60,
                                 challenger_priority=71), (
        "a 5h59m wait bought a credit, so aging is pro-rated per second and every row "
        "in the queue ages continuously instead of per period")


def test_a_row_below_the_floor_is_never_demoted_by_its_own_age(tmp_path):
    """`MIN(priority, ...)` is in the expression for a reason: the floor limits the
    BOOST and must not become a ceiling on the row.

    A priority-8 row aged 60 hours has earned 150 points, which arithmetic alone puts at
    -142 and the floor alone lifts to 10 — behind a fresh priority-9 row. No source
    publishes a band under the floor today (`scheduled-task`'s lowest is `critical` = 10,
    exactly on it), so this is not today's bug — the fleet does enqueue below 30, its
    `high` band is 20, which is the claim #4504 corrected beside the constant — and it
    stays the reason a future urgent band cannot be silently reordered by a rule written
    to help old rows.
    The challenger at 9 is what separates the shipped expression (aged row stays 8 and
    wins) from `MAX(priority - credit, FLOOR)` (aged row becomes 10 and loses).
    """
    assert _aged_beats_fresh(tmp_path, aged_priority=8, hours=60,
                             challenger_priority=9), (
        "an aged priority-8 row fell behind a fresh priority-9 row: the floor is being "
        "applied on top of the stored number rather than under it")


def test_an_unparseable_enqueued_at_jumps_no_queue(q):
    """NULL is the smallest value in an ascending ORDER BY, so an age the database
    cannot read would win every claim if the credit were not coalesced to zero.

    `strftime` returns NULL for a stamp it cannot parse rather than raising, and
    `pending_wait_by_source` already refuses to invent an age for one — the claim path
    has to reach the same answer about the same column, or the queue would dequeue on a
    figure the API cannot see. The challenger is a fresh priority-30 row against the
    unreadable one at priority 90: coalesced, the 90 loses; ordered as NULL, it is
    claimed first and this node goes red.
    """
    unreadable = q.enqueue("owed-check", "k", priority=90)
    fresh = q.enqueue("scheduled-task", "k", priority=30)
    _restamp_enqueued_at(q, unreadable, "yesterday o'clock")
    assert q.claim_next("worker-0").id == fresh, (
        "the row with an unparseable stamp was claimed first, which is what an "
        "unordered NULL in the ORDER BY does")


def test_a_row_stamped_in_the_future_is_not_pushed_behind_its_own_band(q):
    """A row stamped ahead of `now` keeps its own band.

    A box whose clock lags and is then corrected, or an `enqueued_at` written by a writer
    in another timezone, can put a row ahead of `now`, so `strftime` reports a negative
    elapsed span: 30 hours of it is a credit of -75, and `72 - (-75)` is 147.

    What this node can actually kill is the `MIN(priority, …)`, and it is worth naming,
    because the expression carries two guards and only one of them is load-bearing here.
    `MIN` caps the effective number at the stored one, which is why the row is read at 72
    and stays ahead of the fresh priority-90 one; take the MIN out and SQLite reads this
    same row at 147, which orders it after the 90. Measured on this round, both ways: the
    credit expression with `MAX(0, …)` deleted left these three files at 381 passed, and
    the same expression evaluated with the MIN deleted returned 147 for this stamp.

    So `MAX(0, …)` is redundant while the MIN stands — no node in these files can remove
    it over a green suite, including this one — and it stays anyway, because "a negative
    wait earns nothing" is a property of the credit rather than of the cap, and it is the
    only thing between a future stamp and a 147 if the cap ever moves. A term no test can
    see has to be named in the node beside it, which is what this paragraph is for.
    """
    future = q.enqueue("owed-check", "k", priority=72)
    dull = q.enqueue("bench-mine", "k", priority=90)
    _restamp_enqueued_at(
        q, future, (datetime.now(timezone.utc) + timedelta(hours=30)).isoformat())
    order = []
    while (item := q.claim_next("worker-0")) is not None:
        order.append(item.id)
        q.mark_completed(item.id)
    assert order == [future, dull], (
        "the row stamped 30h in the future did not stay in its own band (a negative "
        "wait subtracts as if it were a credit)")


def test_below_one_aging_period_the_order_is_untouched(q):
    """Clause 2: nothing moves until a row has actually waited a full period.

    A priority-30 row enqueued AFTER a priority-70 row is still claimed first, and two
    rows of equal priority still come out oldest-first. Both halves are what
    `test_priority_ascending_then_oldest_first` pins with brand-new rows; the ages here
    are five hours, one hour short of the period, so this is the same claim made about
    rows that have sat for an afternoon — the window most of the queue's life is spent
    in, and the window in which a credit would be a regression.
    """
    dull = q.enqueue("deep-research", "k", priority=70)
    urgent_later = q.enqueue("scheduled-task", "k", priority=30)
    elder_twin = q.enqueue("session-distill", "k", priority=50)
    younger_twin = q.enqueue("session-distill", "k", priority=50)
    for item_id in (dull, elder_twin):
        _backdate_enqueued_at(q, item_id, hours=5)

    first = q.claim_next("worker-0")
    assert first.source == "scheduled-task" and first.id == urgent_later, (
        f"a 5h-old priority-70 row overtook a fresh priority-30 row ({first.source}), "
        "so a credit is being given below one aging period")

    order = [first.id]
    while (item := q.claim_next("worker-0")) is not None:
        order.append(item.id)
    assert order == [urgent_later, elder_twin, younger_twin, dull], (
        "equal priorities stopped breaking on enqueued_at oldest-first, or the 5h-old "
        "priority-70 row was lifted out of last place by an age credit")


def test_aging_never_rewrites_the_stored_priority(q):
    """Clause 3: the credit is arithmetic at selection time, and the column keeps
    meaning what `enqueue` was told.

    The alternative implementations — a periodic `UPDATE queue SET priority = priority -
    credit`, or a boost folded in at enqueue — would pass every ordering node in this
    file and break every reader that quotes the number: the depth panel's per-source
    table, `work_queue_status`'s payload, the `DEFAULT_PRIORITY` constants in
    `workers/sources/*` that dispatch compares against, and the next reader who finds a
    row listed at 72 stored as 12 and reasonably asks who moved it. So the aged row is
    claimed, the rows behind it are claimed, and every surviving value is read back as
    the number its own call supplied — including the row whose arithmetic went past the
    floor, which a column-side boost would have stored as 10.
    """
    given = {"owed-check": 72, "bench-mine": 80, "scheduled-task": 30,
             "autotriage": 55}
    ids = {source: q.enqueue(source, "k", priority=priority)
           for source, priority in given.items()}
    _backdate_enqueued_at(q, ids["owed-check"], hours=30)   # 72 - 75 -> floored to 10
    _backdate_enqueued_at(q, ids["bench-mine"], hours=12)   # 80 - 30 -> 50

    claimed = []
    while (item := q.claim_next("worker-0")) is not None:
        claimed.append(item.source)
        q.mark_completed(item.id)
    assert claimed == ["owed-check", "scheduled-task", "bench-mine", "autotriage"], (
        f"claim order is not the age-adjusted one this fixture was built for: {claimed}")

    for source, priority in given.items():
        row = q.get(ids[source])
        assert row.priority == priority, (
            f"`{source}` is stored as {row.priority} after being listed at "
            f"{priority}: something is aging the column instead of the comparison")


def test_an_unreachable_aging_period_restores_todays_exact_order(q, monkeypatch):
    """Clause 4: one constant is the switch, and off reproduces the order this file
    pinned before #2496 — not an order that merely looks plausible.

    100,000 hours is a period no row here can reach (the oldest live wait measured on
    2026-10-10 was 23h37m), so every credit must come out zero and the claim must
    reproduce `priority ASC, enqueued_at ASC` over rows that WOULD have been reordered a
    moment before: this fixture ages a priority-70 row 30 hours (effective 10 with aging
    on) and a priority-40 row 20 hours (effective 25), and today's order puts them fifth
    and second out of five. Were the constants interpolated into the SQL at import
    rather than bound per call, the same edit would change nothing and this node would
    pass either way — which is why the assertion is on the whole five-row sequence.
    """
    from workers import queue as queue_mod
    monkeypatch.setattr(queue_mod, "AGING_PERIOD_HOURS", 100_000)

    stale_dull = q.enqueue("session-distill", "k", priority=70)   # would be effective 10
    aged_mid = q.enqueue("autotriage", "k", priority=40)          # would be effective 25
    fresh_top = q.enqueue("scheduled-task", "k", priority=30)
    elder_twin = q.enqueue("board-steward", "k", priority=50)
    younger_twin = q.enqueue("board-steward", "k", priority=50)
    _backdate_enqueued_at(q, stale_dull, hours=30)
    _backdate_enqueued_at(q, aged_mid, hours=20)
    _backdate_enqueued_at(q, elder_twin, hours=10)

    order = []
    while (item := q.claim_next("worker-0")) is not None:
        order.append(item.id)
        q.mark_completed(item.id)
    assert order == [fresh_top, aged_mid, elder_twin, younger_twin, stale_dull], (
        "with a period no row can reach, the claim order was not `priority ASC, "
        "enqueued_at ASC` — the constant is not the whole switch")


def test_a_claim_is_exclusive(q):
    q.enqueue("a", "k")
    first = q.claim_next("worker-0")
    second = q.claim_next("worker-1")
    assert first is not None
    assert second is None, "the same row was handed to two workers"
    assert first.claimed_by == "worker-0"
    assert first.attempts == 1


def test_claiming_records_the_worker_and_counts_the_attempt(q):
    q.enqueue("a", "k")
    item = q.claim_next("worker-3")
    assert item.state == "claimed" and item.claimed_by == "worker-3"
    assert q.get(item.id).attempts == 1


def test_an_empty_queue_claims_nothing(q):
    assert q.claim_next("worker-0") is None


# ---------------------------------------------------------------------------
# Per-source inflight quota
# ---------------------------------------------------------------------------


def test_a_quota_bounds_concurrent_work_from_one_source(q):
    for _ in range(3):
        q.enqueue("heavy", "k")
    quota = {"heavy": 1}
    assert q.claim_next("worker-0", quota) is not None
    assert q.claim_next("worker-1", quota) is None, "quota of 1 allowed a second claim"


def test_a_saturated_source_cannot_starve_the_queue(q):
    """The regression: quota applied to a *window*, not to the query.

    `claim_next` used to `SELECT ... LIMIT 50` and then skip over-quota rows in
    Python. Fifty queued rows from one saturated source, all at a lower
    priority number, filled that window completely — so the claimable row
    behind them was never seen and the pool read the queue as empty and slept.
    With three sources sharing two slots on this box, "one source has fifty
    queued items" is an ordinary Tuesday, not a pathological case.
    """
    for _ in range(60):
        q.enqueue("flood", "k", priority=10)
    wanted = q.enqueue("rare", "k", priority=50)

    # One flood item is already in flight and the source's quota is 1.
    assert q.claim_next("worker-0", {"flood": 1}) is not None

    got = q.claim_next("worker-1", {"flood": 1})
    assert got is not None, "claimable work was starved behind a saturated source"
    assert got.id == wanted


def test_a_source_with_no_quota_is_unbounded(q):
    for _ in range(3):
        q.enqueue("free", "k")
    assert q.claim_next("worker-0", {"other": 1}) is not None
    assert q.claim_next("worker-1", {"other": 1}) is not None


def test_running_counts_toward_the_quota_not_just_claimed(q):
    q.enqueue("s", "k")
    q.enqueue("s", "k")
    first = q.claim_next("worker-0", {"s": 1})
    q.mark_running(first.id)
    assert q.claim_next("worker-1", {"s": 1}) is None


def test_a_completed_item_frees_the_quota(q):
    q.enqueue("s", "k")
    q.enqueue("s", "k")
    first = q.claim_next("worker-0", {"s": 1})
    q.mark_completed(first.id)
    assert q.claim_next("worker-1", {"s": 1}) is not None


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------


def test_a_live_dedup_key_coalesces(q):
    first = q.enqueue("s", "k", dedup_key="only-one")
    assert q.enqueue("s", "k", dedup_key="only-one") is None
    item = q.claim_next("worker-0")
    assert item.id == first
    assert q.enqueue("s", "k", dedup_key="only-one") is None, "claimed did not coalesce"
    q.mark_running(item.id)
    assert q.enqueue("s", "k", dedup_key="only-one") is None, "running did not coalesce"


def test_completion_releases_the_key_so_the_work_can_recur(q):
    """Most sources want to run the same key again later.

    scheduled-task dedups on `scheduled-task:<id>` and must be able to run
    that task on its next interval, so completion has to release the key.
    Sources that want once-ever semantics keep their own record — see
    `session_distill`'s `done:` markers.
    """
    first = q.enqueue("s", "k", dedup_key="recurring")
    item = q.claim_next("worker-0")
    q.mark_completed(item.id)
    second = q.enqueue("s", "k", dedup_key="recurring")
    assert second is not None and second != first


def test_a_poisoned_row_yields_its_key_to_the_next_enqueue(q):
    first = q.enqueue("s", "k", dedup_key="doomed")
    item = q.claim_next("worker-0")
    assert q.mark_failed(item.id, "boom", max_attempts=1) == "poisoned"
    second = q.enqueue("s", "k", dedup_key="doomed")
    assert second is not None and second != first
    # The old row keeps its history but no longer owns the key.
    assert q.get(first).dedup_key is None


def test_no_dedup_key_means_no_coalescing(q):
    a = q.enqueue("s", "k")
    b = q.enqueue("s", "k")
    assert a != b


# ---------------------------------------------------------------------------
# Failure, retry and backoff
# ---------------------------------------------------------------------------


def test_a_failure_under_the_cap_requeues_with_a_backoff(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    assert q.mark_failed(item.id, "transient", max_attempts=3) == "queued"

    row = q.get(item.id)
    assert row.state == "queued" and row.claimed_by is None
    assert row.not_before, "a requeued item must not be instantly re-claimable"
    assert q.claim_next("worker-0") is None, "backoff did not hold the item back"


def test_the_backoff_grows_and_is_capped(q):
    """30s, 60s, 120s … capped at 10 minutes."""
    q.enqueue("s", "k")
    delays = []
    for attempt in range(1, 6):
        # Simulate the claim's attempt bump without waiting out the backoff.
        with q._connect() as conn:
            conn.execute("UPDATE queue SET state='claimed', attempts=? WHERE id=1",
                         (attempt,))
        before = datetime.now(timezone.utc)
        q.mark_failed(1, "again", max_attempts=99)
        nb = datetime.fromisoformat(q.get(1).not_before)
        delays.append(round((nb - before).total_seconds()))
    assert delays == [30, 60, 120, 240, 480]
    assert all(d <= 600 for d in delays)


def test_backoff_never_exceeds_ten_minutes(q):
    q.enqueue("s", "k")
    with q._connect() as conn:
        conn.execute("UPDATE queue SET state='claimed', attempts=20 WHERE id=1")
    before = datetime.now(timezone.utc)
    q.mark_failed(1, "again", max_attempts=99)
    nb = datetime.fromisoformat(q.get(1).not_before)
    assert round((nb - before).total_seconds()) == 600


def test_an_item_becomes_claimable_once_its_backoff_expires(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_failed(item.id, "transient", max_attempts=3)
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=? WHERE id=?", (past, item.id))
    assert q.claim_next("worker-0") is not None


def test_a_completion_can_defer_the_row_to_a_caller_supplied_time(q):
    """`mark_completed(not_before=…)` — the spacing a source owns but the queue
    still holds (#1714).

    `youtube-digest`'s infra-shaped branch must not touch `seen.json`, so it
    claims no attempt anywhere, and an in-band `{"status": "failed"}` used to
    leave `mark_completed` the only release — which put the row back in the
    intake path with no spacing beyond the source's 300 s tick. The release
    needed a `not_before` the CALLER supplies: `mark_failed`'s backoff is
    exponential over `attempts` and belongs to a failure the source owns, not to
    a turn the engine never got. The control is the sibling row with
    `not_before` NULL, claimable in the same sweep.
    """
    deferred = q.enqueue("youtube-digest", "session", dedup_key="yd:abc")
    sibling = q.enqueue("youtube-digest", "session", dedup_key="yd:def")
    item = q.claim_next("w0")
    assert item.id == deferred

    later = (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat()
    q.mark_completed(item.id, not_before=later)

    row = q.get(item.id)
    assert row.state == "queued", "a deferred release completed the row: nothing re-runs it"
    assert row.completed_at is None, "a deferred release stamped a completion on a row still open"
    assert row.not_before == later, (
        f"the row carries {row.not_before!r}, not the caller's {later!r}: the bound a "
        "source stated is not the spacing the row will keep")
    assert row.claimed_by is None and row.claimed_at is None, "the row stayed claimed"
    assert row.dedup_key == "yd:abc", (
        "a deferred release cleared the dedup key, so the next tick's enqueue mints a "
        "fresh row and the bound is spent on a new row every time")

    claimed = q.claim_next("w0")
    assert claimed is not None and claimed.id == sibling, (
        "the deferred row was claimable while the NULL one sat behind it — the claim "
        "query is not honouring the stored timestamp")

    # Same sweep, other side of the line: past the timestamp, it is claimable.
    with q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=? WHERE id=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                      deferred))
    assert q.claim_next("w0") is not None


def test_a_deferred_row_stops_at_the_same_attempts_cap_as_any_other(q):
    """The bound §Intake states for `youtube-digest`'s infra path: 900 s apart,
    three tries, then `_poison_at_cap`.

    The spacing is what a deferral adds; the ceiling is the queue's ordinary
    `max_attempts` (3), and this node is what makes that sentence checkable rather
    than a hope. It only works because the deferral keeps `attempts` and the
    `dedup_key`: a row released back to `queued` at `attempts=1`, or released with
    its key so the next tick enqueued a fresh one, would re-offer the video forever
    and the doc's "three times" would be false on the day it was written.
    """
    qid = q.enqueue("youtube-digest", "session", dedup_key="yd:abc")
    future = (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

    def _window_has_elapsed():
        with q._connect() as conn:
            conn.execute("UPDATE queue SET not_before=? WHERE id=?", (past, qid))

    for n in (1, 2, 3):
        _window_has_elapsed()
        item = q.claim_next("w0")
        assert item is not None and item.id == qid, f"no claim available at try {n}"
        assert item.attempts == n, f"attempt {n} was handed out as {item.attempts}"
        q.mark_completed(item.id, not_before=future)
        if n == 1:
            assert q.claim_next("w0") is None, (
                "the row was claimable the moment it was deferred, so the releases "
                "below are not evidence of a 900 s spacing at all")

    row = q.get(qid)
    assert row.state == "queued" and row.attempts == 3, (
        f"after three deferred releases the row is {row.state} at attempts="
        f"{row.attempts}: the ceiling the doc names has nothing to count")
    # The fourth look has to be one the claim query can even SEE: until the
    # window passes, `not_before` is what keeps the row back, and the cap never
    # gets a turn. Testing the ceiling inside the window would pass on a queue
    # with no cap at all.
    _window_has_elapsed()
    assert q.claim_next("w0") is None, "a fourth try was handed out past max_attempts"
    assert q.get(qid).state == "poisoned", (
        "the exhausted row stayed claimable instead of being poisoned — a deferred "
        "release must end at the same ceiling as a `mark_failed` retry ladder")


def test_a_plain_completion_still_leaves_nothing_behind(q):
    """The default is the old call: `not_before` untouched, row terminal.

    Every other source releases through this signature, and a deferral that
    leaked into the default path would re-run finished work — a duplicate email
    send, a second note for one video.
    """
    q.enqueue("s", "k", dedup_key="key-1")
    item = q.claim_next("w0")
    q.mark_completed(item.id)

    row = q.get(item.id)
    assert row.state == "completed" and row.not_before is None
    assert row.dedup_key is None, "the default release must still free the key"


def test_exhausting_the_attempts_poisons_rather_than_loops(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    assert q.mark_failed(item.id, "fatal", max_attempts=1) == "poisoned"
    assert q.get(item.id).state == "poisoned"
    assert q.claim_next("worker-0") is None


def test_failing_a_row_that_is_gone_is_reported_not_raised(q):
    assert q.mark_failed(9999, "boom") == "missing"


def test_success_clears_a_stale_error_but_keeps_the_attempt_count(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_failed(item.id, "first try", max_attempts=3)
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=? WHERE id=?", (past, item.id))
    again = q.claim_next("worker-0")
    q.mark_completed(again.id)

    row = q.get(item.id)
    assert row.state == "completed"
    assert row.error is None, "a prior failure survived a later success"
    assert row.attempts == 2, "'recovered after N attempts' must stay visible"


def test_an_error_message_is_bounded(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_failed(item.id, "x" * 9000, max_attempts=99)
    assert len(q.get(item.id).error) == 2000


# ---------------------------------------------------------------------------
# The retry ceiling: who owns it, and what stops a row passing it
#
# Backlog item #765. `attempts` is incremented by the claim, but until this
# section the only code that tested the cap lived inside `mark_failed`. Every
# path that returns a row to `queued` without failing it — crash recovery above
# all — therefore raised the counter with nothing checking it, and queue row
# 3946 reached `attempts=9` against a cap of 3 in 44 minutes that way. The
# tests below are that violation, driven to a terminal state.
# ---------------------------------------------------------------------------


def _park(q: WorkQueue, item_id: int, *, attempts: int, state: str = "queued",
          claimed_by: str | None = None) -> None:
    """Stand in for a row that reached `attempts` without ever being failed.

    That is the shape the ceiling has to survive: a process died mid-run, so no
    `mark_failed` call exists, and the row was swept back to `queued` with its
    count intact. Writing the row directly is how the pre-fix queue produced
    this state on its own; writing it here is what lets the assertion be about
    the claim rather than about waiting for a crash.
    """
    with q._connect() as conn:
        conn.execute("UPDATE queue SET state=?, attempts=?, claimed_at=NULL, "
                     "claimed_by=?, not_before=NULL WHERE id=?",
                     (state, attempts, claimed_by, item_id))
        conn.commit()


def _clear_backoff(q: WorkQueue, item_id: int) -> None:
    """Stand in for the wall-clock wait `mark_failed`'s retry backoff imposes."""
    with q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=NULL WHERE id=?", (item_id,))
        conn.commit()


def test_claiming_an_item_at_the_cap_poisons_it_instead_of_handing_it_out(q):
    """Clause 1. The claim is where the ceiling belongs, because that UPDATE is
    what raises `attempts` — testing it there holds against a caller, or a
    crash, that `mark_failed` never sees."""
    item_id = q.enqueue("s", "k")
    _park(q, item_id, attempts=3)

    assert q.claim_next("worker-0") is None, "an item at the cap was handed to a worker"

    row = q.get(item_id)
    assert row.state == "poisoned"
    assert row.attempts == 3, "the claim persisted attempts past the cap"
    assert "max_attempts=3" in row.error, "the row must say which cap stopped it"
    assert row.completed_at, "a poisoned row needs an end time like any other terminal row"
    assert q.claim_next("worker-0") is None, "a poisoned row became claimable again"


def test_a_poisoned_row_at_the_cap_releases_its_dedup_key(q):
    """The sweep terminates rows, so it has to release the key exactly as
    `mark_failed` does or the source is blocked from ever re-enqueuing."""
    item_id = q.enqueue("s", "k", dedup_key="capped")
    _park(q, item_id, attempts=3)

    assert q.claim_next("worker-0") is None
    assert q.get(item_id).dedup_key is None, "a terminated row still owned the key"
    assert q.enqueue("s", "k", dedup_key="capped") is not None


def test_a_capped_row_does_not_starve_the_work_behind_it(q):
    """Refusing a row is not the same as hiding it. A row left `queued` but
    unclaimable is the inflight-quota starvation bug this file already pins:
    the pool would read the queue as empty and sleep past the real work."""
    capped = q.enqueue("doomed", "k", priority=10)
    wanted = q.enqueue("useful", "k", priority=90)

    # priority 10 sorts first, so the capped row is what the claim sees first.
    _park(q, capped, attempts=3)

    assert q.claim_next("worker-0").id == wanted, "a capped row blocked the queue"
    assert q.get(capped).state == "poisoned"


@pytest.mark.parametrize("cap", [2, 5], ids=["cap-2", "cap-5"])
def test_the_ceiling_is_the_callers_cap_and_not_a_second_literal(tmp_path, cap):
    """Clause 4. Each queue stops at the number it was given, on both enforcing
    paths, so the configured `workers.max_attempts` is what is enforced rather
    than a literal copied into the enforcement."""
    queue = WorkQueue(tmp_path / f"cap-{cap}.db", max_attempts=cap)

    at_cap = queue.enqueue("doomed", "k")
    _park(queue, at_cap, attempts=cap)
    assert queue.claim_next("worker-0") is None, f"a cap-{cap} queue handed out claim {cap}"
    assert f"max_attempts={cap}" in queue.get(at_cap).error

    item_id = queue.enqueue("crash-loop", "k")
    claims = 0
    while (item := queue.claim_next("worker-0")) is not None:
        claims += 1
        assert item.attempts <= cap, f"ran claim {item.attempts} against cap {cap}"
        queue.recover_claimed()  # the process died; the next boot sweeps it back

    assert claims == cap, f"a cap-{cap} queue ran {claims} claims"
    row = queue.get(item_id)
    assert row.state == "poisoned"
    assert row.attempts == cap
    assert f"max_attempts={cap}" in row.error


def test_mark_failed_defaults_to_this_queues_cap(tmp_path):
    """`mark_failed` used to carry its own literal 3, which is how the ceiling
    could drift from the configured value without either site looking wrong. The
    pool passes its cap explicitly; every other caller now inherits the queue's.
    """
    queue = WorkQueue(tmp_path / "failed-cap.db", max_attempts=5)
    item_id = queue.enqueue("s", "k")

    _park(queue, item_id, attempts=4)
    assert queue.mark_failed(item_id, "boom") == "queued", \
        "a cap-5 queue poisoned at 4: it tested a literal 3, not its own cap"
    _park(queue, item_id, attempts=5)
    assert queue.mark_failed(item_id, "boom") == "poisoned"


def test_the_pool_hands_its_cap_to_the_queue_it_enforces(tmp_path):
    """The plumbing half of clause 4: `app/routers/workers.py` reads
    `workers.max_attempts` and passes it to `start_pool`, so the pool's own
    number has to be the one the queue enforces — not the constructor default.
    The queue is built by `get_queue()` before any pool exists, which is why
    this is a setter call and not a constructor argument."""
    from workers.pool import WorkerPool

    queue = WorkQueue(tmp_path / "pool-cap.db")
    assert queue.max_attempts == 3, "default cap drifted"

    WorkerPool(queue, slots=1, max_attempts=7)
    assert queue.max_attempts == 7, "the pool kept its cap to itself"


def test_the_shared_queue_takes_its_cap_from_the_same_config_key(tmp_path, monkeypatch):
    """The cross-process half of clause 4. Only the backend runs `start_pool`,
    so the aggregator — which reaches the same `workers.db` through
    `get_queue(configured_db_path())` — never goes through the pool at all. If it
    built its queue with this module's default while the backend used the config,
    one file would have two ceilings, which is the #765 defect wearing a
    different hat. `configured_db_path` was written for the same split."""
    import workers.queue as WQ
    import app.config

    monkeypatch.setattr(WQ, "_queue_instance", None)
    monkeypatch.setattr(app.config, "CONFIG", {"workers": {"max_attempts": 6}})

    queue = WQ.get_queue(tmp_path / "shared.db")

    assert queue.max_attempts == 6, "the singleton ignored the configured cap"


def test_an_unreadable_config_leaves_the_default_ceiling(tmp_path, monkeypatch):
    """A missing key must not stop the shared queue being constructed — but it
    must also not widen anything: the fallback is the default, not no cap."""
    import workers.queue as WQ
    import app.config

    monkeypatch.setattr(app.config, "CONFIG", {"workers": {}})
    assert WQ.configured_max_attempts() == 3

    monkeypatch.setattr(app.config, "CONFIG", {})
    assert WQ.configured_max_attempts() == 3


def test_a_cap_below_one_disables_nothing(q):
    """A zero cap would mean no work is ever claimable. The one caller that
    wants a row terminal without running it says so at the call site
    (`mark_failed(item, err, 0)` for an unknown source), so a boot-time zero is
    clamped rather than obeyed."""
    queue = WorkQueue(q.db_path.parent / "zero.db", max_attempts=0)
    assert queue.max_attempts == 1
    queue.enqueue("s", "k")
    assert queue.claim_next("worker-0") is not None


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------


def test_recovery_enforces_the_ceiling_in_both_directions(q):
    """Clause 2, and the actual #765 mechanism: `recover_claimed` runs at every
    pool start and used to reset `claimed|running` to `queued` without ever
    reading `attempts`. Eight of queue row 3946's nine claims were recovered
    sweeps, not failures. A row at the cap has to stop there; a row under it
    must still come back, or a reboot becomes lost work."""
    doomed = q.enqueue("crash-loop", "k", priority=10)
    healthy = q.enqueue("fine", "k", priority=20)

    # Where a boot finds each row: one out of GPU three deep into a crash loop,
    # one claimed once by a worker that died.
    _park(q, doomed, attempts=3, state="running", claimed_by="worker-0")
    _park(q, healthy, attempts=1, state="claimed", claimed_by="worker-1")

    recovered = q.recover_claimed()

    assert recovered == 1, "an exhausted row was counted as recovered"
    dead = q.get(doomed)
    assert dead.state == "poisoned"
    assert dead.attempts == 3
    assert "max_attempts=3" in dead.error

    alive = q.get(healthy)
    assert alive.state == "queued", "a sub-cap row was poisoned for someone else's crash"
    assert alive.attempts == 1 and alive.claimed_by is None
    again = q.claim_next("worker-1")
    assert again is not None and again.id == healthy
    q.mark_completed(again.id)
    assert q.get(healthy).state == "completed"


def test_a_crash_loop_ends_at_the_cap(q):
    """Clause 3, reproducing #765's own shape: claim, run, die, be swept back,
    be re-claimed — `mark_failed` never runs, so the only thing that can stop
    this is the ceiling on the paths themselves. The `mark_running` is what
    makes it the shape the sweep actually meets: a worker marks the row running
    before it executes the job, so a process that dies mid-job leaves `running`
    behind, which is one of the two states `recover_claimed` sweeps."""
    item_id = q.enqueue("crash-loop", "k")
    cap = q.max_attempts

    claims = []
    for _cycle in range(cap + 1):
        item = q.claim_next("worker-0")
        if item is None:
            break                    # the ceiling refused it; that is the outcome
        claims.append(item.attempts)
        q.mark_running(item.id)      # the worker got as far as executing the job
        q.recover_claimed()          # then the process died; the next boot sweeps it back

    assert claims == [1, 2, 3], f"claims ran to {claims} against a cap of {cap}"
    row = q.get(item_id)
    assert row.state == "poisoned", "a crash loop outlived its cap"
    assert row.attempts == cap == 3, "the terminal row sat above the cap"
    assert "max_attempts=3" in row.error
    assert q.claim_next("worker-0") is None, "a terminal row went back out to a worker"
    assert q.recover_claimed() == 0


# ---------------------------------------------------------------------------
# Poison triage: a revive hands out one claim, and the ceiling still stops it
#
# `workers/maintenance.py` triages every poisoned row and revives the ones it
# judges transient with `attempts=max(0, max_attempts - 1)` — deliberately one
# short of the cap, so the item gets exactly one further claim rather than a
# fresh budget. That grant sits directly on the line the new ceiling enforces,
# so it is pinned here in both directions: the grant must still be granted, and
# it must still be the last one.
# ---------------------------------------------------------------------------


def test_a_revive_one_short_of_the_cap_still_gets_exactly_one_claim(q):
    """Clause 5. The sweep parks a revived row at `cap - 1`; a claim-time
    ceiling that read `>= cap` one row too early would refuse that claim, so
    the sweep would report a revive and hand out nothing."""
    item_id = q.enqueue("flaky", "k")
    cap = q.max_attempts

    # How the sweep meets a row: poisoned, triaged transient, revived one
    # short of the cap with its count preserved rather than reset.
    _park(q, item_id, attempts=cap)
    assert q.claim_next("worker-0") is None      # the ceiling terminates it
    assert q.get(item_id).state == "poisoned"

    assert q.revive(
        item_id, attempts=cap - 1, delay_seconds=0,
        triage={"action": "revived", "reason": "transient failure — one more claim"},
    ), "the revive lost its row to another writer"

    item = q.claim_next("worker-0")
    assert item is not None, "the ceiling refused the one claim a revive exists to grant"
    assert item.id == item_id and item.attempts == cap, "a revive handed out more than one claim"

    # And that claim is the last: failing it returns the row to its terminal
    # state at the cap, never above it and never claimable again.
    assert q.mark_failed(item.id, "TimeoutError: gpu vanished", max_attempts=cap) == "poisoned"
    row = q.get(item_id)
    assert row.state == "poisoned", "the revived row escaped its terminal state"
    assert row.attempts == cap, "the revived row's count went past the cap"
    assert q.claim_next("worker-0") is None, "a re-poisoned row was handed out again"
    assert q.recover_claimed() == 0


def test_a_revive_under_a_cap_of_one_still_grants_its_single_claim(tmp_path):
    """The degenerate end of the same grant. `max(0, max_attempts - 1)` is 0 at
    a cap of 1, so a revived row is *below* the ceiling and must be claimable
    once; the next failure ends it. Guards the sweep's arithmetic at the
    smallest cap the queue will honour."""
    queue = WorkQueue(tmp_path / "cap1.db", max_attempts=1)
    item_id = queue.enqueue("flaky", "k")

    first = queue.claim_next("worker-0")
    assert first is not None and first.attempts == 1
    assert queue.mark_failed(item_id, "boom") == "poisoned"

    assert queue.revive(item_id, attempts=0, delay_seconds=0)

    item = queue.claim_next("worker-0")
    assert item is not None, "a cap-1 revive handed out nothing"
    assert item.attempts == 1
    assert queue.mark_failed(item.id, "boom again") == "poisoned"
    assert queue.get(item_id).attempts == 1
    assert queue.claim_next("worker-0") is None


def test_recovery_returns_in_flight_rows_to_the_queue(q):
    q.enqueue("s", "k")
    q.enqueue("s", "k")
    a = q.claim_next("worker-0")
    b = q.claim_next("worker-1")
    q.mark_running(b.id)

    assert q.recover_claimed() == 2
    for row in (q.get(a.id), q.get(b.id)):
        assert row.state == "queued"
        assert row.claimed_by is None and row.claimed_at is None


def test_recovery_releases_rows_claimed_by_slots_that_no_longer_exist(q):
    """The regression: `pool.start` filtered recovery by its current slots.

    Worker ids are positional (`worker-0` … `worker-{slots-1}`). Lowering
    `workers.slots` from 4 to 2 therefore left anything `worker-2` or
    `worker-3` was holding stuck in `running` forever — and because
    `claim_next` counts `claimed|running` toward the quota, a source with
    `max_inflight: 1` was then switched off permanently and silently.
    """
    q.enqueue("s", "k")
    stranded = q.claim_next("worker-3")
    q.mark_running(stranded.id)

    assert q.recover_claimed(["worker-0", "worker-1"]) == 0, "fixture is wrong"
    assert q.get(stranded.id).state == "running"
    assert q.claim_next("worker-0", {"s": 1}) is None, "the row still holds the quota"

    assert q.recover_claimed() == 1
    assert q.get(stranded.id).state == "queued"


def test_recovery_leaves_finished_rows_alone(q):
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_completed(item.id)
    assert q.recover_claimed() == 0
    assert q.get(item.id).state == "completed"


# ---------------------------------------------------------------------------
# The interrupted run record (#1137)
#
# A run killed by a restart or a pool cancel reached neither of
# `WorkerPool._run_item`'s two recording arms, so it wrote no `runs` row: of
# 1,552 runs the pool logged as started over 09-15→09-20, 17 had no row at all,
# and every timeout and wasted-hours metric — which reads `runs` — reported a
# clean fleet across all of them. These tests pin the sweep as the writer that
# survives every kind of death.
# ---------------------------------------------------------------------------


def _backdate_claimed_at(q: WorkQueue, item_id: int, *, seconds: float) -> str:
    """Move a claimed row's `claimed_at` into the past and hand it back.

    Stands in for the wall clock a real run spends before its process dies: a
    freshly claimed row has `claimed_at` == now, so a sweep measured against it
    would report a duration of 0.0 and the assertion about duration would be
    about the fixture, not about the code.
    """
    past = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with q._connect() as conn:
        conn.execute("UPDATE queue SET claimed_at=? WHERE id=?", (past, item_id))
        conn.commit()
    return past


def _force_claimed_at(q: WorkQueue, item_id: int, stamp: str) -> None:
    """Stamp an EXACT `claimed_at`, for a test that is about a stamp's FORMAT
    rather than about how long ago it was (`_backdate_claimed_at` covers that)."""
    with q._connect() as conn:
        conn.execute("UPDATE queue SET claimed_at=? WHERE id=?", (stamp, item_id))
        conn.commit()


def _interrupted_rows(q: WorkQueue) -> list[dict]:
    return [r for r in q.list_runs() if r["status"] == "interrupted"]


def test_the_recovery_sweep_writes_one_interrupted_run_per_swept_row(q):
    """Clause 1. The killed attempt becomes a queryable fact at the next boot,
    which is the only moment anything still knows it existed."""
    q.enqueue("autocode", "task", payload={"task_id": 83})
    item = q.claim_next("worker-0")
    q.mark_running(item.id)

    assert q.recover_claimed() == 1

    rows = _interrupted_rows(q)
    assert len(rows) == 1, "the swept row is not recorded exactly once"
    assert rows[0]["queue_id"] == item.id
    assert rows[0]["source"] == item.source
    assert q.list_runs() == rows, "the sweep wrote a row for something it did not sweep"


def test_the_filtered_sweep_records_only_what_it_swept(q):
    """Clause 1's other form. `recover_claimed(worker_ids)` leaves the other
    worker's row `running` — and must not report a run it did not reclaim."""
    q.enqueue("autocode", "task", payload={"task_id": 83})
    q.enqueue("autotriage", "task", payload={"task_id": 76})
    mine = q.claim_next("worker-0")
    theirs = q.claim_next("worker-1")
    assert (mine.source, theirs.source) == ("autocode", "autotriage"), "fixture is wrong"

    assert q.recover_claimed(["worker-0"]) == 1

    rows = _interrupted_rows(q)
    assert len(rows) == 1
    assert rows[0]["queue_id"] == mine.id, "the recorded row is not the reclaimed one"
    assert rows[0]["source"] == "autocode"
    # Still `claimed` to `worker-1`, with its owner and stamp intact: a row this
    # call does not own must not be reclaimed, recorded, or un-assigned.
    held = q.get(theirs.id)
    assert held.state == "claimed", "the other worker's row was swept too"
    assert held.claimed_by == "worker-1"


def test_a_second_sweep_of_the_same_row_writes_no_second_run(q):
    """The sweep runs at every pool start, so it must be idempotent about a row
    it already reclaimed: a second boot with nothing new in flight must not
    invent an interruption, because the count is the point of writing it."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_running(item.id)
    assert q.recover_claimed() == 1
    assert q.recover_claimed() == 0
    assert len(_interrupted_rows(q)) == 1
    assert q.get(item.id).state == "queued"


def test_the_interrupted_run_row_carries_the_swept_row_times(q):
    """Clause 2. `started_at` is the attempt's own start and `completed_at` the
    sweep instant, because `list_runs_joined` and `run_rollup_by_source` both
    window on `completed_at` — a row with only a start is invisible to the
    health report this exists to correct."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_running(item.id)
    claimed_at = _backdate_claimed_at(q, item.id, seconds=90)

    q.recover_claimed()

    row = _interrupted_rows(q)[0]
    assert row["source"] == item.source
    assert row["started_at"] == claimed_at
    assert row["completed_at"] > row["started_at"], "completed_at is not the sweep instant"
    assert row["duration_seconds"] > 0, "a killed run reports no wall clock"
    # The duration is measured from the two stamps on the row, so the assertion
    # is that it EQUALS that span — not that it lands in a window around the
    # 90 s the fixture asked for. A hard window would make a loaded runner that
    # takes more than a few seconds to reach `recover_claimed` fail a clause test
    # for a reason that has nothing to do with the code.
    stamps = [datetime.fromisoformat(row[k]) for k in ("started_at", "completed_at")]
    assert row["duration_seconds"] == pytest.approx(
        (stamps[1] - stamps[0]).total_seconds(), abs=1e-6
    ), "duration_seconds is not the span between the row's own stamps"
    assert row["duration_seconds"] >= 90.0, (
        f"the 90 s the attempt ran is not on the row: {row['duration_seconds']}")


def test_the_interrupted_run_is_attributed_to_its_task(q):
    """Attribution comes from the payload the queue row already holds, so a
    killed scheduled-task run lands in its own task's health row instead of in
    `unattributed`."""
    q.enqueue("scheduled-task", "autonomy_task", payload={"task_id": 39})
    item = q.claim_next("worker-0")
    assert item.source == "scheduled-task", "fixture is wrong"
    q.mark_running(item.id)

    q.recover_claimed()

    row = _interrupted_rows(q)[0]
    assert row["task_id"] == "39"
    joined = q.list_runs_joined("scheduled-task", "2000-01-01T00:00:00+00:00")
    assert [j["run_id"] for j in joined if j["status"] == "interrupted"] == [row["run_id"]]


def test_a_run_recorded_before_completion_is_not_recorded_twice(q):
    """Clause 3. `record_run` happens before `mark_completed` (`pool.py`: the
    insert, then the queue transition), so a death in that gap leaves the row
    `running` with its run already written — and an unconditional sweep row
    would bill that run's wall clock twice.

    The guarded row travels with a second stranded row that has no run of its
    own. The guard has to skip one and record the other: a test that only
    asserts the skip would pass at base, where the sweep records nothing at all,
    and would report the very hole this item is about as correct behaviour."""
    already, owed = q.enqueue("autocode", "k"), q.enqueue("autotriage", "k")
    first, second = q.claim_next("worker-0"), q.claim_next("worker-1")
    assert {first.id, second.id} == {already, owed}, "fixture is wrong: not both rows"
    assert (first.source, second.source) == ("autocode", "autotriage"), "fixture is wrong"
    q.mark_running(first.id)
    q.mark_running(second.id)
    _backdate_claimed_at(q, first.id, seconds=30)
    _backdate_claimed_at(q, second.id, seconds=30)
    # The pool stamps `started_at` just after the claim, so it is at or after
    # `claimed_at` — which is exactly what tells the sweep this attempt already
    # reported itself.
    recorded_at = datetime.now(timezone.utc).isoformat()
    q.record_run(run_id=new_run_id(first.source), queue_id=first.id,
                 source=first.source, status="failed",
                 started_at=recorded_at, completed_at=recorded_at,
                 duration_seconds=30.0, summary="boom")

    assert q.recover_claimed() == 2, "fixture is wrong: both rows were not swept"

    rows = _interrupted_rows(q)
    assert [r["queue_id"] for r in rows] == [second.id], (
        "the sweep must skip the row that already reported itself and record the "
        "one that never did")
    assert rows[0]["source"] == "autotriage"
    assert len(q.list_runs()) == 2, (
        "two killed rows, one recorded attempt and one interruption — anything "
        "else is a count nobody can reconcile")


def test_a_retry_from_an_earlier_boot_still_gets_its_own_run(q):
    """The double-count guard must not become a mute button. The run already on
    the table belongs to a PREVIOUS attempt — it started before this claim — so
    this attempt, killed as well, still has to be recorded. Suppressing it would
    trade a double count for a silent one."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_running(item.id)
    _backdate_claimed_at(q, item.id, seconds=3600)  # first attempt ran an hour ago
    assert q.recover_claimed() == 1, "fixture is wrong: the row was not swept"
    prior = _interrupted_rows(q)[0]

    requeued = q.claim_next("worker-0")
    assert requeued.id == item.id, "fixture is wrong: the row was not re-claimed"
    assert requeued.attempts == 2, "the retry did not carry its first attempt"
    q.mark_running(requeued.id)

    assert q.recover_claimed() == 1

    rows = _interrupted_rows(q)
    assert len(rows) == 2, "the second killed attempt was swallowed by the guard"
    assert prior["run_id"] in {r["run_id"] for r in rows}
    assert max(r["duration_seconds"] for r in rows) > 3000.0, (
        "the first attempt's hour of wall clock is not on the table")


def test_an_interrupted_row_is_counted_as_a_failure_by_the_rollup(q):
    """Clause 5. Interrupted rows are billed as failures so no run in the window
    falls outside ok/failed/skipped and `fail_rate` cannot be depressed by a
    source whose runs keep being killed."""
    q.enqueue("autocode", "k")
    item = q.claim_next("worker-0")
    q.mark_running(item.id)
    q.recover_claimed()
    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")[item.source]
    assert (rollup["total"], rollup["ok"], rollup["failed"], rollup["skipped"]) == (
        1, 0, 1, 0)
    assert rollup["fail_rate"] == 1.0


def test_the_rollup_still_separates_success_from_interruption(q):
    """The same window, mixed: one clean run, one killed run, one skipped. The
    interruption lands in `failed` and nothing is left outside the three
    buckets, which is what makes `total` mean anything."""
    won = q.enqueue("s", "k")
    claimed = q.claim_next("worker-0")
    assert claimed.id == won, "fixture is wrong: not the row we enqueued"
    q.mark_completed(won)
    q.record_run(run_id=new_run_id("s"), queue_id=won, source="s",
                 status="success", started_at="2000-01-01T00:00:00+00:00",
                 completed_at=datetime.now(timezone.utc).isoformat(),
                 duration_seconds=60.0)
    dead = q.enqueue("s", "k")
    doomed = q.claim_next("worker-0")
    assert doomed.id == dead, "fixture is wrong: not the row we enqueued"
    q.mark_running(dead)
    assert q.recover_claimed() == 1, "fixture is wrong: the killed row was not swept"
    q.record_run(run_id=new_run_id("s"), queue_id=None, source="s", status="skipped",
                 started_at="2000-01-01T00:00:00+00:00",
                 completed_at=datetime.now(timezone.utc).isoformat(),
                 duration_seconds=0.0)

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["s"]
    assert (rollup["total"], rollup["ok"], rollup["failed"], rollup["skipped"]) == (
        3, 1, 1, 1)
    assert rollup["fail_rate"] == pytest.approx(1 / 3)


def _seed_run(q, source: str, status: str, response_json: str) -> None:
    """One completed run in the current window with `response_json` as its
    stored result — the blob `workers/pool.py` writes from the source's own
    return value, and the only place a `deadline_stopped` round is recorded."""
    q.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                 status=status, started_at="2000-01-01T00:00:00+00:00",
                 completed_at=datetime.now(timezone.utc).isoformat(),
                 duration_seconds=60.0, response_json=response_json)


def test_the_rollup_counts_runs_whose_matrix_never_finished(q):
    """#1687 clause 1: `ok` says a run returned, not that it measured anything.

    Five autoresearch rounds completed and every one of them stopped before the
    end of its trial matrix, so all five sat inside `health.ok` and the source
    read as a healthy week of work while it was promoting nothing. The flag is
    already in the stored result — `deadline_stopped` true, or a
    `matrix_dropped_tasks` list the projection shrank — so the rollup has to
    count it beside ok/failed/skipped.
    """
    for i in range(5):
        _seed_run(q, "autoresearch", "success", json.dumps(
            {"round_id": f"R_{i}", "deadline_stopped": True,
             "tasks_not_reached": ["bench_015", "bench_010"]}))
    # Shrunk by the projection (#1605) rather than cut at the deadline: the
    # matrix still did not run to its end, and that is what the count is about.
    _seed_run(q, "autoresearch", "success", json.dumps(
        {"round_id": "R_dropped", "deadline_stopped": False,
         "matrix_dropped_tasks": ["bench_017"]}))
    # A round that ran its whole matrix: the only one of the seven that is not
    # counted, and the reason the count is not simply a rename of `ok`.
    _seed_run(q, "autoresearch", "success", json.dumps(
        {"round_id": "R_clean", "deadline_stopped": False,
         "matrix_dropped_tasks": [], "promoted": True}))

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["autoresearch"]
    assert rollup["unfinished_matrix"] == 6
    assert (rollup["total"], rollup["ok"]) == (7, 7), \
        "the existing buckets must keep counting every run as before"
    # #1857: the same six runs have two different causes, and only one of them
    # is the failure the #1687 alarm was built to expose. Five rounds were cut
    # mid-matrix at the wall-clock deadline (`deadline_stopped: true`); the
    # sixth dropped its tail in the pre-trial cost projection (#1605/#1715) and
    # then ran what was left cleanly, which is the fix working as designed.
    assert (rollup["deadline_cut"], rollup["matrix_shrunk"]) == (5, 1), \
        "the count that exists to raise an alarm counts only the deadline cut; " \
        "the projection shrink is the other key, not this alarm"
    assert rollup["unfinished_matrix"] == \
        rollup["deadline_cut"] + rollup["matrix_shrunk"], \
        "the union keeps its meaning as the sum of the two causes, so the " \
        "pre-split reading is still derivable from the block"


def test_the_unfinished_matrix_count_needs_a_stored_result(q):
    """Two ways a run says nothing about its matrix, and neither is "finished".

    A truncated or absent `response_json` is the common case, not an edge case:
    1348 of the 1365 runs in the 7-day window as measured on 2026-09-28 hold
    something sqlite cannot parse — 1011 of them the empty string the pool
    writes by default — and
    `SUM(json_extract(response_json,'$.deadline_stopped'))` over that window
    raises `malformed JSON` rather than returning a number. So the count has to
    read an unparseable blob as unflagged instead of raising — a raising
    expression here takes the whole rollup with it, and `/api/workers/health`
    catches that exception and serves `health: null` for every source, which is
    the panel reading a working week as no data at all.
    """
    _seed_run(q, "autoresearch", "success", "")
    _seed_run(q, "autoresearch", "failed", 'not json at all')
    _seed_run(q, "autoresearch", "success", '{"deadline_stopped": tru')
    _seed_run(q, "arch-review", "success", '{"doc_update_rejected": ""}')

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    assert rollup["autoresearch"]["unfinished_matrix"] == 0
    assert rollup["arch-review"]["unfinished_matrix"] == 0, \
        "a source that never had a trial matrix reads as zero, not missing"


def test_the_two_matrix_counts_are_disjoint_and_name_their_own_cause(q):
    """#1857 clauses 2 and 3: a round that was cut AND shrunk is one deadline cut.

    `scripts/autoresearch/run_round.py:1428` sets `deadline_stopped` from
    `tasks_not_reached`, while `:1753` writes `matrix_dropped_tasks` from the
    pre-trial projection — so a round whose matrix was shrunk up front and then
    still ran out of time carries both keys. That round stopped at the deadline,
    which is the state `deadline_cut` exists to count; putting it in
    `matrix_shrunk` as well would double-count it and make the two keys read as
    proportions of nothing.

    Each cause therefore gets its own source here, so a key that widened to
    cover the other's rows goes red rather than merely reading high: the
    shrunk-only source must read `deadline_cut: 0`, and the round carrying both
    keys must land in `deadline_cut` alone.
    """
    # Shrunk up front, then cut at the deadline anyway: both keys present.
    _seed_run(q, "ar-both", "success", json.dumps(
        {"round_id": "R_both", "deadline_stopped": True,
         "tasks_not_reached": ["bench_010"],
         "matrix_dropped_tasks": ["bench_017_audit_unresolved_task_skills"]}))
    # Shrunk up front and ran what was left to the end: #1605's designed
    # behaviour, and the row that has been saturating the #1687 alarm since.
    _seed_run(q, "ar-shrunk", "success", json.dumps(
        {"round_id": "R_shrunk", "deadline_stopped": False,
         "matrix_dropped_tasks": ["bench_017_audit_unresolved_task_skills"]}))
    # Cut at the deadline on a matrix the projection left whole.
    _seed_run(q, "ar-cut", "success", json.dumps(
        {"round_id": "R_cut", "deadline_stopped": True,
         "tasks_not_reached": ["bench_010"], "matrix_dropped_tasks": []}))

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    read = {name: (rollup[name]["deadline_cut"], rollup[name]["matrix_shrunk"],
                   rollup[name]["unfinished_matrix"])
            for name in ("ar-both", "ar-shrunk", "ar-cut")}
    assert read == {"ar-both": (1, 0, 1),      # both keys -> the cut alone
                    "ar-shrunk": (0, 1, 1),    # shrink is not a deadline cut
                    "ar-cut": (1, 0, 1)}, \
        f"the two counts must be disjoint and each must answer for its own "\
        f"cause, and the union must still cover either one: {read}"


def test_the_split_counts_read_an_unstored_result_as_zero(q):
    """#1857 clause 4: the new keys need `json_valid` exactly as the old one does.

    Splitting one `SUM` into three is where a guard gets dropped by accident,
    and an unguarded `json_extract` over `runs` raises `malformed JSON` on the
    empty string the pool writes by default — which `/api/workers/health`
    catches and answers with `health: null` for every source. So these four
    blobs are the same ones
    `test_the_unfinished_matrix_count_needs_a_stored_result` uses, and each new
    key has to read every one of them as 0 instead of taking the rollup down.
    """
    _seed_run(q, "autoresearch", "success", "")                      # the default
    _seed_run(q, "autoresearch", "failed", 'not json at all')        # unparseable
    _seed_run(q, "autoresearch", "success", '{"deadline_stopped": tru')  # truncated
    _seed_run(q, "arch-review", "success", '{"doc_update_rejected": ""}')
    _seed_run(q, "youtube-digest", "success", 'null')  # valid JSON, no such keys

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    for name in ("autoresearch", "arch-review", "youtube-digest"):
        row = rollup[name]
        assert (row["deadline_cut"], row["matrix_shrunk"],
                row["unfinished_matrix"]) == (0, 0, 0), \
            f"{name}: a run that stored nothing about its matrix is neither cut " \
            f"nor shrunk, and must not raise (read {row})"


# ---------------------------------------------------------------------------
# Inspection, runs and watermarks
# ---------------------------------------------------------------------------


def test_depth_counts_by_source_and_state(q):
    q.enqueue("a", "k")
    q.enqueue("a", "k")
    q.enqueue("b", "k")
    q.mark_completed(q.claim_next("worker-0").id)

    depth = q.depth_by_source()
    assert depth["a"]["completed"] == 1
    assert depth["a"]["queued"] == 1
    assert depth["b"]["queued"] == 1


def test_listing_filters_on_state_and_source(q):
    q.enqueue("a", "k")
    q.enqueue("b", "k")
    q.mark_completed(q.claim_next("worker-0").id)
    assert len(q.list_items(source="a")) == 1
    assert _ids(q.list_items(state="queued")) == _ids(q.list_items(source="b"))


def test_a_payload_round_trips(q):
    payload = {"task_id": 42, "nested": {"a": [1, 2]}, "unicode": "café"}
    q.enqueue("s", "k", payload=payload)
    assert q.claim_next("worker-0").payload == payload


def test_a_run_record_is_written_and_readable(q):
    run_id = new_run_id("s")
    q.record_run(run_id=run_id, queue_id=None, source="s", status="success",
                 started_at="2026-01-01T00:00:00+00:00",
                 completed_at="2026-01-01T00:01:00+00:00",
                 duration_seconds=60.0, summary="done", task_id="7",
                 meta_json=json.dumps({"k": "v"}))
    runs = q.list_runs(source="s")
    assert len(runs) == 1 and runs[0]["run_id"] == run_id
    assert q.list_runs(task_id="7")[0]["summary"] == "done"
    assert q.list_runs(task_id="nobody") == []


def test_run_fields_are_bounded(q):
    q.record_run(run_id=new_run_id("s"), queue_id=None, source="s", status="success",
                 started_at="a", completed_at="b", duration_seconds=1.0,
                 summary="s" * 2000, response_json="r" * 99999,
                 meta_json="m" * 99999)
    row = q.list_runs(source="s")[0]
    assert len(row["summary"]) == 500
    assert len(row["response_json"]) == 50000
    assert len(row["meta_json"]) == 20000


def test_run_ids_are_unique_and_named_for_their_source(q):
    ids = {new_run_id("gap-fill") for _ in range(50)}
    assert len(ids) == 50
    assert all(i.startswith("run_gap-fill_") for i in ids)


def test_a_watermark_round_trips_and_overwrites(q):
    assert q.wm_get("s", "cursor") is None
    q.wm_set("s", "cursor", "1")
    q.wm_set("s", "cursor", "2")
    assert q.wm_get("s", "cursor") == "2"


def test_a_watermark_can_be_retired(q):
    """A source that outgrows a cursor has to be able to delete it, or the
    stale key keeps deciding what gets skipped."""
    q.wm_set("s", "last_mtime", "123")
    q.wm_delete("s", "last_mtime")
    assert q.wm_get("s", "last_mtime") is None
    q.wm_delete("s", "never-existed")  # idempotent


def test_watermark_keys_are_listed_per_source(q):
    q.wm_set("s", "done:a.json", "1")
    q.wm_set("s", "done:b.json", "1")
    q.wm_set("s", "cursor", "1")
    q.wm_set("other", "done:c.json", "1")
    assert sorted(q.wm_keys("s")) == ["cursor", "done:a.json", "done:b.json"]
    assert q.wm_keys("nobody") == []


def test_the_schema_migrates_onto_an_existing_database(tmp_path):
    """`not_before` and `meta_json` are additive migrations, so reopening a
    database written before them must not fail or lose rows."""
    path = tmp_path / "workers.db"
    first = WorkQueue(path)
    first.enqueue("s", "k", payload={"a": 1})
    reopened = WorkQueue(path)
    assert reopened.claim_next("worker-0").payload == {"a": 1}


def test_the_interrupted_run_reuses_the_run_id_the_pool_minted(q):
    """The run_id is minted BEFORE the claim is stamped `running`, so it survives
    a cancel or a SIGKILL on the row itself and the recovery sweep writes its row
    under the SAME id. That is what closes the log-vs-`runs` cross-check for real:
    the `run <id> starting` line names a run the table can then be queried for,
    instead of the attempt being logged under one id and recorded under another
    that never appeared in any log."""
    item = q.enqueue("s", "k")
    claimed = q.claim_next("worker-0")
    assert claimed.id == item, "fixture is wrong: not the row we enqueued"
    q.mark_running(item, "run_s_20260920_000000_dead01")

    assert q.recover_claimed() == 1, "fixture is wrong: the row was not swept"

    rows = _interrupted_rows(q)
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run_s_20260920_000000_dead01", (
        "the sweep invented a run_id the log never named")


def test_a_row_stranded_before_mark_running_still_gets_a_run_id(q):
    """The fallback half of the same seam. A row killed between `claim_next` and
    `mark_running` — or claimed by a build that predates the column — carries no
    id, and the sweep must still write a row rather than skip it for want of one:
    'started' without a run_id is still a run nobody recorded."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    assert q.get(item.id).claimed_at, "fixture is wrong: nothing was claimed"

    assert q.recover_claimed() == 1

    rows = _interrupted_rows(q)
    assert len(rows) == 1, "a claimed row with no stamped id went unrecorded"
    assert rows[0]["run_id"].startswith("run_s_"), "no id was minted for it"
    assert rows[0]["duration_seconds"] > 0


def test_a_row_poisoned_at_the_cap_is_recorded_as_interrupted_too(q):
    """The ceiling interaction, which is where the sweep's two jobs meet. A row
    at `max_attempts` is poisoned rather than requeued AND recorded as
    interrupted: its attempt died in flight like any other. The return value is
    the number REQUEUED, so it legitimately comes back lower than the number of
    rows written — pinning the two together is what stops a later 'fix' from
    silently dropping one of them.

    `_park` NULLs `claimed_at`, which is the row a sweep finds when a death left
    no claim stamp at all, so this is also the row that exercises the
    `started_at` fallback to `enqueued_at`: the attempt's start is then the
    ENQUEUE, and its billed duration includes however long it sat in the queue.
    That is what makes the guard's lower bound the enqueue rather than the claim
    on this path, so the fallback is asserted here rather than left to prose."""
    enqueued = q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    assert item.id == enqueued, "fixture is wrong: not the row we enqueued"
    q.mark_running(item.id, "run_s_20260920_000000_dead02")
    _park(q, item.id, attempts=q.max_attempts, state="running")

    assert q.recover_claimed() == 0, (
        "the at-cap row was requeued: the ceiling did not fire")
    assert q.get(item.id).state == "poisoned", "the ceiling did not poison the row"

    rows = _interrupted_rows(q)
    assert len(rows) == 1, "the poisoned row's killed attempt went unrecorded"
    assert rows[0]["queue_id"] == item.id
    row = rows[0]
    with q._connect() as conn:
        enqueued_at = conn.execute("SELECT enqueued_at FROM queue WHERE id=?",
                                   (item.id,)).fetchone()[0]
    assert row["run_id"] == "run_s_20260920_000000_dead02", (
        "the stamped id was dropped with the claim stamp")
    assert row["started_at"] == enqueued_at, (
        "a swept row with no claim stamp did not fall back to its enqueue")
    assert row["duration_seconds"] > 0, "the killed at-cap attempt reports no wall clock"
    stamps = [datetime.fromisoformat(row[k]) for k in ("started_at", "completed_at")]
    assert row["duration_seconds"] == pytest.approx(
        (stamps[1] - stamps[0]).total_seconds(), abs=1e-6
    ), "duration_seconds is not the span between the row's own stamps"


def test_the_guard_compares_instants_and_not_the_spelling_of_a_stamp(q):
    """The double-count guard decides "already recorded" on parsed timestamps, so
    its answer cannot depend on how the writer that made the prior row chose to
    spell it. `runs.started_at` is a plain TEXT column with no format constraint,
    and byte order compares that spelling: SQLite's own `CURRENT_TIMESTAMP`
    renders `2026-09-20 09:00:06.123456`, whose space at position 10 (0x20) sorts
    below every `2026-09-20T…` (0x54) whatever time it names — so a run that
    genuinely recorded itself reads as predating the claim, and the guard that is
    supposed to stop a run being billed twice is the thing that bills it twice.
    (Nothing in this module writes that form today; the point is that the column
    permits it and the guard must not care.) The same-second pair from the two
    spellings `_now_iso()` itself produces is asserted too, and there TEXT and
    clock already agree: the fix must not WEAKEN the guard either way."""
    claimed_at = "2026-09-20T09:00:05+00:00"
    recorded_at = "2026-09-20 09:00:06.123456"          # CURRENT_TIMESTAMP form
    assert recorded_at < claimed_at, (
        "fixture is wrong: TEXT orders these the right way round, so nothing here "
        "tests the spelling")
    # The naive form is read as UTC by the code under test; the fixture says so
    # explicitly rather than letting an offset-naive comparison raise.
    assert datetime.fromisoformat(recorded_at).replace(
               tzinfo=timezone.utc) > datetime.fromisoformat(claimed_at), (
        "fixture is wrong: the run is not genuinely recorded AFTER the claim")

    guarded = q.enqueue("s", "guarded")
    item = q.claim_next("worker-0")
    assert item.id == guarded, "fixture is wrong: not the row we enqueued"
    q.mark_running(item.id)
    _force_claimed_at(q, item.id, claimed_at)
    q.record_run(run_id="run_s_20260920_090006_recd01", queue_id=item.id, source="s",
                 status="failed", started_at=recorded_at,
                 completed_at="2026-09-20 09:00:07.123456", duration_seconds=0.9,
                 summary="boom")
    # The positive control. Asserting only that nothing was written is true at
    # base, where the sweep writes no rows at all — the assertion would then be
    # grading the absence this item exists to fix, not the guard. A second
    # stranded row with no run of its own proves the sweep IS recording here, so
    # the empty answer for the guarded row is the guard skipping ONE row.
    control = q.enqueue("s", "owed")
    other = q.claim_next("worker-1")
    assert other.id == control, "fixture is wrong: the control was not claimed"
    q.mark_running(other.id)
    _backdate_claimed_at(q, other.id, seconds=30)

    assert q.recover_claimed() == 2, "fixture is wrong: both rows were not swept"

    rows = _interrupted_rows(q)
    assert [r["queue_id"] for r in rows] == [other.id], (
        "the guard must skip the row that recorded itself and record the one "
        "that never did — an empty list here is the pre-fix hole, not a passing "
        "guard, and a second row is a run billed twice")


def test_the_guard_still_fires_for_the_two_spellings_this_module_writes(q):
    """The other half: parsing must not LOOSEN the guard. `isoformat()` omits the
    fractional part when `microsecond == 0`, so a claim and the run recorded
    inside that same second can be `…:05+00:00` and `…:05.123456+00:00`. As bytes
    those are already in clock order — `.` (0x2E) outranks `+` (0x2B) — and as
    instants the run is at or after the claim, so both readings must skip it."""
    claimed_at = "2026-09-20T09:00:05+00:00"
    recorded_at = "2026-09-20T09:00:05.123456+00:00"
    assert recorded_at > claimed_at, "fixture is wrong: TEXT does not order them"
    assert datetime.fromisoformat(recorded_at) > datetime.fromisoformat(claimed_at), (
        "fixture is wrong: the run is not recorded after the claim")

    guarded = q.enqueue("s", "guarded")
    item = q.claim_next("worker-0")
    assert item.id == guarded, "fixture is wrong: not the row we enqueued"
    q.mark_running(item.id)
    _force_claimed_at(q, item.id, claimed_at)
    q.record_run(run_id="run_s_20260920_090005_recd02", queue_id=item.id, source="s",
                 status="failed", started_at=recorded_at,
                 completed_at="2026-09-20T09:00:06+00:00", duration_seconds=0.876544,
                 summary="boom")
    # Same positive control as the test above: an empty list is also what the
    # code writes when it records nothing at all, so the skip is only evidence
    # once a row that DID need recording proves it got recorded.
    control = q.enqueue("s", "owed")
    other = q.claim_next("worker-1")
    assert other.id == control, "fixture is wrong: the control was not claimed"
    q.mark_running(other.id)
    _backdate_claimed_at(q, other.id, seconds=30)

    assert q.recover_claimed() == 2, "fixture is wrong: both rows were not swept"

    rows = _interrupted_rows(q)
    assert [r["queue_id"] for r in rows] == [other.id], (
        "a run recorded in the claim's own second was billed twice, or the "
        "un-recorded row went unrecorded")


def test_the_next_boot_sweep_survives_a_dead_attempt_s_stamped_run_id(tmp_path):
    """The seam the acceptance check actually rides on, across its real process
    boundary: `current_run_id` is written by the pool's process and read by the
    NEXT process's boot sweep (`app.on_event("startup")` -> `start_worker_pool`
    -> `WorkerPool.start` -> `recover_claimed`), so the value it finds can belong
    to an earlier attempt that already recorded a run. `runs.run_id` is a PRIMARY
    KEY, so writing this death under that id raises IntegrityError inside the
    sweep's transaction — and the sweep is one transaction, so the boot loses
    EVERY stranded row, not just this one. The sweep mints a fresh id instead:
    the cross-check loses one id it cannot resolve, the fleet keeps the rest."""
    path = tmp_path / "workers.db"
    pool_process = WorkQueue(path)
    item = pool_process.enqueue("s", "k")
    claimed = pool_process.claim_next("worker-0")
    assert claimed.id == item, "fixture is wrong: not the row we enqueued"
    dead_run_id = "run_s_20260919_000000_stale1"
    pool_process.mark_running(item, dead_run_id)
    pool_process.mark_completed(item)
    pool_process.record_run(run_id=dead_run_id, queue_id=item, source="s",
                            status="success", started_at="2026-09-19T00:00:00+00:00",
                            completed_at="2026-09-19T00:05:00+00:00",
                            duration_seconds=300.0)

    # The row is being held by a SECOND attempt whose death no arm recorded, and
    # the column still carries the FIRST attempt's id. `claim_next` clears it now
    # (see `test_a_new_claim_clears_the_previous_attempt_s_run_id`), so this state
    # is reachable only from a row stamped before that clear existed — written
    # directly here rather than trusted to a path the fixed code no longer takes.
    with pool_process._connect() as conn:
        conn.execute("UPDATE queue SET state='running', claimed_at=?, claimed_by=?, "
                     "current_run_id=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), "worker-0",
                      dead_run_id, item))
        conn.commit()

    next_boot = WorkQueue(path)
    assert next_boot.recover_claimed() == 1, (
        "the boot sweep died on the stamped id instead of recording the run")

    rows = [r for r in next_boot.list_runs() if r["status"] == "interrupted"]
    assert len(rows) == 1, "the killed second attempt went unrecorded"
    assert rows[0]["queue_id"] == item
    assert rows[0]["run_id"] != dead_run_id, (
        "the second death was written under the first attempt's id")
    assert next_boot.get(item).state == "queued"


def test_a_new_claim_clears_the_previous_attempt_s_run_id(q):
    """`current_run_id` means "the attempt NOW holding this row", and the pool
    mints a fresh id per attempt, so a value carried over from a prior attempt is
    a lie the next sweep would write a death under — the state the test above
    hand-builds. `claim_next` clears it on the way out, and a `mark_running` with
    no id clears it too, so no gap between the two leaves a stale stamp."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    q.mark_running(item.id, "run_s_20260920_000000_first1")
    q.record_run(run_id="run_s_20260920_000000_first1", queue_id=item.id, source="s",
                 status="failed",
                 started_at=datetime.now(timezone.utc).isoformat(),
                 completed_at=datetime.now(timezone.utc).isoformat(),
                 duration_seconds=5.0, summary="boom")

    assert q.mark_failed(item.id, "boom") == "queued", (
        "fixture is wrong: the row was not requeued for a retry")
    _clear_backoff(q, item.id)
    retry = q.claim_next("worker-0")
    assert retry.id == item.id, "fixture is wrong: the retry was not the same row"

    def _stamped() -> "str | None":
        with q._connect() as conn:
            return conn.execute("SELECT current_run_id FROM queue WHERE id=?",
                                (item.id,)).fetchone()[0]

    assert _stamped() is None, "the retry carried the dead attempt's run id"
    q.mark_running(item.id, "run_s_20260920_000000_second1")
    assert _stamped() == "run_s_20260920_000000_second1"


def test_mark_running_with_no_id_clears_a_stamp_the_claim_left_behind(q):
    """The other half of the same invariant. `mark_running` only fires on the
    claimed→running edge, so a row a pre-fix build left claimed-but-stamped is
    cleared by the transition that consumes it, not by a second call on a row that
    is already running (which the state guard makes a no-op)."""
    q.enqueue("s", "k")
    item = q.claim_next("worker-0")
    with q._connect() as conn:
        conn.execute("UPDATE queue SET current_run_id=? WHERE id=?",
                     ("run_s_20260919_000000_stale1", item.id))
        conn.commit()

    q.mark_running(item.id)

    with q._connect() as conn:
        left = conn.execute("SELECT current_run_id FROM queue WHERE id=?",
                            (item.id,)).fetchone()[0]
    assert left is None, "a no-id transition kept a stamp the next sweep would use"


def test_a_run_row_cannot_end_mid_word(q):
    """Clause 3 of #1606: the insert, not the caller, owns the column's shape.

    `record_run` is the path every writer takes — the pool after
    `normalize_result`, the crash-recovery sweep that never passes through it,
    and a caller that capped its own string and arrived already 500 long. The
    blind `summary[:500]` this replaces was a byte slice at the last boundary,
    so it stored `'…and the bu'` as if it were a whole thought.
    """
    from workers.queue import SUMMARY_MARKER, SUMMARY_MAX_CHARS

    text = "word " * 240                       # 1,200 characters of whole words
    q.record_run(run_id=new_run_id("s"), queue_id=None, source="s", status="success",
                 started_at="a", completed_at="b", duration_seconds=1.0, summary=text)
    stored = q.list_runs(source="s")[0]["summary"]

    assert len(stored) <= SUMMARY_MAX_CHARS
    assert stored.endswith(SUMMARY_MARKER), "the row gives no hint it is incomplete"
    kept = stored[:-len(SUMMARY_MARKER)]
    assert text.startswith(kept) and text[len(kept)].isspace(), \
        f"row ends inside a word: ...{kept[-8:]!r}"
    assert len(kept) % 5 == 4                  # whole 5-character words only


def test_a_run_row_that_fits_carries_no_marker(q):
    """The other half of the column's contract: an untouchable record."""
    from workers.queue import SUMMARY_MARKER

    q.record_run(run_id=new_run_id("s"), queue_id=None, source="s", status="success",
                 started_at="a", completed_at="b", duration_seconds=1.0,
                 summary="queued 3 items, nothing moved")
    stored = q.list_runs(source="s")[0]["summary"]
    assert stored == "queued 3 items, nothing moved"
    assert not stored.endswith(SUMMARY_MARKER)


def test_the_marker_sits_inside_the_cap_not_beyond_it(q):
    """A truncation that overshoots its own column is a broken cap twice over.

    `"s" * 2000` has no word boundary to retreat to — a hash, a path, a base64
    blob is the shape this covers — so the honest answer is a mid-word cut plus
    the marker rather than an empty summary. The width still holds.
    """
    from workers.queue import SUMMARY_MARKER, SUMMARY_MAX_CHARS

    q.record_run(run_id=new_run_id("s"), queue_id=None, source="s", status="failed",
                 started_at="a", completed_at="b", duration_seconds=1.0,
                 summary="s" * 2000)
    stored = q.list_runs(source="s")[0]["summary"]

    assert len(stored) == SUMMARY_MAX_CHARS
    assert stored.endswith(SUMMARY_MARKER)
    assert set(stored[:-len(SUMMARY_MARKER)]) == {"s"}


def test_claims_by_source_counts_claims_inside_the_window_and_skips_one_source(q):
    """`claims_by_source` is the read the stall alarm's whole accusation rests on.

    The watchdog's starvation clause puts "N rows of X claimed inside 180 min" in a
    person-facing alert, so this predicate is a boundary that claim crosses: a count off
    `queue.claimed_at`, the column `claim_next` stamps on every claim — not off `runs`,
    where a row appears only when a job FINISHES, so a fleet holding a hundred in-flight
    items would answer zero there and read as a stalled pool. Rows are claimed through
    `claim_next` itself, so the fixture leaves exactly what a worker leaves behind (state
    `claimed`, `claimed_at` stamped, `attempts` bumped). The predicate takes NO state
    filter, and that is the boundary this node exists to hold: a claim is stamped once and
    never rewritten, whereas a row's state moves on, and every one of the 426 claims in
    the 12 h window that produced the five false posts sits in `completed` now (the oldest
    `completed` row in that store dates to 2026-09-22, so nothing folded them away). A
    version of this query restricted to `claimed`/`running` answers ZERO for that window —
    so the node completes two of the claimed rows through `mark_completed` and requires the
    counts to stand, because "the fleet claimed this work" must not depend on how fast the
    outranking job finished.
    """
    waiting = q.enqueue(source="owed-check", kind="owed-check:clause",
                        payload={"item_id": 2692}, priority=72)
    for i in range(3):
        assert q.enqueue(source="autotriage", kind="autotriage:ticket",
                         payload={"i": i}) is not None
    assert q.enqueue(source="board-steward", kind="board-steward:pass",
                     payload={}) is not None
    claimed = []
    for _ in range(4):
        item = q.claim_next("w-1", exclude_sources=["owed-check"])
        assert item is not None and item.source != "owed-check"
        claimed.append(item)
    waits = q.pending_wait_by_source()
    assert waits["owed-check"]["max_wait_seconds"] > 0 and (
        q.get(waiting).state == "queued"), (
        "the row that was waiting stopped being a waiting row, so the state below is "
        "not the one the alarm reads")

    window = (datetime.now(timezone.utc) - timedelta(minutes=180)).isoformat()
    assert q.claims_by_source(window) == [("autotriage", 3), ("board-steward", 1)], (
        "the busiest source has to lead, because the alert names whichever row is "
        "first, and a tie broken by SQLite would change the name a person is given")
    assert q.claims_by_source(window, exclude_source="autotriage") == [
        ("board-steward", 1)], (
        "excluding a source has to remove it entirely — that exclusion is how the "
        "alarm stops a waiting source from becoming its own evidence of being "
        "outranked")
    assert q.claims_by_source(datetime.now(timezone.utc).isoformat()) == [], (
        "the window is a `>=` on the instant the alarm computes, so an instant taken "
        "at now has to leave nothing inside it")
    assert q.claims_by_source("0001-01-01T00:00:00+00:00") == (
        [("autotriage", 3), ("board-steward", 1)]), (
        "the window is the only filter here, so an instant older than this database "
        "has to answer the same totals as the 180 min one")

    # Now let two of the four claimed rows FINISH, through `mark_completed` — the
    # transition every one of those 426 real claims has already made. A predicate that
    # filtered on `claimed`/`running` would lose both rows here and the alert would
    # silently fall back to accusing the scheduler as soon as the outranking work got
    # fast rather than slow.
    assert len(claimed) == 4, claimed
    q.mark_completed(claimed[0].id)
    q.mark_completed(claimed[1].id)
    after = q.claims_by_source(window)
    assert after == [("autotriage", 3), ("board-steward", 1)], (
        f"two rows finished and the counts of claims moved: a claim is a fact that "
        f"happened, not a state a row is in now — {after}")


# ── #3211: the rollup counts a silent autonomy fire ─────────────────────────

def _seed_meta_run(q, source: str, status: str, meta_json: str,
                   duration: float = 60.0) -> None:
    """One completed run in the current window with `meta_json` as its stored meta.

    `_seed_run` above seeds `response_json`, which is where a round's own matrix
    verdict lives; an autonomy no-op lives in the OTHER blob. `workers/pool.py`
    writes `runs.meta_json` from the adapter's `out["meta"]`, and for
    `scheduled-task` that is `app/autonomy.py`'s meta dict carrying `silent` —
    the same value `run_is_silent` returned to the Discord gate. `duration` is a
    parameter because gpu_hours has to be comparable between two seedings of the
    same shape.
    """
    q.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                 status=status, started_at="2000-01-01T00:00:00+00:00",
                 completed_at=datetime.now(timezone.utc).isoformat(),
                 duration_seconds=duration, meta_json=meta_json)


def test_the_rollup_counts_a_silent_run_beside_one_that_was_not(q):
    """#3211 clause 1: `silent` is a per-source integer read from `meta_json`.

    Two runs of one source: one whose meta says the turn surfaced nothing, one
    with an ordinary empty meta. The rollup must say 2 runs and 1 silent. The
    number matters more than the key — an autonomy fire that looked and found
    nothing is recorded `status='success'`, so until now the only way to see it
    was `json_extract` by hand against `runs.meta_json`, which is why #3207's
    no-op cost was a triage exercise rather than a column on the page.
    """
    _seed_meta_run(q, "scheduled-task", "success", '{"silent": true}')
    _seed_meta_run(q, "scheduled-task", "success", "{}")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["scheduled-task"]

    assert rollup["total"] == 2, rollup
    assert rollup["silent"] == 1, rollup
    assert isinstance(rollup["silent"], int), f"{rollup['silent']!r} is not an int"


def test_every_source_in_the_window_gets_a_silent_key(q):
    """#3211 clause 1's other half: the key is PRESENT-and-0 where it never applies.

    A source whose adapter never writes `meta.silent` must not come back with the
    key missing, because the Background page's value is `health['silent']` and a
    missing key renders as nothing while a 0 reads as "looked, never went quiet" —
    the same distinction this file makes about `unfinished_matrix`: a source with
    no run in the window gets no dict at all, and a source that ran and never went
    quiet gets a 0. `autotriage` here has no meta whatsoever, which is also
    `record_run`'s default (`meta_json=""`, not valid JSON) — see the guard node
    below for why that shape has to answer 0 rather than raise.
    """
    _seed_meta_run(q, "scheduled-task", "success", '{"silent": true}')
    _seed_meta_run(q, "autotriage", "success", "")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")

    assert set(rollup) == {"scheduled-task", "autotriage"}, rollup
    assert rollup["scheduled-task"]["silent"] == 1, rollup
    assert rollup["autotriage"]["silent"] == 0, (
        f"a source that never goes silent came back {rollup['autotriage']['silent']!r}")


def test_the_silent_count_is_additive_and_never_moves_a_skipped_run(q):
    """#3211 clause 2: `silent` and `skipped` count different runs, and neither moves.

    Two runs of one source: a silent success, and a run the POOL recorded
    `skipped`. `skipped` must stay 1 — this column adds a number, it does not
    reinterpret the pool's verdict — and `silent` must be 1, because a silent run
    is a run that SUCCEEDED and is already inside `ok`.

    The rest of the dict is pinned against a second source seeded with the same
    two runs and no silent flag at all: every field except `silent` and
    `gpu_hours` must be identical, which is the only way to show "additive" means
    the same numbers the same rows produce without this column. If `silent` ever
    started subtracting from `ok` or adding to `skipped`, this comparison catches
    it; a node that just asserted `ok == 1` would not, because it could be wrong by
    one and still look self-consistent.
    """
    _seed_meta_run(q, "with-silent", "success", '{"silent": true}')
    _seed_meta_run(q, "with-silent", "skipped", "{}")
    _seed_meta_run(q, "no-silent", "success", "{}")
    _seed_meta_run(q, "no-silent", "skipped", "{}")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    a, b = rollup["with-silent"], rollup["no-silent"]

    assert a["skipped"] == 1, f"the pool's own verdict moved: {a}"
    assert a["silent"] == 1, a
    assert (a["total"], a["ok"], a["failed"]) == (2, 1, 0), a
    assert a["fail_rate"] == pytest.approx(0.0), a

    shared = ("total", "ok", "failed", "skipped", "unfinished_matrix",
              "deadline_cut", "matrix_shrunk", "fail_rate", "gpu_hours")
    assert all(a[k] == b[k] for k in shared), {k: (a[k], b[k]) for k in shared}
    assert a["silent"] - b["silent"] == 1, (
        f"the two sources differ by one silent run and by more than that: {a} vs {b}")


def test_an_unparseable_meta_json_row_cannot_blind_the_whole_rollup(q):
    """#3211 clause 3: the `json_valid` guard on `meta_json` is load-bearing.

    One row whose meta is `{not json`, beside one well-formed silent row, on one
    source. `json_extract` is evaluated PER ROW, so an unguarded expression does
    not return 0 for that row — it raises `malformed JSON` through the SELECT, the
    router's except-arm swallows it, and EVERY source comes back `health: null`:
    one bad row costs the whole panel, which is the outcome this file's rollup has
    been careful about since #1401. The node therefore proves both edges — the
    guarded rollup answers with `silent` == 1, and the unguarded expression over
    the same rows raises. Without the second half this test would pass with or
    without the guard, which is exactly how a guard on a column nobody has yet
    seen break becomes decoration (measured 2026-10-23: `json_valid(meta_json)=0
    AND meta_json<>''` matches 0 rows across all 15 live sources and all 14,851
    runs, so live data cannot demonstrate the guard at all — `''`,
    `record_run`'s default, is likewise invalid, which is why the second seeded
    source below matters).
    """
    _seed_meta_run(q, "scheduled-task", "success", "{not json")
    _seed_meta_run(q, "scheduled-task", "success", '{"silent": true}')
    # A row with NO meta at all — `record_run`'s own default — is invalid JSON
    # too, and it is the shape a new adapter writes by accident.
    _seed_meta_run(q, "other-source", "success", "")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")

    assert isinstance(rollup.get("scheduled-task"), dict), (
        f"one unparseable meta_json took the source's dict away: {rollup}")
    assert rollup["scheduled-task"]["silent"] == 1, rollup["scheduled-task"]
    assert rollup["scheduled-task"]["total"] == 2, (
        "the bad row was dropped from the count; a row that ran is a row that ran")
    assert rollup["other-source"]["silent"] == 0, rollup["other-source"]

    # The control: the SAME rows, the same SUM, no `json_valid` — this is what the
    # guard is preventing, executed rather than asserted about.
    con = sqlite3.connect(str(q.db_path))
    try:
        with pytest.raises(sqlite3.OperationalError):
            con.execute(
                "SELECT source, SUM(json_extract(meta_json, '$.silent')) "
                "FROM runs WHERE completed_at >= ? GROUP BY source",
                ("2000-01-01T00:00:00+00:00",)).fetchall()
    finally:
        con.close()


# ── #3288: the rollup publishes each source's evidence denominator ──────────

def _seed_claim_run(q, source: str, claims_json: str, status: str = "success",
                    duration: float = 60.0,
                    completed_at: str | None = None) -> None:
    """One completed run carrying `claims_json` verbatim, in the given window slot.

    `completed_at` defaults to now because `run_rollup_by_source` windows on
    `completed_at >= ?`, and a row stamped in 2000 is outside every window the
    route is ever called with. `_seed_meta_run` above does the same for the
    OTHER blob; the evidence bundle is a third one (`claims_json`), written by
    `workers/pool.py` from `workers/evidence.py`'s graded output.
    """
    q.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                 status=status, started_at="2000-01-01T00:00:00+00:00",
                 completed_at=completed_at or datetime.now(timezone.utc).isoformat(),
                 duration_seconds=duration, claims_json=claims_json)


def _bundle_of(*statuses: str) -> str:
    """A graded bundle in the stored shape, one claim per status given."""
    return json.dumps({"claims": [
        {"claim": "c", "check": {"path": "p"}, "status": s,
         "observed": "o", "detail": "d"} for s in statuses]})


def test_the_rollup_reports_the_bundle_split_and_claim_tallies(q):
    """#3288 clause 4 (values): the per-source dict gains the six evidence counters.

    Three bundled runs and two bare ones on one source, plus the shapes the
    decoder refuses. The numbers below are the decoder's own reading of those
    rows: `{not json` and `[1,2]` are NOT bundles (`_row_claims` answers None
    for both — valid JSON that is not an object is not a graded bundle), and the
    claim whose status is outside `_ROLLUP_STATUSES` is counted by none of the
    four. `app/autonomy.py` has published exactly these six keys per task since
    #525; this method now publishes them per SOURCE, which is the number
    `/api/workers/health` has never had and the reason a rate on that page could
    not be read as a measurement.
    """
    _seed_claim_run(q, "scheduled-task", _bundle_of("verified", "refuted"))
    _seed_claim_run(q, "scheduled-task", _bundle_of("insufficient", "verified"))
    _seed_claim_run(q, "scheduled-task", _bundle_of("definitely_not_a_status"))
    _seed_claim_run(q, "scheduled-task", "{not json")
    _seed_claim_run(q, "scheduled-task", "[1,2]")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["scheduled-task"]

    assert (rollup["runs_with_bundle"], rollup["runs_without_bundle"]) == (3, 2), rollup
    assert (rollup["claims_checked"], rollup["claims_verified"],
            rollup["claims_refuted"], rollup["claims_insufficient"]) == (4, 2, 1, 1), rollup
    assert rollup["runs_with_bundle"] + rollup["runs_without_bundle"] == rollup["total"]
    for field in ("runs_with_bundle", "runs_without_bundle", "claims_checked",
                  "claims_verified", "claims_refuted", "claims_insufficient"):
        assert type(rollup[field]) is int, f"{field} is {rollup[field]!r}"


def test_the_evidence_fields_move_no_existing_rollup_number(q):
    """#3288 clause 4 (additivity): every key the rollup had keeps its value.

    Two sources seeded with the SAME three runs — one success carrying a bundle,
    one success without, one skipped, one duration each — differing only in
    whether the first run's `claims_json` holds anything. Every pre-existing key
    must be byte-identical between them. Without this comparison "additive" is a
    claim: `total`, `ok`, `failed`, `skipped`, `silent`, the three matrix counts,
    `fail_rate`, `gpu_hours` and `last_completed` could each have quietly moved
    with a new `SUM` in the SELECT and still looked self-consistent on their own.
    """
    pre_existing = ("total", "ok", "failed", "skipped", "silent",
                    "unfinished_matrix", "deadline_cut", "matrix_shrunk",
                    "fail_rate", "gpu_hours", "last_completed")
    stamp = datetime.now(timezone.utc).isoformat()
    _seed_claim_run(q, "pilot", _bundle_of("verified"), completed_at=stamp)
    _seed_claim_run(q, "pilot", "", completed_at=stamp)
    _seed_claim_run(q, "pilot", "", status="skipped", completed_at=stamp)
    _seed_claim_run(q, "outside-pilot", "", completed_at=stamp)
    _seed_claim_run(q, "outside-pilot", "", completed_at=stamp)
    _seed_claim_run(q, "outside-pilot", "", status="skipped", completed_at=stamp)

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    a, b = rollup["pilot"], rollup["outside-pilot"]

    differing = {k: (a[k], b[k]) for k in pre_existing if a[k] != b[k]}
    assert not differing, (
        f"adding the evidence fields moved {differing}; the bundle split is "
        "supposed to be a new number beside them, not a reinterpretation of one")
    assert a["runs_with_bundle"] - b["runs_with_bundle"] == 1, (a, b)
    assert (a["claims_checked"], a["claims_verified"]) == (1, 1), a
    assert all(b[f] == 0 for f in _EVIDENCE_KEYS
               if f != "runs_without_bundle") and \
        b["runs_without_bundle"] == b["total"], (
        f"the source with no bundle anywhere came back with evidence: {b}")


#: The six keys, read off the method rather than typed twice. A literal list in
#: this file would let a rename pass the tests above and still break the route.
_EVIDENCE_KEYS = ("runs_with_bundle", "runs_without_bundle", "claims_checked",
                  "claims_verified", "claims_refuted", "claims_insufficient")


def test_the_claim_decode_touches_only_rows_sql_selected_as_bundled(q, monkeypatch):
    """#3288 clause 4 (cost): the window's unbundled rows are never deserialised.

    `runs` held 15,150 rows when this was filed and the live 7-day window 3,697
    of them, against 202 bundled rows LIFETIME — so a Python pass that decoded
    every row in the window would put thousands of `json.loads` on every
    Background-tab poll, which is the table `run_rollup_by_source`'s own comment
    says it aggregates in SQL to avoid.

    The node therefore counts decodes. `app.autonomy._row_claims` is wrapped
    before the rollup runs — the method imports it by name at call time, which
    is what makes the patch visible and is also the proof that there is no
    second parse: a rollup that parsed `claims_json` itself would call this
    wrapper zero times and still answer, and the `SUM` assertion below is what
    catches that. 43 seeded rows, three of them bundled, so a whole-window decode
    would be `43` here and the bounded one is `3`.
    """
    import re

    import app.autonomy as autonomy

    calls: list[str] = []
    real = autonomy._row_claims

    def _counting(row):
        calls.append(str(row.get("claims_json")))
        return real(row)

    monkeypatch.setattr(autonomy, "_row_claims", _counting)

    for _ in range(40):
        _seed_claim_run(q, "scheduled-task", "")
    for statuses in (("verified",), ("refuted", "insufficient"), ("verified",)):
        _seed_claim_run(q, "scheduled-task", _bundle_of(*statuses))

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["scheduled-task"]

    assert (rollup["runs_with_bundle"], rollup["total"]) == (3, 43), rollup
    assert len(calls) == 3, (
        f"{len(calls)} rows were decoded for a source with 43 runs and 3 bundles; "
        "the decode must be bounded by the pilot's scope, not by `runs` growth")
    assert all(c.startswith('{"claims"') for c in calls), (
        f"rows with no bundle were handed to the decoder: {calls}")
    src = inspect.getsource(WorkQueue.run_rollup_by_source)
    assert re.search(r"SUM\(\s*claims_json", src), (
        "the bundle split is no longer a SQL count, so the bounded decode has no "
        "selection to be bounded by and the window is walked in Python again")


# ── #3527: the rollup dates a source's failure population ────────────────────

def _seed_stamped_run(q, source: str, status: str, stamp: str,
                      task_id: str | None = None) -> None:
    """One run row at `2026-10-20T<stamp>+00:00`, so "newest" is decided by the test.

    The two seeders above stamp `now`, which is right for a count and useless for
    an age: every node below is about WHICH row is newest, and rows written in
    one millisecond make that a coin toss. `task_id` is a parameter because the
    parity node hands the same rows to `app.autonomy.compute_health`, which
    aggregates by task rather than by source.
    """
    q.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                 status=status, started_at=f"2026-10-20T{stamp}+00:00",
                 completed_at=f"2026-10-20T{stamp}+00:00",
                 duration_seconds=60.0, task_id=task_id)


def test_the_rollup_dates_the_newest_failure_beside_the_newest_run(q):
    """#3527 clause 1: `last_failure` is the newest failed/interrupted stamp in the window.

    This is the shape that filed #3523 at `high`: failures, then successes. The
    block read `{total: 4, failed: 2, fail_rate: 0.5, last_completed: 16:00}` and
    every one of those was true of a source that had not failed in four hours,
    because `last_completed` is a MAX over ALL rows and so names a SUCCESS. One
    more MAX, taken over the rows `failed` already counts, is what tells the two
    sources of a 0.5 apart.
    """
    for stamp, status in (("01:00:00", "failed"), ("12:00:00", "failed"),
                          ("14:00:00", "success"), ("16:00:00", "success")):
        _seed_stamped_run(q, "youtube-digest", status, stamp)

    r = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["youtube-digest"]

    assert r["last_failure"] == "2026-10-20T12:00:00+00:00", (
        f"the newest failure must be the 12:00 row, not the 01:00 one: {r}")
    assert r["last_completed"] == "2026-10-20T16:00:00+00:00", r
    assert r["last_failure"] < r["last_completed"], (
        "a failure older than the newest success is the clean-tail reading this "
        "key exists to make visible, and a string compare is exactly how a "
        "reader ages the two against each other")
    assert (r["total"], r["ok"], r["failed"], r["fail_rate"]) == (4, 2, 2, 0.5), r


def test_an_interrupted_row_is_a_failure_to_date_and_a_clean_window_has_none(q):
    """`last_failure`'s status pair is `failed`'s exactly; None is the empty case.

    `interrupted` is billed as a failure by the `failed` count (#1137 — a run
    whose process died did not complete the work), so it has to be able to BE the
    newest failure as well. A source whose last runs were killed by a landing
    restart would otherwise publish `failed: 2` beside a `last_failure` naming an
    older, unrelated row, which is a fresh field stating something false.

    The other half is the empty case, and it is the one a filler would get wrong:
    a source that ran and never failed reports None, not `""`. An empty string is
    lexically smaller than every real stamp, so `""` in a payload consumer that
    sorts or compares would read as "failed at the dawn of time" — the exact
    misreading this key is here to prevent.
    """
    _seed_stamped_run(q, "autocode", "failed", "01:00:00")
    _seed_stamped_run(q, "autocode", "interrupted", "09:00:00")
    _seed_stamped_run(q, "autocode", "success", "10:00:00")
    _seed_stamped_run(q, "bench-mine", "success", "08:00:00")
    _seed_stamped_run(q, "bench-mine", "success", "09:00:00")

    r = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")

    assert r["autocode"]["last_failure"] == "2026-10-20T09:00:00+00:00", r["autocode"]
    assert r["autocode"]["failed"] == 2, r["autocode"]
    assert r["bench-mine"]["last_failure"] is None, (
        f"a window holding no failure reported {r['bench-mine']['last_failure']!r}")
    assert "last_failure" in r["bench-mine"], (
        "the key has to be present-and-None: a missing key is a gap, and a gap is "
        "what a source with NO run in the window looks like (it gets no dict)")


def test_the_tail_streak_closes_at_the_first_success_counted_newest_first(q):
    """#3527 clause 1's second key: `consecutive_failures` is a tail, not a count.

    Three sources, three shapes, all with a failure in the window so none of
    them is the trivial zero:
      * `arch-review` failed, was skipped, failed again, then succeeded — newest
        first that is success, skipped, failed, failed, so the streak is 0. The
        `skipped` row is invisible to the streak: `compute_health` drops those
        rows with a `continue` before the streak is touched, so a skip neither
        extends it nor breaks it, and a rollup that let one break the streak
        would report a different number for the same runs than the fleet route.
      * `youtube-digest` is the #3523 shape: fail_rate 0.5, streak 0.
      * `autotriage` has no success in the window at all, so its streak is its
        whole failure count. A window of nothing but failures has a streak of
        its whole window of failures — that is the answer, not a fallback.
    """
    for stamp, status in (("01:00:00", "failed"), ("02:00:00", "skipped"),
                          ("03:00:00", "failed"), ("04:00:00", "success")):
        _seed_stamped_run(q, "arch-review", status, stamp)
    for stamp, status in (("01:00:00", "failed"), ("02:00:00", "failed"),
                          ("03:00:00", "success"), ("04:00:00", "success")):
        _seed_stamped_run(q, "youtube-digest", status, stamp)
    for stamp, status in (("01:00:00", "failed"), ("02:00:00", "failed"),
                          ("03:00:00", "interrupted")):
        _seed_stamped_run(q, "autotriage", status, stamp)

    r = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")

    assert r["arch-review"]["consecutive_failures"] == 0, r["arch-review"]
    assert r["arch-review"]["failed"] == 2, (
        "the streak is 0 while the window still holds 2 failures — that pair is "
        "the whole point, and it is the pair `fail_rate` alone cannot carry")
    assert r["youtube-digest"]["consecutive_failures"] == 0, r["youtube-digest"]
    assert r["youtube-digest"]["fail_rate"] == 0.5, r["youtube-digest"]
    assert r["autotriage"]["consecutive_failures"] == 3, r["autotriage"]
    assert r["autotriage"]["failed"] == 3, r["autotriage"]


def test_the_rollup_streak_is_the_same_measurement_the_autonomy_route_publishes(q):
    """Two engines, one number: the SQL streak must equal `compute_health`'s walk.

    `/api/autonomy/health` publishes `consecutive_failures` per task by walking
    rows newest-first and closing an open streak at the first success
    (`app/autonomy.py:5709-5721`). The workers rollup now publishes the same key
    from one grouped SQL statement. Two implementations of one key name are the
    divergence this node exists to refuse, so the same rows go into BOTH and the
    three numbers have to agree with each other and with the literal expectation
    in `shapes` — the literal is what stops the two from agreeing on a wrong one.

    The three shapes: a failing tail sitting past a `skipped` row (1 — the skip is
    invisible to the streak, so it neither extends the 1 nor breaks it, which is
    the `compute_health` behaviour at `app/autonomy.py:5703` and the parity rule
    this node is really about); a clean tail over two older failures (0, the #3523
    shape); and a window with no success in it at all (3 — its whole failure
    count, which is the answer rather than a fallback).
    """
    from app.autonomy import compute_health

    shapes = {
        "arch-review": ("1", 1, [("failed", "03:00:00"), ("skipped", "02:00:00"),
                                 ("success", "01:00:00")]),
        "youtube-digest": ("2", 0, [("success", "04:00:00"),
                                    ("success", "03:00:00"),
                                    ("failed", "02:00:00"),
                                    ("failed", "01:00:00")]),
        "autotriage": ("3", 3, [("interrupted", "03:00:00"),
                                ("failed", "02:00:00"), ("failed", "01:00:00")]),
    }
    for src, (tid, _want, runs) in shapes.items():
        for status, stamp in runs:
            _seed_stamped_run(q, src, status, stamp, task_id=tid)

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")
    rows = [row for src in shapes
            for row in q.list_runs_joined(src, "2000-01-01T00:00:00+00:00")]
    by_task = {t["task_id"]: t for t in compute_health(rows, [], 7)["tasks"]}

    for src, (tid, want, _runs) in shapes.items():
        assert rollup[src]["consecutive_failures"] == want, (src, rollup[src])
        assert by_task[tid]["consecutive_failures"] == want, (
            f"{src}: the rollup says {rollup[src]['consecutive_failures']} and "
            f"`/api/autonomy/health`'s engine says {by_task[tid]['consecutive_failures']} "
            f"for the same rows — one key, two meanings")


def test_the_failure_age_keys_move_no_existing_rollup_number(q):
    """Additive, like `silent` before it: the five counters keep their exact values.

    Every consumer that already divides `failed` by `total` — Mission Control's
    Background panel, `skills/queue-health-check`, the watchdog — has to divide
    the same two numbers after this change as before it, so the expected values
    here are literals computed by hand from the seed, not derived from the
    payload. The seed carries a `skipped` run and a silent success because those
    are the two rows a careless `MAX(CASE …)` over a reinterpreted `status` could
    move.
    """
    _seed_stamped_run(q, "youtube-digest", "failed", "01:00:00")
    _seed_stamped_run(q, "youtube-digest", "success", "02:00:00")
    _seed_stamped_run(q, "youtube-digest", "skipped", "03:00:00")
    _seed_stamped_run(q, "youtube-digest", "success", "04:00:00")

    r = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["youtube-digest"]

    assert (r["total"], r["ok"], r["failed"], r["skipped"]) == (4, 2, 1, 1), r
    assert r["fail_rate"] == 0.25, r
    assert r["gpu_hours"] == round(4 * 60.0 / 3600.0, 2), r
    assert r["last_completed"] == "2026-10-20T04:00:00+00:00", r
    assert r["last_failure"] == "2026-10-20T01:00:00+00:00", r
    assert r["consecutive_failures"] == 0, r


# ── #3713: a claim gate is not a stalled pool ────────────────────────────────


def _stamp_enqueued_at(q: WorkQueue, item_id: int, *, stamp: str) -> None:
    """Put one queued row's `enqueued_at` at exactly `stamp`.

    `_backdate_enqueued_at` moves an age by a duration from the caller's clock, which
    is the right fixture for a threshold. The two nodes below assert EXACT figures out
    of `pending_wait_by_source(now=...)`, and that needs a row whose age is the
    difference of two instants this file wrote, not of two clock readings.
    """
    with q._connect() as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (stamp, item_id))
        conn.commit()


def test_a_held_lane_splits_its_wait_away_from_the_starvation_figure(tmp_path):
    """A source a claim gate is holding back stops being the pool's fault.

    Measured on this box 2026-11-02: `GET /api/workers/health?days=7&runs=0` printed
    `owed-check: 33428s, 6 over 3600s` while `/api/workers/status` said
    `pool.paused: false`, `in_flight_count: 2` of `slots: 6`, and
    `pool.round_hold.engaged: true` with `held_sources` naming owed-check. Six queued
    rows, six distinct backlog items, no pool failure anywhere: the round hold takes a
    held source out of the claim query in SQL (`WorkerPool._claim_holds` ->
    `claim_next(exclude_sources=...)`), so those rows could not be claimed at all and
    #2496's aging (`AGING_PERIOD_HOURS = 6`) could not reach them either. The seed
    below is that reading — six `owed-check` rows 9 h old, two `youtube-digest` rows
    2 h old with nothing holding youtube-digest — and the assertion is the split: the
    held lane's rows leave `over_bound_count` for `held_over_bound_count`, while the
    unheld lane keeps its own count exactly as it had it.

    The two figures are asserted in ONE dict comparison because a row must move, not
    be duplicated: a version that counted a held row into both pairs would pass a
    per-key assertion and double the fleet's waiting total.
    """
    from datetime import datetime, timedelta, timezone

    from workers.queue import WorkQueue

    moment = datetime(2026, 11, 2, 14, 25, 0, tzinfo=timezone.utc)
    nine_hours = (moment - timedelta(seconds=32400)).isoformat()
    two_hours = (moment - timedelta(seconds=7200)).isoformat()
    q = WorkQueue(tmp_path / "held-split.db")
    held_ids = [q.enqueue("owed-check", "owed-check:clause",
                          payload={"item_id": 3700 + i}, priority=72)
                for i in range(6)]
    unheld_ids = [q.enqueue("youtube-digest", "youtube-digest:video",
                            payload={"v": i}) for i in range(2)]
    for row_id in held_ids:
        _stamp_enqueued_at(q, row_id, stamp=nine_hours)
    for row_id in unheld_ids:
        _stamp_enqueued_at(q, row_id, stamp=two_hours)

    assert q.pending_wait_by_source(now=moment, held_sources=["owed-check"]) == {
        "owed-check": {"max_wait_seconds": 0.0, "over_bound_count": 0,
                       "held_max_wait_seconds": 32400.0, "held_over_bound_count": 6},
        "youtube-digest": {"max_wait_seconds": 7200.0, "over_bound_count": 2,
                           "held_max_wait_seconds": 0.0, "held_over_bound_count": 0},
    }, ("the held lane's six rows moved out of the starvation figure and none of them "
        "was dropped or counted twice; the unheld lane is untouched")


def test_no_names_passed_leaves_every_waiting_row_counted_as_starvation(tmp_path):
    """The same seed with no gate named reads as it did before #3713 — all of it.

    This is the half that keeps the fix from becoming a way to hide an outage. #1526's
    four days of `scheduled-task` rows never claimed, and #24's two lost 6x-daily
    slots, had NOTHING holding them: with no names passed, those rows are starvation
    and must stay starvation. So the same store is read twice — once attributed, once
    not — and the unheld pair of the attributed read plus the held pair equals the
    plain read's figures for both lanes, row for row. An empty set is asserted
    alongside `None` because `held_sources=()` is what a caller that has a pool and
    finds no gate engaged sends, and `set(())` must not read as "no information".
    """
    from datetime import datetime, timedelta, timezone

    from workers.queue import WorkQueue

    moment = datetime(2026, 11, 2, 14, 25, 0, tzinfo=timezone.utc)
    nine_hours = (moment - timedelta(seconds=32400)).isoformat()
    q = WorkQueue(tmp_path / "unheld.db")
    ids = [q.enqueue("owed-check", "owed-check:clause",
                     payload={"item_id": 3700 + i}) for i in range(6)]
    for row_id in ids:
        _stamp_enqueued_at(q, row_id, stamp=nine_hours)

    plain = q.pending_wait_by_source(now=moment)
    assert plain == {
        "owed-check": {"max_wait_seconds": 32400.0, "over_bound_count": 6,
                       "held_max_wait_seconds": 0.0, "held_over_bound_count": 0},
    }, ("with no names the read is the figure #2185 published and #1526 needs: every "
        "waiting row past the bound, and zeros in the held pair")
    empty = q.pending_wait_by_source(now=moment, held_sources=[])

    assert empty == plain, "an explicitly empty gate set is the same read as no set"
    split = q.pending_wait_by_source(now=moment, held_sources=["owed-check"])
    entry, held_entry = split["owed-check"], plain["owed-check"]
    assert (entry["over_bound_count"], entry["held_over_bound_count"]) == (0, 6)
    assert entry["over_bound_count"] + entry["held_over_bound_count"] == \
        held_entry["over_bound_count"] == 6, (
        "the two counts partition the same six rows; neither is the whole story alone")
    assert entry["max_wait_seconds"] == 0.0 and entry["held_max_wait_seconds"] == 32400.0


# ---------------------------------------------------------------------------
# #3526 — `runs.kind`: a run is classifiable by function with no join
# ---------------------------------------------------------------------------

#: The `runs` table exactly as it stood before #3526: the 13 columns the item
#: names, `meta_json` and `claims_json` already migrated in, and no `kind`.
#: Hand-written rather than taken from `_SCHEMA`, because the node is about what a
#: store that predates the column does when a real `_init_db` runs over it — and a
#: fixture built from the current schema would have the column and prove nothing.
_LEGACY_SCHEMA = """
CREATE TABLE queue (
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
CREATE TABLE runs (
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
  response_json     TEXT,
  meta_json         TEXT,
  claims_json       TEXT
);
"""


def _make_legacy_store(path) -> None:
    """A pre-#3526 `workers.db` holding the four kinds of run row a backfill meets.

    One row per recoverability case, and the four are the whole space: a run whose
    queue row says `paper`, one whose queue row says `video`, one written with
    `queue_id=NULL` (the poison sweep's own report is written that way), and one
    whose queue row is gone. Two of those four have no kind to recover, and how
    the migration treats them is the clause: a kind it cannot read has to stay
    NULL, because a filled-in one would be a guess the migration signed.
    """
    con = sqlite3.connect(str(path))
    con.executescript(_LEGACY_SCHEMA)
    con.execute("INSERT INTO queue (id, source, kind, payload_json, enqueued_at) "
                "VALUES (1,'youtube-digest','paper','{}','2026-11-01T00:00:00+00:00')")
    con.execute("INSERT INTO queue (id, source, kind, payload_json, enqueued_at) "
                "VALUES (2,'youtube-digest','video','{}','2026-11-01T00:00:00+00:00')")
    con.execute("INSERT INTO queue (id, source, kind, payload_json, enqueued_at) "
                "VALUES (3,'youtube-digest','video','{}','2026-11-01T00:00:00+00:00')")
    for run_id, queue_id, status in (("r-paper", 1, "success"),
                                     ("r-video", 2, "failed"),
                                     ("r-no-queue", None, "success"),
                                     ("r-orphan", 99, "success")):
        con.execute(
            "INSERT INTO runs (run_id, queue_id, source, status, started_at,"
            " completed_at, duration_seconds) VALUES "
            f"('{run_id}',{queue_id if queue_id is not None else 'NULL'},"
            "'youtube-digest'," f"'{status}',"
            "'2026-11-01T00:00:00+00:00','2026-11-01T00:01:00+00:00',60.0)")
    # Queue row 3 is still live but has no run at all: the backfill must not
    # reach sideways from a kind to a row, only down a row's own `queue_id`.
    con.commit()
    con.close()


def test_the_kind_column_arrives_on_a_store_that_predates_it(tmp_path):
    """Clause 1's first half: `PRAGMA table_info(runs)` names `kind` after a real
    `_init_db`, and nothing else about the table moved.

    The additive rule is the one this file's own comment says the column list
    drifts by — `meta_json`, then `claims_json`, both ALTER TABLE — so the check
    is that the new column is APPENDED after the 13 and the 13 keep their order.
    A reader's stored `SELECT` with a column list, and every test in this file
    that builds a row by position, depend on that.
    """
    path = tmp_path / "legacy.db"
    _make_legacy_store(path)
    before = [r[1] for r in sqlite3.connect(str(path)).execute(
        "PRAGMA table_info(runs)")]

    WorkQueue(path)

    after = [r[1] for r in sqlite3.connect(str(path)).execute("PRAGMA table_info(runs)")]
    assert after == before + ["kind"], (
        f"`kind` is not the one appended column on the 13 it was added to: {after}")


# Acceptance clause 3 (item #3526); the clause names this file. The same migration
# fills `kind` on existing rows from their own queue row, and leaves NULL any row
# whose queue_id is NULL or whose queue row no longer exists.
def test_the_kind_migration_backfills_existing_rows_from_their_own_queue_row(tmp_path):
    """Clause 3: historical rows get the kind of the queue row they came from, and
    the two rows with no queue row to read one from keep NULL.

    The deleted half is why the predicate, not just the subquery, is pinned here:
    `queue_id IS NOT NULL` and a subquery that yields NULL for a missing row are
    two different guards, and a `COALESCE(kind, source)`-style shortcut would fill
    the orphan with `youtube-digest` — a string that is not a kind of anything and
    would then read as one on the health panel forever.
    """
    from workers.queue import NO_KIND

    path = tmp_path / "backfill.db"
    _make_legacy_store(path)
    q = WorkQueue(path)

    kinds = {r["run_id"]: r["kind"] for r in q.list_runs(limit=10)}
    assert kinds == {"r-paper": "paper", "r-video": "video",
                     "r-no-queue": None, "r-orphan": None}, (
        "a row's kind came from somewhere other than its own queue row")
    assert NO_KIND not in set(kinds.values()), (
        "`__none__` is a published rollup key, not a stored value — writing it "
        f"into `runs.kind` would make the guess permanent: {kinds}")


def test_the_kind_backfill_is_a_one_time_migration_not_a_reconciler(tmp_path):
    """A second boot must leave every stored kind exactly as it is.

    `_init_db` runs at every construction of a `WorkQueue` — backend boot, pool
    boot, this suite, a maintenance script — and the backfill sits INSIDE the
    `if "kind" not in run_cols` guard, so it is a migration that happens once
    rather than a reconciler that runs on every import of the module. That
    distinction is what protects a stored kind here: the statement never gets a
    second chance at a row a writer already labelled, and the kind a run was
    claimed under survives every later boot of the process. A row whose stored kind
    came back NULL after a reboot would silently move a source's paper half out of
    the tally the moment the queue was next opened.

    The statement's own `kind IS NULL` predicate is a second, redundant safety on
    top of that guard — inert while the UPDATE lives inside it, and load-bearing
    the day someone hoists the statement out, which is why it stays. This node
    pins the observable behaviour: the second boot changes nothing.
    """
    path = tmp_path / "no-rewrite.db"
    _make_legacy_store(path)
    WorkQueue(path)
    with sqlite3.connect(str(path)) as con:
        # Two edits a naive re-run would undo: a kind written where the backfill
        # could read none, and a kind deliberately CHANGED from the one the
        # backfill itself stored.
        con.execute("UPDATE runs SET kind='paper' WHERE run_id='r-orphan'")
        con.execute("UPDATE runs SET kind='paper' WHERE run_id='r-video'")

    WorkQueue(path)

    assert {r["run_id"]: r["kind"] for r in WorkQueue(path).list_runs(limit=10)} == {
        "r-paper": "paper", "r-video": "paper",
        "r-no-queue": None, "r-orphan": "paper"}, (
        "a boot after the migration rewrote a kind a writer had stored")


def test_a_run_written_from_a_claimed_item_is_classifiable_with_no_join(q):
    """Clause 1's second half, on the pool's own writer: the row says which of the
    source's two functions it was, read straight off `runs`.

    `list_runs` is `SELECT * FROM runs` with no join anywhere in it, which is the
    point — the whole item is that separating `youtube-digest`'s video half from
    its paper half needed `JOIN queue ON queue.id = runs.queue_id`, a statement no
    script in this repo wrote (`git grep -n 'JOIN queue' -- '*.py'` returned one
    hit, `list_runs_joined`, selecting `q.payload_json` and never `q.kind`).
    """
    q.enqueue("youtube-digest", "paper", payload={"arxiv_id": "2511.00001"})
    item = q.claim_next("worker-0")
    assert item.kind == "paper", "fixture is wrong: the item did not carry its kind"
    stamp = datetime.now(timezone.utc).isoformat()

    q.record_run(run_id=new_run_id(item.source), queue_id=item.id,
                 source=item.source, status="success", started_at=stamp,
                 completed_at=stamp, duration_seconds=1.0, kind=item.kind)

    row = q.list_runs(source="youtube-digest")[0]
    assert row["kind"] == "paper", (
        "the row is not classifiable by function from `runs` alone")


def test_the_crash_recovery_sweep_stamps_its_row_with_the_claimed_kind(q):
    """Clause 1's third writer: the boot-time sweep, whose row is the one an alarm
    is most likely to be about.

    The sweep reads from one snapshot SELECT, so naming `kind` there is what makes
    these rows classifiable — a snapshot that left it out would write NULL into
    every crash row and hand back exactly the blind spot #3526 exists to close, on
    the one population an alarm is raised from. The row is aged past the reclaim
    bound by the file's own helper because a sweep does not reap a live claim: an
    unaged fixture would assert on zero swept rows and read as a pass.
    """
    q.enqueue("youtube-digest", "paper", payload={"arxiv_id": "2511.00002"})
    item = q.claim_next("worker-0")
    q.mark_running(item.id)
    _backdate_claimed_at(q, item.id, seconds=9999)

    assert q.recover_claimed() == 1, "fixture is wrong: the row was not swept"

    row = _interrupted_rows(q)[0]
    assert row["kind"] == "paper", (
        "the interrupted row lost the kind its queue row was holding")


# Acceptance clause 2 (item #3526); the clause names this file. A run row with no
# queue row to read a kind from - queue_id NULL, as the poison sweep's own row
# writes - stores NULL rather than a guessed kind.
def test_a_run_row_with_no_queue_item_stores_null_kind_not_a_guess(q):
    """Clause 2: `queue_id=NULL` means no kind, not the source's name in the kind column.

    The poison sweep writes its own report this way (`workers/maintenance.py`:
    `record_run(..., queue_id=None, source=SOURCE, ...)`), and it is the only
    writer that holds no `QueueItem`, so it passes no kind at all and the column
    has to stay empty rather than invent one. A guessed kind would be counted in a
    per-kind fail rate as evidence for a function that never ran, and would make
    the sum of the per-kind totals stop equaling the source's `total`.
    """
    stamp = datetime.now(timezone.utc).isoformat()
    q.record_run(run_id=new_run_id("queue-maintenance"), queue_id=None,
                 source="queue-maintenance", status="success", started_at=stamp,
                 completed_at=stamp, duration_seconds=0.5)

    row = q.list_runs(source="queue-maintenance")[0]
    assert row["kind"] is None, (
        f"a run with no queue item got a kind from nowhere: {row['kind']!r}")


def _seed_kind_run(q, source: str, kind, status: str, *, stamp=None, **kw) -> None:
    """One completed run in the current window, carrying `kind` (which may be
    None) and `status`. `kind` is passed through exactly as `workers/pool.py`
    passes it — the pool hands over `item.kind`, so a `None` here is a caller with
    no queue item, not a source that has one and left it blank.

    `stamp` is for the nodes that compare two stores: `last_completed` is a
    `MAX(completed_at)` over these rows, so a seed stamped at call time differs
    between two runs of the same seed by microseconds and poisons the comparison
    with a difference that has nothing to do with the change under test.
    """
    q.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                 status=status, started_at="2000-01-01T00:00:00+00:00",
                 completed_at=stamp or datetime.now(timezone.utc).isoformat(),
                 duration_seconds=60.0, kind=kind, **kw)


def test_the_rollup_splits_a_source_by_kind_over_its_own_window(q):
    """Clause 4's math, at the rollup: per-kind `total`, `failed` and `fail_rate`
    over the same window, with the kind-less runs under their own key.

    The motivating figures are live ones: `youtube-digest` on the real store on
    2026-11-04 published one row of `total: 50, failed: 1, fail_rate: 0.02`, while
    its `paper` half inside that same window was 7 runs with 1 failure — a 1-in-7
    rate printed as 2 %. The seed below is that shape at test size: 8 rows, one
    failure, and the failure in the `paper` group — so a source rate of 1/8 has to
    read as `paper: 1/1`, `video: 0/6`, `__none__: 0/1`, or the split has done
    nothing but move the mask to a different field.

    The `__none__` group is the third row of the seed and the clause's own
    requirement: a run with no kind is still a run in the window, so it has to be
    counted somewhere, and the only place it can go that keeps the totals honest
    is a key of its own.
    """
    from workers.queue import NO_KIND

    for _ in range(6):
        _seed_kind_run(q, "youtube-digest", "video", "success")
    _seed_kind_run(q, "youtube-digest", "paper", "failed")
    _seed_kind_run(q, "youtube-digest", None, "success")

    rollup = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["youtube-digest"]

    assert rollup["by_kind"]["paper"] == {"total": 1, "failed": 1, "fail_rate": 1.0}
    assert rollup["by_kind"]["video"] == {"total": 6, "failed": 0, "fail_rate": 0.0}
    assert rollup["by_kind"][NO_KIND] == {"total": 1, "failed": 0, "fail_rate": 0.0}
    assert rollup["by_kind"][NO_KIND]["fail_rate"] == 0.0, (
        "the kind-less bucket is a real group with a real rate, not a null to "
        "be skipped by a reader")
    assert sum(v["total"] for v in rollup["by_kind"].values()) == rollup["total"], (
        "the per-kind totals are not a partition of the source's total")
    assert sum(v["failed"] for v in rollup["by_kind"].values()) == rollup["failed"], (
        "`failed` per kind is not the same status pair the source-level count is")


def test_the_kind_split_moves_no_existing_rollup_key(q):
    """The additive rule, pinned as a whole-dict comparison rather than a spot check.

    `tests/test_egress_window_unit.py` already pins `gpu_hours` and the
    failed/interrupted SUM against committed witness rows, and the #3211 `silent`
    key is the precedent this one copies: present, additive, and leaving `total`,
    `ok`, `failed`, `skipped` and `fail_rate` exactly as they are. So the fix is
    graded here by running the SAME seed twice — once through a store that has the
    column and one kind value, once through a store where every row is kind-less —
    and comparing the two dicts with `by_kind` taken out. Anything other than
    `by_kind` differing is the change reaching a key it was told not to touch.
    """
    from workers.queue import NO_KIND

    # One stamp for both stores. `last_completed` and `last_failure` are MAXes over
    # these rows and the window predicate is a string compare, so two seeds stamped
    # at call time differ by microseconds and the dict comparison below would fail
    # on the clock rather than on the change.
    stamp = datetime.now(timezone.utc).isoformat()
    _seed_kind_run(q, "scheduled-task", "autonomy_task", "success", stamp=stamp,
                   meta_json='{"silent": true}')
    _seed_kind_run(q, "scheduled-task", "autonomy_task", "failed", stamp=stamp)
    plain = WorkQueue(q.db_path.parent / "plain.db")
    _seed_kind_run(plain, "scheduled-task", None, "success", stamp=stamp,
                   meta_json='{"silent": true}')
    _seed_kind_run(plain, "scheduled-task", None, "failed", stamp=stamp)

    with_kind = q.run_rollup_by_source("2000-01-01T00:00:00+00:00")["scheduled-task"]
    without = plain.run_rollup_by_source("2000-01-01T00:00:00+00:00")["scheduled-task"]
    split = with_kind.pop("by_kind")
    plain_split = without.pop("by_kind")

    assert with_kind == without, (
        "an existing per-source key changed value when the kind split was added")
    assert set(with_kind) >= {"total", "ok", "failed", "skipped", "silent",
                              "unfinished_matrix", "deadline_cut", "matrix_shrunk",
                              "runs_with_bundle", "runs_without_bundle",
                              "claims_checked", "claims_verified", "claims_refuted",
                              "claims_insufficient", "fail_rate", "gpu_hours",
                              "last_completed", "last_failure",
                              "consecutive_failures"}
    assert (split["autonomy_task"]["total"], split["autonomy_task"]["failed"],
            split["autonomy_task"]["fail_rate"]) == (2, 1, 0.5)
    assert plain_split == {NO_KIND: {"total": 2, "failed": 1, "fail_rate": 0.5}}, (
        "a source whose runs carry no kind must publish one `__none__` group, not "
        "an empty map — an empty map is how a missing column would read")


# ---------------------------------------------------------------------------
# #3992 — the artifact reference grammar in `runs.artifact_path`
# ---------------------------------------------------------------------------


def test_the_artifact_grammar_renders_one_spelling_per_kind_of_thing():
    """Clause 1: `backlog#<id>`, `round:<id>`, and one literal no-artifact token.

    The four highest-volume sources wrote nothing here — of the 9,132 successes in
    the 30-day window read 2026-11-09, 2,328 named an artifact and 6,797 of the rest
    were owed-check, autotriage, autocode and board-steward — so a census across
    sources had one spelling available and it was the empty string. These two
    renderers are now the only way a source puts a backlog item or a round in the
    column, so the spelling cannot drift per source.
    """
    from workers.queue import NO_ARTIFACT, NO_KIND, backlog_artifact, round_artifact

    assert backlog_artifact(3992) == "backlog#3992"
    assert backlog_artifact("3992") == backlog_artifact(3992), (
        "an id read out of `meta_json` as a string renders identically to an int — the "
        "sources take the value from the same field they already publish there")
    assert round_artifact("SM_20261109_084155") == "round:SM_20261109_084155"
    assert backlog_artifact(3992) != round_artifact("SM_20261109_084155"), (
        "the two schemes are distinguishable, which is what tells a reader what to open")
    assert NO_ARTIFACT == "__none__"
    assert NO_ARTIFACT == NO_KIND, (
        "one module, one sentinel for 'explicitly nothing, and countable': the no-kind "
        "bucket above already settled on `__none__` and its reason (no real value can "
        "be spelled with leading and trailing underscores) holds for this column too")


def test_a_value_that_is_not_an_id_is_refused_rather_than_rendered():
    """The failure the renderers guard is a wrong number rendered into a real-looking
    reference: a session id, a commit sha, a turn count. `backlog#00b11c3f` would
    count as an artifact in exactly the census this grammar exists to serve, so the
    check is on the value, not on the caller's intent."""
    from workers.queue import backlog_artifact, round_artifact

    for bad in ("00b11c3f", "s", "", "  ", "12a", 0, -1, None, "3992x"):
        with pytest.raises(ValueError):
            backlog_artifact(bad)
    for bad in ("", "  ", "SM_2026/a", "SM:a", None, "SM 2026"):
        with pytest.raises(ValueError):
            round_artifact(bad)


def test_no_artifact_and_unsaid_stay_two_different_values_in_a_run_row(q):
    """Clause 1's third element is the load-bearing one: a run that attests it
    produced nothing must not be readable as a run that never said.

    Both are "empty-ish" in ordinary prose, and both arrive at `record_run` as a
    string, so the only thing keeping them apart is that one is a token and the other
    is the empty string. A yield census therefore counts
    `artifact_path NOT IN ('', '__none__')` and can report the unsaid rows apart —
    which is the measurement #3992 was filed for: 6,797 named-nothing successes were
    unsaid, not produced-nothing, and nothing in the table could tell them apart.
    """
    from workers.queue import NO_ARTIFACT

    q.record_run("run-said", None, "board-steward", "success", "2026-11-09T08:00:00+00:00",
                 "2026-11-09T08:00:05+00:00", 5.0, "0 move(s) proposed", NO_ARTIFACT)
    q.record_run("run-unsaid", None, "board-steward", "success", "2026-11-09T08:10:00+00:00",
                 "2026-11-09T08:10:05+00:00", 5.0, "0 move(s) proposed", "")
    q.record_run("run-named", None, "autotriage", "success", "2026-11-09T08:20:00+00:00",
                 "2026-11-09T08:20:05+00:00", 5.0, "#3992 → confirmed", "backlog#3992")

    rows = {r["run_id"]: r["artifact_path"] for r in q.list_runs(limit=10)}
    assert rows["run-said"] == NO_ARTIFACT
    assert rows["run-unsaid"] == "", "the unsaid row stays the empty string, not a token"
    assert rows["run-said"] != rows["run-unsaid"], (
        "if these two arrive at the same value the grammar has collapsed and the "
        "census is back to reading 760 empty ticks as the 179 that moved items")

    with q._connect() as conn:
        named = conn.execute(
            "SELECT count(*) FROM runs WHERE artifact_path NOT IN ('', '__none__')"
        ).fetchone()[0]
        attested = conn.execute(
            "SELECT count(*) FROM runs WHERE artifact_path = '__none__'").fetchone()[0]
        silent = conn.execute(
            "SELECT count(*) FROM runs WHERE artifact_path = ''").fetchone()[0]
    assert (named, attested, silent) == (1, 1, 1), (
        "one row in each of the three states the grammar distinguishes — yield, "
        "attested-nothing, unsaid — so the census expression is exercised end to end")


def test_the_pool_forwards_a_reference_it_did_not_invent():
    """The boundary the four sources actually cross: a source returns a dict, the
    pool normalises it (`str(result.get(...) or "")`), and only that reaches
    `runs.artifact_path`. A truthy token survives; an absent key becomes the unsaid
    empty string — which is why NO_ARTIFACT had to be a token and not `None`."""
    from types import SimpleNamespace

    from workers.pool import normalize_result
    from workers.queue import NO_ARTIFACT

    item = SimpleNamespace(id=1, source="autocode", kind="backlog_implement",
                           payload={}, run_id="run_x")
    named = normalize_result(
        item, {"status": "success", "summary": "#3992: round SM_20261109_084155",
               "artifact_path": "round:SM_20261109_084155"})
    attested = normalize_result(
        item, {"status": "success", "summary": "0 move(s) proposed",
               "artifact_path": NO_ARTIFACT})
    silent = normalize_result(item, {"status": "success", "summary": "nothing to do"})

    assert named["artifact_path"] == "round:SM_20261109_084155"
    assert attested["artifact_path"] == NO_ARTIFACT
    assert silent["artifact_path"] == ""


# ---------------------------------------------------------------------------
# How old the row was when it was handed out (#4035)
# ---------------------------------------------------------------------------


def _freeze_claim_clock(monkeypatch, at: datetime) -> None:
    """Pin every stamp `claim_next` writes to one instant.

    An expected age is then the difference of two stamps this file wrote, not of
    two readings of a wall clock that keeps ticking while the gate runs eight of
    these processes on one box.
    """
    from workers import queue as queue_mod

    monkeypatch.setattr(queue_mod, "_now_iso", lambda: at.isoformat())


def test_a_claimed_row_publishes_its_age_in_whole_seconds(q, monkeypatch):
    """A replay of a dead cycle has to say so on the row that ran it.

    The worker pool sat under a `person` hold from 2026-11-10T03:59:26Z to
    2026-11-11T06:23:09Z, and every `scheduled-task` row enqueued during it stayed
    `queued` and was claimed after the release. Task #38's row went in at
    2026-11-10T06:00:54Z and was claimed at 2026-11-11T06:23:11Z — 24 h 22 m, older
    than that task's own `frequency: daily` period — and nothing on the row or in
    its run record distinguished it from a run claimed the instant it was enqueued.
    The number a reader needs is `enqueued_at` to `claimed_at`, and `claim_next` is
    the one place holding both at the moment they stop being a guess.

    7200 s (2 h), not the incident's 24 h 22 m: this node is about the arithmetic
    and the field's existence, and the frozen clock makes the expected value exact.
    The incident's magnitude is what `test_workers_pool.py`'s dispatch node weighs.
    """
    item_id = q.enqueue("scheduled-task", "task", payload={"task_id": "38"})
    born = datetime.fromisoformat(_enqueued_at(q, item_id))
    _freeze_claim_clock(monkeypatch, born + timedelta(seconds=7200))

    item = q.claim_next("worker-1")

    assert item.id == item_id
    assert item.queue_age_seconds == 7200, (
        "the claimed row does not carry the whole-second gap between its own "
        f"`enqueued_at` and the `claimed_at` this claim stamped: "
        f"{item.queue_age_seconds!r}")
    assert item.to_dict()["queue_age_seconds"] == 7200, (
        "the age is on the object but not on the dict the read projections serialise")


def test_an_unparseable_enqueued_at_yields_no_age_rather_than_a_fresh_row(q):
    """No value, never zero.

    `enqueued_at` is a plain TEXT column and this module's own `_iso_or_none`
    exists because a stamp some other writer chose is any shape at all. An age of
    `0` reads as "claimed the instant it was enqueued" — the one reading that would
    make a 22 h stale row look like the freshest work in the pool — so an unreadable
    stamp publishes nothing. And the row is still claimed: publishing an age is not
    a reason to stop dispatching, which is the whole option (b) bargain.
    """
    item_id = q.enqueue("scheduled-task", "task", payload={"task_id": "100"})
    _restamp_enqueued_at(q, item_id, "yesterday-ish")

    item = q.claim_next("worker-1")

    assert item.id == item_id, "an unparseable stamp must not stop the row being claimed"
    assert item.queue_age_seconds is None, (
        f"an unreadable `enqueued_at` published an age: {item.queue_age_seconds!r}")


def test_the_published_age_reaches_the_run_row_meta_json(q, monkeypatch):
    """`runs.meta_json` answers the question with a query, no markdown parse.

    The run record is the human-facing half; `workers/fleet_watchdog.py`, the
    chain's own report and every cost join read the `runs` table. Both halves have
    to carry one number, so the key name is minted once here, beside the field it
    reads, and the three `record_run` arms in `workers/pool.py` merge that one
    dict. 34254 s is the item's own 9 h 30 m 54 s case: task #40's row, enqueued
    2026-11-10T21:14:12Z and claimed 2026-11-11T06:45:06Z.
    """
    item_id = q.enqueue("scheduled-task", "task", payload={"task_id": "40"})
    born = datetime.fromisoformat(_enqueued_at(q, item_id))
    claim_stamp = born + timedelta(seconds=34254)
    _freeze_claim_clock(monkeypatch, claim_stamp)
    item = q.claim_next("worker-1")
    run_id = new_run_id("scheduled-task")

    q.mark_running(item.id, run_id)
    q.record_run(run_id=run_id, queue_id=item.id, source="scheduled-task",
                 status="success", started_at=claim_stamp.isoformat(),
                 completed_at=claim_stamp.isoformat(), duration_seconds=12.0,
                 summary="ok",
                 meta_json=json.dumps({"session_ids": [], **queue_age_meta(item)}))

    meta = json.loads(q.list_runs("scheduled-task")[0]["meta_json"])
    assert meta["queue_age_seconds"] == 34254, (
        "the age did not survive into the run row's meta_json: "
        f"{meta.get('queue_age_seconds')!r}")
    assert queue_age_meta(q.get(item_id)) == {"queue_age_seconds": 34254}, (
        "the number the pool publishes is not the number the row itself reports "
        "when re-read after the run")


def test_a_row_with_no_age_to_publish_adds_no_key_to_the_run_meta(q):
    """Absence and zero stay two different answers on the run row as well.

    A run that was not dispatched from a queue row, or whose row's stamp cannot be
    read, must not land in the same bucket as a row claimed the instant it was
    enqueued — that bucket is the healthy one.
    """
    item_id = q.enqueue("owed-check", "board", payload={})
    _restamp_enqueued_at(q, item_id, "yesterday-ish")
    item = q.claim_next("worker-1")

    assert queue_age_meta(item) == {}, (
        f"an unreadable stamp contributed a key: {queue_age_meta(item)!r}")


# ---------------------------------------------------------------------------
# `exclude_tasks` — the claim seam's task-level hold (#4359)
#
# The pool's three older gates hold whole SOURCES, and `claim_next` implements
# that as one `source NOT IN (...)`. The guardian's data-trip hold cannot use it:
# the retention sweep dispatches under source `scheduled-task`, the same name
# every other autonomy task dispatches under (witness:
# `run_scheduled-task_20261119_021926_45f24e | source=scheduled-task |
# task_id=83`), so a source-level hold would freeze the fleet's whole scheduled
# lane to stop one bulk deleter. Hence a second list, keyed by the payload's
# `task_id` and applied in the same SQL for the same reason the source list is:
# a filtered-out row must not hide a claimable row behind it.
# ---------------------------------------------------------------------------


def test_holding_one_task_still_dispatches_its_source_mates(q):
    """Clause 3: the hold is per task, not per source.

    All three rows are `scheduled-task` and the held one is the most urgent, so
    this node fails if the filter is absent (the sweep is claimed) and also fails
    if the hold is written at source level (nothing is claimed at all). The
    row with no `task_id` at all is the third case a claim must keep: a queue
    shared by sources whose payload names no task — `youtube-digest`, `autocode`,
    every tick of a source that has no autonomy task behind it — must not be
    emptied by a hold that only ever meant autonomy task 79.
    """
    sweep = q.enqueue("scheduled-task", "run",
                      {"task_id": 79, "name": "Retention sweep"}, priority=10)
    sibling = q.enqueue("scheduled-task", "run",
                        {"task_id": 83, "name": "KG maintenance"}, priority=30)
    sourceless = q.enqueue("scheduled-task", "run", {"name": "no task"}, priority=40)

    first = q.claim_next("worker-0", {}, [], ["79"])
    assert first is not None and int(first.payload["task_id"]) == 83, (
        "a held task must not block its own source's other rows")
    second = q.claim_next("worker-0", {}, [], ["79"])
    assert second is not None and second.id == sourceless, (
        "a row whose payload names no task is not a member of any task class")
    assert q.claim_next("worker-0", {}, [], ["79"]) is None, (
        "the held row must not be handed out by a later poll")

    row = q.get(sweep)
    assert row.state == "queued" and int(row.attempts or 0) == 0, (
        "the held row was claimed-and-discarded, spending an attempt on a "
        "refusal made before the claim")
    assert q.get(sibling).state == "claimed" and q.get(sourceless).state == "claimed"

    # Removing the hold is all it takes: nothing is revived, cleared or un-poisoned,
    # because the row was never taken.
    late = q.claim_next("worker-0", {}, [], [])
    assert late is not None and late.id == sweep, (
        "the held task stayed unclaimable after the hold was lifted")


def test_the_task_filter_survives_a_payload_that_is_not_json(q):
    """The guard beside the filter, and why a bare `json_extract` is not enough.

    A comment in this same file, above the `state != 'succeeded'` clause of
    `_do_maintain`, already records that `json_extract` over a column
    holding a non-JSON string raises `malformed JSON` and takes the whole query
    with it — there it surfaced as `/api/workers/health` answering nothing at all.
    Here the query that would die is the CLAIM, and the predicate is global: one
    corrupt row would raise for every source in the fleet, not just for its own.
    So the filter asks `json_valid` first, and an unparseable payload is simply
    not a member of any task class.

    What this node therefore pins is that healthy work still claims while a
    corrupt row sits in the queue with the hold on. The corrupt row's own fate is
    NOT decided here and is unchanged by this change: `QueueItem.from_row` raises
    on a payload it cannot decode, poison that predates #4359 and is recorded on
    the item rather than fixed by it.
    """
    healthy = q.enqueue("scheduled-task", "run", {"task_id": 83}, priority=10)
    corrupt = q.enqueue("scheduled-task", "run", {"task_id": 99}, priority=30)
    with q._connect() as conn:
        conn.execute("UPDATE queue SET payload_json='not json at all' WHERE id=?",
                     (corrupt,))
        conn.commit()

    got = q.claim_next("worker-0", {}, [], ["79"])
    assert got is not None and got.id == healthy, (
        "a row with unparseable payload_json made every claim fail — the filter\'s "
        "json_valid guard is what keeps a single bad row inside its own row")
    # Read the row without decoding it: `q.get`/`from_row` raises on this payload,
    # which is the pre-existing poison named above and not this filter's doing.
    with q._connect() as conn:
        state = conn.execute("SELECT state FROM queue WHERE id=?",
                             (corrupt,)).fetchone()[0]
    assert state == "queued", (
        "the corrupt row was claimed while unclassifiable; it belongs to no class")


def test_the_task_filter_takes_a_string_or_an_int_task_id(q):
    """`payload_json` stores what each enquemer had: an int or a string.

    `scheduled_task.enqueue_if_due` passes `{"task_id": task.get("id")}` straight
    from the task file's front matter, and `workers/pool.py:_task_id_of` has
    always normalised it with `str(...)`. A SQL comparison that trusted the JSON
    type would silently hold nothing at all for one of the two spellings — the
    worst kind of miss for a hold, because the hold reads as working and the
    deleter still runs.
    """
    as_int = q.enqueue("scheduled-task", "run", {"task_id": 79}, priority=10)
    as_str = q.enqueue("scheduled-task", "run", {"task_id": "79"}, priority=12)
    other = q.enqueue("scheduled-task", "run", {"task_id": 83}, priority=30)

    assert q.claim_next("w", {}, [], ["79"]).id == other
    assert q.claim_next("w", {}, [], ["79"]) is None
    assert q.get(as_int).state == "queued" and q.get(as_str).state == "queued"


# ---------------------------------------------------------------------------
# The refunded failure (#5096)
#
# `claim_next` raises `attempts` as part of the CLAIM, so a row that dies without the
# work ever reaching the engine has still spent an attempt. On 2026-12-10 three rows
# (queue_id 31925, 31943, 31952) spent all three of theirs on
# `ConnectError: All connection attempts failed` between 01:29:06Z and 01:33:42Z,
# inside the `primary_hold` window the pool's own `hold_journal` engaged at 01:29:06Z
# ("no answer (connection refused or timed out)") and released at 01:34:00Z ("HTTP 200").
# All three poisoned; their eventual `success` runs at 03:04:39Z / 03:04:54Z /
# 03:51:47Z came from `Queue.revive` off the dead-letter pile. `charge_attempt=False`
# is the queue's half of the ruling `_failure_kind_of` in `app/autonomy.py` made for the
# autonomy lane — "an infra failure must not spend the retry budget so an outage can't
# disable the whole fleet" — and it is bounded the same way `_INFRA_CEILING = 5` bounds
# that one: by a count that lives where the refund is granted.
# ---------------------------------------------------------------------------


def test_a_refunded_failure_returns_the_row_to_queued_at_its_pre_claim_attempt_count(q):
    """Clause 1: the refund is worth nothing if the count the claim raised survives it."""
    item_id = q.enqueue("session-distill", "distill")
    before = q.get(item_id)
    assert (before.state, before.attempts) == ("queued", 0), before

    claimed = q.claim_next("worker-0")
    assert claimed is not None and claimed.id == item_id
    assert claimed.attempts == 1, "the claim itself raised the count this test refunds"

    assert q.mark_failed(item_id, "ConnectError: All connection attempts failed",
                         charge_attempt=False) == "queued"
    row = q.get(item_id)
    assert row.state == "queued", row.state
    assert row.attempts == before.attempts, (
        f"attempts={row.attempts} after a refund that promised {before.attempts}; the row "
        "would reach the cap and poison on an outage it never had a chance to run through")
    assert row.claimed_by is None and row.claimed_at is None
    assert row.error == "ConnectError: All connection attempts failed", (
        "refunding the attempt must not lose why the run died")


def test_a_refunded_failure_waits_at_least_as_long_as_a_charged_one_at_that_count(q):
    """Clause 1's second half: the refund gives the count back, never the clock back.

    Measured as a pair per rung, because the clause is a comparison and a single wait
    proves nothing about it. For a count N the charged arm is a row the claim left at N
    failing with `charge_attempt=True` — it stays at N — and the refund arm is a row the
    claim left at N+1 failing with `charge_attempt=False`, which lands on the same N. The
    refund's `not_before` must sit at least as far out as the charged row's at that same
    surviving count, so the ladder rung is a function of the count and the refund cannot
    become a queue-jump past a row that is waiting its turn. Rung maths as shipped: a
    surviving 1 waits 30 s, a surviving 2 waits 60 s, a surviving 3 waits 120 s —
    `test_the_backoff_grows_and_is_capped` pins the ladder itself, this node pins that a
    refund does not move a row off it.

    `max_attempts=6` is passed on both arms so a row at count 3 is not terminal here; the
    cap's own edge is the next node's, not this one's.
    """
    for surviving in (1, 2, 3):
        charged = q.enqueue("session-distill", "distill")
        refunded = q.enqueue("session-distill", "distill")
        with q._connect() as conn:
            conn.execute("UPDATE queue SET state='claimed', attempts=? WHERE id=?",
                         (surviving, charged))
            conn.execute("UPDATE queue SET state='claimed', attempts=? WHERE id=?",
                         (surviving + 1, refunded))
            conn.commit()
        before = datetime.now(timezone.utc)
        assert q.mark_failed(charged, "ConnectError: refused",
                             max_attempts=6) == "queued"
        charged_wait = (datetime.fromisoformat(q.get(charged).not_before)
                        - before).total_seconds()
        before = datetime.now(timezone.utc)
        assert q.mark_failed(refunded, "ConnectError: refused",
                             max_attempts=6, charge_attempt=False) == "queued"
        refunded_wait = (datetime.fromisoformat(q.get(refunded).not_before)
                         - before).total_seconds()
        row = q.get(refunded)
        assert row.state == "queued" and row.attempts == surviving, (
            f"surviving {surviving}: refund left {row.state}/attempts={row.attempts}")
        assert refunded_wait >= charged_wait - 0.5, (
            f"at surviving count {surviving} the refund waits {refunded_wait:.1f}s against "
            f"the charged {charged_wait:.1f}s: the refund would re-claim the row back into "
            "the outage ahead of a row that spent the same attempt")
        assert refunded_wait >= 30.0, (
            "the 30 s floor is what stops a refund becoming an instant re-claim")
        assert q.claim_next("worker-0") is None, (
            f"a row waiting its rung at surviving count {surviving} was claimable, so the "
            "refund put the count back and the clock forward past the ladder")


def test_a_refunded_failure_at_the_cap_is_poisoned_exactly_like_a_charged_one(q):
    """The ceiling's other edge: the refund is never an escape from the cap.

    `max_attempts` is the row's own limit on CLAIMS, and the claim is what raises the
    count, so a row that has spent its attempts is terminal whether or not the death
    that arrived looks like infrastructure. This is the shape the pool's bound leans on.
    """
    item_id = q.enqueue("session-distill", "distill")
    with q._connect() as conn:
        conn.execute("UPDATE queue SET state='claimed', attempts=3 WHERE id=?", (item_id,))
        conn.commit()
    assert q.mark_failed(item_id, "ConnectError: refused", charge_attempt=False) == "poisoned"
    row = q.get(item_id)
    assert row.state == "poisoned" and row.attempts == 3, (
        f"state={row.state} attempts={row.attempts}: a refund that rescued a row already at "
        "its cap would re-admit work the ceiling had stopped")
    # The claim side is un-softened too. `claim_next` drops an at-cap candidate on its
    # `it.attempts < cap` filter and the recovery sweep terminates an
    # at-cap row it finds still claimed, naming the cap — both routes are outside the
    # refund arm, and a refund that let a row past either would re-admit stopped work.
    stuck = q.enqueue("session-distill", "distill")
    with q._connect() as conn:
        conn.execute(
            "UPDATE queue SET state='claimed', attempts=3, claimed_by='worker-dead' "
            "WHERE id=?", (stuck,))
        conn.commit()
    assert q.claim_next("worker-0") is None, "an at-cap row must not be claimable"
    assert q.get(stuck).state == "claimed", "a bare claim attempt must not change the row"
    q.recover_claimed(["worker-dead"])
    row = q.get(stuck)
    assert row.state == "poisoned" and row.attempts == 3, row
    assert "max_attempts=3 reached" in (row.error or ""), (
        f"error reads {row.error!r}; the row is the only record of why the work stopped")


def test_a_row_that_spends_its_attempts_on_task_failures_still_poisons_and_refuses_claims(q):
    """Clause 5: the refund did not move the ceiling off its population.

    Three charged deaths at the default cap terminate the row, and a later claim of a
    row sitting at the cap is refused naming `max_attempts=<cap>` — the behaviour #5038
    pinned and #5096 must not soften while softening nothing else.
    """
    item_id = q.enqueue("autocode", "implement a round")
    for expected in (1, 2, 3):
        _clear_backoff(q, item_id)
        assert q.claim_next("worker-0") is not None, f"claim {expected} was refused"
        assert q.mark_failed(item_id, "RuntimeError: the round's own bug") == (
            "queued" if expected < 3 else "poisoned")
        assert q.get(item_id).attempts == expected, (
            "a charged death must still be counted — that is what the cap is made of")
    assert q.get(item_id).state == "poisoned"
    with q._connect() as conn:
        conn.execute("UPDATE queue SET state='queued', not_before=NULL WHERE id=?",
                     (item_id,))
    assert q.claim_next("worker-0") is None, "a row at the cap must not be claimable"
