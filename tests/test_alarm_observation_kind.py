"""#5181 — one alarm clause says what it looked at, and for how long.

A sampler of period T reading instantaneous state catches an event of duration d with
probability `min(1, d/T)`. Measured on this box over the 30 days to 2026-12-13: the
worker queue holds 12,147 runs (404.9 a day) with a median run of 101.35 s and a p90 of
1065.2 s, while 57 of the 60 autonomy instruments that declare a frequency run daily or
slower. A daily state-prober therefore has roughly a 0.1 % sight of a median-length
event, so a quiet alarm log is not evidence of a quiet fleet.

The remedy is not a faster report. It is that a clause admit which of two shapes it is:
`instant`, a probe taken at run time, or `window:<hours>`, a durable read whose hours
come from `app.autonomy._health_window_fields` and nowhere else. Every node below pins
one failure mode of that rule; none of them pins a number the module could fudge.

The two seats that were converted are
`scripts/memory/knowledge-health-report.py::test_...` (see
tests/test_knowledge_health_stale_facts.py) and the throughput census in
tests/test_fleet_watchdog.py. This file pins the shared definition itself and the rule
that the mark is per clause.
"""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.alarms import (                              # noqa: E402
    INSTANT, AlarmKindError, hours, instant_kind, kind_of, mark_clause, marker,
    window_kind, window_kind_from_fields, window_kind_from_store)
from app.autonomy import _health_window_fields        # noqa: E402

NOW = datetime(2026, 12, 13, 0, 5, tzinfo=timezone.utc)
TWO_DAYS = 2


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


class _StubQueue:
    """A queue that answers the accessor and nothing else.

    Deliberately has no `execute`, no `_connect` and no SQL: the whole claim of the
    store-backed route is that it resolves the window through the queue's own accessor,
    so a stub that could run a query would let a re-derivation pass for a seam crossing.
    """

    def __init__(self, oldest):
        self._oldest = oldest
        self.calls = 0

    def oldest_run_completed_at(self):
        self.calls += 1
        return self._oldest


# ---------------------------------------------------------------------------
# Clause 1: one definition, two shapes, the hours from the one accessor
# ---------------------------------------------------------------------------

def test_an_instant_clause_carries_no_number_of_hours():
    """`instant` is the shape that must not borrow a number it does not have.

    The failure this prevents is the seductive one: an instrument that runs daily writing
    `window:24`, because the report is daily. The hours would be the cadence, not the
    evidence — the run reads the state at one instant, and a reader who saw `24` would
    weight the line as a day of history when it is a sample of one moment inside it.
    """
    assert marker(instant_kind()) == INSTANT, (
        "an instant clause's marker grew a second spelling, so a census of the note "
        "cannot match on it")
    assert ":" not in marker(INSTANT) and not re.search(r"\d", marker(INSTANT)), (
        f"`{marker(INSTANT)}` carries a number: an instant clause has no period to "
        "publish, and any number it prints will be read as one")
    assert hours(INSTANT) is None, (
        "`hours()` answered a number for an instant clause; None is the honest answer "
        "and the caller formats the difference")

    line = mark_clause("active edges 10 is below 50% of the baseline 100", INSTANT)
    assert line.startswith("[instant] "), line
    assert kind_of(line) == {"kind": INSTANT, "hours": None}, line


def test_a_window_clause_hours_are_what_health_window_fields_returns():
    """The hours on the marker ARE the accessor's answer, including its clamp.

    The store covers the requested window, so the accessor answers null and the requested
    span stands; a store that holds only 20 hours of a 48-hour request must publish 20.0,
    not 48 — the whole reason #1401 exists is that a reader who takes `days` at face
    value over-reads the evidence by an unknown factor, and a marker that printed the
    request would reintroduce exactly that error in a new place.
    """
    covered = _health_window_fields(NOW, TWO_DAYS, _iso(30), True)
    thin = _health_window_fields(NOW, TWO_DAYS, _iso(0.8333), True)
    assert covered["window_clamped_to_hours"] is None, covered
    assert thin["window_clamped_to_hours"] is not None, thin

    covered_kind = window_kind_from_fields(covered, requested_hours=48.0)
    thin_kind = window_kind_from_fields(thin, requested_hours=48.0)
    assert covered_kind["hours"] == 48.0, covered_kind
    assert thin_kind["hours"] == thin["window_clamped_to_hours"], (
        f"the marker's hours {thin_kind['hours']} are not the accessor's "
        f"{thin['window_clamped_to_hours']}: a second definition of the span would "
        "disagree here and nowhere else")
    assert marker(thin_kind) == f"window:{thin['window_clamped_to_hours']:g}", (
        f"printed {marker(thin_kind)!r} against the accessor's "
        f"{thin['window_clamped_to_hours']}: the marker is a rounded rendering, so the "
        "figure a reader can see and the figure the accessor measured have to be the same "
        "string or the printed one is unfalsifiable")
    parsed = kind_of(mark_clause("throughput: 45 against 20", thin_kind))
    assert abs(parsed["hours"] - thin["window_clamped_to_hours"]) < 0.011, (
        f"{parsed['hours']} did not round-trip the accessor's "
        f"{thin['window_clamped_to_hours']}: the marker is printed with a rounding that "
        "loses the figure a reader would have to re-derive")


def test_the_module_defines_no_span_of_its_own():
    """No second `min()`, no second column, no second window.

    Structural because the failure is silent and cheap to reintroduce: a helper that
    computes `now - oldest` itself would pass every behavioural node above as long as it
    agreed by accident, and then drift the first time `_health_window_fields` is amended.
    """
    import inspect

    import app.alarms as alarms

    src = inspect.getsource(alarms)
    assert "window_clamped_to_hours" in src, (
        "the module stopped reading the accessor's clamp field, so its hours cannot be "
        "the accessor's hours")
    for forbidden in ("SELECT", "execute(", "sqlite3", "total_seconds("):
        assert forbidden not in src, (
            f"app/alarms.py now contains {forbidden!r}: the hours must come through "
            "`_health_window_fields` and the store's own accessor, and a query or a span "
            "computed here is a second definition of the window nobody will keep in step "
            "with the first")
    assert "_health_window_fields" in inspect.getsource(
        window_kind_from_store), "the store route no longer calls the one accessor"


def test_both_seats_import_this_module_and_neither_formats_a_marker():
    """Clause 1's other half: ONE definition, and the two kinds of caller that need it.

    The two seats are deliberately different kinds of process. `scripts/memory/
    knowledge-health-report.py` is a standalone script the scheduler runs by path, with its
    own `sys.path` shim and no app package loaded first; `workers/fleet_watchdog.py` is a
    coroutine inside the worker pool's loop. A marker defined twice is the failure this node
    is for, because the two spellings drift silently — one gains hours, the other does not,
    and a census of the note then counts clauses that do not exist.

    Checked structurally on the two files rather than behaviourally: an import proves the
    route is shared, and the absence of a local bracket-formatting expression proves
    neither seat grew a private renderer that could disagree with `marker()`.
    """
    seats = ["scripts/memory/knowledge-health-report.py", "workers/fleet_watchdog.py"]
    for rel in seats:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "from app.alarms import" in src, (
            f"{rel} no longer imports the shared definition, so its markers are its own")
        # A seat that renders the brackets itself has grown a second format, and the import
        # above would still pass while it did. These are the three spellings of "build a
        # bracketed token by hand" that a Python author reaches for.
        for hand_rolled in ('f"[{', '"[%s]"', '"[" +'):
            assert hand_rolled not in src, (
                f"{rel} contains {hand_rolled!r}: `app.alarms.marker()` is the one "
                "renderer, and a second spelling drifts the first time one of them gains "
                "hours the other does not")
    assert marker(instant_kind()) == "instant" and marker(window_kind(25.08)) == "window:25.08"


def test_the_store_route_asks_the_queue_and_refuses_to_guess():
    """A window clause resolves its age through the accessor, and a queue that cannot
    answer is an error rather than an `instant`.

    This is the item's own caveat turned into a rail: the naive classifier pattern-matches
    `from runs` and so re-rates a queue-accessor read as instantaneous — the failure
    direction being an honest alarm silently downgraded to blind. Defaulting a failed
    lookup to `instant` is the same error wearing a code path, so it raises.
    """
    thin = _StubQueue(_iso(0.8333))
    kind = window_kind_from_store(thin, requested_days=TWO_DAYS, now=NOW)
    assert thin.calls == 1, "the accessor was not the route to the store's age"
    assert kind["kind"] == "window" and kind["hours"] < 48.0, kind

    class _NoAccessor:
        pass

    with pytest.raises(AlarmKindError) as refused:
        window_kind_from_store(_NoAccessor(), requested_days=TWO_DAYS, now=NOW)
    assert "oldest_run_completed_at" in str(refused.value), refused.value

    # A store that holds nothing answers with no age at all, and the accessor's clamp for
    # that shape is `0.0` — a clause over no usable row must raise rather than print a
    # window of zero length.
    empty = _StubQueue(None)
    with pytest.raises(AlarmKindError) as refused_empty:
        window_kind_from_store(
            empty, requested_days=TWO_DAYS, now=NOW,
            window_fields=lambda now, days, oldest, observed: {
                "oldest_input": None, "window_clamped_to_hours": 0.0})
    assert "no usable row" in str(refused_empty.value), refused_empty.value

    # The same accessor answering no clamp at all (the store covers the request) is a
    # full window, and the route still measured it rather than assuming one.
    full = window_kind_from_store(
        _StubQueue(None), requested_days=TWO_DAYS, now=NOW,
        window_fields=lambda now, days, oldest, observed: {
            "oldest_input": None, "window_clamped_to_hours": None})
    assert full["hours"] == 48.0, full

    with pytest.raises(AlarmKindError):
        window_kind(0.0)
    with pytest.raises(AlarmKindError):
        window_kind(-1.0)


def test_a_zero_clamp_is_refused_rather_than_printed_as_a_short_window():
    """`window_clamped_to_hours: 0.0` means the window held no row, not a short window.

    Rendered as `window:0` it would be read as a very tight window — an instrument
    looking at a moment — when the truth is that it looked at nothing. The #4858 class: a
    clean-looking figure standing in for an absent measurement.
    """
    with pytest.raises(AlarmKindError) as refused:
        window_kind_from_fields({"oldest_input": "x", "window_clamped_to_hours": 0.0},
                                requested_hours=48.0)
    assert "no usable row" in str(refused.value), refused.value


# ---------------------------------------------------------------------------
# Clause 3: the mark is a property of a clause, not of a report
# ---------------------------------------------------------------------------

def test_two_clauses_of_different_backing_carry_two_marks_and_never_one():
    """One report, two shapes, two markers — and no clause inherits its neighbour's.

    A field on the task file or on the report could not express this, which is why #5181
    scopes the marker below the front matter: a report that reads the ledger for one
    clause and the live tree for another would have to say `both`, and `both` informs
    nobody. Each line here gets its own kind, and reading the pair back gives the pair of
    kinds, not a merge of them.
    """
    lines = [
        mark_clause("active edges 10 is below 50% of the baseline 100", INSTANT),
        mark_clause("worker pool failure throughput: 45 against 20",
                    window_kind(47.98)),
    ]
    assert all(re.match(r"^\[(instant|window:[0-9.]+)\] ", line) for line in lines), lines
    kinds = [kind_of(line) for line in lines]
    assert [k["kind"] for k in kinds] == [INSTANT, "window"], kinds
    assert kinds[0]["hours"] is None and kinds[1]["hours"] == 47.98, kinds

    joined = "\n".join(lines)
    assert len(re.findall(r"\[(?:instant|window:[0-9.]+)\]", joined)) == 2, joined
    assert kind_of("worker pool failure throughput: 45 against 20") is None, (
        "an unmarked line read as some kind: an unmarked clause is an unmeasured one, "
        "and a census that counted those as `instant` would publish a verdict about the "
        "fleet that was never taken")


def test_a_clause_may_not_be_marked_twice():
    """Two marks on one clause is two claims, and they can disagree.

    The cheap way for that to happen is a seat that marks at the clause and a transport
    that marks again on the way out — plausible, silent, and it leaves a line reading
    `[window:48] [instant] …`, which every reader resolves differently.
    """
    once = mark_clause("3 fact files carry duplicate fact IDs", INSTANT)
    with pytest.raises(AlarmKindError) as refused:
        mark_clause(once, window_kind(48.0))
    assert "already carries" in str(refused.value), refused.value


def test_a_marker_would_not_be_placed_on_the_fold_s_head():
    """The daily-note fold keys a family with `re.match` at `^`, so a prefix on a folded
    alarm is not cosmetic: it un-folds the alarm and one finding writes a line per fire.

    #2694 built the fold against exactly this — an alarm whose head prefix moves with what
    the queue can prove (#2692) was already splitting a family — and neither of #5181's
    two seats is folded, so the guard is unexercised by production today. It is pinned
    here because the next seat to be marked may well be, and a marker that quietly
    disabled the fold would trade a 0.1 % blindness for a 24x alert flood.
    """
    folded = ("autonomy scheduler may be stalled: the newest due autonomy job has "
              "been waiting 240 min")
    from app.discord_notify import _alarm_family
    assert _alarm_family(folded) is not None, (
        "this fixture is no longer a folded alarm, so the node would pass vacuously")
    with pytest.raises(AlarmKindError) as refused:
        mark_clause(folded, INSTANT)
    assert "fold" in str(refused.value), refused.value


def test_the_kind_survives_a_transport_that_wraps_the_clause():
    """The emitter does not own the last word: a report bullet and a note sentence both
    get put in front of the clause, and the kind has to be readable after them.

    The marker's reader is the person with the daily note, not the caller that produced
    the string, so a reader-side parser must not insist the kind is at byte 0 of the
    line. It is still a strict token — brackets, one of two spellings — so ordinary prose
    about a window does not read as a kind.
    """
    clause = mark_clause("90 facts_idx rows whose file_path the walk parsed no fact "
                         "file for — above the 60 floor", INSTANT)
    wrapped = ("**Scheduler alert not delivered** (no Discord token), so it is written "
               "here instead — Knowledge Health Report: Knowledge-graph health alarm: "
               f"• {clause}")
    assert kind_of(wrapped) == {"kind": INSTANT, "hours": None}, wrapped
    assert kind_of("the window this clause names is 1085 min") is None, (
        "the word `window` in prose read as an observation kind")
    assert kind_of("[windows:48] something") is None
    assert kind_of("[]") is None
