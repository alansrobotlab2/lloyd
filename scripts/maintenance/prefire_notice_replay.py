#!/usr/bin/env python3
"""Replay #4938's pre-fire projection over a committed `pause_journal` extract.

`windowwatch.prefire_notice` pages when a live hold covers a tracked window unit's NEXT
fire. Before #4938 landed, a hold that declared no release covered EVERY fire ahead of the
tick — and `windowwatch.py`'s own `PREFIRE_HORIZON_S` comment has carried the cost of that
reading since it landed ("12 page events = 0.48/day of which only 4 fell inside a span that
really did consume a fire — 33% precision", "the same replay bounded to one day gives 2
pages") with no file anywhere backing those numbers. This script is that file: it re-derives
them from the extract alone, so the comment stays checkable after the groundskeeper's 30-day
prune deletes the live rows they were measured against.

    scripts/maintenance/prefire_notice_replay.py \
        ~/obsidian/backlog/data/2026-12-08.4938-lloyd-data-workers.db \
        --fire lloyd-persistence-window=Mon:02:10-08:00 \
        --fire lloyd-egress-window=Mon:06:23-08:00

The two fires are the two `OnCalendar=` lines of the tracked timers as the unit files state
them (`agent-services/systemd/lloyd-*-window.timer`: `Mon *-*-* 02:10:00` and
`Mon *-*-* 06:23:00`), written here with the box's own UTC offset so the expansion does not
need a tz database: every date in this window is PST (-08:00), because DST ended
2026-11-01, which is why 02:10 local is 10:10Z and 06:23 local is 14:23Z. The bound is read
from `windowwatch.PREFIRE_HORIZON_S`; it is not restated here.

THE MODEL, exactly (this is what a reader has to audit, so it is not left in prose):

  * span  — a `value='1'` take row closed by the earliest `value='0'` row naming it in
    `hold_id` — the pairing `2026-11-19.4327-lloyd-data-workers.witness.md` states and uses.
    A take with no lift inside the id range is not a span (an open hold has no window to
    replay). The id range defaults to 39-84, the projection's range: 23 spans, first take
    2026-11-08T05:08:24.710281+00:00, last lift 2026-12-03T02:10:11.387724+00:00.
  * tick  — a wall-clock hour boundary (minute 0, second 0, UTC) with take < tick <= lift.
    The guardian re-reads hourly (`windowwatch.CHECK_INTERVAL_S = 3600.0`), and the tick is
    the `now` it would have called the predicate with.
  * fire  — each unit's next fire at or after the tick, expanded weekly from the calendars
    above across the whole span range. `prefire_notice` skips a fire already gone
    (`fire < now`) and covers one at or after it.
  * page  — ONE event per span: the first tick at which the predicate is satisfied for at
    least one unit. One per span because the alert latches — the condition repeating on the
    next tick does not page again — so a page is a notice an operator received, not a tick.
    Counting per tick instead gives ~40 and is not the figure.
        - unbounded arm  — any next fire at or after the tick covers (the reading #4938
          replaced). Against two weekly timers there is always one, so a span pages exactly
          when it contains an hour boundary at all: 12 of the 23.
        - bounded arm    — the same, and `fire - tick <= PREFIRE_HORIZON_S`. Two pages:
          id 65 (first paged tick 2026-11-16T11:00Z, next egress fire 2026-11-16T14:23Z,
          3.4 h ahead) and id 75 (tick 2026-11-22T22:00Z, next persistence fire
          2026-11-23T10:10Z, 12.2 h ahead). Of those two only 75 consumed anything, so
          this arm prints 1 true positive of 2 — 50%, which is NOT the 33% above and is
          not the figure the comment carries. This is "the same replay bounded to one day
          gives 2 pages", and it is what the constant's 86,400 s value was chosen against.
  * true positive — a page whose span really did consume one of those fires: a fire instant
    falls inside [take, lift], OR the take lands within CONSUME_LAG_MAX_S AFTER a fire (the
    run that fire launched is the thing that took the hold). Backlog #4938's own finding names
    this shape — spans 51 (Nov 9 14:24:55Z), 67 (Nov 16 14:25:23Z) and 81 (Nov 30 14:25:26Z),
    "eval-window machine holds that landed 1m55s-2m26s AFTER the 06:23 PST egress fire whose
    run they consumed" — and this replay measures those lags independently at 115.0 s, 143.2 s
    and 146.2 s: 1m55s, 2m23s, 2m26s. (`windowwatch.py`'s wording for the same three is the
    wider "3-4 h spans"; the 1m55s-2m26s phrase is #4938's, and the item, not the comment, is
    its source.) This label is the replay's analytic, not a windowwatch behaviour: at tick time
    the check has no idea whether the fire ahead will be consumed. Of the four, only id 75 is a
    covers-hit — the #4695 shape, live 12h53m before the 2026-11-23T10:10Z persistence fire
    (take 2026-11-22T21:17:25Z) and before that Monday's 14:23Z egress fire too.

    What the missing 8 of 12 are, because "33% precision" needs its complement stated: the
    paged spans that consumed nothing are 55 (31.6 min), 59 (1583.7 min), 61 (807.5 min), 63
    (2803.6 min), 65 (59.1 min), 69 (1309.0 min), 77 (121.7 min) and 83 (347.8 min) — 7,064.1
    min = 117.7 h of window paged on nothing, 116.2 h of it (99%) in six person holds
    (59, 61, 63, 69, 77, 83) and 90.7 min in two short `eval-window` holds (55, 65). Not one
    of the eight contains a tracked fire: of the twelve weekly instants the replay expands
    (10:10Z and 14:23Z on Mondays 11-02 through 12-07; eight of them inside the span window),
    none falls inside any of the eight — a page on one of them is noise by construction, the
    hourly gate having found an hour boundary inside a hold that had nothing to do with any
    window. That is the imprecision the horizon was bought to spend.

    The lag bound is a RANGE, not a point, and the range is printed with the answer so the
    sensitivity is visible: of the 12 paged spans the largest lag counted is 146.2 s (id 81,
    2026-11-30T14:25:26Z, after the 14:23Z fire) and the nearest lag NOT counted is 238.7 s
    (id 65, 2026-11-16T10:13:58Z, after the 10:10Z persistence fire — which it never covered,
    lifting at 11:13Z). Any bound in (146.2, 238.7) s answers 4 true positives; 180 s sits in
    that gap. A reader who disputes the gap disputes one number and can re-run it, which is
    the point of committing the replay instead of the figure.

No live store is read and nothing is written: the extract is opened `file:…?mode=ro`.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_GUARDIAN = ROOT / "agent-services" / "guardian"
if str(_GUARDIAN) not in sys.path:
    sys.path.insert(0, str(_GUARDIAN))

import windowwatch as WW  # noqa: E402  (imported for PREFIRE_HORIZON_S and nothing else)

#: Beyond this a take is no longer read as "the run this fire launched". Sensitivity is
#: printed with the answer; see the docstring's true-positive clause.
CONSUME_LAG_MAX_S = 180.0

COLS = "id, at, value, holder_kind, actor, hold_id"

#: `Mon:06:23-08:00` — weekday, local HH:MM, and the local UTC offset.
FIRE_RE = re.compile(
    r"^(?P<day>Mon|Tue|Wed|Thu|Fri|Sat|Sun):(?P<hh>\d{1,2}):(?P<mm>\d{2})"
    r"(?P<oh>[+-]\d{2}):(?P<om>\d{2})$")
WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def _ts(text: str) -> datetime:
    """`2026-11-08T05:08:24.710281+00:00` -> aware UTC datetime."""
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def spans(con: sqlite3.Connection, id_min: int, id_max: int) -> list[dict]:
    """Closed take/lift pairs in the id range, ordered by take id."""
    rows = con.execute(
        f"select {COLS} from pause_journal where id between ? and ? order by id",
        (id_min, id_max)).fetchall()
    lifts: dict[int, str] = {}
    for _id, at, value, _kind, _actor, hold_id in rows:
        if value == "0" and hold_id is not None:
            cur = lifts.get(hold_id)
            if cur is None or at < cur:                 # earliest lift naming this take
                lifts[hold_id] = at
    return [{"take_id": tid, "take": _ts(at), "lift": _ts(lifts[tid]),
             "kind": kind, "actor": actor}
            for tid, at, value, kind, actor, _hold in rows
            if value == "1" and tid in lifts]


def parse_fire(spec: str) -> tuple[str, dict]:
    """`lloyd-egress-window=Mon:06:23-08:00` -> (unit, calendar).

    The offset is the box's own, so a unit file's local `OnCalendar` expands to the UTC
    instants systemd will fire at without reading a tz database.
    """
    unit, _, rest = spec.partition("=")
    m = FIRE_RE.match(rest)
    if not m:
        raise SystemExit(f"--fire {spec!r}: expected UNIT=Weekday:HH:MM±HH:MM "
                         f"(e.g. lloyd-egress-window=Mon:06:23-08:00)")
    g = m.groupdict()
    oh, om = int(g["oh"]), int(g["om"])
    sign = -1 if g["oh"].startswith("-") else 1
    return unit, {"weekday": WEEKDAYS[g["day"]], "hour": int(g["hh"]),
                  "minute": int(g["mm"]),
                  "offset": timedelta(hours=abs(oh), minutes=om) * sign}


def expand_fires(calendars: dict[str, dict], lo: datetime, hi: datetime) -> dict[str, list[datetime]]:
    """Weekly expansion of each calendar, covering [lo - 7d, hi + 7d]."""
    out: dict[str, list[datetime]] = {}
    for unit, cal in calendars.items():
        day = datetime(*(lo - timedelta(days=7)).date().timetuple()[:3],
                       cal["hour"], cal["minute"], tzinfo=timezone(cal["offset"]))
        instants = []
        while day <= hi + timedelta(days=7):
            if day.weekday() == cal["weekday"]:
                instants.append(day.astimezone(timezone.utc))
            day += timedelta(days=1)
        out[unit] = instants
    return out


def hour_ticks(lo: datetime, hi: datetime) -> list[datetime]:
    """Wall-clock hour boundaries in (lo, hi] — the guardian's hourly re-reads."""
    tick = (lo + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    out = []
    while tick <= hi:
        out.append(tick)
        tick += timedelta(hours=1)
    return out


def lag_after_fire(span: dict, instants: list[datetime]) -> float | None:
    """Seconds between this span's take and the nearest fire at or before it."""
    lags = [(span["take"] - f).total_seconds() for f in instants if f <= span["take"]]
    return min(lags) if lags else None


def classify(span: dict, instants: list[datetime]) -> dict:
    """Did this span really consume a fire, and how close did its take land?"""
    covers = any(span["take"] <= f <= span["lift"] for f in instants)
    lag = lag_after_fire(span, instants)
    by_lag = (not covers) and lag is not None and lag <= CONSUME_LAG_MAX_S
    return {"covers": covers, "lag": lag, "true_positive": covers or by_lag,
            "lag_counted": by_lag}


def replay(db: Path, calendars: dict[str, dict], id_min: int, id_max: int) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    sp = spans(con, id_min, id_max)
    meta = con.execute(
        "select captured_at_utc, pause_rows_at_capture, source_bytes from witness_meta"
    ).fetchone()
    table = con.execute("select min(id), max(id), count(*) from pause_journal").fetchone()
    con.close()
    if not sp:
        raise SystemExit(f"no closed take/lift spans in {db} ids {id_min}-{id_max}")

    lo = min(s["take"] for s in sp)
    hi = max(s["lift"] for s in sp)
    per_unit = expand_fires(calendars, lo, hi)
    all_fires = sorted(f for inst in per_unit.values() for f in inst)
    window_days = (hi - lo).total_seconds() / 86400.0

    out: dict = {"extract": str(db), "captured_at_utc": meta[0],
                 "rows_at_capture": meta[1], "source_bytes": meta[2],
                 "table_ids": f"{table[0]}-{table[1]}", "table_rows": table[2],
                 "id_min": id_min, "id_max": id_max, "spans": len(sp),
                 "window_days": window_days, "first": lo, "last": hi,
                 "horizon_s": WW.PREFIRE_HORIZON_S, "arms": {}}

    for arm, horizon in (("unbounded", None), ("bounded", WW.PREFIRE_HORIZON_S)):
        limit = None if horizon is None else timedelta(seconds=horizon)
        paged: list[int] = []
        first_tick: dict[int, tuple[datetime, list[str]]] = {}
        for s in sp:
            for tick in hour_ticks(s["take"], s["lift"]):
                covered = [u for u, inst in per_unit.items()
                           if any(f >= tick and (limit is None or f - tick <= limit)
                                  for f in inst)]
                if covered:
                    paged.append(s["take_id"])
                    first_tick[s["take_id"]] = (tick, covered)
                    break
        verdicts = {s["take_id"]: classify(s, all_fires) for s in sp if s["take_id"] in paged}
        tps = sorted(i for i, v in verdicts.items() if v["true_positive"])
        out["arms"][arm] = {
            "pages": len(paged), "paged_ids": paged, "first_tick": first_tick,
            "pages_per_day": (len(paged) / window_days) if window_days else 0.0,
            "true_positives": len(tps), "tp_ids": tps,
            "tp_share_pct": round(100.0 * len(tps) / len(paged)) if paged else 0,
            "verdicts": verdicts,
            # The answer as a function of CONSUME_LAG_MAX_S: any bound strictly inside
            # this interval yields the printed true-positive count. None when no page in
            # this arm was classified by the lag rule at all, which is the arm saying it
            # does not test the bound — not the bound being 0.
            "lag_range_s": None,
        }
        lagged = [v["lag"] for v in verdicts.values() if v["lag_counted"]]
        rejected = [v["lag"] for v in verdicts.values()
                    if not v["true_positive"] and v["lag"] is not None]
        if lagged and rejected:
            out["arms"][arm]["lag_range_s"] = f"({max(lagged):.1f}, {min(rejected):.1f})"
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("extract", type=Path, help="pause_journal witness .db (opened ro)")
    ap.add_argument("--fire", action="append", required=True, dest="fires",
                    metavar="UNIT=WEEKDAY:HH:MM±HH:MM",
                    help="one per tracked window timer, as its OnCalendar line reads; "
                         "normally twice")
    ap.add_argument("--id-min", type=int, default=39)
    ap.add_argument("--id-max", type=int, default=84)
    a = ap.parse_args(argv)

    r = replay(a.extract, dict(parse_fire(s) for s in a.fires), a.id_min, a.id_max)
    print(f"extract={r['extract']}")
    print(f"captured_at_utc={r['captured_at_utc']} rows_at_capture={r['rows_at_capture']} "
          f"source_bytes={r['source_bytes']}")
    print(f"table=ids {r['table_ids']} ({r['table_rows']} rows) replayed=ids "
          f"{r['id_min']}-{r['id_max']}")
    print(f"spans={r['spans']} first={r['first'].isoformat()} last={r['last'].isoformat()} "
          f"window_days={r['window_days']:.2f}")
    for arm in ("unbounded", "bounded"):
        x = r["arms"][arm]
        tag = f"bounded(horizon={r['horizon_s']:.0f}s)" if arm == "bounded" else arm
        print(f"{tag} pages={x['pages']} paged_ids={','.join(map(str, x['paged_ids']))} "
              f"pages_per_day={x['pages_per_day']:.2f} "
              f"true_positives={x['true_positives']} "
              f"tp_ids={','.join(map(str, x['tp_ids']))} "
              f"true_positive_share={x['tp_share_pct']}%")
        rng = x["lag_range_s"]
        print(f"{tag} consume-lag bound={CONSUME_LAG_MAX_S:.0f}s; "
              + (f"any bound inside {rng} s answers {x['true_positives']} true positives"
                 if rng else
                 "no page in this arm needed the lag rule (every true positive covers a "
                 "fire outright), so this arm does not test the bound"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
