"""What one alarm clause actually looked at, and for how long (#5181).

A sampler of period ``T`` reading **instantaneous state** catches an event of
duration ``d`` with probability ``min(1, d / T)``. Measured on this box over the
30 days to 2026-12-13: the worker queue holds 12,147 runs (404.9 a day) with a
median run of 101.35 s and a p90 of 1065.2 s, and 57 of the 60 autonomy
instruments that declare a frequency run daily or slower. A daily state-prober
therefore has roughly a 0.1 % sight of a median-length event — which means a
quiet alarm log is not evidence of a quiet fleet, and no defect is required to
explain one.

The remedy is not a faster report and not more instruments. It is that a clause
say which of the two shapes it is, so a reader can weight it:

* ``instant`` — its input is a probe taken at run time: a tree walk, a store
  ``stats()`` call, one stored counter. It says nothing about the hours between
  runs, and it carries **no number of hours**, because there are none to carry.
* ``window:<hours>`` — its input is a durable-store read spanning a period, and
  ``<hours>`` is that period.

The kind belongs on the **clause**, never on the task file or the report. That
is not stylistic: the blind rate is a property of a single assertion, and a
report routinely mixes the two shapes — ``scripts/automod/landed_outcomes.py``
reads the ledger for one clause and the filesystem for another in the same run.
An instrument-level field would have to read ``both`` for almost every
instrument and inform nobody, which is why #5181 explicitly scopes this below
the front matter.

The hours come from exactly one place: ``app.autonomy._health_window_fields``
(#1401), which already answers "how much of the requested window can this store
actually speak over" — ``now - max(window_start, oldest_input)``, null when the
store covers the window. This module reads that accessor's output; it never
re-derives a span over a different column, because a second definition is a
second number to disagree.

Two aperture rules, both learned the hard way and both pinned in
``tests/test_alarm_observation_kind.py``:

1. A durable read that goes through an accessor carries no SQL text.
   ``workers/fleet_watchdog.py``'s throughput census opens the store with
   ``queue._connect()`` and never spells ``from runs``, yet it is the clearest
   window-backed alarm on the box. Classifying by pattern-matching the query
   would re-rate it ``instant`` — and the failure direction of that error is an
   honest alarm silently downgraded to blind, which is worse than no marker. So
   a caller DECLARES the backing, and a store-backed caller resolves the age
   through the queue's own accessor.
2. A head-prefix marker lands inside the daily-note fold's match. That fold
   (#2694) decides an alarm's family with ``re.match`` anchored at ``^``, so a
   prefix on a folded line turns two fires of one finding back into a line per
   fire — the outage the fold exists to prevent, and the same shape as #2692's
   "an alarm whose head prefix moves with what the queue can prove".
   :func:`mark_clause` therefore refuses to mark a line whose fold family the
   marker would change, rather than quietly disabling the fold.
"""

from __future__ import annotations

import datetime
import re
import sys
from typing import Any, Optional

#: The two kinds, as they appear inside the marker.
INSTANT = "instant"
WINDOW = "window"

#: Where a kind is read back from. NOT anchored at the head of a line: a clause that
#: leaves this module at the head of its own line is rewritten by every transport it
#: crosses — the report's alarm block puts a bullet before it, and the daily note puts a
#: bold delivery-failure sentence before that (#2890's route). Anchoring here would make
#: the marker unreadable on the one surface a person actually reads, which is the
#: surface the whole change exists for. It is still a strict token: brackets, one of the
#: two spellings, and a space after.
_MARKER_RE = re.compile(r"\[(?P<kind>instant|window(?::(?P<hours>\d+(?:\.\d+)?))?)\]")


class AlarmKindError(ValueError):
    """A backing was declared in a shape this module cannot honour."""


def instant_kind() -> dict:
    """A clause whose input is a probe taken at run time. Carries no hours."""
    return {"kind": INSTANT, "hours": None}


def window_kind(hours: float) -> dict:
    """A clause whose input is a durable read over `hours` of the store.

    `hours` must be a real measured span. Zero is refused: `_health_window_fields`
    returns `0.0` for a window that holds no usable row, and that is a verdict over
    nothing — it must not leave the machine as `window:0`, which a reader can only
    read as a very short window rather than as no evidence at all.
    """
    try:
        value = float(hours)
    except (TypeError, ValueError):
        raise AlarmKindError(f"window hours must be a number, got {hours!r}")
    if value <= 0.0:
        raise AlarmKindError(
            f"window hours must be positive, got {hours!r}: a zero span is "
            "`_health_window_fields`'s `window_clamped_to_hours: 0.0`, which means the "
            "window held no usable row, and a clause over nothing is not a short window")
    return {"kind": WINDOW, "hours": value}


def window_kind_from_fields(fields: dict, *, requested_hours: float) -> dict:
    """The kind for a clause read over a window, from `_health_window_fields`' output.

    That accessor answers null when the store covers the requested window — the
    requested span IS the evidence — and otherwise publishes the shorter span the
    verdict actually rests on. Taking the hours from here, and only here, is what
    keeps one number per window in the system (#1401).
    """
    if not isinstance(fields, dict):
        raise AlarmKindError(f"expected a `_health_window_fields` dict, got {fields!r}")
    clamped = fields.get("window_clamped_to_hours")
    hours = requested_hours if clamped is None else float(clamped)
    return window_kind(hours)


def window_kind_from_store(queue: Any, *, requested_days: int, now: datetime.datetime,
                           observed: bool = True, accessor: str = "oldest_run_completed_at",
                           window_fields: Any = None) -> dict:
    """The kind for a clause that read the durable store through `queue`.

    The oldest row is asked of the queue's own accessor, because that is the seam
    between "the store has rows" and "a query can see them": `WorkQueue` resolves it
    with its own connection, so a caller holding a queue needs no SQL text and must
    not write any. An object that cannot answer is refused rather than defaulted to
    `instant` — defaulting on a read failure is exactly how a window-backed clause
    gets re-rated as blind.

    `window_fields` is injectable for tests; in production it is
    `app.autonomy._health_window_fields`, the single definition of the span.
    """
    lookup = getattr(queue, accessor, None)
    if lookup is None:
        raise AlarmKindError(
            f"{type(queue).__name__} has no {accessor}(): refusing to classify a "
            "store-backed clause without the store's own age — guessing `instant` here "
            "would silently downgrade a window-backed alarm")
    if not callable(lookup):
        raise AlarmKindError(f"{type(queue).__name__}.{accessor} is not callable")
    oldest = lookup()
    if window_fields is None:
        from app.autonomy import _health_window_fields as window_fields  # single definition
    fields = window_fields(now, requested_days, oldest, observed)
    return window_kind_from_fields(fields, requested_hours=float(requested_days) * 24.0)


def marker(kind: dict | str) -> str:
    """`instant` or `window:<hours>` — the text that goes inside the brackets."""
    resolved = _as_kind(kind)
    if resolved["kind"] == INSTANT:
        return INSTANT
    return f"{WINDOW}:{_format_hours(resolved['hours'])}"


def hours(kind: dict | str) -> Optional[float]:
    """The hours a clause is backed by, or None for an `instant` clause.

    None is the honest answer for a run-time probe, not zero: the whole claim of
    this module is that an instant clause has no period to publish.
    """
    return _as_kind(kind)["hours"]


def mark_clause(text: str, kind: dict | str) -> str:
    """Prefix one clause with its observation kind, e.g. ``[instant] index ghosts: 7``.

    Per clause, never per report: a report whose clauses differ must carry a marker
    on each, so that a ledger-backed clause in the same run is not swept up under an
    `instant` mark belonging to its neighbour.
    """
    resolved = _as_kind(kind)
    if kind_of(text) is not None:
        raise AlarmKindError(
            f"this clause already carries an observation kind: {text[:80]!r}. One mark "
            "per clause is the claim; a second would let one line report two backings")
    marked = f"[{marker(resolved)}] {text}"
    _guard_fold_family(text, marked)
    return marked


def kind_of(line: str) -> Optional[dict]:
    """The kind a marked line carries, or None when it carries none.

    An unmarked line reads as None and not as `instant`, so that "no marker" is
    never mistaken for "instantaneous": the fleet is mostly unmarked today, and
    reading those as `instant` would publish a verdict about the corpus that was
    never measured.
    """
    found = _MARKER_RE.search(line)
    if not found:
        return None
    if found.group("kind") == INSTANT:
        return instant_kind()
    return window_kind(float(found.group("hours")))


def marked_lines(lines: Any) -> list[tuple[str, Optional[dict]]]:
    """Each line beside its kind, with the unmarked ones as (None). The shape a
    census of the fleet runs over — one row per clause, not one per report."""
    return [(line, kind_of(line)) for line in lines]


def _as_kind(kind: dict | str) -> dict:
    if isinstance(kind, dict):
        if kind.get("kind") == INSTANT:
            return instant_kind()
        if kind.get("kind") == WINDOW:
            return window_kind(kind["hours"])
        raise AlarmKindError(f"unknown observation kind {kind!r}")
    if kind == INSTANT:
        return instant_kind()
    raise AlarmKindError(f"unknown observation kind {kind!r}")


def _format_hours(hours_value: float) -> str:
    """Up to two decimals, trailing zeros dropped, never scientific notation.

    `window:48` and `window:36.5` are both readable at a glance in a note; the
    `%g` default would render a long span as `1.23457e+06` and a day as `48`.
    """
    text = f"{round(float(hours_value), 2):.2f}".rstrip("0").rstrip(".")
    return text if text else "0"


def _guard_fold_family(plain: str, marked: str) -> None:
    """Refuse a marker that would move a line across the daily-note fold.

    The fold's families are matched with `re.match` anchored at `^`
    (`app/discord_notify._ALARM_FAMILIES`), so a head prefix is not cosmetic for a
    folded alarm: it stops the match, the family stops folding, and one finding
    writes a line per fire again (#2694). Imported lazily and by name because this
    module is imported by standalone scripts that must not pay for the transport;
    when the fold table cannot be read the mark still goes out, but loudly — a
    silent skip here is a guard that has stopped existing.
    """
    try:
        from app.discord_notify import _alarm_family
    except Exception as exc:                                    # pragma: no cover
        print(f"[alarms] daily-note fold table unreadable ({exc}); the fold-family "
              "guard is not weighing this mark", file=sys.stderr)
        return
    before = _alarm_family(plain)
    if before is None:
        return
    after = _alarm_family(marked)
    if after is None or after.name != before.name:
        raise AlarmKindError(
            f"marking this clause would change its daily-note fold family from "
            f"{before.name!r} to {None if after is None else after.name!r}: the fold "
            "matches at the head of the line, so a prefix there un-folds the alarm and "
            "one finding writes a line per fire (#2694). Put the kind somewhere other "
            "than the head for a folded alarm.")


def utc_now() -> datetime.datetime:
    """The clock every hours computation here is measured against: UTC-aware.

    A naive stamp in a machine-facing payload is read as UTC by every later reader
    (one-clock), and `_health_window_fields` subtracts its argument from aware
    stamps, so a naive `now` would raise there rather than here.
    """
    return datetime.datetime.now(datetime.timezone.utc)
