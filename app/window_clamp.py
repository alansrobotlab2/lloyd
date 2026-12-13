"""One definition of how deep a report's window actually reached.

Two surfaces ask the same question and must never answer it twice. The health
endpoints ask it for the run store behind a verdict (`app/autonomy.py::_health_window_fields`
for `/api/autonomy/health`, spliced by `app/routers/workers.py` for
`/api/workers/health`), and three direct-SQL instruments ask it of the very same
`workers.db:runs` table (`scripts/automod/landed_outcomes.py`,
`scripts/util/bench_drop_watch.py`, `scripts/reasoning_by_job_class.py`). Until #5180
only the endpoints answered: the instruments published a figure whose wording named a
period — "the 30-day join", "runs=12137", "since 2026-11-13" — over a store the retention
sweep prunes on a rolling horizon (`scripts/groundskeeper/retention-sweep.py` deletes
`runs` rows past `WORKER_RUN_MAX_AGE_DAYS`), so a window asked for as 30 days could be
spoken over 27.9 and read as 30.

This module is the arithmetic for both, and the only place it exists. It is deliberately
stdlib-only and imported by `app/autonomy.py` rather than the reverse: `workers/__init__.py`
pulls in `workers.queue` and `workers.pool` to reach any submodule, and a lean read-only
instrument that dies because the worker pool's imports failed is an instrument that
reports nothing at all.

The rule every caller inherits, stated once here because `skills/queue-health-check`
publishes it and `scripts/maintenance/cost_replay.py:117-121` enforces it with an exit
code: **a short store is the normal state of this box.** The clamp is printed, loudly,
beside the figure it qualifies, and the run still exits 0. Nothing here raises on a
window the store cannot cover, and no caller may either.
"""
from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path
from typing import Any, Optional

#: A window that is covered to within a nanosecond is covered: `span_hours` and
#: `requested_hours` are both floats, and comparing them with `==` would call a store
#: that reaches 720.0000000001 h a 719.9999999999 h one and print a clamp nobody needs.
_CLAMP_EPSILON_HOURS = 1e-9

#: The depth a `runs` figure implicitly claims when the instrument states no window of
#: its own: the horizon the retention sweep prunes `workers.db:runs` at
#: (`WORKER_RUN_MAX_AGE_DAYS` in `scripts/groundskeeper/retention-sweep.py`, 30 as
#: measured there, and the same horizon the `queue` table shares). A reader who sees
#: `runs=12137` with no period beside it reasonably assumes that store is 30 days deep,
#: so that is the claim an instrument must either confirm or clamp — and the clamp is
#: measured from the store, never from this number: the sweep prunes on a rolling
#: horizon, so the real depth drifts between ~28 and ~30 days and every figure below
#: moves with it. `tests/test_workers_pool.py` pins this constant to the sweep's.
RUN_STORE_RETENTION_DAYS = 30


def parse_store_stamp(raw: Any) -> Optional[datetime.datetime]:
    """A store's ISO stamp as an aware datetime, or None for "the store did not say".

    The same tolerance `app/autonomy.py::_parse_iso` applies to the health endpoint's
    input — a trailing `Z`, a naive stamp meaning UTC, the words `null`/`none`, and
    anything unparseable reading as absent rather than as a guess — because the clamp
    has to answer the same question for both surfaces on one set of bytes.
    """
    if not raw or str(raw).strip().lower() in ("null", "none", ""):
        return None
    try:
        s = str(raw).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def window_reach(now: datetime.datetime, days: float,
                 oldest_input: Optional[str],
                 observed: bool = True) -> dict[str, Any]:
    """How far into the requested window `days` this store actually reaches.

    Never nulls, never a refusal — the instruments publish these three fields even when
    the answer is "fully covered", because a row count or a "since" that prints with no
    reach beside it is what #5180 is about:

    * `window_requested_hours` — `days * 24`, what the wording claims.
    * `oldest_input` — the stamp of the oldest row the store holds, unfiltered by the
      window. None when the store is empty or absent, which is a different fact from
      "empty within the window" and must not be printed as one.
    * `window_seen_hours` — `now - max(window_start, oldest_input)`: the span the figure
      rests on, and `0.0` when `observed` is False (the window held no row that reached
      the tallies, which is a verdict over nothing, and nothing is shorter than any
      window).
    * `window_clamped` — whether `window_seen_hours` is short of `window_requested_hours`,
      i.e. whether a reader who took the wording at face value is over-reading the
      evidence by an unknown factor.

    The reference is the caller-supplied store age, never the window-filtered rows: those
    are empty in the case that matters most (every row predates the window), and an
    absent field there wears the same face as the clean bill of health this exists to
    expose. `now` is the same instant the window's far edge was taken from — one clock per
    report, or the span describes a window nobody queried.
    """
    requested_hours = float(days) * 24.0
    oldest = parse_store_stamp(oldest_input)
    if oldest is None:
        return {"window_requested_hours": round(requested_hours, 2),
                "oldest_input": None, "window_seen_hours": None,
                "window_clamped": False}
    window_start = now - datetime.timedelta(hours=requested_hours)
    span_hours = (0.0 if not observed
                  else (now - max(window_start, oldest)).total_seconds() / 3600.0)
    return {"window_requested_hours": round(requested_hours, 2),
            "oldest_input": oldest_input,
            "window_seen_hours": round(span_hours, 2),
            "window_clamped": span_hours < requested_hours - _CLAMP_EPSILON_HOURS}


def health_window_fields(now: datetime.datetime, days: float,
                         oldest_input: Optional[str],
                         observed: bool) -> dict[str, Any]:
    """The pair the health endpoints emit, both null when the store covers the window.

    `window_reach`'s projection into the payload shape #1401 settled on —
    `oldest_input` / `window_clamped_to_hours`, and a bare `days` is taken to describe
    the verdict whenever the store is deep enough for that to be true. `app/autonomy.py::_health_window_fields`
    is a delegation to this function, so the endpoints and the instruments cannot drift
    apart on where 720 hours ends.
    """
    reach = window_reach(now, days, oldest_input, observed)
    if not reach["window_clamped"]:
        return {"oldest_input": None, "window_clamped_to_hours": None}
    return {"oldest_input": reach["oldest_input"],
            "window_clamped_to_hours": reach["window_seen_hours"]}


def clamp_note(reach: dict[str, Any]) -> str:
    """The clause to append to a printed figure, or "" when nothing is clamped.

    Says the requested span, the seen span and the store's own oldest row, in that order,
    so a reader can reproduce the number: `window_clamped to 668.4 of 720.0 h (oldest row
    2026-11-15T03:58:05+00:00)`. Printed beside the figure, never instead of it, and never
    as a failure — see the module docstring's exit-code rule.
    """
    if not reach.get("window_clamped"):
        return ""
    return (f"window_clamped to {reach['window_seen_hours']} of "
            f"{reach['window_requested_hours']} h "
            f"(oldest row {reach['oldest_input']})")


def reach_fields(reach: dict[str, Any]) -> str:
    """The pair as one printable field-run: `oldest_input=… window_seen_hours=…`.

    One printer for every instrument so a grep for the clamp words finds the fields, not
    three paraphrases of them. An unknown depth prints as `unknown`, never as `0`: a
    store that will not say how deep it is has not said it is empty, and a zero here
    would read as "this store covers no period at all" — the exact inverse of the truth.
    """
    seen = reach.get("window_seen_hours")
    out = (f"oldest_input={reach.get('oldest_input') or 'unknown'} "
           f"window_seen_hours={'unknown' if seen is None else seen} "
           f"window_requested_hours={reach.get('window_requested_hours')}")
    note = clamp_note(reach)
    if note:
        out += f" [{note}]"
    if reach.get("reach_error"):
        out += f" [reach_error: {reach['reach_error']}]"
    return out


def runs_store_reach(db_path: str | Path, *, days: float,
                     now: Optional[datetime.datetime] = None,
                     observed: bool = True) -> dict[str, Any]:
    """`window_reach` for one `workers.db` store, its age read by the queue's own accessor.

    The store age comes from `workers.queue.oldest_run_completed_at` — the one
    `MIN(completed_at) FROM runs` the repo has — so an instrument's `oldest_input` and
    `/api/workers/health`'s are the same measurement of the same file. A second `MIN()`
    over `started_at` would publish two ages for one store and start an argument nobody
    can settle, which is why no caller of this is allowed to bring its own query.

    The read is read-only (`mode=ro`) and never creates a file. A store that is absent,
    or a `runs` table whose schema this box's queue does not have (a hand-made fixture),
    yields `oldest_input=None` and names the reason in `reach_error` rather than
    inventing a depth — `None` is "the store said nothing", which the instruments print
    as `unknown` instead of as zero.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    error: Optional[str] = None
    oldest: Optional[str] = None
    try:
        from workers.queue import oldest_run_completed_at
        oldest = oldest_run_completed_at(db_path)
    except sqlite3.Error as exc:
        error = f"{type(exc).__name__}: {str(exc)[:120]}"
    reach = window_reach(now, days, oldest, observed)
    reach["reach_error"] = error
    reach["db"] = str(Path(db_path))
    return reach
