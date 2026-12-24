"""Fleet surveillance for the autonomy scheduler — the alarms, not the dispatch.

Nine steps live here, and none of them is about enqueuing:

- the grossly-overdue stall alarm (#24/#48/#75, #1550), `_grossly_overdue`, with the
  operator-pause clause that says when a held pool, not a stuck scheduler, owns a
  backlog (#1744);
- the starving-queue clause of that same alarm (#2692), `_queue_starving`, which
  names which source is waiting and says priority starvation when the pool is
  demonstrably claiming other work;
- the lost-cycle ledger (#2552), `_window_losses`, which records a windowed task
  whose `preferred_hours` occurrence closed while the pool's claims were held — the
  one reader that can see the hold at all — and carries the instant the current
  outage's first alert went out;
- the second stall assertion (#421), `_next_run_stalled`, keyed on each task's own
  `next_run`, on its own streak and its own 24 h cooldown;
- the failure-throughput census (#2890, extended by #2899 and #2956),
  `_census_failure_throughput`, last in the tick because it counts all of it, and on
  a cadence of its own because a job that fails every ten minutes is working, not
  failing;
- the unparseable-task-file scan (#939), `_scan_unparseable_task_files`, on its own
  30 min cadence, which is the only thing that notices a task file the scheduler
  silently drops;
- the engine-build check (#4137), `_check_engine_build`, on its own 6 h cadence and last
  in the tick, behind both stall alarms — the caller
  `scripts/maintenance/engine_build_drift.py` never had, which is why a true DRIFT sat at
  exit 1 for 32 days with the doc attributing the property to a build that no longer
  answered. Since #5350 it closes the other half of that loop too: a DRIFT whose next
  reading is PASS is retracted once, in the same daily note the alarm was written to,
  naming the build that cleared and whether the property was RE-MEASURED or the engine
  ROLLED BACK without re-measurement — an alarm that outlives its own condition is a
  standing instruction nobody can retract. It is the one seat here that reaches the
  engine, and only for `/version`, so its position in the tick is what keeps a slow
  answer off the stall alarms' path. A detector, not an alarm: it adds no stall
  assertion and no throughput class;
- the research-artifact watch (#4273, gate widened by #4743, second arm by #4971),
  `_check_research_artifacts`, on its own 6 h cadence: the scheduled reader
  `app.research_store`'s two absence arms never had — `stats()["missing_artifacts"]`
  ({count, paths}, a note gone from the working tree) and `stats()["undurable_notes"]`
  ({count, ids}, a settle whose snapshot copy never landed, so the vault note is the only
  copy). It records both every run and alerts whenever EITHER arm names a path or a row id
  the last record did not — one rule over both arms, whatever either count did, so a note
  restored and another lost inside one window holds the count level while a note still goes
  missing, and three rows newly unsnapshotted are a fire at a level missing count. It also
  carries its own witness since #5310 (`_research_arm_witness`): a read that returns moves
  a clean-read stamp, a read that raises records the failed instant instead, and an arm
  still asking twice its cadence after its last completed read posts — so this bullet's
  "records both every run" is a claim a later reader can check rather than one the stamp
  asserted;
- the untracked-research-note probe (#4865), `_check_research_untracked`, on its own
  4 min cadence and NOT behind the 6 h gate above, because the exposure it brackets — a
  note written, never committed, then deleted — was measured at 2 min 50 s to 1 h 34 min.
  It is the attribution half the eight closed items in that family never had: the notes
  were recoverable and anonymous, and `git log --all --diff-filter=D --
  knowledge/research/` has produced 0 rows forever.

This is the fleet-watch seat's roster of record (#3516). The steps are decided in one
place, `tick()`, and `tests/test_fleet_watchdog.py` derives them from its source and
holds this list — and the copy in `WorkerPool._watch_fleet`'s docstring — to that
derivation, so a step that arrives in the tick has to be named here in the same
change. The headline count is checked against the list beneath it for the reason it
rotted: #2552 and #2890 both landed under a headline that still counted three alarms
and a scan, and a reader of `pool.py` never learned the seat had grown.

They used to sit inside `workers/sources/scheduled_task.py:enqueue_if_due`, and that
cost more than length: `workers/pool.py` skips that call outright for a source whose
config block says `enabled: false`, so a dispatch-side switch disarmed every alarm
here and raised no alert about the disarmament — an alarm cannot report its own
silencing (#1682). They were also paced by the dispatch tick and paid its watermark
round-trip, while their own cooldowns are 6 h, 24 h and 30 min.

The seat is `WorkerPool._watch_fleet`, beside `_maybe_sweep_poisoned` and
`_probe_services`, whose docstring is the precedent: a reader that has to run when
the fleet is not running cannot be a work source, because a work source is starved
exactly when the fleet is backed up.

What stayed on the dispatch side, and why:

- `_vllm_healthy` and the gate that acts on it, plus `_note_vllm_outage` and the
  outage accounting it drives. #938's invariant is that an outage pauses DISPATCH and
  not WATCHING, and the gate is dispatch: `enqueue_if_due` probes it, accounts for the
  tick, and returns before enqueuing. If the gate moved here the invariant would hold
  only while nothing sat behind it, which is how #938 broke the first time; #1683 owns
  the outage alarm's threshold, so it stays put for that round too.
- `get_due_tasks`, the per-task model-server skip, and the enqueue itself.

The pacing came with the functions: the 5-tick streaks, the 6 h and 24 h cooldowns and
the 30 min scan are the constants below, unchanged, and the pool's own tick (60 s)
paces them exactly as the source's tick did. The one value read from the source's
config block is `max_duration_seconds` — never its `enabled` key, which is the whole
point of the move.
"""

from __future__ import annotations

import asyncio
import logging
import re

from workers.queue import MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, WorkQueue
# #3713: the stall alarm and the Mission Control figure attribute a wait the same
# way or not at all, so they share the one function that answers which lanes a claim
# gate is holding back. `workers.pool` imports this module only inside
# `WorkerPool._watch_fleet`, never at module scope, so importing it here is not a
# cycle; a box with no pool in this process gets `[]` and every waiting row counts as
# starvation, which is the side that cannot hide an outage.
from workers.pool import current_held_source_names
# The observation kind this module's alarms carry (#5181). The throughput census reads
# `runs` for two complete UTC days through `queue._connect()`, so its clause is
# window-backed even though its SQL is reached through an accessor and no `from runs`
# grep that is case-sensitive finds it — which is exactly why the kind is declared here
# and its hours resolved through the queue's own accessor, in the one definition that
# exists (`app.alarms`, which reads `app.autonomy._health_window_fields`).
from app.alarms import mark_clause, window_kind_from_store

logger = logging.getLogger("lloyd-workers.fleet_watchdog")

#: The queue `source` id of the dispatch path these alarms watch, and the
#: sources-config block whose `max_duration_seconds` the starving clause weighs the
#: backlog against. The same string as `scheduled_task.NAME`, spelled out here rather
#: than imported: the watchdog must not have to import the dispatcher to ask it what it
#: is called, and a key of the watchdog's own in `config.yaml` would be a config change
#: outside what a round of this size may land.
NAME = "scheduled-task"
#: The fallback the dispatch tick applied before the split (`src_cfg.get(
#: "max_duration_seconds", 1800)`), kept rather than trusted from the live config so
#: a missing block reads as the old default instead of as zero. NOT the pool's cap:
#: #4103 unified THAT to one reader (`workers/pool.py::source_max_duration_seconds`,
#: whose fallback is 900) and deliberately left this number out of it — this one only
#: weighs the oldest claimable item against a ceiling to decide whether dispatch is
#: starving, so inheriting 900, or 0 from a missing block, would call ordinary queued
#: work starving. `tests/test_fleet_watchdog.py` pins the behaviour that depends on it.
#:
#: #4506 moved WHAT that ceiling is: the starving clause now pages at
#: `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` (imported above from `workers/queue.py`, 6 h =
#: 21 600 s), which is the claim path's own opinion of a legitimate wait, and not at
#: three times this field. On the live config (`max_duration_seconds: 3600`) that bound
#: was 3 x 3600 = 180 min, and two consecutive hold-free healthy days crossed it — so
#: the field is read here for the run-cap question it answers, and the page bound is no
#: longer one of its uses. The read stays, and stays a single field: #1682's clause is
#: that the watchdog reads this one field and never the source's `enabled` key, and a
#: round that deleted the read to tidy it would delete that guard with it.
DEFAULT_MAX_DURATION_SECONDS = 1800

# Stall alarm: a task overdue by more than this multiple of its interval (with its
# dependency met) should have run; if any are for N consecutive checks, alert once.
_STALL_INTERVAL_MULT = 2.5
_STALL_ALARM_TICKS = 5
# The alarm fired 100 times in 6 days because it could not tell "dispatch is
# broken" from "there is no capacity": #24/#48/#68/#75 are permanently overdue
# when demand exceeds the 2 shared slots. Re-alerting at most this often keeps
# a genuine stall visible instead of drowned.
_STALL_ALERT_INTERVAL_SECONDS = 6 * 3600
# The second, quieter stall assertion (#421). The alarm above is keyed on
# due-ness and `last_run` and its three exclusions are load-bearing for noise —
# they are also exactly the shapes that sat silent for 41 h and 60 h on
# 2026-09-07/08, so this one is keyed on each task's own `next_run` and reads
# none of those three inputs. Quieter by construction: the key is a whole
# period (not 2.5x a partial one) and the cooldown is a day, not 6 hours. Its
# streak is a separate counter so neither alarm can reset the other's.
_STALL_NEXTRUN_TICKS = 5
_STALL_NEXTRUN_ALERT_INTERVAL_SECONDS = 24 * 3600
#: How far past its OWN `next_run` an upstream may sit, with a `success` newest run
#: record, before its lateness is a reason to name the chain: one hour. #2695 set the
#: shape and the width it shipped with (30 min); #2950 widened the width to what its
#: own measurement said.
#:
#: A completion is what moves `next_run` (`app/autonomy.py`, `next_run_gap`'s own
#: docstring), so between an upstream's launch and its finish its stamp is behind by
#: exactly the length of its run — and on the 05:00 nightly chain that window is the
#: whole 05:00-05:09 slot the watchdog's own tick lands in. Without a threshold here,
#: `up_hours > 0` admitted the dependent every single night: 2026-10-08 through
#: 2026-10-13 each carry the alert, #42 named at 0.1 h behind an upstream that was
#: four minutes into a run that finished eight minutes later. An alarm that fires on
#: the arithmetic of a healthy chain is not an alarm, and its 24 h cooldown made it a
#: metronome.
#:
#: What the grace does NOT touch is the other disjunct. A newest run record that is
#: not a `success` opens the door at any lateness, including none, because that is the
#: fault #2417 was built for — #38 dying at 05:04:09Z on 2026-10-08 and its three
#: dependents going 6.2 h / 3.4 h / 2.7 h late behind it, unpinned byte for byte by
#: `test_a_dependent_three_hours_behind_a_failed_upstream_is_flagged`. Sibling in
#: reasoning: `MISSING_ARTIFACT_GRACE_HOURS` (`grep -n '^MISSING_ARTIFACT_GRACE_HOURS'
#: app/autonomy.py`) bounds a hold that no longer has a thing to wait for, the same
#: shape of judgement on the dispatch side.
#:
#: The width is a ruling, and a measured one — #2695's `ruling` field, executed here.
#: Over 2026-10-14..10-17 the readings this grace actually suppressed ran 1…29 min
#: (`grep -ho "sits [0-9]* min past its own" ~/lloyd-data/logs/server.err*` over the
#: retained logs), so the 30 min it shipped with sat at 97% of its own tail and one
#: slightly longer upstream run would have re-opened the alarm #2695 killed; #24's
#: 28.8-min run at 2026-10-17T16:18Z is that same reading from the run side. One hour
#: is 2x the worst measured run. The alternative #2695 weighed and REJECTED is deriving
#: the grace as a fraction of the UPSTREAM's own interval, and it stays rejected for two
#: reasons: an interval says nothing about run length — #24 is `daily` and its run was
#: 28.8 min, so a fraction wide enough for it is nowhere near wide enough for an
#: `every-15min` upstream, which is exactly where the nightly arithmetic #2695 closed
#: lives — and a bound that moves with a schedule field cannot be read off the line this
#: record prints, which is the only evidence a reader of `server.err` has. One fixed
#: named constant, widened when a measurement says the tail moved, is the ruling.
#:
#: One scan says so in the log per suppressed chain, unsuppressed by any cooldown: the
#: window this closes runs from zero to `_NEXTRUN_UPSTREAM_GRACE_HOURS`, so the record
#: cannot repeat the way the declared-park log could, and that log's 24 h slot is what
#: keeps "nothing is late" and "everything late was parked" two sentences rather than
#: this one's budget. Its LOWER edge is #2950: an upstream whose own stamp is still in
#: the future is not a late upstream being forgiven, and printing it as one is what put
#: 3,556 lines reading `sits -167 min past its own next_run` for #98 -> #24 into four
#: days of log.
_NEXTRUN_UPSTREAM_GRACE_HOURS = 1.0
#: Where the `next_run` alarm's last-reached-a-person instant is persisted: the
#: queue's own watermark table, under this source, in the same row pattern the
#: operator pause uses (`workers/pool.py:PAUSE_WM_SOURCE`). See
#: `_last_alert_instant` for why the instant is the VALUE rather than the row's
#: `updated_at`.
_NEXTRUN_WM_KEY = "nextrun_alerted_at"
#: The due-ness alarm's own row beside it (#2662) — same source, its own key, so
#: neither alarm can spend the other's cooldown. The key string is also the `_state`
#: key it mirrors, which is what lets one pair of functions serve both alarms: the
#: `_state` name and the watermark name for an alarm's instant are the same word.
_STALL_WM_KEY = "stall_alerted_at"

# How often to re-scan the task files for ones the scheduler cannot parse (#939).
# This used to be a one-shot per process: the flag was set on the first tick and
# every later tick inherited that first tick's answer, so a file that turned
# unparseable while the scheduler was up — a half-written file from a crashed
# vault sync, a bulk edit cut off before its closing `---` fence — stopped being
# dispatched and produced no alert until the next backend restart, which a round
# under observation can defer for a day. Re-scanning is the cheap half; neither
# stall alarm can cover this class, because both iterate sets built from files
# that ALREADY parse, so a file parsing to `None` is missing from their input as
# well as from dispatch. 30 min costs one directory scan per interval at the
# pool's 60 s tick and sits inside the one-hour ceiling #939 sets.
_UNPARSEABLE_SCAN_SECONDS = 30 * 60
# ── the worker pool's failure-throughput census (#2890) ──────────────────────
#: The day-over-day ratio that is worth a line: the newer complete UTC day must
#: carry at least this many times the older day's `failed` count, with the
#: denominator floored at 1 so a quiet predecessor does not divide away a day of
#: real failures. Priced on the live store rather than guessed — over the 24
#: adjacent pairs of COMPLETE UTC days that `workers.db` could evaluate on
#: 2026-10-17, this fires on 2: `2026-09-23` (10 failed vs 1) and `2026-10-16`
#: (137 vs 7). Two lines across the 26 days of `runs` rows that store spans is a
#: census of an event, which is why this is not the daily-note flap counter Config
#: Application #40 declined on 2026-10-01 (`run_40_20261001_090101.md:67`) for
#: instrumenting a channel whose flapper was already fixed: that one measured a
#: producer known to be quiet, this one writes for a population no writer covered.
_THROUGHPUT_RATIO = 10
#: The absolute floor, #2899's second leg on the SAME reading. A ratio is a
#: comparison, and a comparison is blind on exactly the days #2890's owed entry
#: named: `2026-09-29` (187 `failed` runs against 27 = 6.93x) and `2026-10-07` (75
#: against 12 = 6.25x) are the two worst days the live store holds and neither
#: reached a note, because the day before each was ALREADY bad. This leg asks the
#: other question of the same newest-complete-day pair — is this day itself bad,
#: whatever its predecessor looked like — so it inherits the adjacency gate and the
#: rule that an absent predecessor is not a zero, rather than counting a day the
#: pool never ran. Pinned rather than derived, because a baseline computed from
#: recent days is the very blindness being repaired: over the 25 complete UTC days
#: `workers.db` held on 2026-10-17 the sorted per-day `failed` counts are
#: [1,5,6,6,7,7,8,8,9,9,10,10,10,12,13,14,15,20,27,27,32,57,75,137,187], and the
#: only gap wide enough to separate an ordinary bad day from the four worth a line
#: is 32→57, so ANY floor inside it fires on exactly {09-24:57, 09-29:187,
#: 10-07:75, 10-16:137} — three lines in 25 days beyond the one the ratio already
#: caught. Where inside that gap to put it, and whether 40 is still the right place
#: after a week of real traffic, is #2899's owed measurement, not a call this
#: constant can make for a future store.
_THROUGHPUT_FLOOR = 40
#: This alarm's own "we already told someone" row, holding the UTC DAY it last
#: reported — a day string, not an instant. The dedupe unit is a day, so a
#: cooldown in seconds would let the first tick after the pair rolls over post the
#: SAME day again, and a promise about a day cannot be kept with a stopwatch. Keyed
#: beside `_STALL_WM_KEY` and `_NEXTRUN_WM_KEY` under this module's own name, so no
#: alarm can spend another's silence and no alarm's persisted instant moves when
#: this one fires. It is also the ONLY throughput row: the ratio leg and the floor
#: leg (#2899) are two rules over one reading of one day, so they share this
#: watermark rather than each carrying a key of its own — a per-leg key would let a
#: day that trips both reach a person twice, which is one alarm spending its own
#: silence.
_THROUGHPUT_WM_KEY = "throughput_day"

#: How much of the store this census speaks over, in days: the last two COMPLETE UTC
#: days, which is what `_throughput_census` selects. Declared rather than re-derived so
#: the alarm's own window has one spelling, and the hours the marker publishes come from
#: `app.alarms.window_kind_from_store` over that span — never from a second `min()` here.
_THROUGHPUT_WINDOW_DAYS = 2
#: Failure classes, read off `runs.summary` as substrings. These are the strings
#: the 2026-10-16 census actually found (99 / 24 / 3 / 6 / 3 / 1 of its 137), not a
#: taxonomy imposed on it — and the census reports an `other` remainder beside them
#: regardless, so the tallies always sum to the count on the line and a failure mode
#: nobody has classified yet reads as "other grew" instead of as silence.
_THROUGHPUT_CLASSES: tuple[tuple[str, str], ...] = (
    ("no structured answer", "no structured answer"),
    ("connect error", "ConnectError"),
    ("connect timeout", "ConnectTimeout"),
    ("peer closed connection", "peer closed connection"),
    ("turn never completed", "turn never completed"),
    ("model server refused the task", "deferring task"),
)
#: The floor on the since-boot window, in minutes (#2956). The line expresses the
#: day's failures that fall at or after the host boot instant as a rate per this many
#: minutes, so a boot-window burst and an hour of live pressure are readable on one
#: scale. It is a FLOOR on the denominator, not a fixed denominator: a census that
#: runs two minutes after a boot with 3 failures behind it would divide by 2 and
#: print 22.5 / 15 min, which is arithmetic about how recently the machine came up
#: rather than a rate anything can be compared to. Fifteen minutes is the unit the
#: defect was argued in ("with a post-boot rate of 0 / 15 min, report the post-boot
#: rate beside the raw day count"), so the line keeps that unit.
_THROUGHPUT_RATE_WINDOW_MINUTES = 15
#: How wide the failure CLUSTER the #3494 field measures is, in minutes. This is the
#: ONLY place that width appears: `_throughput_census` hands it to
#: `_largest_failure_cluster` and `_throughput_alert_message` prints it, both by name,
#: for the reason #3063 recorded one constant above — a literal unit agrees with its
#: divisor only until the divisor moves, and here the thing it would silently disagree
#: with is the window a reader judges a burst against.
#:
#: It is NOT `_THROUGHPUT_RATE_WINDOW_MINUTES`, and the two must never be unified:
#: that one is the denominator a since-boot RATE is normalised to (15 min, the unit the
#: #2956 defect was argued in), this one is the sliding window a COUNT is taken over.
#: Five minutes is the item's stated width, adopted by its 2026-10-27 triage as the
#: contract's call, and it is wide enough to hold the 2026-10-26 signature that the
#: day totals cannot see — 15 failures in 207 s across 4 sources, which is one shared
#: dependency failing at once, not four defective sources.
_THROUGHPUT_CLUSTER_WINDOW_MINUTES = 5
#: Where the host's uptime is read (#2956). `/proc/uptime`'s first field is seconds
#: since boot, so boot is `now - uptime`, and that is one `open()` beside the
#: `workers.db` read the census already does. `uptime -s` returns the same instant and
#: costs a fork on a tick that runs every 60 s, which is the reason this reads the
#: file rather than shelling out. Absent outside Linux, and the caller reads that as
#: no boot knowledge and prints the line it prints today — never as a guess.
_PROC_UPTIME_PATH = "/proc/uptime"
# Surveillance state, module-global for the reason the source had it: the streaks and
# cadence slots have to survive from one scheduler tick to the next, and
# `tests/test_autonomy_scheduler.py` restores this dict's CONTENTS around every test
# that reads it so no test inherits another's streak (#939, #1682). The outage's three
# keys stayed in `scheduled_task._state` with the alarm that writes them.
_state = {
          # `_unparseable_scan_at` is the instant the parse scan last ran (None
          # until the first tick takes its slot) and `_unparseable_alerted` the
          # file names it has already raised. Together they make the scan a
          # cadence with transition-only alerting, so neither an unchanged bad
          # set nor a healthy one sends a message every half hour.
          "unparseable_scan_at": None, "unparseable_alerted": set(),
          "stall_streak": 0, "stall_alerted_at": None,
          # `nextrun_alerted_at` is the instant the `next_run` alarm last REACHED A
          # PERSON, and is written only on that route. A scan that found nothing but
          # declared parks never reaches one, so it writes the key beside it instead —
          # its own log cadence, so the record repeats at the alarm's interval without
          # spending the alert cooldown that a real stall will need (#1661). Of these
          # Both alert instants are mirrored into the queue — `nextrun_alerted_at`
          # under `_NEXTRUN_WM_KEY` (#1735) and `stall_alerted_at` under
          # `_STALL_WM_KEY` (#2662) — because each is the promise "once per 24 h" /
          # "once per 6 h" and that promise outlives the process that posted the
          # message. A streak and a log slot stay in here: they are this tick's
          # business, and #1735's rationale was always the route to a person, not the
          # name of one key.
          "nextrun_streak": 0, "nextrun_alerted_at": None,
          "nextrun_parked_logged_at": None,
          # `throughput_day` is the UTC day the failure-throughput census last put on
          # the note (#2890) — a day string, mirroring `_THROUGHPUT_WM_KEY`, and the
          # only key in here that is not an instant. The census has no streak: a day
          # either carried the ratio or it did not, and re-confirming that across five
          # ticks would add nothing a single read of the store does not already say.
          "throughput_day": None}


def _source_cfg() -> dict:
    """The `scheduled-task` block of the sources config, re-read every tick.

    The import is function-local because it is the cycle that matters, not the taste:
    `workers.sources` imports `workers.pool`, and `workers.pool` reaches this module
    from `_scheduler_loop`. Re-reading is also what makes `/api/workers/enable` and the
    Tools page take effect without a restart — and the one field taken out of the
    result is `max_duration_seconds`, never `enabled`.
    """
    from workers.sources import get_sources_config
    return dict(get_sources_config().get(NAME) or {})


def _max_duration_seconds() -> int:
    """What the starving clause weighs the oldest claimable item against.

    Read here instead of handed in as `src_cfg`, so the watchdog needs nothing from the
    dispatch path, and falls back to the same 1800 s the dispatch tick fell back to
    rather than to zero — a zero cap would call every queued item starving.
    """
    try:
        return int(_source_cfg().get("max_duration_seconds")
                   or DEFAULT_MAX_DURATION_SECONDS)
    except (TypeError, ValueError):
        return DEFAULT_MAX_DURATION_SECONDS


def _unparseable_task_files() -> list[str]:
    """Task files the scheduler cannot parse (invisible to dispatch).

    Reads `autonomy.AUTONOMY_DIR`, the one directory constant the scans beside it
    already use (`recover_stuck_tasks` at app/autonomy.py:96, `_find_task_file` at
    :161), rather than spelling `Path.home() / "obsidian" / "autonomy"` a second
    time: the value is the same in production — that is how the constant is
    defined, at app/autonomy.py:77 — and the indirection is what lets a test point the
    real scan at a scratch fleet instead of the live board it would alert about."""
    from app import autonomy
    d = autonomy.AUTONOMY_DIR
    bad = []
    for p in d.glob("*.md"):
        if not re.match(r"\d+-", p.name):
            continue
        if autonomy._parse_task_file(p) is None:
            bad.append(p.name)
    return bad


def _active_task_ids(queue: WorkQueue) -> set:
    """Task ids with a live queue row (queued/claimed/running)."""
    try:
        items = queue.list_items(source=NAME, limit=500)
    except Exception:
        return set()
    return {str(i.payload.get("task_id")) for i in items
            if i.state in ("queued", "claimed", "running")
            and i.payload.get("task_id") is not None}


def _grossly_overdue(queue: WorkQueue) -> list:
    """Tasks that are DUE RIGHT NOW yet overdue by > _STALL_INTERVAL_MULT *
    interval AND have no queue row waiting for them.

    The queue-row exclusion is the whole point: a task sitting in the queue
    behind a saturated pool is starved for capacity, not stalled, and flagging
    it forever is what turned this alarm into noise. A task that is due, this
    stale, and NOT in the queue means the dispatch path itself is broken (the
    2026-05-28 silent stall this was built for)."""
    from app import autonomy
    # One resolution set and one instant, the same pair `get_due_tasks` uses
    # (#870): this used to hand `_is_task_due` the runnable set to resolve
    # `depends_on` with, so a `paused` upstream was invisible here too and the
    # alarm's idea of "due" was not dispatch's idea of due.
    resolution = autonomy.dependency_resolution_set()
    active = _active_task_ids(queue)
    now = autonomy._utcnow()
    overdue = []
    for t in autonomy._all_runnable_tasks(resolution):
        if not autonomy._is_task_due(t, resolution, now=now):
            continue
        if str(t.get("id")) in active:
            continue
        interval = autonomy._frequency_interval_seconds(t)
        last = autonomy._parse_iso(t.get("last_run"))
        if not interval or not last:
            continue
        if (now - last).total_seconds() > _STALL_INTERVAL_MULT * interval:
            overdue.append(t.get("id"))
    return overdue


def _row_vs_records(task: dict) -> dict:
    """What a task's own run records claim, set beside what its row's stamps claim.

    The watchdog's "did it actually run" half, asked of the records (#2342). This is
    the file's only read of them, and it is a recent one: before this function
    existed the scan reasoned from the row alone — `hours` from
    `autonomy.next_run_gap`, `hold` from `autonomy.hold_reason`, `queued` from live
    queue rows — and a search of this file for the run-record tree, its database or
    a run listing answered with one hit, prose in `_last_alert_instant`'s (then
    `_last_nextrun_alert`'s) docstring
    warning against raw SQL. So `last_run`, a field in a vault file another writer
    may never have advanced, was the only account this alarm had, and a row that lost
    a completion produced a cause claim about dispatch that the run's own record on
    disk contradicted: `run_79_20261006_051105.md` finished at
    `2026-10-06T05:17:08+00:00` while the alert at 22:00:28 that evening read a
    `next_run: 2026-10-06T05:00:00` as 24 h of silence.

    Four fields, and what each is for:

    * `record_at` / `record_run` — the newest `success` record's finished instant and
      its id, quoted into the alert so a reader can open the file. `''` when the
      records answer nothing, which covers "no directory", "unreadable front matter"
      and "no success" alike: `app.autonomy.newest_successful_run` cannot tell those
      apart and neither can a sentence, because inventing a claim about records this
      reader did not read is the same defect pointed the other way. Such a task keeps
      the wording it has always had, and still alerts.
    * `row_last` — the row's own `last_run`, echoed so the alert can show BOTH sides
      of a disagreement instead of asserting one.
    * `lost_completion` — a success the row never recorded. Strictly newer than
      `last_run`, because `last_run` tracks the last SUCCESS (#86): a record from
      before the row's own stamp is the two accounts agreeing.

    The shape this function cannot describe — a row with no `next_run` at all, which
    `past_next_run` can never flag because the bound requires
    `hours_past_next is not None` — is admitted by the scan itself and shows up here
    as `row_last: ''` beside a real `record_at`. That is #96, unalerted on both
    alarms since before this file existed while its 2026-10-05 success record sat on
    disk.

    Cost, measured on the live board the evening this landed rather than estimated:
    38 rows in the resolution set, 2 shortlisted for a record walk (#68, 499 h past
    its `next_run`, and #96 with no stamp at all), so 2 walks of one small directory
    per tick. That is not a new kind of cost here: `_is_task_due` and `hold_reason`
    each walk one of these same directories for any task everything else called due
    (`app/autonomy.py:2282`, `:2407`, `:2419`), on the scheduler's own 60 s tick.
    """
    from app import autonomy
    at, run_id = autonomy.newest_successful_run(task.get("id"))
    row_last = autonomy._parse_iso(task.get("last_run"))
    return {
        "record_at": at.isoformat() if at else "",
        "record_run": run_id,
        "row_last": row_last.isoformat() if row_last else "",
        "lost_completion": bool(at is not None
                                and (row_last is None or at > row_last)),
    }


def _upstream_block(task: dict, gap: dict, resolution: list[dict], now) -> dict:
    """What the upstream of a late dependent is itself doing — #2417's early door.

    The nightly chain of 2026-10-08 is the shape this exists for: #38's run died at
    `05:04:09Z`, and #42, #39 and #40 went ~6.2 h / 3.4 h / 2.7 h late as a block
    while the only alarm that could see them waited a full declared period apiece.
    Two facts answer that door, both about the task named in `depends_on`: what its
    NEWEST run record says, from `autonomy.newest_run_record` — status-agnostic,
    because `newest_successful_run` answers "failed" and "no records at all" with
    the same `(None, "")` — and whether its own `next_run` stamp is behind.

    The verdict is `late_or_dead`, and it is the union of those two facts and
    nothing else: the newest record is not a `success`, OR the upstream is itself
    past its own `next_run` by more than `_NEXTRUN_UPSTREAM_GRACE_HOURS`. The second
    disjunct's threshold is #2695, and it exists because the stamp is not a health
    signal on its own: `next_run` moves at COMPLETION (`next_run_gap`'s own
    docstring, `app/autonomy.py`), so an upstream that launched on time and is still
    running has a stamp behind it by exactly the length of that run. On the 05:00
    nightly chain the watchdog's tick lands inside that window every single morning,
    which made `> 0` a line the fleet could not stop printing — six nights running,
    about a chain that completed minutes later each time.

    The suppression RECORD that sits beside the verdict carries BOTH edges of that
    threshold, and that is #2950: it is emitted only for
    `0 < up_hours <= _NEXTRUN_UPSTREAM_GRACE_HOURS`, because what it prints asserts the
    upstream is behind, while `not late_or_dead` is equally true of a negative
    `up_hours` — a `daily` upstream whose own completion moved its stamp hours into the
    future, which is the ordinary state of the fleet's most reliable chain and was the
    3,556-line `sits -167 min` record. The VERDICT is not part of that change: an
    upstream ahead of its own stamp has never named a chain, and the dependent's own
    lateness stays the one-period bound's sentence.

    What the grace lets through is unchanged in kind: an early report here still
    means the upstream has not finished what the dependent is waiting on, either
    because its newest record says so or because it is late doing it. A `paused` or
    `draft` upstream that last completed cleanly is still NOT named early — its
    lateness is a decision somebody wrote down, and the one-period bound still
    catches it.

    Two shapes answer `{}`: no `depends_on` (no chain to name), and a `depends_on`
    whose id names no task file — #558's case, where the hold is already held and
    there is no record and no stamp to name in a sentence. Such a row keeps the
    bound it has always had.

    Cost is one walk of the UPSTREAM's record directory, paid only for a row that
    already names an upstream AND is past its own `next_run`. A healthy board has
    no such row, for the same reason the verdict comes out False there: completing
    moved its stamp forward. `gap` is handed in rather than recomputed, so the
    dependent's own arithmetic stays in one place.
    """
    from app import autonomy
    import datetime as _dt
    up_id = task.get("depends_on")
    hours_past = gap.get("hours_past_next_run")
    if up_id is None or not (hours_past is not None and hours_past > 0):
        return {}
    up = next((u for u in resolution
               if u.get("id") is not None and str(u.get("id")) == str(up_id)),
              None)
    if up is None:
        return {}
    up_hours = autonomy.next_run_gap(up, now=now)["hours_past_next_run"]
    status, when, run_id = autonomy.newest_run_record(up_id)
    # Only the STAMP disjunct carries the grace, and only when the record is clean:
    # a `success` newest record plus a stamp minutes behind is a chain mid-flight,
    # which is the shape `_NEXTRUN_UPSTREAM_GRACE_HOURS` exists to hold shut. The
    # record disjunct is untouched, so a dead upstream opens this door at any
    # lateness and `late_or_dead` says so with the same words it always used.
    late_or_dead = (status != autonomy.RUN_STATUS_SUCCESS
                    or (up_hours is not None
                        and up_hours > _NEXTRUN_UPSTREAM_GRACE_HOURS))
    # Both edges of the grace, not just the upper one (#2950). The record below claims
    # "the upstream IS past its own `next_run`, just not by enough to say so", and
    # `not late_or_dead` alone does not establish the first half: the only lateness bound
    # in this function is the DEPENDENT's (`hours_past` above), so the conjunction was
    # true for every `up_hours <= 0` — a healthy upstream whose completion moved its
    # stamp forward, still hours ahead of the tick. #98 -> #24 printed 3,556 of those
    # between 2026-10-14 and 2026-10-17, each attributing a healthy hold to the grace.
    # The VERDICT is unchanged by this: an upstream ahead of its own stamp never names a
    # chain, and the dependent's own lateness stays the one-period bound's sentence.
    if (status == autonomy.RUN_STATUS_SUCCESS
            and up_hours is not None
            and 0.0 < up_hours <= _NEXTRUN_UPSTREAM_GRACE_HOURS):
        # The grace is what closed the door: the upstream IS past its own `next_run`,
        # just not by enough to say so. One record names both ends of the chain and
        # the minutes, so a reader of the log can see the suppression and the size of
        # it — and no alert, which is the whole point of #2695.
        logger.warning(
            "nextrun stall alarm did not name the chain #%s -> #%s: the upstream's "
            "newest run record is a success and it sits %.0f min past its own "
            "next_run, inside the %.1f h grace",
            task.get("id"), up.get("id"), up_hours * 60.0,
            _NEXTRUN_UPSTREAM_GRACE_HOURS)
    return {
        "upstream_id": up.get("id"),
        "upstream_status": status,
        # The form the alert quotes: one instant, UTC, whole seconds, and a `Z` so
        # a reader cannot mistake it for local wall clock. `_row_vs_records` prints
        # `isoformat()` for its own fields; this one is a new sentence and follows
        # the shape #2417's report asked for.
        "upstream_at": (when.astimezone(_dt.timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ") if when else ""),
        "upstream_run": run_id,
        "upstream_hours_past": up_hours,
        "late_or_dead": late_or_dead,
    }


def _next_run_stalled(queue: WorkQueue) -> list[dict]:
    """Tasks of ANY status sitting more than one period past their OWN `next_run`.

    The companion to `_grossly_overdue`, and deliberately not a variant of it:
    the only task state it reads is `next_run` (plus `frequency` to know what a
    period is), so the three filters that make the noisy alarm survivable — skip
    not-due, skip queue-waiting, skip never-run — cannot hide a stall here. Those
    three are the shapes #421 was filed for: #51 41 h and #40 60 h overdue,
    `failure_count: 0`, no run record, because an upstream's run was never
    recorded and that makes the dependent not-due forever.

    It used to read `status` as well, and that is the one thing #1121 had to
    change: line 174 of this file was `if status != "up_next": continue`, which
    dropped `draft`, `paused` and `failed` out of the only mechanism built to
    catch a stall. An unattributed `up_next -> draft` flip is exactly how #68
    (frequency `every-15min`, the fleet's highest-volume task) stopped, and the
    alarm shipped for that purpose reported zero stalls while #68 sat ~50 cycles
    past its own `next_run`. The status is not a reason to skip the scan any
    more; it is the REASON, carried in `status` and in `hold` — `hold_reason`
    returns the status string itself for any non-`up_next` task, so widening the
    scan needed no new reason code.

    Each entry therefore carries the reason dispatch itself would give —
    `hold_reason`, the same function the dispatch loop's "Holding #" line uses —
    so the alert says WHY it has not run rather than only THAT it has not. A task
    with no hold reason was skipped below this loop: a per-task model-server
    health check, or the model-server gate. Since #938 that gate sits BELOW this
    scan rather than above it, so an `up_next` task past its own period with no
    queue row is flagged while the engine is down too, and reads as a task
    nothing holds: dispatch skipped it because the model server was
    unreachable, which is the outage alert's own sentence, and the two arrive
    together.

    The bound is unchanged and strict (> one interval), and it comes from
    `autonomy.next_run_gap`, the same predicate `compute_health` reads, so the
    alert and the fleet report cannot call the same board two different things.
    Since #2342 the predicate still decides which stamped rows are listed, and the
    one row it structurally cannot see — no `next_run` key — is admitted beside it
    and then judged by its run records, because widening the shared bound is what
    #421 was filed against. So each entry also carries what the RECORDS say, from
    `_row_vs_records`: `record_at`, `record_run`, `row_last` and `lost_completion`.
    `past_period` records which of those two routes the row came through — True for
    a row the bound itself admitted — and since #2417 a third route exists, a row the
    bound can measure but has not crossed: `blocked_by`, from `_upstream_block`, is
    non-empty exactly when the row is past its own `next_run` and the upstream named
    in its `depends_on` is late or has a newest run record that is not a `success`.
    Nothing about the bound moved; this is a second question, asked only of rows that
    already name an upstream, that lets a chain be reported the hour it goes late
    instead of a day later. `hours` is None exactly on the admitted-without-a-stamp shape,
    and the return drops such an entry when its records are empty too — a row with
    no stamps and no record has never run, and is the noise this alarm's budget is
    spent avoiding.

    The instant is `autonomy._utcnow()`, like the alarm beside it, so one clock
    pin moves both.

    Each entry carries `parked`: the declaration from that task's OWN file, via
    `autonomy.parked_declaration`, or '' when it says nothing. The scan does not
    filter on it, and that is deliberate twice over. First, `_nextrun_alert_message`
    is the surface a person reads, so that is where a declared park is taken out and
    counted — see its docstring for why the count has to survive; second, the list
    here is what a reader of the mechanism, not of the alert, consults, and a task
    silently missing from it would be indistinguishable from one the gap predicate
    never looked at.

    The declaration is asked of the file and never inferred from `status`, because a
    status is precisely what #1121 proved can flip by accident: #68, parked on
    purpose by Alan on 2026-09-17 with the ruling that nobody restore it or re-file
    an item to re-enable it, sits `draft` exactly like an accidental flip does. A
    suppression derived from `draft` would have undone that widening in one line, a
    few above the test that pins it."""
    from app import autonomy
    now = autonomy._utcnow()
    resolution = autonomy.dependency_resolution_set()
    active = _active_task_ids(queue)
    stalled = []
    for t in resolution:
        gap = autonomy.next_run_gap(t, now=now)
        # Two doors. The first is the predicate, untouched by #2342. The second is the
        # row with NO `next_run` key at all: such a row fails `past_next_run` on its
        # own `hours_past_next is not None` guard, so #96 was invisible HERE exactly as
        # it is to the due-ness alarm, and the only thing that knew it had run is its
        # own record. `gap` is not consulted for it — there is nothing to measure.
        # `next_run_gap` itself is unchanged (clause 5): this is a reporter noticing a
        # shape the predicate is built not to see, not a widening of the bound.
        #
        # Cost stays bounded because the door is keyed on a missing field, not on a
        # slow one: `grep -L '^next_run:' ~/obsidian/autonomy/[0-9]*-*.md` names #96
        # alone fleet-wide, so the record walk below runs for the flagged rows plus
        # that one, not for all 38. Whether the unstamped row is reportable is then
        # answered by the records themselves, in the filter on the return.
        # Three doors. The first is the predicate, untouched by #2342 and by #2417.
        # The second is the row with NO `next_run` key at all: such a row fails
        # `past_next_run` on its own `hours_past_next is not None` guard, so #96 was
        # invisible HERE exactly as it is to the due-ness alarm, and the only thing
        # that knew it had run is its own record. `gap` is not consulted for it —
        # there is nothing to measure. `next_run_gap` itself is unchanged (clause 5
        # of #2342): these are a reporter noticing shapes the predicate is built not
        # to see, not a widening of the bound.
        #
        # The third is #2417's, and it is the only one that admits a row the bound
        # can measure: a dependent that is PAST its own `next_run` but by less than a
        # period, whose upstream is demonstrably late or dead. It goes through
        # `_upstream_block`, which is what keeps the general bound intact — a
        # dependency-held row 3 h late behind a HEALTHY upstream still waits its
        # period, or this alarm becomes the noise #2342 removed.
        #
        # Cost stays bounded because door two is keyed on a missing field and door
        # three on a stamp that is already behind, neither of which a healthy board
        # has: `grep -L '^next_run:' ~/obsidian/autonomy/[0-9]*-*.md` names #96 alone
        # fleet-wide, and completing a run moves `next_run` forward, so the record
        # walks below and in `_upstream_block` run for the flagged rows and nothing
        # else, not for all 38. Whether an unstamped row is reportable is then
        # answered by the records themselves, in the filter on the return.
        blocked = _upstream_block(t, gap, resolution, now)
        if not (gap["past_next_run"]
                or autonomy._parse_iso(t.get("next_run")) is None
                or blocked.get("late_or_dead", False)):
            continue
        stalled.append({
            "id": t.get("id"),
            "name": t.get("name"),
            # The file the pair above were read out of (#3840). `id` and `name` come
            # from ONE front matter, so a hand-stamped `id:` makes them agree with
            # each other and disagree with the id's owner: on 2026-11-02 and 11-03 the
            # daily note printed `#104 (scheduled-ceiling flip-gate daily record …)`
            # while `104-artcraft-repo-sync.md` was ArtCraft Repo Sync and the
            # flip-gate subject belonged to `107-…-daily-record.md` (#3730). The
            # filename's `NN-` prefix is the only half of the pair that is not
            # hand-editable alongside the id, so `_stall_subject` needs it to be able
            # to refuse the pairing. The entry keeps `name` uncorrected: this field
            # exists for the alarm's cross-check, not to rewrite the scan's read.
            "task_file": t.get("_path"),
            "status": str(t.get("status", "")).strip(),
            "hours": gap["hours_past_next_run"],
            "gap_ratio": gap["gap_ratio"],
            # Which door this row came through, kept as its own field rather than
            # inferred from `hours`: `gap["past_next_run"]` is the shared one-period
            # predicate, and `_nextrun_alert_message` has to count the rows it held
            # separately from the ones #2417's door reached, or the head sentence
            # claims a bound it did not apply.
            "past_period": bool(gap["past_next_run"]),
            "hold": autonomy.hold_reason(t, resolution, now=now),
            "queued": str(t.get("id")) in active,
            "parked": autonomy.parked_declaration(t),
            # What the named upstream is doing, {} when there is nothing to name.
            "blocked_by": blocked,
            # Read AFTER the shortlist, so the record walk costs what it claims to
            # cost in `_row_vs_records`: the flagged rows, 0 or 1 on a healthy board,
            # not all 38 of them every tick.
            **_row_vs_records(t),
        })
    return [e for e in stalled
            if e["hours"] is not None or e["record_at"]]


#: How long ago a lost occurrence may be and still be recorded. `_window_occurrences`
#: already yields only ±2 local days, so this is a filter on what that list contains,
#: not a scan cost — and it is what stops a tick whose clock was wound back from
#: re-litigating a month of windows.
_WINDOW_LOSS_LOOKBACK_SECONDS = 2 * 86400


def _window_losses(queue: WorkQueue) -> list[dict]:
    """Record every window occurrence that closed unrun with claims held.

    The durable half of #2552. On 2026-10-10 the operator pause was held from
    2026-10-09T17:57:57Z to 2026-10-10T14:49:34Z; #30, which declares
    `preferred_hours: []`, ran 11.5 min after the release on the queue row it had
    accumulated during the hold, while the three windowed jobs of the nightly
    reflection chain — #42 `[22,23,0,1,2,3,4]`, #39 `[1,2,3,4]`, #40 `[2,3,4]` —
    lost the night outright, because `preferred_hours` is an ENQUEUE gate and a
    hold on claims therefore starves a windowed task's whole occurrence while it
    costs a windowless task nothing. No run record, no queue row, no
    `memory/learnings/2026-10-10.md`; the chain resumed the next night and nothing
    anywhere said a cycle had been dropped rather than delayed.

    Why the writer sits here and not beside the gate it concerns: `app/autonomy.py`
    could not see the block at all (`git grep -n operator_paused -- app/autonomy.py`
    was empty before this item), and the dispatch path is precisely what the block
    is refusing. This module is the reader that already runs while claims are held —
    that is #1682's whole reason for this seat — and `operator_pause_state` is the
    one accessor both surfaces agree on (#1550).

    Two conditions, both read from the row rather than inferred:

    * the occurrence is CLOSED (`close <= now`), its close is inside
      `_WINDOW_LOSS_LOOKBACK_SECONDS`, and the pause's `since` is at or before the
      occurrence's OPEN — the block held across the entire window, so the task never
      had one unblocked minute in it. A hold taken mid-window is not claimed as the
      cause: the task had unblocked time and something else may have held it.
    * the completion stamp is older than the opening. The stamp alone, not the run
      record: this is a reader on the pool's 60 s tick, and the backstop that reads
      the disk lives in `_is_task_due`, where a stamp reverted by a vault sweep
      spends its false grant and is refused (#1296).

    The key carries the occurrence's opening instant because `watermarks` is
    `PRIMARY KEY (source, key)` — one row updated in place — and the question this
    item was filed with ("how many cycles did this lose?") is unanswerable if a
    second loss overwrites the first. So each lost occurrence is its own row.

    Never raises. A ledger that could not be written leaves the fleet exactly where
    it already is, and an exception out of here would skip the two stall alarms
    that share this tick — an alarm cannot report its own silencing (#1682).
    """
    written: list[dict] = []
    try:
        import json

        from app import autonomy
        from workers.pool import operator_pause_state

        now = autonomy._utcnow()
        state = operator_pause_state(queue)
        if not state["paused"]:
            return written          # the common case, and it costs one indexed read
        since = _parse_iso_safe(state["since"])
        if since is None:
            # A hold with no durable instant (`automod`'s, which is deliberately
            # never persisted) is not evidence that a block covered a window, and
            # inventing one is exactly the false authorisation this ledger must
            # never become.
            return written

        for task in autonomy.dependency_resolution_set():
            if str(task.get("status", "")).strip() != "up_next":
                continue
            if autonomy.parked_declaration(task):
                continue            # it declares itself parked on purpose
            hours = autonomy._window_hours(task)
            if not hours:
                continue
            stamp = task.get("last_run")
            last_run = autonomy._parse_iso(stamp)
            if stamp and last_run is None:
                continue            # an unparseable stamp is not evidence of a loss
            for occ_open, occ_close in autonomy._window_occurrences(hours, now):
                if occ_close > now:
                    continue
                if (now - occ_close).total_seconds() > _WINDOW_LOSS_LOOKBACK_SECONDS:
                    continue
                if since > occ_open:
                    continue        # the hold began inside the window: not its doing
                if last_run is not None and last_run >= occ_open:
                    continue        # it ran in that occurrence
                key = autonomy.window_loss_key(task.get("id"), occ_open)
                if queue.wm_get(autonomy.WINDOW_LOSS_WM_SOURCE, key) is not None:
                    continue        # already recorded; a loss is recorded once
                row = {
                    "task_id": task.get("id"),
                    "name": task.get("name"),
                    "window_hours": autonomy._hour_windows(hours),
                    "window_open": occ_open.isoformat(),
                    "window_close": occ_close.isoformat(),
                    "pause_since": state["since"],
                    "recorded_at": now.isoformat(),
                }
                queue.wm_set(autonomy.WINDOW_LOSS_WM_SOURCE, key,
                             json.dumps(row))
                written.append(row)
                logger.warning(
                    "preferred_hours occurrence lost: task #%s (%s) window %s "
                    "[%s -> %s] closed with the task unrun while the operator pool "
                    "was held since %s — recorded as %s, and one out-of-window "
                    "catch-up is now authorised for it",
                    task.get("id"), task.get("name"), row["window_hours"],
                    row["window_open"], row["window_close"], row["pause_since"],
                    key)
    except Exception as e:
        logger.error("window-loss ledger failed: %s", e, exc_info=True)
    return written


def _parked_note(entry: dict) -> str:
    """The declaration carried on a flagged entry, '' if its file declares nothing."""
    return str(entry.get("parked") or "").strip()


def _nextrun_alert_message(stalled: list[dict],
                           queue: WorkQueue | None = None) -> str:
    """Alert text for the scan above, describing the statuses it actually found.

    The count line used to read `N up_next task(s)` unconditionally, which was
    only true while the scan filtered on that status. Now it names the statuses
    in the flagged set: an alert that misdescribes its own contents is the
    failure this item is about, because a reader who knows #68 is `draft` and
    reads "up_next task(s)" concludes the message is about some other task and
    drops it. When every flagged task is `up_next` — late against its own
    `next_run` and held by nothing — the wording is exactly what it was before
    the widening, so a reader of the old alert reads the same sentence.

    A task whose file declares it parked is then taken OUT of that list, and the
    asymmetry is why the count must ride along rather than the entry quietly
    disappearing: suppressing a declared park removes a named task, so silence after
    the suppression is indistinguishable from the silence #1121 was filed about. Zero
    used to mean nothing was late; it can now also mean every late task talked itself
    out of the alert. A count is the cheapest marker that keeps "nothing is stalled"
    and "everything stalled was parked" two different sentences, so it is appended
    even when nothing un-suppressed is left — and the caller alerts on the scan's
    list, not on this string's arithmetic, which is what lets that case be said at
    all. The names behind the count stay in the task files: a park is a decision
    somebody wrote down, and the reader needs proof the scan looked, not a rerun of
    a ruling they made.

    The head carries a second count since #2342, for the entries the predicate cannot
    measure at all (no `next_run` key), and the first count covers only the rows it
    did measure. That split is the same rule as the status one two paragraphs up: a
    line that says "N tasks more than one period past their own next_run" may only
    count tasks that are. On a board where every flagged row has its stamps — the
    shape every test of the legacy alarm seeds — the string is byte-identical.

    #2417 adds a third count for the same reason, not a decoration. Its door admits
    rows that are past their own `next_run` by LESS than a period, so once a single
    one is present the first count would be naming tasks the bound never crossed
    under the very clause that says "more than one period" — the misdescribing-alert
    defect again, one door over. The counts are read off `past_period`, which is the
    bound's own verdict, and each new clause says what its rows actually are.

    #4210 is the `queue` parameter, and it is a reachability fix, not a new opinion.
    Every cause clause this function prints came out of the row: `_hold_note` answers
    from `entry["hold"]`, which is `autonomy.hold_reason` — a PER-TASK hold — so on a
    board whose whole fleet the operator has paused the line still read `nothing holds
    it; dispatch did not enqueue it`. The published instance is `memory/2026-11-14.md`:
    `:12` at 00:33 PST states the pool is `PAUSED by operator (person hold), held 27.3 h
    since 2026-11-13T05:14:28.410328+00:00`, and `:14` at 02:02 PST posts a 16-task
    alert from this builder blaming dispatch, with that same hold ~28.8 h live. Two
    lines of one page cannot describe one fleet, and the wrong one is the line that
    could not read the pause: `_operator_pause_clause(queue)` needs a queue, and this
    signature never had one, so the call was impossible here no matter what the tick
    knew — `tick(queue)` hands the clause to the due-ness alarm a few lines above the
    two call sites below.

    The clause is therefore that same function's output, so one held board prints one
    holder kind and one held-hours figure on both stall lines. The parameter is optional
    and the clause is empty whenever no hold is persisted, which is the same rule
    `_operator_pause_clause` gives for itself: an accusation leaking into the unheld case
    breaks the guard that greps these sentences and blames a person who touched nothing.
    What the clause does NOT do is remove the per-row sentence — that is what
    `test_a_stall_with_no_newer_record_still_blames_dispatch`
    (`tests/test_fleet_watchdog.py:1428`) exists to catch, and whether a live fleet pause
    should additionally suppress the per-row dispatch claim is a separate wording ruling
    this function does not make."""
    suppressed = [e for e in stalled if _parked_note(e)]
    late = [e for e in stalled if not _parked_note(e)]
    # The head sentence claims "more than one period past their own next_run", and a
    # row with no `next_run` is not that — it is the row with nothing to measure
    # against. Counting it in that clause would reproduce, one level up, the exact
    # defect #1121 was filed about: an alert that misdescribes its own contents. So
    # the count covers the measured entries and the unstamped ones get their own
    # clause, which also keeps the legacy string byte-identical on a board where
    # every flagged row has its stamps.
    measured = [e for e in late if e.get("hours") is not None
                and e.get("past_period")]
    # #2417's rows: measurable, past their stamp, but inside the period. They are
    # here because an upstream was caught late or dead, and the clause below says so
    # rather than lending them the sentence above.
    short = [e for e in late if e.get("hours") is not None
             and not e.get("past_period")]
    unstamped = [e for e in late if e.get("hours") is None]
    statuses = sorted({str(e.get("status") or "unknown") for e in late})
    # `up_next task(s)` alone reproduces the pre-widening string byte for byte,
    # so anything that matches on the old alert text keeps matching.
    scope = f"{'/'.join(statuses)} task(s)" if late else "task(s)"
    lines = "; ".join(_stall_line(e) for e in late[:15])
    head = (f"{len(measured)} {scope} more than one period past "
            f"their own next_run, which the due-ness stall alarm cannot see")
    if short:
        head += (f" | {len(short)} task(s) past their own next_run by less than one "
                 f"period, which that bound cannot reach, held behind an upstream "
                 f"that is itself past its next_run or whose newest run record is "
                 f"not a success")
    if unstamped:
        head += (f" | {len(unstamped)} task(s) whose row carries no next_run stamp "
                 f"at all, which that predicate cannot see either")
    tail = (f" | {len(suppressed)} task(s) suppressed as declared parked in "
            f"their own file (`parked:`) and not counted above"
            if suppressed else "")
    body = f"{head}: {lines}{tail}" if lines else f"{head}{tail}"
    # The fleet's own cause, appended only while a hold is persisted (#4210). Read here,
    # on the alert path, for the reason `_operator_pause_clause` is read there and not
    # per tick: an absent hold must cost this line nothing, and an unheld board's bytes
    # are what `test_the_nextrun_alert_is_byte_identical_when_no_pause_is_held` pins
    # against all three ways of taking the parameter.
    pause = _operator_pause_clause(queue) if queue is not None else ""
    return f"{body} | {pause}" if pause else body


def _stall_subject(entry: dict) -> str:
    """`#<id> (<name>)`, or bare `#<id>` when the name cannot be traced to that id.

    The reader of this alarm has nothing but the id and the name, and `#3840` is about
    a pair that was both self-consistent and false: `_next_run_stalled` reads `id` and
    `name` out of ONE front matter, so a hand-stamped `id:` makes them agree with each
    other and disagree with the id's owner. The daily note of 2026-11-02 and 11-03
    printed `#104 (scheduled-ceiling flip-gate daily record …)` for two days while id
    104 was `104-artcraft-repo-sync.md` (`name: ArtCraft Repo Sync`) and the flip-gate
    subject belonged to `107-scheduled-ceiling-flip-gate-daily-record.md`; two files
    declaring `id: 104` at once was the mechanism (#3730), and the line looked well
    formed, so nothing on the page told the reader to go and look. A wrong name is
    therefore worse than no name — the bare id is the one thing in the sentence that
    cannot be lying.

    The name is printed only when the file the entry was read from carries that id in
    the position a `name:` edit cannot move: the `NN-` prefix `_all_board_tasks`
    filters on and `app.autonomy._id_from_filename` derives an id from. Three shapes
    refuse it and degrade to the bare id:

    * the file's prefix is a different number than the id being printed — a file
      declaring an id that is not its own, which the task linter only WARNS about
      (`scripts/autonomy/validate_tasks.py`'s own docstring: "nothing arms itself from
      here", and no production path runs it);
    * the file declares no `name:` at all, or a blank one — the line used to print
      `#96 (None)`, a subject no file declares, and the one shape reachable with no
      mis-stamped id at all;
    * the entry names no source file, so nothing vouches for the pair. The scan always
      records one (`_parse_task_file` stamps `_path` on every task it parses), so this
      branch is unreachable on the live path and is here because the promise is about
      what a file declares.

    An entry whose id is its file's prefix and whose file declares a name prints
    byte-for-byte what it printed before #3840; that half is pinned by
    `test_an_id_that_matches_its_file_keeps_its_name_and_a_nameless_row_goes_bare`."""
    from pathlib import Path

    bare = f"#{entry.get('id')}"
    name = str(entry.get("name") or "").strip()
    if not name:
        return bare
    source = entry.get("task_file")
    if not source:
        return bare
    declared = re.match(r"(\d+)-", Path(str(source)).name)
    if declared is None or declared.group(1) != str(entry.get("id")):
        return bare
    return f"{bare} ({name})"


def _stall_line(entry: dict) -> str:
    """One flagged task, in the sentence the alert actually shows.

    Three shapes, chosen by what the scan could prove rather than by what it wishes.
    The middle one is the whole point of #2342: the row being late AND a run record
    having completed after the row's own `last_run` is a BOOKKEEPING miss, and
    reporting that as a dispatch failure costs the same attention as a real stall
    while teaching the reader to ignore this alarm.

    `hours` is None on the unstamped shape only, so the two measured branches never
    guard their `:.1f`; a caller that handed an unstamped entry with an elapsed
    figure attached would raise here rather than print `Noneh`.

    Since #2417 the third shape also carries `_blocked_note` — the upstream's id and
    what that upstream's own newest run record says — because a chain going late is
    one event and the reader needs its cause in the same breath as its symptom. The
    other two shapes deliberately do NOT gain it: the middle one's whole finding is
    that the row's bookkeeping, not the chain, is what is wrong, and the unstamped
    one's is that the row carries no stamps at all. Naming a second cause beside
    either would put two explanations in one line where the evidence supports one,
    and the reader would have to decide which the alarm meant.

    All three shapes open with `_stall_subject(entry)`, not with the raw pair (#3840).
    Three interpolation sites are the reason the check is a function and not a guard on
    one of them: a name the flagged id's own file does not declare has to be refused by
    every sentence the alarm can print, or the degrade depends on which door the row
    came through — and 2026-11-02's line came through the unstamped one."""
    if entry.get("hours") is None:
        missing = ("no next_run and no last_run" if not entry.get("row_last")
                   else "no next_run")
        said = (f"run record {entry['record_run']} says it succeeded at "
                f"{entry['record_at']}" if entry.get("record_at")
                else "its run records answer nothing")
        return (
            f"{_stall_subject(entry)} has {missing} on its row while {said} "
            f"— a row with no stamps can never satisfy the past_next_run predicate, "
            f"so no other alarm can see it")
    if entry.get("lost_completion"):
        return (
            f"{_stall_subject(entry)} row bookkeeping lost a completion: "
            f"run record {entry.get('record_run') or '?'} succeeded at "
            f"{entry.get('record_at')}, after the row's last_run "
            f"{entry.get('row_last') or '(absent)'}, and the row is still "
            f"{entry['hours']:.1f}h past its next_run — that elapsed figure is "
            f"measured from a stamp the task's own records contradict")
    return (f"{_stall_subject(entry)} is {entry['hours']:.1f}h past its "
            f"next_run — {_hold_note(entry)}{_blocked_note(entry)}")


def _hold_note(entry: dict) -> str:
    """Why a flagged task has not dispatched, in dispatch's own words.

    Reached only for an entry the run records do NOT contradict. Since #2342 the
    caller asks `_row_vs_records` first, because this function reasons from the row
    alone, and a row that lost a completion turns 'dispatch did not enqueue it' into
    a claim the run record on disk refutes — the sentence that fired at 2026-10-06
    22:00:28 about #79, whose run had finished at 05:17:08 that same morning.
    """
    if entry["hold"]:
        return f"held: {entry['hold']}"
    if entry["queued"]:
        return "nothing holds it; a queue row is already waiting for capacity"
    return "nothing holds it; dispatch did not enqueue it"


def _blocked_note(entry: dict) -> str:
    """The chain behind a late dependent, named: which upstream, and what it did.

    #2417. `held: waiting on #38` is dispatch's own reason, and #1739 made sure it is
    not said over a completed cycle — but it has never been able to say anything
    about #38 itself, and the reader of the 2026-10-08 alert needed exactly that: the
    upstream had DIED at 05:04:09Z, which is the fact that turns "three tasks are
    late" into "one run failed and nobody retried it". Handed the first sentence
    without the second, a reader goes and looks at three schedulers instead of one
    run record.

    Three branches, chosen by the strongest fact `_upstream_block` could prove:

    * a newest record that is not a `success` — `which failed at
      2026-10-08T05:04:09Z`, the shape #2417's report asked for, with the upstream's
      own lateness appended when it has one, since "failed and not retried" is the
      whole news;
    * a `success` record and a stamp behind it by more than the grace — nothing
      upstream is broken except its clock, so the lateness IS the finding. Since #2695
      this branch cannot be reached by a run that is merely still going: the minutes
      have to exceed `_NEXTRUN_UPSTREAM_GRACE_HOURS` first;
    * no readable record at all, which is not the same thing as a success and says
      so rather than going quiet.

    It returns '' whenever `late_or_dead` is False, so on a healthy chain the line is
    byte-identical to the pre-#2417 sentence, and whenever the entry came through a
    door with no upstream to name. The clause rides AFTER `_hold_note`'s rather than
    replacing it: `waiting on #38` remains why dispatch refused, and this is why that
    refusal now deserves a person rather than another day of waiting.
    """
    from app import autonomy
    blocked = entry.get("blocked_by") or {}
    if not blocked.get("late_or_dead"):
        return ""
    up_id = blocked.get("upstream_id")
    status = str(blocked.get("upstream_status") or "")
    at = str(blocked.get("upstream_at") or "")
    hours = blocked.get("upstream_hours_past")
    late_tail = (f" and is {hours:.1f}h past its own next_run"
                 if hours is not None and hours > 0 else "")
    if status and status != autonomy.RUN_STATUS_SUCCESS:
        said = (f"which {status} at {at}" if at
                else f"which last reported `{status}` with no completed stamp")
        return f", blocked-by #{up_id}, {said}{late_tail}"
    if status == autonomy.RUN_STATUS_SUCCESS:
        # A `success` upstream can only have opened this door through its own stamp,
        # so there is always an `hours` to print here.
        return (f", blocked-by #{up_id}, which is "
                f"{hours:.1f}h past its own next_run")
    return (f", blocked-by #{up_id}, whose run records report no success"
            f"{late_tail}")


def _queue_starving(queue: WorkQueue, max_duration: int,
                    held_sources=None) -> float:
    """Age in seconds of the oldest claimable queued item, if it is older than the
    system's one bound on a legitimate wait. Catches the opposite failure: dispatch
    fine, workers dead.

    That bound is `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` — 6 h = 21 600 s, imported from
    `workers/queue.py`, where the aging dead band IS its definition (#4506). It used to
    be three times `max_duration`, which made this alarm's threshold a consequence of one
    source's run cap: 180 min on the live `max_duration_seconds: 3600`, against a claim
    path that did not start compensating a wait until 6 h. The same measured row was
    therefore an alarm and a non-event depending on which of the two files a reader had
    open, and two consecutive hold-free healthy days crossed the 180 min figure on
    ordinary traffic. `max_duration` is still the parameter it was — `tick` calls this
    positionally through `run_in_executor` and a spy in
    `tests/test_autonomy_scheduler.py` asserts that stays a number — it simply no longer
    sets the threshold.

    `held_sources` names the lanes a claim gate is holding back. `None` — the
    argument `tick()` leaves it at — asks the running pool, so the answer comes from
    the same read the health route answers with; an explicit sequence pins it, which
    is what a test needs to say "this row was held" without a pool.

    **Every source, and the oldest row rather than the newest 500.** This read used
    to be `queue.list_items(source=NAME, limit=500)`, and asking one question about
    one source bought two blind spots out of it. `NAME` is `scheduled-task`, so a
    backlog of `owed-check`, `session-distill`, `board-steward`, `bench-mine` or
    `frontend-probe-canary` rows was invisible to the alarm that exists to notice a
    backlog: on 2026-10-10 the queue held 31 claimable rows at attempts=0, oldest
    23h37m, every one of them in the 65-80 priority bands and none of them
    `scheduled-task`, and this function returned 0.0 for every hour they waited. And
    `list_items` ends `ORDER BY enqueued_at DESC LIMIT ?`, so once more than 500 rows
    are queued the rows it drops are the OLDEST ones — the figure under-reports by
    exactly as much as the backlog has grown, which is the one direction that matters.

    `WorkQueue.pending_wait_by_source` is the read that already had this right:
    source-agnostic, no `since` window, no LIMIT, and the same two exclusions this
    loop made by hand — a row whose `not_before` is still in the future is waiting by
    design (`mark_failed`'s back-off, not pool starvation), and a row whose
    `enqueued_at` cannot be parsed contributes no age. Both are stated on that
    method, so they are not restated as rules here; the max over its per-source
    figures is all this detector needs, and the alarm and the Mission Control panel
    cannot disagree about how long the fleet has been waiting.

    What has not moved is the shape of the answer: the age above the bound, and 0.0
    when nothing qualifies, which the alert's wording and the
    streak logic in `tick()` both depend on. A read that raises still returns 0.0 —
    an unreadable queue is not evidence of a stall, and a watchdog that alarmed on its
    own exception would spend a person's cooldown on a lock.

    #3713 is why the read is passed `held_sources`. A claim gate takes a source out of
    the claim query in SQL (`WorkerPool._claim_holds` -> `claim_next(exclude_sources=
    ...)`), so a held lane is NOT a pool failing to claim: on 2026-11-02 a round hold
    engaged at 12:40:24Z held 11 lanes, and this detector was posting the age of rows
    the pool had deliberately skipped as a stall. The fix is `entry["max_wait_seconds"]`
    — the UNHELD max of the split `pending_wait_by_source` now returns — which is why
    the max below does not name a held row and does not need to subtract one. The
    attribution is read at the shared read rather than here: this function and the
    Mission Control figure call the same method with the same set of names, so the
    alert and the panel cannot disagree about whose fault a wait is. With no gate
    engaged the set is empty and the figure is today's, which is what keeps #1526's
    four-day outage — rows past every bound with nothing holding them — alarming.
    """
    # Outside the try, because a gate this cannot see is NOT evidence of a healthy
    # pool: `current_held_source_names` already swallows its own failure and answers
    # `[]`, which counts every waiting row as starvation, while routing it through
    # the `except` below would answer 0.0 and silence the alarm on a read that merely
    # went wrong.
    held = (current_held_source_names() if held_sources is None
            else list(held_sources))
    try:
        waits = queue.pending_wait_by_source(held_sources=held)
    except Exception:
        return 0.0
    oldest = max((entry["max_wait_seconds"] for entry in waits.values()),
                 default=0.0)
    return (oldest if oldest > MAX_LEGITIMATE_QUEUE_WAIT_SECONDS else 0.0)


def _oldest_wait(queue: WorkQueue, held_sources=None) -> tuple[float, str | None]:
    """The longest CLAIMABLE wait on the queue, and WHICH SOURCE is serving it.

    The same read `_queue_starving` makes, with the key it discards. `waits` is keyed by
    source, so carrying the name costs nothing, and one line of the produced alert is the
    reason it has to be carried: a post reading `oldest claimable queue item is 915 min
    old` names nobody, so a reader cannot tell a queue that stopped moving from a
    low-priority stream sitting behind a busy high-priority one — and those two want
    opposite actions. Same exception rule: an unreadable queue is `(0.0, None)`, which
    never crosses the threshold, so a watchdog never alarms on its own failure to read.

    `held_sources` is the same argument `_queue_starving` takes, and it is taken from the
    same read for the same reason: this figure is printed in the SAME sentence as the age
    `_queue_starving` weighed (#2692), so if one named a held lane and the other skipped
    it the alert would attribute a gate's wait to a source and then name a different
    source as starving. `entry["max_wait_seconds"]` is the unheld figure since #3713, so
    a held lane contributes 0.0 here and can never win the `max`.
    """
    held = (current_held_source_names() if held_sources is None
            else list(held_sources))
    try:
        waits = queue.pending_wait_by_source(held_sources=held)
    except Exception:
        return 0.0, None
    if not waits:
        return 0.0, None
    source, entry = max(waits.items(), key=lambda kv: kv[1]["max_wait_seconds"])
    best = float(entry["max_wait_seconds"])
    # A held-only queue has no claimable wait to name, and answering `(0.0, "owed-check")`
    # would print a source beside a zero age — the shape that reads as "this lane is
    # starving at 0 min". `(0.0, None)` is the same answer the empty queue gets.
    if best <= 0.0:
        return 0.0, None
    return best, source


def _outranked_clause(
    queue: WorkQueue, starving: float, starving_source: str | None,
) -> str:
    """A clause naming the work being claimed ahead of the waiting row, or "".

    Empty string UNLESS the fleet is demonstrably claiming: some source other than the
    waiting one has rows in `claimed` or `running` stamped inside the same
    `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` window the wait is weighed against — the
    window bound `_queue_starving` pages at, so the count and the accusation can never
    be about two different intervals (#4506: this branch, its lookback and the printed
    minutes below all carried a raw three-times-`max_duration` expression, and binding
    only the threshold
    would have left the alert's own sentence quoting a window the alarm no longer used).
    That is what "the pool is
    taking work" means, read off `queue.claimed_at` — the column `claim_next` stamps on
    every claim — rather than inferred from run rows, which only appear when a job
    finishes. The waiting source is excluded from the count on purpose: an `owed-check`
    row claiming work while its own older sibling waits is the anomaly (the pool takes
    the best-ranked claimable row), not evidence that someone is ahead of it.

    The claims read carries a SECOND bound beside `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS`:
    the instant an engaged operator hold opened (`_operator_hold_instant`, #4530), and
    the window this prints is the one those two bounds leave. A hold stops
    `WorkerPool` from claiming at all, so on a held board every claim still inside the
    window was stamped BEFORE the hold opened: the accusation was counting history the
    hold itself made by stopping claims, and it died on its own the moment the 6 h
    look-back slid past the hold's opening edge — which is why the 8.0 h and 12.9 h
    lines of the same hold carry the hold clause alone. Measured on
    `~/lloyd-data/workers.db` for the post at `~/obsidian/memory/2026-11-22.md:18`,
    written 56 min into a person hold taken at 2026-11-22T21:17:25.838782+00:00: of the
    64 claims in that alert's own window (`owed-check` excluded) — autotriage 39,
    autocode 14, scheduled-task 4, youtube-digest 2, board-steward 2, backlog-cluster
    2, autoresearch 1, the printed "39 autotriage rows, plus work from 6 other
    sources" — the number stamped at or after the hold's opening instant is ZERO, and
    the newest claim before it is 21:07:07.829403+00:00, ten minutes ahead of the
    pause. The one sentence accused priority starvation and then said "claims are held
    by that pause, not by this scheduler". A hold that really did claim is still
    accused, with the shorter window it was weighed over; a hold older than the window
    leaves the floor, and so the printed figure, at 360.

    The alarm drops the word "stalled" whenever this clause is non-empty, because on that
    board the word is false. Measured on this box 2026-10-14 with the command at the head
    of `tests/test_fleet_watchdog.py`'s #2692 section — which pipes through
    `grep -F fleet_watchdog:` because each post is written TWICE, once as this module's
    ERROR line and once as a `lloyd-server: discord_alert` echo, so a bare `grep -c`
    returns 44 lines for 22 posts — 22 posts of this alarm over the eleven rotated
    `server.err*` files, 18 of them age-only and 4 carrying the #1550 pause clause. The
    18 run from 2026-10-11 16:17:42 (185 min) to 2026-10-14 02:05:42 (196 min), and both
    of those instants are the endpoints of all 22 posts too: 892, 570, 456 then 185
    minutes across 2026-10-13 is a head age that FALLS, which is only possible while the
    head is being claimed and replaced. A stalled pool's head age rises. What keeps its
    bytes exactly is the case this returns "" for: a queue nothing has claimed, whose
    sentence `agent-services/guardian/detect.py:336` cites as the chronic signature and
    which
    `tests/test_autonomy_scheduler.py::test_a_starving_queue_with_no_pause_alerts_byte_identically`
    pins.

    What makes the clause decidable rather than a judgement call is that the claim count
    is a fact about the queue. On this box 2026-10-14, `select source, min(priority),
    max(priority), count(*) from queue group by source` puts ELEVEN sources wholly above
    `owed-check`'s 72 — every one of their rows beats it, because max(priority) is below 72
    for all eleven and NO source spans the 72 line at all (so this is not the min()
    projection outranking on one lucky row), and no row in the store sits at priority 1 or 2
    (the `priority=1` / `priority=2` arguments at `workers/sources/autotriage.py:1240` and
    `workers/sources/owed_check.py:358` are `run_prompt_in_session`'s model-request
    priority, not a queue row's, so they are not in this ranking):
    `scheduled-task` 20-50, `autocode` 40, `autotriage` 40-55, `youtube-digest` 45,
    `autoresearch` 60, `arch-review` 62, `backlog-cluster` 65, `board-steward` 68, and
    `automod-regression`, `deep-research` and `session-distill` at 70. What actually makes
    the wait is the aggregate rate, not any one of them: 426 claims from 14 sources between
    2026-10-13T04:00 and 2026-10-14T04:00, 384 of them not `owed-check`'s own. A source's
    rows inherit its configured priority at enqueue (`int(src_cfg.get("priority", ...))`),
    so this ranking is the one `sources.yaml` holds today, not a property of these rows.

    Computed on the alert path only, for the same reason `_operator_pause_clause` is: the
    read is `SELECT source, COUNT(*) ... WHERE claimed_at >= ? GROUP BY source`, and
    `claimed_at` carries no index of its own, so the cost is a scan of the `queue` table —
    9,520 rows on this box 2026-10-14, which at alert-path frequency is nothing, and which
    is why the read is not hoisted into the tick's ordinary path.
    """
    if starving < MAX_LEGITIMATE_QUEUE_WAIT_SECONDS or starving_source is None:
        return ""
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    floor = now - _dt.timedelta(seconds=MAX_LEGITIMATE_QUEUE_WAIT_SECONDS)
    # The window's SECOND bound (#4530): an engaged operator hold stops `WorkerPool`
    # from claiming at all, so every claim the first 6 h of one finds was stamped
    # BEFORE it opened. `held > floor` is the only case that moves the floor: a hold
    # older than the window leaves it alone, because then no claim can post-date the
    # hold and the read below returns nothing on its own.
    held = _operator_hold_instant(queue)
    if held is not None and held > floor:
        floor = held
    # Printed below: the window THIS read weighed, whichever of the two bounds set it.
    window_min = int((now - floor).total_seconds() // 60)
    try:
        claims = queue.claims_by_source(floor.isoformat(),
                                        exclude_source=starving_source)
    except Exception:
        # A claims read that will not answer is not evidence the pool is busy. The
        # sentence falls back to the one that accuses nothing beyond the wait itself,
        # and the alarm is never silenced: this branch changes the words, not the post.
        return ""
    if not claims:
        return ""
    leader, count = claims[0]
    ahead = f"{count} {leader} row" + ("s" if count != 1 else "")
    others = len(claims) - 1
    if others:
        ahead += f", plus work from {others} other source" + ("s" if others != 1 else "")
    return (
        f" — priority starvation: it is outranked by higher-priority work,"
        f" {ahead} claimed inside {window_min} min"
    )


def _operator_hold_instant(queue: WorkQueue):
    """When the engaged operator hold opened, or None if nothing bounds the read.

    #4530's bound on `_outranked_clause`. #1550 gave the due-ness alarm its hold
    clause and #4210 handed the same read to the nextrun alert's cause clause; this
    is the third seat, the one that still had the queue in front of it and did not
    look. One `operator_pause_state(queue)` read, on the alert path like the claims
    read it bounds — one row of the `watermarks` table in `workers/queue.py`'s
    `_SCHEMA`, whose `PRIMARY KEY (source, key)` is its own index, so this is not a
    second scan of `queue`.

    None is the answer that leaves today's behaviour exactly alone, and it is the
    answer for four different situations: no hold engaged; a hold whose watermark
    carries no parsable `since`; an automod hold, which `worker_pause` keeps
    unpersisted by design; and a read that raises. The last is why the whole body
    sits in one `try`: a database hiccup here must fall back to the accusation the
    board already proved, never to the held-pool sentence, because "the pool is
    paused" printed for a pool that is merely outranked would send someone to
    Mission Control to release a hold that is not engaged. `operator_pause_state`
    swallows its own failures already, so that `except` is reached by a failure to
    import or to read the returned mapping, and it is logged rather than silent.

    A returned instant is tz-aware. `app.autonomy._parse_iso` stamps UTC onto a
    naive value (`app/autonomy.py:1290-1291`), so the `tzinfo is None` arm below is
    a guard on that other module's promise and not a live path today; it stays
    because the alternative is a `TypeError` from a comparison inside the tick, and
    the failure this whole function is built to avoid is a silenced alert.
    """
    try:
        from workers.pool import operator_pause_state
        state = operator_pause_state(queue)
        if not state["paused"]:
            return None
        opened = _parse_iso_safe(state["since"])
        if opened is None or opened.tzinfo is None:
            return None
        return opened
    except Exception:
        logger.exception("fleet watchdog: could not read the operator hold state")
        return None


def _operator_pause_clause(queue: WorkQueue) -> str:
    """A clause naming an engaged operator pause and how long it has been held.

    Empty string when no operator pause is held, which is the overwhelmingly
    common case and must leave the alert byte-identical to what it said before
    #1550 — `agent-services/guardian/detect.py` greps the surrounding sentence, and
    an accusation that leaked into the unpaused case would both break that watch and
    blame a person who touched nothing.

    Why this exists: an operator pause is durable and has no TTL, so a hold taken
    by hand in Mission Control stops claims for as long as nobody resumes it. On
    2026-09-24 one lasted 16.5 h straight through the 22:00-04:00 nightly window —
    queue row 510 enqueued 05:00:19Z and was claimed at 18:44:52.78Z, one second
    after the resume line at 18:44:51.495 — and every alert in that stretch read
    `autonomy scheduler may be stalled: oldest claimable queue item is 637 min old`
    (then 791 min). The scheduler was healthy. The pause was the entire cause, and
    nothing said so.

    The verdict is read from the persisted `(_pool, operator_paused)` watermark
    through `workers.pool.operator_pause_state`, the same read `WorkerPool` uses to
    re-engage a hold after a restart. It cannot use `get_pool()`: this tick runs in
    the backend process, which after a restart has a pool whose in-memory flags came
    from that row anyway — and during an outage where no pool started at all there
    is no object to ask. The row is the durable fact; memory is a copy of it.
    """
    try:
        from workers.pool import HOLDER_PERSON, operator_pause_state
        state = operator_pause_state(queue)
    except Exception:
        logger.exception("stall alarm: could not read the operator pause; "
                         "alarming without it")
        return ""
    if not state["paused"]:
        return ""
    import datetime as _dt
    held_h = 0.0
    since = state["since"]
    if since:
        taken = _parse_iso_safe(since)
        if taken is not None:
            now = _dt.datetime.now(_dt.timezone.utc)
            held_h = max(0.0, (now - taken).total_seconds() / 3600.0)
    # The kind, from the row the hold journal takes its `holder_kind` from (#2615
    # clause 4). `by operator` alone made a harness's measurement window and a
    # person's deliberate halt read as one sentence, so the reader could not tell
    # "someone is doing this on purpose" from "a process died holding the fleet" —
    # the two things #2498's distinction exists to separate. The journal is the
    # history; this is the live hold, and both now name the same kind.
    holder = state["holder"] or HOLDER_PERSON
    return (f"the worker pool is PAUSED by operator ({holder} hold), held "
            f"{held_h:.1f} h since {since} — claims are held by that pause, not by "
            f"this scheduler; resume it to drain the backlog")


def _parse_iso_safe(value):
    from app import autonomy
    return autonomy._parse_iso(value)


def _last_alert_instant(queue: WorkQueue, key: str, alarm: str):
    """When `alarm` last reached a person, as the FLEET knows it.

    The later of what this process remembers and what the queue's watermark row
    says, because an alert cooldown is a fact about the fleet and `_state` is a fact
    about one process's uptime. That is #1735 for the `next_run` alarm:
    `nextrun_alerted_at` lived only in the module-global dict, so a new process
    satisfied "never alerted" immediately, reached its own `_STALL_NEXTRUN_TICKS`
    streak on the same late board, and re-posted — `~/lloyd-data/logs/server.err` has
    pool starts at 21:10:13 and 22:16:18 on 2026-09-27 with next_run alerts at
    21:14:20 and 22:20:28, 4 min 07 s and 4 min 10 s after each boot, which is exactly
    five of the pool's 60 s scheduler ticks.

    #2662 is the same defect on the due-ness alarm, and it cost 20 posts rather than
    two. Counted on `~/lloyd-data/logs/server.err*` on 2026-10-13, anchored on
    `[ERROR] lloyd-workers.fleet_watchdog: autonomy scheduler may be stalled`: 20 posts
    over 41.9 h (2026-10-11 16:17:42 to 2026-10-13 10:14:02), and ALL 19 consecutive
    gaps fall inside `_STALL_ALERT_INTERVAL_SECONDS` — the largest 4.52 h, so the 6 h
    interval did not hold once in the corpus. Two of them are one continuing stall:
    16:17:42 and 17:05:56 on 10-11, 0.80 h apart, both reading
    `oldest claimable queue item is 185 min old`. No live `_state` can produce that
    pair, because the first post writes the instant and the second needed 6 h.

    `key` is the `_state` key and the watermark key at once, which is why one pair of
    functions serves both alarms: each alarm's instant is stored under the same word
    in both places, and the two rows cannot spend each other's cooldown.

    Why the LATER of two reads rather than the row alone: `_state` keeps the key as
    this process's own cache, so the two can disagree only by one being behind, and
    the later one is the sentence "we already told someone". Reading the row alone
    would let a process that had just alerted, on a queue it cannot read, hand the
    day's silence back and re-post; reading `_state` alone is the defect.

    Why the LATER of two reads rather than the row alone: `_state` keeps the key as
    this process's own cache, so the two can disagree only by one being behind, and
    the later one is the sentence "we already told someone". Reading the row alone
    would let a process that had just alerted, on a queue it cannot read, hand the
    day's silence back and re-post; reading `_state` alone is the defect.

    Why the instant is the row's VALUE and not its `updated_at`, which is where
    `workers/pool.operator_pause_state` reads its clock: that row's value is a
    boolean, so `updated_at` is the only place the instant can go, and #1550 put it
    there so the alert and the Mission Control panel quote one accessor. Here the
    instant IS the payload — `wm_set` writes value and stamp in the same statement,
    so they cannot disagree — and storing it as the value is what keeps the row
    aged through the public API. A row whose `updated_at` is the only clock can only
    be made to look a day old with raw SQL against `workers.db`, which is precisely
    the workaround `wm_updated_at`'s own docstring names as the reason it exists.

    An unreadable or unparseable row is read as no durable knowledge, loudly, and
    the in-process answer stands: this runs inside the scheduler loop, and a
    watermark this tick cannot read is not a reason to stop watching the fleet.
    """
    in_process = _state.get(key)
    try:
        raw = queue.wm_get(NAME, key)
    except Exception:
        logger.exception("%s stall alarm: could not read the persisted alert "
                         "instant; falling back to this process's own record", alarm)
        return in_process
    persisted = _parse_iso_safe(raw)
    if raw and persisted is None:
        logger.warning("%s stall alarm: the persisted alert instant %r under "
                       "(%s, %s) does not parse; ignoring it",
                       alarm, raw, NAME, key)
    if persisted is None or (in_process is not None and in_process > persisted):
        return in_process
    return persisted


def _record_alert_instant(queue: WorkQueue, key: str, when, alarm: str) -> None:
    """Say that `alarm` reached a person, here and durably.

    Both halves of one fact, written on the one route that reaches a person — a
    scan that found nothing but declared parks never gets here (#1661), so a park
    cannot spend the cooldown. The write is guarded and the alert still goes out if
    it fails: an alarm that could not record itself is still an alarm, and the
    failure it produces is the old one — a later process may re-post — rather than a
    silenced one.

    Called on the due-ness route too since #2662, under `_STALL_WM_KEY`. The ordering
    that matters is the caller's: record first, dispatch second, so a send that fails
    still spends the cooldown rather than handing the next process a fresh window
    (#1704).
    """
    _state[key] = when
    try:
        queue.wm_set(NAME, key, when.isoformat())
    except Exception:
        logger.exception("%s stall alarm: alert posted but its instant could not be "
                         "persisted; a restart inside the cooldown may re-post it",
                         alarm)


async def _alert(message: str) -> None:
    try:
        from app.discord_notify import discord_alert
        await discord_alert(message)
    except Exception as e:
        logger.error("alert dispatch failed: %s", e)


def _utc_day(now=None) -> str:
    """Today's UTC day as `YYYY-MM-DD` — the key `runs.started_at` is grouped by."""
    import datetime as _dt

    return (now or _dt.datetime.now(_dt.timezone.utc)).date().isoformat()


def _day_minus_one(day: str) -> str:
    """The calendar day before `day`, which is also what "adjacent" means here."""
    import datetime as _dt

    return (_dt.date.fromisoformat(day) - _dt.timedelta(days=1)).isoformat()


def _host_boot_instant():
    """The HOST's boot instant in UTC, or None when this machine will not say.

    The anchor is the machine's, never this process's: the watchdog restarts ~12x a
    day (#1735, #2662), so a process-relative "since boot" would reset a dozen times
    a day and the figure it prints would describe the restart rather than the pool.
    One module-level helper is the census's only route to it, which is also what lets
    a test hold the anchor still — the instant moves every tick by construction, so a
    node that read the real one could not assert a count over it.

    `/proc/uptime`'s first field is seconds since boot, so boot is `now - uptime`,
    truncated to whole seconds because that is finer than the counter is read; on
    this box the result agreed with `uptime -s` to the second (#2956). Reading the
    file rather than shelling out is deliberate: this is called from the 60 s
    surveillance tick, where a fork per minute buys nothing.

    Any failure to read or parse — no `/proc/uptime` at all, a short file, a
    non-numeric field — returns None rather than raising: the census that calls this
    has to print the line it prints today instead of dying on the pool's scheduler
    loop beside the two stall alarms.
    """
    import datetime as _dt

    try:
        with open(_PROC_UPTIME_PATH, encoding="utf-8") as fh:
            uptime_seconds = float(fh.read().split()[0])
    except Exception:
        logger.debug("failure-throughput census: %s could not be read, so the "
                     "since-boot figure is being left off the line",
                     _PROC_UPTIME_PATH)
        return None
    now = _dt.datetime.now(_dt.timezone.utc)
    return (now - _dt.timedelta(seconds=uptime_seconds)).replace(microsecond=0)


def _largest_failure_cluster(points, window_minutes: int) -> dict | None:
    """The densest `window_minutes`-wide stretch of a day's failures, or None.

    `points` is `[(aware_instant, source), …]` — the same parsed instants the census
    already walks for the since-boot count, so a stamp `_parse_iso_safe` rejects is
    absent from the cluster exactly as it is absent from that count. The window SLIDES
    over those INSTANTS and never over the `started_at` strings: the column is ISO-8601
    with a `+00:00` offset and microsecond precision, so a lexical delta across a
    second boundary either truncates or throws, and 2026-10-26's tightest cluster
    contains a pair 46.6 MILLISECONDS apart (`14:24:28.112615` and `14:24:28.159224`) that
    a minute-granular reading would silently count once.

    The window is CLOSED at both ends: a failure exactly `window_minutes` after the
    first one is inside it, because `[14:23:00, 14:28:00]` is a five-minute window and
    both instants sit in it. Ties go to the EARLIEST densest window, which is the one
    onset a reader is being asked about.

    It exists because two day totals and a min/max span are arithmetically incapable of
    telling one bad day apart from two unrelated episodes inside a day. 2026-10-26
    posted "41 failed runs on UTC 2026-10-26 against 9 on UTC 2026-10-25 (floor rule:
    >= 40) … ; failures span 2026-10-26T05:25Z to 2026-10-26T22:23Z" — measured from
    this store, min/max of the day's 41 failed `started_at` — and a 16 h 58 min span is
    worse than uninformative: it is the arithmetic mean of two events that have nothing
    to do with each other, 9 failures in 220 s from 14:23:00Z across 3 sources, and 15
    in 207 s from 20:36:20Z across 4. A same-instant multi-source failure is the
    signature of ONE shared dependency, not of N defective sources, and a count of 41
    over a span that wide cannot say that while 15 in 207 s across 4 says it out loud.

    Returns `{"count", "start", "end", "sources"}` — `sources` being the DISTINCT
    `source` values inside the winning window, which is what makes a shared dependency
    visible at all — or None when there are no parsed instants to cluster.
    """
    import datetime as _dt

    if not points:
        return None
    ordered = sorted(points, key=lambda p: p[0])
    width = _dt.timedelta(minutes=window_minutes)
    best: dict | None = None
    end = 0
    for i in range(len(ordered)):
        # `end` only ever moves forward: the instant ordering is fixed, so a window
        # starting later cannot need an earlier close, and the scan stays O(n).
        end = max(end, i + 1)
        while end < len(ordered) and ordered[end][0] - ordered[i][0] <= width:
            end += 1
        members = ordered[i:end]
        if best is None or len(members) > best["count"]:
            best = {"count": len(members),
                    "start": members[0][0],
                    "end": members[-1][0],
                    "sources": len({src for _instant, src in members if src})}
    return best


def _throughput_pause_shape(conn, boot, now) -> dict | None:
    """How much of the alarm's own window the pool was held for, and by whom.

    #4089. The window is `[boot, now]` — the SAME window the since-boot clause already
    prints as `(5636 min since boot)` — and the reading is `person_min`, `machine_min`
    and the count of pause spans clipped into it. The measured instance: the line that
    fired on 2026-11-12T00:01Z read `10 failed runs on UTC 2026-11-11 against 1 on UTC
    2026-11-10 (10x rule: 10.0x) … (5636 min since boot)` (`memory/2026-11-11.md:31`),
    while the same window contained ELEVEN pause spans worth 1,583.7 person minutes and
    252.6 machine minutes of its 5,636 — take row 59, opened
    `2026-11-10T03:59:26.118737+00:00` by `skills-review: hold for Alan until lloyd-f1
    all-clear` and lifted `2026-11-11T06:23:09.671403+00:00`, is 1,200.6 of the 1,440 min
    of the base day the 10x ratio divides by. Measured read-only against
    `/home/alansrobotlab/lloyd-data/workers.db` at triage on 2026-11-12 and re-measured
    on 2026-11-16 with this function's own overlap rule; both returned 11 spans,
    1583.7 / 252.6 min, 32.6 % held.

    Why a second pause read when `_operator_pause_clause` already exists: that clause is
    LIVE STATE — it returns "" unless a hold is engaged at the instant it is called — and
    this alarm fires the morning AFTER the day it counts, so the hold that explains the
    numbers has usually been released by then. Hold 59 released 17.6 h before the line
    above was posted; the live read would have printed nothing. The journal is the
    history, and history is what a denominator needs.

    Why the window is the since-boot one and not the counted UTC day: the day pair is
    what the rules weighed, but the only elapsed figure the line prints is the boot
    window, which is also the window the item's own numbers were measured over, and a
    hold spanning midnight corrupts BOTH legs from inside it (hold 59 covers the base day
    AND 383 min of the counted day). No window is invented when the machine will not say
    when it booted: no boot, no window, no shape — the same degradation the boot clause
    already accepts.

    The pairing is the journal's own: a take row (`value = '1'`) is closed by the earliest
    lift that names it (`hold_id`, `value = '0'`), `MIN` rather than a bare join because a
    journal row that names a take twice must not make one hold count twice. A take with no
    lift is held all the way to `now`, which is the honest reading of a hold nobody
    resumed. `holder_kind` is read off the TAKE row — the writer sets it on both edges —
    and normalises exactly like `workers.pool._holder_kind`: `machine` is machine and
    anything else is person, the default that keeps an unattributed halt out of the
    machine column.

    No time bound in the SQL, on purpose: `at` is TEXT ISO and a row stamped in a
    non-UTC zone sorts wrong against a `+00:00` bound, which would silently DROP a hold —
    the exact failure this clause exists to remove — so the bound is applied to parsed
    instants here. The table is bounded by the groundskeeper's `PAUSE_JOURNAL_MAX_AGE_DAYS`
    sweep, so reading it whole is bounded too.

    Returns None — no shape, no clause — when there is no window or the journal will not
    answer, and never raises past its own `except`: this runs on the pool's scheduler tick
    beside two stall alarms and #1682's rule is that one reader's fault may not be the
    thing that stops the others.
    """
    if boot is None:
        return None
    try:
        from workers.pool import HOLDER_MACHINE
        rows = conn.execute(
            "WITH ends AS (SELECT hold_id, MIN(at) AS ended_at FROM pause_journal "
            "                 WHERE value = '0' AND hold_id IS NOT NULL "
            "                 GROUP BY hold_id) "
            "SELECT t.at, e.ended_at, t.holder_kind "
            "FROM pause_journal t LEFT JOIN ends e ON e.hold_id = t.id "
            "WHERE t.value = '1' ORDER BY t.id").fetchall()
    except Exception:
        logger.exception("failure-throughput census: the hold journal could not be "
                        "read; the alarm goes out without its pause shape")
        return None
    # Whole minutes, floored, exactly as `minutes_since_boot` below takes them, so the
    # window this clause names and the window the boot clause prints are one number.
    window_min = int((now - boot).total_seconds() // 60)
    if window_min < 1:
        # A boot in the future — a clock step, an NTP correction — leaves no window for
        # a hold to sit in, and a negative denominator is a sentence nobody can read.
        return None
    person_min = 0.0
    machine_min = 0.0
    spans = 0
    for started_at, ended_at, holder_kind in rows:
        start = _parse_iso_safe(started_at)
        if start is None or start > now:
            # Unplaceable, or taken after the instant this census was read: either way
            # it is not part of this window, and an unparseable stamp is left out of the
            # shape as it is left out of the since-boot count above.
            continue
        end = _parse_iso_safe(ended_at) if ended_at else None
        if end is None:
            end = now
        if end < boot:
            continue          # released before the window even opened
        held_min = (min(end, now) - max(start, boot)).total_seconds() / 60.0
        if held_min <= 0:
            continue          # a lift stamped before its own take: no span to count
        spans += 1
        if (holder_kind or "").strip() == HOLDER_MACHINE:
            machine_min += held_min
        else:
            person_min += held_min
    return {"window_min": window_min, "person_min": person_min,
            "machine_min": machine_min, "spans": spans}


def _throughput_census(queue: WorkQueue, now=None) -> dict | None:
    """The newest COMPLETE UTC day's failed runs, against its own predecessor.

    What the reading is, stated exactly because every number on the line depends on
    it: a day is COMPLETE when it is strictly older than today's UTC day, so the
    census never compares a whole day against a partial one; the pair must be
    calendar-ADJACENT, so a day with no rows at all cannot be silently skipped into a
    comparison across a gap; and the day is the leading 10 characters of
    `runs.started_at`, which this store writes in UTC
    (`2026-10-17T09:24:16.250412+00:00`) — the same reading every count quoted on
    #2890 used, hazards and all, including that a row stamped in a local zone would
    be grouped by its own date digits.

    TWO rules read that one pair (#2890 shipped the first, #2899 the second), and
    either one alone is enough to post: the day-over-day RATIO, `newer >=
    _THROUGHPUT_RATIO * older`, which catches a day that is loud RELATIVE to its
    neighbour; and the absolute FLOOR, `newer >= _THROUGHPUT_FLOOR`, which catches a
    day that is loud on its own terms whatever the neighbour looked like — the case
    the ratio structurally cannot see, because two bad days in a row make the second
    one look ordinary. Both read the same pair, so the floor leg inherits every shape
    above rather than loosening any of them: a single-day store with 137 rows is
    still not a comparison and still says nothing. The point of the second leg is a
    different threshold, not a different query.

    NEITHER rule is asked what it is counting its failures against, and that is the
    defect #2956 is about: the 2026-10-17 line fired the floor on 45 failures, 43 of
    them inside one ~29-minute window that straddled both the UTC midnight boundary
    and the instant the host came up, so a day that was quiet for the other ~23 hours
    reached a person as an incident. The trigger stays exactly as #2899 priced it —
    this reads the same day again, from the rows it already fetched, and reports three
    more numbers with it: `boot`, the host's boot instant from `_host_boot_instant()`
    (None when the machine will not say, in which case the two counts beside it are
    None too and the line keeps the shape it has today); `since_boot`, how many of
    THIS day's failed rows start at or after that instant; and
    `minutes_since_boot`, the whole minutes from the instant to `now`, the clock
    reading this census took. Those three are a reading, not a rule: no threshold
    reads them, no leg fires on them, and `_THROUGHPUT_FLOOR` is untouched. They are
    what lets a reader tell "43 failures in a boot ramp" from "45 failures spread
    across a day of pressure" — the first is the machine coming up, the second is the
    pool failing now.

    `cluster` is #3494, and it is the same kind of reading rather than a third rule: the
    day's densest `_THROUGHPUT_CLUSTER_WINDOW_MINUTES`-wide stretch of failures, from
    `_largest_failure_cluster` over the instants this loop already parsed, carrying the
    count, the two bounding instants and the number of DISTINCT `source` values inside
    it. The two day totals answer "how bad was the day"; the span answers "how long was
    it"; neither answers "was it ONE event", and 2026-10-26 proved that a day can be
    two. It is reported, never read by a leg.

    `now` is the census's clock, defaulted to wall clock: the day gate and
    `minutes_since_boot` are both read from it, so a test that pins it pins the whole
    reading instead of racing the tick against midnight.

    Returns None — nothing to say, and no line — for each of the shapes the store can
    hand back that is not a comparison: no complete day at all, a newest complete day
    whose predecessor has no rows (an absent predecessor is NOT read as a zero,
    because a day the pool did not run is not a day the pool survived), a count that
    trips NEITHER leg, or a store it cannot open. It never raises: this runs on the
    pool's scheduler tick, beside two stall alarms, and #1682's whole point is that a
    fault in one reader here may not be the thing that stops the others.

    The connection is closed explicitly rather than left to `with`, unlike the
    precedent read at `app/failure_ledger.py:615`: that one runs once per ledger
    build, this one runs on every 60 s tick, so a handle that only commits on exit
    would be a descriptor leaked once a minute for the life of the pool.
    """
    if now is None:
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone.utc)
    conn = None
    try:
        today = _utc_day(now)
        conn = queue._connect()
        complete = [r[0] for r in conn.execute(
            "SELECT DISTINCT substr(started_at, 1, 10) FROM runs "
            "WHERE substr(started_at, 1, 10) < ? ORDER BY 1", (today,))]
        if not complete:
            return None
        day = complete[-1]
        prev = _day_minus_one(day)
        if prev not in complete:
            return None
        counts = dict(conn.execute(
            "SELECT substr(started_at, 1, 10), count(*) FROM runs "
            "WHERE status = 'failed' GROUP BY 1"))
        newer, older = counts.get(day, 0), counts.get(prev, 0)
        # Two independent rules over one reading, and WHICH one fired travels with
        # the result: `_throughput_alert_message` has to say so, because a line that
        # printed the ratio on a floor-triggered 2.0x day would send a reader to
        # audit a rule that was never the reason it exists.
        by_ratio = newer >= _THROUGHPUT_RATIO * max(older, 1)
        by_floor = newer >= _THROUGHPUT_FLOOR
        if not (by_ratio or by_floor):
            return None
        # `source` is read HERE, in the one query that already fetches this day's
        # failed rows, because the cluster field below has to count DISTINCT sources and
        # a second `SELECT` over `runs` would be a second reading of a store the census
        # is supposed to have taken once (#2956's invariant, restated at the loop).
        rows = conn.execute(
            "SELECT summary, started_at, source FROM runs WHERE status = 'failed' "
            "AND substr(started_at, 1, 10) = ?", (day,)).fetchall()
        # Read after the legs, so a tick that trips neither — the ordinary case, every
        # minute of the day — never opens the uptime file for a figure nobody prints.
        boot = _host_boot_instant()
        # …and the hold journal is read off the SAME connection, on the same
        # fired-a-leg-only condition (#4089). The pause shape is a statement about the
        # window this line is about, so it is read once here rather than re-derived at
        # print time from a second opening of the store, and it cannot raise: a journal
        # that will not answer costs its own clause, never the alarm.
        pause = _throughput_pause_shape(conn, boot, now)
        # The observation kind travels with the verdict (#5181), resolved HERE, inside
        # the same read: this clause counts rows the store still holds, so the hours it
        # may claim are the store's own span over the two-day request, and the only
        # honest place to take that is the accessor that reads the oldest completed row.
        # A store that cannot answer cannot support an alarm either way, so this sits in
        # the same `try` as the counts rather than degrading to `instant` on a read
        # failure — the one error direction that would quietly re-rate a window-backed
        # alarm as a blind one.
        observation_kind = window_kind_from_store(
            queue, requested_days=_THROUGHPUT_WINDOW_DAYS, now=now, observed=True)
    except Exception:
        logger.exception("failure-throughput census: the runs store could not be "
                        "read; saying nothing rather than guessing")
        return None
    finally:
        if conn is not None:
            conn.close()

    # Tallied in Python, over the day's own rows, because the classes are substrings
    # of a free-text `summary` and several can match one row: an `if` chain would
    # file a `ConnectTimeout` under `connect error` and a `CASE` ladder in SQL would
    # do the same and cost a recompile per tick. A row that matches more than one
    # needle is counted once per class it matches, so the tallies can OVERCOUNT the
    # headline number and the line says "classes" rather than a partition; `other` is
    # the remainder that matched none, floored at zero for exactly that reason.
    tallies = {label: 0 for label, _needle in _THROUGHPUT_CLASSES}
    matched = 0
    stamps = []
    # The since-boot count walks the SAME rows the tallies walk rather than issuing a
    # second query: the population it is asked about is this day's failed runs, which
    # `rows` already is, and a second `SELECT` would be a second reading of a store
    # the census is supposed to have taken once. `_parse_iso_safe` is this file's own
    # reader for a stored instant — it returns an aware datetime (naive read as UTC,
    # `Z` normalised) or None — so an unparseable stamp is left out of the count, as
    # it is left out of `stamps`, instead of being compared against an aware instant
    # and raising past the census. A row stamped exactly at the boot instant counts:
    # the boot ramp's failures are the whole reason the figure exists.
    #
    # The parse is no longer conditional on knowing the boot, because one parsed instant
    # now serves two figures: the same `(instant, source)` pair that feeds the
    # since-boot comparison is the point `_largest_failure_cluster` slides its window
    # over. Parsing once per row is what keeps this a single reading in substance and not
    # only in SQL — and it is why an unparseable stamp is missing from the CLUSTER as
    # well as from the count, rather than being counted in a burst it cannot be placed
    # in. `first`/`last` stay the lexical min/max they have always been: they bound the
    # printed span, and the cluster bounds are printed from the parsed instants the
    # window was measured on, so the two can disagree only on a stamp this parser
    # rejects — which is already the shape of the span today. #3494's clause 4 pins that
    # span byte-identical, so the divergence is recorded as a finding on the item rather
    # than changed by this round.
    since_boot = 0 if boot is not None else None
    stamped: list[tuple[object, object]] = []
    for summary, started_at, source in rows:
        text = summary or ""
        hit = False
        for label, needle in _THROUGHPUT_CLASSES:
            if needle in text:
                tallies[label] += 1
                hit = True
        matched += 1 if hit else 0
        if started_at:
            stamps.append(started_at)
            stamp = _parse_iso_safe(started_at)
            if stamp is not None:
                stamped.append((stamp, source))
                if boot is not None and stamp >= boot:
                    since_boot += 1
    cluster = _largest_failure_cluster(stamped, _THROUGHPUT_CLUSTER_WINDOW_MINUTES)
    # Whole minutes, floored: `// 60` on seconds is the same reading the rate below
    # takes, and a fractional minute is precision the line cannot use. A boot in the
    # future — a clock step, an NTP correction — goes negative here and is clamped by
    # the window floor at print time rather than by a second rule invented here.
    minutes_since_boot = (int((now - boot).total_seconds() // 60)
                          if boot is not None else None)
    return {
        "day": day, "prev": prev, "newer": newer, "older": older,
        "ratio": newer / max(older, 1),
        # Which of the two rules fired. At least one of these is True by the time a
        # dict exists: the only way out of the census with a verdict is a triggered
        # day, and a day that trips both says so twice rather than picking a winner.
        "by_ratio": by_ratio, "by_floor": by_floor,
        "classes": [(label, tallies[label]) for label, _ in _THROUGHPUT_CLASSES],
        "other": max(newer - matched, 0),
        "first": min(stamps) if stamps else None,
        "last": max(stamps) if stamps else None,
        # #2956's reading, and all three of them travel together: no boot instant
        # means no count and no elapsed window, so the formatter can print the line it
        # printed before this existed rather than a rate measured from an anchor it
        # does not have. None is also the shape a test overrides the helper to return.
        "boot": boot, "since_boot": since_boot,
        "minutes_since_boot": minutes_since_boot,
        # #4089, and it is None in exactly two shapes: no boot instant (no window), or a
        # journal that would not answer. It is not a zero — a reading that failed and a
        # window that was never held are different facts, and the second one still says
        # so with `spans: 0` rather than silence.
        "pause": pause,
        # #3494, and it travels with the rest rather than being computed at print time:
        # the formatter would then have to re-derive the instants the census already
        # parsed, and a line whose cluster came from a second reading of the store is
        # the thing this census exists to avoid. None only when no row of the day
        # carried a parsable stamp.
        "cluster": cluster,
        # #5181: how far the counts above actually reach. It rides with the verdict for
        # the same reason `cluster` does — a line whose kind had to be re-derived at
        # print time would be reading a store the census already read once.
        "observation_kind": observation_kind,
    }


def _cluster_stamp(instant) -> str:
    """A parsed instant as the `2026-10-26T20:36:20Z` the line prints its bounds in.

    Converted to UTC rather than sliced: `started_at` is written in UTC, but a row from
    a source that stamped a local zone arrives with that offset on it, and the label
    this prints says `Z`. The span clause above prints lexical digits because its clause
    pins the string; this one has the parsed instant, so it prints what the instant IS.
    """
    import datetime as _dt

    return instant.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _boot_cluster_relation(boot, cluster) -> str | None:
    """Where the host boot sits relative to the day's largest cluster, in words.

    The whole of #3494's correction, and it is a sentence rather than a number because
    the number it replaces was being READ the wrong way. `; 15 of them since host boot
    2026-10-26T21:53:25+00:00` reads as an ONSET — the failures started when the machine
    came up — and on 2026-10-26 it was the exact opposite: 26 of that day's 41 failures
    precede the boot, the boot is the outage's TERMINUS, and the one cluster on the line
    (15 failures in 207 s across 4 sources, 20:36:20Z–20:39:47Z) is over an hour before
    it. One word — precedes / falls inside / follows — turns a false cause into a fact
    about timing.

    The window is CLOSED, so a boot landing exactly on a bound `falls inside` the
    cluster: the bound instant is in the cluster, and a boot ramp beginning at the first
    failure of a burst is that burst, not something beside it. None when either side is
    missing, which leaves the since-boot count standing alone exactly as it reads today.
    """
    if boot is None or not cluster:
        return None
    if boot < cluster["start"]:
        return "boot precedes the largest cluster"
    if boot > cluster["end"]:
        return "boot follows the largest cluster"
    return "boot falls inside the largest cluster"


def _throughput_pause_clause(shape) -> str:
    """The pause sentence, or "" when there is no pause shape to say (#4089).

    Leads with a space and ends with a full stop so that an empty return leaves the
    line's bytes EXACTLY as they were: every other figure on the line is quoted by
    nodes three files away and by the owed re-pricing of the floor, and this clause is
    an addition to that line, never a re-write of it.

    The two held figures stay separate on purpose. `1836.3 min held` would be one more
    number and still not answer the only question the responder has — whether a person
    stopped the pool or a process died stopping it — and those two readings have opposite
    actions attached (resume it, or go find what died). `workers/pool.py`'s `_holder_kind`
    and `_operator_pause_clause`'s `(person hold)` / `(machine hold)` exist for the same
    distinction (#2498); this is that distinction carried onto the line that COUNTS
    failures, where it was missing on 2026-11-11 while a 1,583.7 min person hold sat
    inside the window.

    The majority sentence is a separate sentence because it is a separate claim: the
    first states a shape, this one states that the shape is most of the window, and it is
    the one that changes what a reader should do with the day counts above it. Strictly
    MORE than half — at exactly half the window was as likely held for other reasons as
    not, and a sentence that fired there would say nothing a reader could act on.
    """
    if not shape or not shape["spans"]:
        return ""
    clause = (f" Pool held {shape['person_min']:.1f} min by a person and "
              f"{shape['machine_min']:.1f} min by a machine across {shape['spans']} "
              f"pause span{'s' if shape['spans'] != 1 else ''} inside the "
              f"{shape['window_min']} min window since host boot.")
    if shape["person_min"] * 2 > shape["window_min"]:
        clause += (" More than half that window was held by a person, so a rate over it "
                   "is not a rate over a pool that was free to claim.")
    return clause


def _throughput_alert_message(census: dict) -> str:
    """The one line the census writes. Every number in it came from those rows.

    Both counts are named because "137 failed runs" alone cannot be checked against
    anything, and the day is named twice with the clock on it: the census counts UTC
    days while the note file is keyed to `NOTE_DAY_TZ` = "America/Los_Angeles"
    (app/discord_notify.py:144), so the 00:xxZ failures of a UTC day land in the
    PREVIOUS note. A line that said only "yesterday" would be read against the wrong
    day by the one person it is written for, so it says which clock it counts and
    that this note is keyed to another.

    The parenthetical names EVERY rule that fired, because it used to be hardcoded
    to the ratio (#2899): a floor-triggered 40-vs-20 day would have printed "10x
    rule: 2.0x", a line that misstates its own trigger and points a reader at a
    comparison nobody made. A day that trips both legs says so twice, which is also
    what makes the two rules distinguishable from the notes alone — the owed
    re-pricing of the floor is a count of these lines.

    The since-boot clause is #2956, and it exists because the two counts above cannot
    answer the one question a reader of that line actually had. 2026-10-17 fired the
    floor on 45 failures: 43 of them landed inside one ~29-minute window that straddled
    both UTC midnight and the instant the host came up, and the other 2 were spread over
    the remaining ~23 hours. "45 failed runs against 20" and "45 ≥ 40" are both true of
    that day and neither says whether the pool is failing NOW or was failing before the
    machine came up, which is the difference between an incident and a reboot. So the
    line prints the same day's failures again, measured from the host boot instant, with
    the instant itself on it so the reader can see how long the window was: `12 of them
    since host boot 2026-10-17T00:26:00+00:00 = 0.13 / 15 min (1415 min since boot)` is
    the reading that day would have got, beside the 45 it still says. The day count is
    NOT replaced — the day is what the rules weighed and what a reader re-pricing the
    floor counts — and no rule reads the new number: it is legibility, not a third leg.

    The rate's denominator is
    `max(minutes_since_boot, _THROUGHPUT_RATE_WINDOW_MINUTES)`, not the elapsed
    minutes: three failures two minutes after a boot are 22.5 / 15 min un-floored,
    a figure that describes how recently the machine was switched on rather than how
    hard the pool is failing, and would itself read as the incident this clause is
    meant to discount.

    When the machine would not give an instant the BOOT clause is absent entire — no
    count, no rate, no anchor — because the alternative is printing a rate measured from
    a boot the census does not know, which is the invention the defect being fixed was.
    Everything else keeps its exact bytes: the day counts, the fired-rule parenthetical,
    the class tally and the `failures span …` bounds are what made the 2026-10-16 line
    triageable and no clause of #3494 moves them.

    The cluster clause is #3494, and it says the thing the two day totals cannot. 2026-
    10-26 posted 41 failures against 9 over `failures span 2026-10-26T05:25Z to
    2026-10-26T22:23Z` — 16 h 58 min, the min/max of this store's own 41 rows — with
    "15 of them since host boot 2026-10-26T21:53:25+00:00", a clause that reads as an
    ONSET and was the reverse. 26 of those 41 PRECEDE that boot: the machine came up
    after the damage,
    and the day was not one bad day but two unrelated episodes, 9 failures in 220 s
    across 3 sources at 14:23Z and 15 in 207 s across 4 at 20:36Z. So the line names the
    counted day's densest `_THROUGHPUT_CLUSTER_WINDOW_MINUTES`-wide stretch —
    `; largest cluster 15 failures over 207 s inside a 5 min window
    (2026-10-26T20:36:20Z to 2026-10-26T20:39:47Z) across 4 sources` — and then states
    the boot's position against it in three words: `boot precedes`, `falls inside`, or
    `follows the largest cluster`. The since-boot COUNT is untouched, because three nodes
    and the owed re-pricing of the floor count those lines; what changed is that it no
    longer has to carry a causal reading on its own. The cluster and the relation are both
    printed and read by nothing — the trip arithmetic is exactly as #2899 priced it.

    The pause sentence is #4089, and it is the counted window disclosing its own shape.
    The line fired on 2026-11-12T00:01Z reading `10 failed runs on UTC 2026-11-11 against 1
    on UTC 2026-11-10 (10x rule: 10.0x) … (5636 min since boot)` over a window that held
    eleven pause spans — 1,583.7 min of them taken by a person, 252.6 by a machine — and
    said none of it: the responder had to find the two 11-10 PAUSE alarms in the same daily
    note, a different alarm from a different writer, to learn the pool had been held at
    all. So the line now prints what `_throughput_pause_shape` read from the hold journal
    across the window it already prints: `Pool held 1583.7 min by a person and 252.6 min by
    a machine across 11 pause spans inside the 5636 min window since host boot.`, with a
    sentence of its own when more than half that window was a person's hold. Like the
    cluster and the boot relation it is reported and read by NOTHING — the ratio leg and
    the floor leg are untouched, and whether a person-held base day should still be the
    denominator is the owed ruling #2899 carries. Absent when the census could not read the
    journal, when the machine would not name its boot, or when no span overlapped the
    window; in all three the rest of the line keeps the bytes it had.
    """
    parts = [f"{label} {n}" for label, n in census["classes"] if n]
    parts.append(f"other {census['other']}")
    rules = []
    if census["by_ratio"]:
        rules.append(f"{_THROUGHPUT_RATIO}x rule: {census['ratio']:.1f}x")
    if census["by_floor"]:
        rules.append(f"floor rule: >= {_THROUGHPUT_FLOOR}")
    bounds = ""
    if census["first"] and census["last"]:
        bounds = (f"; failures span {census['day']}T{census['first'][11:16]}Z to "
                  f"{census['day']}T{census['last'][11:16]}Z")
    cluster = census["cluster"]
    cluster_part = ""
    if cluster:
        # Whole seconds, ROUNDED: the bounds are printed to the second, and 207 s is the
        # reading of `20:36:20.730021 → 20:39:47.501810` (206.77) that the item quotes and
        # a reader recomputes. Flooring it would print 206 beside bounds that every reader
        # subtracts to 207.
        seconds = round((cluster["end"] - cluster["start"]).total_seconds())
        # The width is interpolated from the constant for the reason #3063 gives one
        # clause below: a literal `5` here agrees with the window today and stops
        # agreeing the day it moves, and this one is the width a burst is judged by.
        cluster_part = (
            f"; largest cluster {cluster['count']} failures over {seconds} s inside a "
            f"{_THROUGHPUT_CLUSTER_WINDOW_MINUTES} min window "
            f"({_cluster_stamp(cluster['start'])} to {_cluster_stamp(cluster['end'])}) "
            f"across {cluster['sources']} sources")
    boot_part = ""
    if census["boot"] is not None:
        window = max(census["minutes_since_boot"], _THROUGHPUT_RATE_WINDOW_MINUTES)
        rate = (census["since_boot"] * _THROUGHPUT_RATE_WINDOW_MINUTES / window)
        # The unit is interpolated for the same reason the divisor is (#3063): a
        # literal `15` here agrees with the constant today and silently stops agreeing
        # the day it moves, leaving a line that normalises to one window and labels
        # itself another.
        boot_part = (f"; {census['since_boot']} of them since host boot "
                     f"{census['boot'].isoformat()} = {rate:.2f} "
                     f"/ {_THROUGHPUT_RATE_WINDOW_MINUTES} min "
                     f"({census['minutes_since_boot']} min since boot)")
        # …and the count stops being the whole clause (#3494). The count is what #2956
        # shipped; the relation is what makes it mean the thing it says.
        relation = _boot_cluster_relation(census["boot"], cluster)
        if relation:
            boot_part += f"; {relation}"
    # …and the window's own pause shape, after the day's bounds and before the clock
    # caveat (#4089). Placed there because it is a statement about the window those
    # bounds sit in, and because an empty clause has to leave the trailing sentence
    # byte-identical — `_operator_pause_clause`'s precedent is that a pause clause which
    # leaks into the unheld case both breaks the guard that greps this line and blames a
    # person who touched nothing.
    pause_part = _throughput_pause_clause(census.get("pause"))
    # The kind is the FIRST thing on the line (#5181). This alarm is the box's model
    # window-backed clause — its counts come off two complete UTC days of `runs` — and
    # the hours are the store's own span, not the two days a reader would assume, so a
    # thin store says `window:20.5` here rather than implying a full two days.
    return mark_clause(
        (
        f"worker pool failure throughput: {census['newer']} failed runs on UTC "
        f"{census['day']} against {census['older']} on UTC {census['prev']} "
        f"({'; '.join(rules)}){cluster_part}{boot_part}; classes: "
        f"{', '.join(parts)}{bounds}.{pause_part} Times and days are UTC; this note is "
        f"keyed to America/Los_Angeles, so the day named is not necessarily this note's "
        f"day."),
        census["observation_kind"])


def _throughput_reported_day(queue: WorkQueue) -> str | None:
    """The UTC day this alarm last reached a person, fleet-wide.

    The LATER of the two reads, for the reason `_last_alert_instant` gives at length:
    `_state` is one process's cache and the watermark row is the fleet's memory, and
    the pool restarts ~12x a day (#1735, #2662). ISO day strings sort lexicographically,
    so "later" is `max` here and no parsing is needed. An unreadable row is read as no
    durable knowledge, loudly, with the in-process answer standing.
    """
    in_process = _state.get(_THROUGHPUT_WM_KEY)
    try:
        raw = queue.wm_get(NAME, _THROUGHPUT_WM_KEY)
    except Exception:
        logger.exception("failure-throughput alarm: could not read the persisted "
                        "reported day; falling back to this process's own record")
        return in_process
    if not raw:
        return in_process
    return max(raw, in_process) if in_process else raw


def _record_throughput_day(queue: WorkQueue, day: str) -> None:
    """Say that the census for `day` reached a person, here and durably.

    Same ordering as the alarms beside it (#1704): record before dispatch, so a send
    that fails still spends the day rather than handing the next process a fresh one.
    A failed write is logged and the alert still goes out — an alarm that could not
    record itself risks one duplicate line, and a recording failure that silenced it
    would risk the silence this file exists to end.
    """
    _state[_THROUGHPUT_WM_KEY] = day
    try:
        queue.wm_set(NAME, _THROUGHPUT_WM_KEY, day)
    except Exception:
        logger.exception("failure-throughput alarm: the day was posted but its "
                        "watermark could not be persisted; a restart may re-post it")


async def _census_failure_throughput(loop, queue: WorkQueue, now=None) -> None:
    """Post the day's failure-throughput census once, on its own watermark.

    Read on every tick and posted at most once per day named: the store read is one
    `GROUP BY` over `runs`, the same shape `WorkQueue.run_rollup_by_source` already
    pays for the Background tab's poll, and the dedupe is the watermark rather than a
    cadence, so two ticks over the same pair are one line and a restart inside the day
    cannot post a second. A cadence here would make the SECOND tick of the pair a
    non-event and the dedupe unobservable, which is the thing clause 3 of #2890 asks
    to be true of the watermark and not of the clock.

    `now` is forwarded to `_throughput_census`, which defaults it to wall clock — and
    forwarding it is the whole of the point, because that census documents `now` as the
    clock BOTH the day gate and `minutes_since_boot` are read from, "so a test that
    pins it pins the whole reading instead of racing the tick against midnight". The
    sync census has had that seam since #2956; this async route, which is the one the
    watchdog's own tick takes, did not, so the only node that crossed the full route to
    a human's note had to assert the elapsed window against the real clock. It read
    `>= 1140` min beside a boot pinned to 06:00Z yesterday and called that 19 h, but
    the real floor at that arithmetic is 18 h (the census day is yesterday, so the
    window is 18 h at 00:00Z), and the node was red for the hour 00:00–00:59Z — the
    failure the gate reproduced at base 7fab8fb4 (#3097). Forwarding the clock is what
    lets that node state its own expected number instead of guessing at the hour.

    Never raises past `_throughput_census`, which is where every store read lives.
    """
    census = await loop.run_in_executor(None, _throughput_census, queue, now)
    if census is None:
        return
    day = census["day"]
    if _throughput_reported_day(queue) == day:
        return
    _record_throughput_day(queue, day)
    msg = _throughput_alert_message(census)
    logger.error("%s", msg)
    await _alert(msg)

async def _scan_unparseable_task_files(loop) -> None:
    """Scan the task files and alert on a CHANGE in the unparseable set (#939).

    The alert is keyed on the transition, not on the scan: `_state
    ["unparseable_alerted"]` holds the names already raised, so a file that stays
    broken is named once and not again, and a file that heals gets a recovery
    message and leaves the set — which is what lets a later re-corruption be heard
    at all. A per-scan alert would be one message every `_UNPARSEABLE_SCAN_SECONDS`
    for as long as the file is broken, which is the noise that made the stall alarm
    beside it unreadable (see `_STALL_ALERT_INTERVAL_SECONDS`).

    The recovery half is not decoration. Without it the alert channel records the
    injury and never its repair, and the only surviving account of a resolved
    incident is an instruction to act on it.

    Runs on the caller's event loop with the directory walk on an executor thread,
    like every other scan here: it parses every task file, and the pool's scheduler
    loop is the same loop that dispatches.
    """
    bad = set(await loop.run_in_executor(None, _unparseable_task_files))
    alerted = set(_state.get("unparseable_alerted") or ())
    _state["unparseable_alerted"] = bad
    newly_bad = bad - alerted
    if newly_bad:
        still = alerted & bad
        msg = (f"{len(newly_bad)} autonomy task file(s) unparseable and INVISIBLE "
               f"to the scheduler: {', '.join(sorted(newly_bad))}"
               + (f" (already alerted, still unparseable: "
                  f"{', '.join(sorted(still))})" if still else ""))
        logger.error("%s", msg)
        await _alert(msg)
    recovered = alerted - bad
    if recovered:
        msg = (f"{len(recovered)} autonomy task file(s) parseable again and back "
               f"on the scheduler: {', '.join(sorted(recovered))}")
        logger.warning("%s", msg)
        await _alert(msg)


async def tick(queue: WorkQueue) -> None:
    """One pass of fleet surveillance, called from the pool's scheduler loop.

    The body is the surveillance the dispatch tick used to run, in the order it ran it,
    with the dispatch half left behind: the vLLM probe and gate, `recover_stuck_tasks`
    (which resets claims so dispatch can resume them) and `get_due_tasks` all stay in
    `scheduled_task.enqueue_if_due`. It never probes the model server on the alarm path:
    watching the fleet needs nothing from it, which is exactly what #938 was about. The
    one read that does reach the engine is #4137's engine-build check, which asks
    `/version` — not `/v1/models`, so it cannot trip #938's 404-parked-the-whole-pool
    failure — through a subprocess, on a 6 h cadence, positioned below both stall alarms
    so a slow answer cannot delay them.

    Raises are the seat's business — `WorkerPool._watch_fleet` catches, because an
    alarm's own failure must not take the loop that enqueues everything down with it.
    Every detector here is read-only.
    """
    from app import autonomy

    loop = asyncio.get_event_loop()


    # Validation of the task files against the scheduler's own parser, on a
    # cadence rather than once per process: any file the scheduler cannot parse is
    # silently dropped (the 2026-05-28 stall), and neither stall alarm can see it.
    # The slot is claimed BEFORE the scan so a scan that raises — an unreadable
    # directory, a mount mid-flip — costs the next interval, not one executor call
    # per tick. It needs no model server, which since #1682 is a fact about this
    # module rather than a note about sitting above the vLLM gate.
    scan_at = _state.get("unparseable_scan_at")
    scan_now = autonomy._utcnow()
    if (scan_at is None
            or (scan_now - scan_at).total_seconds() >= _UNPARSEABLE_SCAN_SECONDS):
        _state["unparseable_scan_at"] = scan_now
        await _scan_unparseable_task_files(loop)

    # Stall alarm — due, grossly overdue, and NOT waiting in the queue.
    import datetime as _dt
    max_dur = _max_duration_seconds()
    overdue = await loop.run_in_executor(None, _grossly_overdue, queue)
    starving = await loop.run_in_executor(None, _queue_starving, queue, max_dur)
    # `_queue_starving` keeps its `(queue, max_duration) -> float` signature: `tick`
    # calls it positionally through `run_in_executor`, three test files call it
    # directly, and tests/test_autonomy_scheduler.py replaces it with a two-argument
    # spy that asserts the value stays a number. So the source of that same wait comes
    # from a second read — taken only once there IS a wait to name, and only on this
    # alert path, never as a per-tick cost (#2692).
    starving_source = None
    if overdue or starving:
        _state["stall_streak"] += 1
        now = _dt.datetime.now(_dt.timezone.utc)
        # Read off the queue as well as out of `_state` (#2662): the pool restarts
        # ~12x a day, and an instant that dies with the process let the same
        # sentence re-post on every fresh boot — six posts of one finding in 21 h
        # on 2026-10-10/11, four in 15 h on 2026-10-09. Read BEFORE the streak check,
        # and an unreadable read still alerts (None): a transient lock may lose a
        # cooldown, it may not silence the alarm.
        last_alert = _last_alert_instant(queue, _STALL_WM_KEY, "due-ness")
        due_for_alert = (last_alert is None or
                         (now - last_alert).total_seconds() >= _STALL_ALERT_INTERVAL_SECONDS)
        if _state["stall_streak"] >= _STALL_ALARM_TICKS and due_for_alert:
            # Recorded before the message is built and dispatched, the ordering
            # #1704 fixed for the alarm beside it: a send that fails still spends
            # the cooldown rather than handing the next process a fresh 6 h.
            _record_alert_instant(queue, _STALL_WM_KEY, now, "due-ness")
            # #2692: the source of the oldest wait comes from a second read of
            # `pending_wait_by_source()` because `_queue_starving` keeps its
            # `(queue, max_duration) -> float` signature — `tick` calls it positionally
            # through `run_in_executor`, three test files call it directly, and
            # `tests/test_autonomy_scheduler.py` replaces it with a two-argument spy that
            # asserts the value stays a number. Like `_operator_pause_clause` below, this
            # read belongs to the alert and never to the tick.
            parts = []
            # The age above came from `_queue_starving`, and the streak, the cooldown and
            # the printed number all weigh that one reading. The source is the only fact
            # this second read adds, so the age is deliberately NOT re-derived here: if the
            # head row were claimed in between, re-deriving could drop the wait under the
            # threshold and post an alert whose parts list holds NO finding at all — a
            # message ending at its own colon. Keeping the confirmed age costs something
            # smaller and self-healing instead: at worst one post names a source that
            # stopped waiting a moment earlier. And the race can never invent the word
            # "stalled", because that prefix is only chosen when this clause is empty,
            # which requires claims this tick can see.
            outranked = ""
            if starving:
                _, starving_source = await loop.run_in_executor(
                    None, _oldest_wait, queue)
            if overdue:
                parts.append(f"{len(overdue)} task(s) due and overdue "
                             f">{_STALL_INTERVAL_MULT}x their interval with no queue row "
                             f"(ids: {overdue[:15]})")
            if starving:
                # Name the source the age belongs to ONLY where the queue can prove the
                # pool is taking work. Without that proof the clause below is today's
                # string character for character — the guardian watch at
                # `agent-services/guardian/detect.py:336` cites it, and
                # `test_a_starving_queue_with_no_pause_alerts_byte_identically` pins its
                # bytes — so a source name never leaks into the genuine-stall case.
                outranked = _outranked_clause(queue, starving, starving_source)
                if outranked:
                    parts.append(f"the {starving_source} stream has a claimable row "
                                 f"{starving/60:.0f} min old{outranked}")
                else:
                    parts.append(f"oldest claimable queue item is "
                                 f"{starving/60:.0f} min old")
            # #1550: attribute a starving queue to a held pool before attributing it
            # to anything. Computed on the alert path only — one indexed read of the
            # watermark row, not a per-tick cost — and empty unless an operator pause
            # is actually persisted, so the unpaused message is untouched.
            pause_clause = _operator_pause_clause(queue)
            if pause_clause:
                parts.append(pause_clause)
            # The clause above can name what the wait actually is, and then the word
            # that accuses the scheduler is false on that board: an alert that said
            # both would be two findings arguing with each other. So the prefix moves
            # with it. The else branch is today's prefix character for character.
            head = ("queue behind higher-priority work: " if outranked
                    else "autonomy scheduler may be stalled: ")
            msg = head + "; ".join(parts)
            logger.error("%s", msg)
            await _alert(msg)
    else:
        _state["stall_streak"] = 0

    # Second stall assertion (#421), keyed on each task's own `next_run` so it
    # sees the three shapes the alarm above is built to exclude. Separate
    # streak, separate cooldown, separate message: nothing about the noisy
    # alarm's exclusions or text moved.
    #
    # The streak below stays on the scan's own list, declared parks included, so a
    # board whose only late tasks are parked is still a board the scan CONFIRMED late.
    # Filtering the scan would make it indistinguishable from a healthy one, which is
    # the silence #1121 was filed about. What is suppressed here is the ROUTE, not the
    # finding (#1661): a board that flags nothing but tasks which declare their own
    # park has nothing a person has not already written down, and on this fleet that is
    # the steady state — #68 is parked by a standing ruling — so posting it was one
    # daily-note line per restart on the one surface the fallback exists to reach.
    # The finding is logged instead, carrying the same message, so "nothing is late"
    # and "everything late was parked" remain two different sentences in the log as
    # they are in the alert.
    # The lost-cycle ledger (#2552). Ahead of this alarm rather than after it: a
    # next_run stall alert that fires in the same minute an occurrence is recorded
    # as lost should be reading a board that already says which occurrence the
    # block took, and `_window_losses` never raises, so nothing below it is ever
    # silenced by it.
    await loop.run_in_executor(None, _window_losses, queue)

    stalled = await loop.run_in_executor(None, _next_run_stalled, queue)
    _state["nextrun_streak"] = (
        (_state.get("nextrun_streak", 0) + 1) if stalled else 0)
    if stalled and _state["nextrun_streak"] >= _STALL_NEXTRUN_TICKS:
        nr_now = _dt.datetime.now(_dt.timezone.utc)
        # One test decides both branches, and it is the test the message applies:
        # `_parked_note`, so a task cannot be counted as suppressed by the string and
        # still counted as late by the trigger.
        if any(not _parked_note(e) for e in stalled):
            last_nextrun = _last_alert_instant(queue, _NEXTRUN_WM_KEY, "next_run")
            if (last_nextrun is None
                    or (nr_now - last_nextrun).total_seconds()
                    >= _STALL_NEXTRUN_ALERT_INTERVAL_SECONDS):
                # Recorded before the message is dispatched, so a failed send still
                # spends the cooldown rather than handing the next process a fresh
                # day (#1704's ordering), and recorded durably as well as here, so
                # the next PROCESS is included in that same sentence (#1735).
                _record_alert_instant(queue, _NEXTRUN_WM_KEY, nr_now,
                                    "next_run")
                # The queue is already in scope here — `tick(queue)` reads it for the
                # due-ness alarm above — and handing it over is the whole fix: without
                # it this alert cannot see a fleet pause (#4210).
                msg = _nextrun_alert_message(stalled, queue=queue)
                logger.error("%s", msg)
                await _alert(msg)
        else:
            # Nothing late is unaccounted for, so no alert is posted and the ALERT
            # cooldown is deliberately not consumed: spending a day's silence on a
            # park would mute the first genuinely late task for 24 h, which is the
            # silence this file exists to prevent. The log record has its own slot at
            # the same interval, so the scan says it looked without becoming a line
            # every 60 s for as long as the park stands.
            last_parked_log = _state.get("nextrun_parked_logged_at")
            if (last_parked_log is None
                    or (nr_now - last_parked_log).total_seconds()
                    >= _STALL_NEXTRUN_ALERT_INTERVAL_SECONDS):
                _state["nextrun_parked_logged_at"] = nr_now
                # The same handover as the posted branch (#4210): this record carries
                # the same cause clause, so a log that named a fleet the alert had just
                # exonerated would keep the wrong sentence on the surface a reader goes
                # to when nothing was posted.
                logger.warning(
                    "nextrun stall alarm not posted, declared parks only: %s",
                    _nextrun_alert_message(stalled, queue=queue))

    # #4137: the engine-build detector, on its own 6 h cadence. It is the caller
    # `architecture/harness.md` P6(b) used to describe as turning a re-run into
    # something that happens, which it was not until this line: the script had been
    # exiting 1 on a real drift for 32 days with nothing invoking it. Its one
    # `GET /version` goes through `workers.maintenance` as a subprocess, so the verdict
    # is the script's and not a second implementation here, and an engine that will not
    # answer is recorded as UNKNOWN and not alerted.
    #
    # The placement is load-bearing and is the census's own argument below, borrowed:
    # this is the only detector in the loop that asks a live model engine anything over a
    # socket (#4865 added a second process-spawning step, `_check_research_untracked`,
    # which runs local `git` and a read-only `supervisorctl` status and never touches the
    # engine; it goes after this one for the same reason), so it goes AFTER both stall
    # alarms — an engine that stalls its 5 s read must not
    # become the reason a stall alert went out late. (It goes before the census, which
    # keeps the ordering claim in that comment true.) `tests/test_engine_build_drift.py`
    # pins the order, because a re-order here is invisible in the arm's own tests: every
    # one of them calls `_check_engine_build` directly and none of them runs the loop.
    await _check_engine_build(queue)

    # #4273: the research registry's missing-artifact count, read through the store's
    # own `stats()` on a 6 h cadence. Before the census, which stays last.
    await _check_research_artifacts(queue)

    # #4865: the untracked-research-note probe, on its own minutes-long cadence and NOT
    # behind the 6 h gate above. The measured exposure of a never-committed note is
    # 2 min 50 s to 1 h 34 min, so an arm that looks every 6 h can report that a note is
    # gone and can never bracket the window it went missing in — which is the whole
    # difference between this step and the one above it. Last but for the census, and
    # with the same bounded-subprocess safety as the engine arm: `git` and
    # `supervisorctl` with timeouts, run in an executor, and a fault here cannot reach a
    # stall alarm because both alarms have already run in this tick.
    await _check_research_untracked(queue)

    # The worker pool's failure-throughput census (#2890). Last in the tick, which is
    # the whole of its safety argument and is stated here rather than hidden in a
    # try/except: `tick` guards none of its alarms individually — the seat that calls
    # it does, at `workers/pool.py` `_watch_fleet`, whose "Never raises" is what keeps a
    # fault here from taking the loop and every enqueue in the fleet with it. Adding a
    # per-alarm handler would be a second guard on a path that already has one, so what
    # this placement buys instead is an ordering property: by the time the census is
    # read, both stall alarms and the lost-cycle ledger have already run in this tick,
    # so no bug in the new reader can be the reason a stall alert did not go out.
    # And nothing here consults a source config's `enabled` key: the census counts what
    # the POOL ran, which no source's dispatch switch has any standing to define away
    # (#1682).
    await _census_failure_throughput(loop, queue)


# ── #4137: the arm that runs the engine-build detector ─────────────────────────
#
# `scripts/maintenance/engine_build_drift.py` decided correctly for 32 days and told no
# one. It printed `engine-build-drift DRIFT: recorded build 0.31.1rc1.dev260+ga98247ab4
# … live build 0.33.0rc1.dev1148+g8f2ba935a` with RC=1 the whole time, because nothing
# ran it: no job in `workers/`, nothing in `config.yaml`, no rung of any gate — and
# `architecture/harness.md` P6(b) described the script as "the detector that turns that
# re-run into something that happens", which is the sentence that let the class stay
# closed. This is the caller that sentence was promising.
#
# It goes here rather than into a cron because everything this needed is already in this
# module: a scheduler loop that runs whether or not a task is due, a watermark store for
# "when did I last ask" and "when did I last tell a person", and `_alert`, the one route
# that reaches a human on this box. The detector's own exit-code contract stays its own:
# `workers.maintenance.engine_build_verdict` runs it as a subprocess and reads the
# verdict word off its line, so this file holds no second definition of what DRIFT means
# and cannot drift from it.
#
# What an engine rebuild actually costs a reader: `harness.finalizer` and
# `harness.max_turns_wrapup` (`models: [primary]`) rest on `tool_choice: "none"`
# rendering the same prompt as `"auto"`. That is per-build. On a DRIFT the right action
# is to re-run `eval/tool_choice_none_probe.py` and re-record the build beside the
# result — which is a decision about the engine and its measurement, so the alarm asks
# for it rather than silently re-recording it. An UNKNOWN — the engine will not name its
# build — is recorded and NOT alerted: on this box the watchdog runs while the engine is
# restarting for entirely ordinary reasons, and a wake-up that fires during every
# restart is a wake-up that gets ignored during the one it is for.

#: How often to ask. The thing watched moves once per engine rebuild — weeks apart on
#: this box — so this is a backstop for a rebuild that went by without anyone
#: re-recording the build, not a poll of anything live. Six hours is the interval the
#: unparseable-task scan above uses, chosen so a second slow arm does not double the
#: worst-case work in one tick.
_ENGINE_BUILD_SCAN_SECONDS = 6 * 3600

#: When this process last ran the detector, and when a DRIFT last reached a person. The
#: alert interval is a day: the condition persists until someone re-measures, and a
#: person reading the same DRIFT every six hours stops reading it.
#:
#: Two keys with two different readers, on purpose. The alert key goes through
#: `_last_alert_instant`/`_record_alert_instant`, which is the pair that reads a
#: cooldown as a fact about the fleet rather than this process (#2662). The scan stamp is
#: read and written straight through `wm_get`/`wm_set` instead: both helpers word their
#: failure logs and their docstrings as alert cooldowns ("%s stall alarm: the persisted
#: alert instant…"), so routing a "when did we last run the check" stamp through them
#: makes the log claim a cooldown read that is not one, and a cadence that silently
#: inherits an alert's log line is how an interval looks like an alarm to the next reader.
_ENGINE_BUILD_SCAN_KEY = "engine_build_scanned_at"
_ENGINE_BUILD_ALERT_KEY = "engine_build_drift_alerted_at"
_ENGINE_BUILD_ALERT_INTERVAL_SECONDS = 24 * 3600

#: The detector's last reading, kept beside the other two so a Mission Control row can
#: show the build verdict without running anything (#3891).
_ENGINE_BUILD_STATE_KEY = "engine_build"

#: The detector's line from the DRIFT that is currently outstanding, written with the alert
#: stamp and deleted with it (#5350). Its only job is to survive an intervening UNKNOWN:
#: `_ENGINE_BUILD_STATE_KEY` is overwritten by every reading, including the "the engine would
#: not name its build" one that a restart produces, and a rollback is usually taken DURING a
#: restart. Without this row the PASS that finally arrives would have no recorded pair to
#: compare against and every honest resolution would have to read CANNOT TELL — which is the
#: mode that names no build and credits nothing, on the one transition where the item needs
#: both. It is written only while an alarm is outstanding, so its absence is not a lost
#: reading: it means nothing is outstanding, which is what the retraction below concludes.
_ENGINE_BUILD_ALARM_LINE_KEY = "engine_build_drift_line"

#: Its own watermark SOURCE, not `NAME`. The stall alarms keep their alert instants
#: under `NAME` and `tests/test_fleet_watchdog.py` reads that source back to prove an
#: instant is durable queue state — a scan stamp that merely happens to parse as an
#: instant is a second row there and a false alarm of a different kind. So the arm's
#: rows live under their own source, read and written directly.
_ENGINE_BUILD_WM_SOURCE = "fleet-watchdog-engine-build"


def _eb_wm_get(queue: WorkQueue, key: str):
    """The arm's own watermark read; an unreadable store reads as "never happened".

    Returning None on failure is the loud side for both callers: a cadence that cannot be
    read runs the check again, and an alert cooldown that cannot be read re-posts an alarm
    that is still true. Neither can silently stop checking.
    """
    try:
        return queue.wm_get(_ENGINE_BUILD_WM_SOURCE, key)
    except Exception:
        logger.exception("engine-build check: watermark %s unreadable", key)
        return None


def _eb_wm_set(queue: WorkQueue, key: str, value: str) -> None:
    try:
        queue.wm_set(_ENGINE_BUILD_WM_SOURCE, key, value)
    except Exception:
        logger.exception("engine-build check: watermark %s not persisted", key)


def _eb_wm_delete(queue: WorkQueue, key: str) -> None:
    """Drop one of the arm's rows; a row that will not go is logged, not fatal.

    One caller: the drift cooldown after a retraction (#5350). Failing here leaves a
    returning drift muted for the rest of the old window, which is the same miss the
    cooldown already carries — it does not stop the check or hide a reading.
    """
    try:
        queue.wm_delete(_ENGINE_BUILD_WM_SOURCE, key)
    except Exception:
        logger.exception("engine-build check: watermark %s not cleared", key)


def _engine_build_message(reading: dict) -> str:
    """The alarm, with the detector's own line in it verbatim.

    Not re-worded: the line names both builds — the one `finalizer.py`'s docstring
    records and the one `/version` answers — and the re-record route, which is the whole
    action. Paraphrasing it here would drop one of the two builds, and a drift alarm that
    names only the live build cannot be acted on without a second command.
    """
    return (
        "Engine build drift: the build the primary serves no longer matches the build "
        "the `tool_choice: \"none\"` property was measured on, so the max-turns wrap-up "
        "and the finalizer are resting on a measurement of an engine that is not "
        "answering.\n\n"
        f"{reading.get('line') or '(the detector printed nothing)'}\n\n"
        "Re-run `eval/tool_choice_none_probe.py` and record the build beside the result: "
        "`Re-verified <date> on <build>` in `app/harness/finalizer.py`, whose docstring "
        "is the record this check reads."
    )


# ── #5350: retracting the DRIFT alarm when the build stops drifting ──────────────
#
# The alarm above reaches a person as a line in that day's daily note (`_alert` →
# `app.discord_notify.discord_alert`, which on this box falls through to
# `app.autonomy.append_daily_alert_line`). Until #5350 nothing answered it: a DRIFT whose
# next reading was PASS stored the PASS in the `engine_build` watermark and left the alarm
# standing. Measured on 2026-12-20 — `~/obsidian/memory/2026-12-20.md:53` still carried the
# DRIFT line after the 20:02 restart put the recorded build back on the socket 44 minutes
# before the watchdog itself recorded `{"verdict": "PASS"}`, and the item that alarm had
# spawned was still asking for a re-measurement of a build this box no longer served. The
# gap in this file was one line: `if reading.get("verdict") != "DRIFT": return reading`,
# and `_alert` was the only route to a human.
#
# Why the writer is this arm and not `scripts/maintenance/guardian_note_sweep`. The sweep's
# block model is keyed by TITLE inside `GUARDIAN_TITLE` sections and every refuter is bound
# to a title with a re-readable witness; this alarm has no title of its own —
# `append_daily_alert_line` drops a bare `- HH:MM %Z — …` bullet at end of file, which on
# 2026-12-20 landed inside the span of an unrelated dispatch-hold heading — so a title-keyed
# refuter would either never match or date that block off an engine reading. And
# `notify.DAILY_CLEARED_PREFIX` is the honest marker here for the reason the sweep's own
# header gives: `dated:` is a refutation inferred from a later read, `cleared:` is a
# recovery somebody watched. This arm is the only component holding both readings — the
# stored DRIFT row and this PASS row — so it is the only one that may claim the second word.

#: The two sentences `engine_build_drift.verdict()` prints, and the only place a
#: resolution's mode can be read from. `workers.maintenance.engine_build_verdict` hands the
#: arm exactly `{"verdict", "line", "rc", "at"}` — no build fields — so the recorded
#: `(build, measured date)` pair survives in the watermark only as the detector's own
#: wording. Parsing that wording is therefore load-bearing, and
#: `tests/test_engine_build_drift.py::test_the_modes_are_read_from_the_detectors_own_sentences`
#: feeds these patterns the lines `verdict()` really prints rather than a copy of them
#: written here, so a re-wording in the script fails that node instead of quietly turning
#: every resolution into CANNOT TELL.
_EB_RECORDED_DRIFT = re.compile(
    r"recorded build (?P<build>\S+) \(measured (?P<date>\d{4}-\d{2}-\d{2})\)")
#: A PASS names one build, because `verdict()` returns this sentence only when the live
#: build IS the recorded one — so the live build and the date it names ARE the pair.
_EB_RECORDED_PASS = re.compile(
    r"live build (?P<build>\S+) is the build .*?measured on \((?P<date>\d{4}-\d{2}-\d{2})\)")
#: The build the engine was answering when the stored reading was taken. `\S+` is greedy,
#: so the sentence's trailing full stop lands inside the match and comes off below: a build
#: string is full of dots (`0.35.0rc1.dev42+g44693d511`) and a character class that banned
#: them would return `0`.
_EB_LIVE_BUILD = re.compile(r"live build (?P<build>\S+)")

#: The three modes a flip can clear in, as they are printed. Constants, because the reader
#: of the note has to be able to tell which one a line claims and a test has to be able to
#: assert that exactly one of them is in it. A bare "resolved" is the false claim this
#: section exists to refuse: on 2026-12-20 the property cleared because the engine was
#: restarted back onto the OLD build, and `app/harness/finalizer.py` still reads
#: `Re-verified 2026-12-02 on 0.35.0rc1.dev42+g44693d511` — nothing was re-measured.
_EB_MODE_ROLLED_BACK = "ROLLED BACK, not re-measured"
_EB_MODE_RE_MEASURED = "RE-MEASURED"
_EB_MODE_UNKNOWN = "CANNOT TELL"


def _eb_stored_reading(raw: str | None) -> dict | None:
    """The arm's last reading, back out of its watermark row, or None when there is none.

    None covers a first-ever scan, a row that is not JSON and an unreadable store alike.
    With no previous reading there is no transition to report, and the arm does not invent
    a recovery it did not watch.
    """
    import json

    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _engine_build_recorded(line: str | None) -> tuple[str, str] | None:
    """The `(build, measured date)` pair a detector line asserts as recorded, or None.

    None is an answer, not a crash: it means the line is not one of the two sentences
    above, and a caller that cannot read a pair out of both readings says CANNOT TELL
    rather than guessing which mode it is in.
    """
    if not line:
        return None
    for pattern in (_EB_RECORDED_DRIFT, _EB_RECORDED_PASS):
        found = pattern.search(line)
        if found:
            return (found.group("build"), found.group("date"))
    return None


def _engine_build_drifted_build(line: str | None) -> str | None:
    """The build the engine was serving when `line` was printed, or None."""
    if not line:
        return None
    found = _EB_LIVE_BUILD.search(line)
    return found.group("build").rstrip(".,;:") if found else None


def _daily_note_retraction_marker() -> str | None:
    """`notify.DAILY_CLEARED_PREFIX`, read from its one definition, or None.

    `agent-services` is not a package (hyphen in the directory name), so the crossing is
    the one `app/prefix_miss._announce` already makes: put the guardian directory on the
    path and import the module — `notify` itself does `import daily_note` at its top, which
    a bare `spec_from_file_location` of this file could not resolve. Lazy rather than
    module-level for the reason every lazy crossing here gives: this file is imported by
    the pool's watch loop at boot, and a guardian directory that moved must not take the
    fleet watchdog down with it.

    None is returned rather than a literal `"cleared:"` being typed here. A second copy of
    the marker is how a retraction stops matching the alarm it retracts, which is what
    `notify.py`'s own header says the constant is for; a None caller logs and writes
    nothing, which leaves an open alarm standing — the old bug, but loud — instead of
    publishing a seal no reader can find.
    """
    import sys
    from pathlib import Path

    gdir = Path(__file__).resolve().parents[1] / "agent-services" / "guardian"
    if not (gdir / "notify.py").is_file():
        return None
    try:
        if str(gdir) not in sys.path:
            sys.path.insert(0, str(gdir))
        import notify
    except Exception:                                     # noqa: BLE001
        logger.exception("engine-build check: the guardian's retraction marker could "
                         "not be loaded from %s", gdir / "notify.py")
        return None
    return getattr(notify, "DAILY_CLEARED_PREFIX", None) or None


def _engine_build_alarm_outstanding(queue: WorkQueue, previous: dict | None) -> bool:
    """Whether a DRIFT alarm is still standing when this reading came in.

    True two ways, and both are records rather than guesses. The previous reading was a
    DRIFT — the common case, one scan after the page. Or the alert stamp is present with no
    retraction behind it, which covers the DRIFT → UNKNOWN → PASS shape: the UNKNOWN
    overwrote `_ENGINE_BUILD_STATE_KEY` without learning anything about the build (the engine
    was mid-restart, which is also when a rollback is usually taken), and an alarm that was
    paged two scans ago and never answered is still open. What is read is
    `_ENGINE_BUILD_ALARM_LINE_KEY`, written in the same breath as the alert stamp and deleted
    with it, so "the row is there" is a fact about somebody having been paged about this
    drift and not yet being told it ended — not a model of what the note currently says.

    What is NOT outstanding: a box that has only ever passed (no previous reading, or a
    previous PASS, and no alarm row), and a box whose DRIFT was already retracted (the row
    went with the retraction). Both write no all-clear, which is clause 1's negative leg.
    """
    if isinstance(previous, dict) and previous.get("verdict") == "DRIFT":
        return True
    return bool(_eb_wm_get(queue, _ENGINE_BUILD_ALARM_LINE_KEY))


def _engine_build_resolution(marker: str, alarm_line: str | None,
                             reading: dict) -> str:
    """One daily-note line retracting the DRIFT alarm, naming how it cleared.

    One line, one paragraph: `append_daily_alert_line` prefixes `- HH:MM %Z — `, and the
    alarm it answers is a bullet too. The detector's own PASS sentence goes in verbatim, as
    in `_engine_build_message`, because it is the sentence that names the build that
    cleared and re-wording it would drop the build or the measured date.

    `alarm_line` is the alarm's own detector sentence — the one stored when the page went
    out — so the comparison below is between the two readings that actually happened, and
    `None` (a pre-#5350 alarm, or a row that could not be read) lands in CANNOT TELL rather
    than an invented mode.
    """
    was = _engine_build_recorded(alarm_line)
    now_pair = _engine_build_recorded(reading.get("line"))
    drifted = _engine_build_drifted_build(alarm_line)
    line = reading.get("line") or "(the detector printed nothing)"
    head = (f"{marker} engine-build-drift — the DRIFT alarm for this check is resolved. "
            f"{line} ")
    if was and now_pair and was == now_pair:
        # The recorded pair did not move, so it is the SERVING build that moved — back to
        # the one the record already names. `Re-verified` is the same line it was, which is
        # exactly how 2026-12-20 read, and a reader must not take a rollback for a pass.
        return head + (
            f"Mode: {_EB_MODE_ROLLED_BACK} — the engine is serving the build the record "
            f"already named ({now_pair[0]}, measured {now_pair[1]}) again, so nothing was "
            f"re-verified: the property is still unmeasured on the build that drifted"
            f"{f' ({drifted})' if drifted else ''}, and `Re-verified` in "
            "`app/harness/finalizer.py` is unchanged. Do not read this line as a fresh "
            "measurement.")
    if was and now_pair:
        return head + (
            f"Mode: {_EB_MODE_RE_MEASURED} — the record moved from {was[0]} (measured "
            f"{was[1]}) to {now_pair[0]} (measured {now_pair[1]}), so "
            "`eval/tool_choice_none_probe.py` was run against the engine and its build "
            "recorded beside the result.")
    return head + (
        f"Mode: {_EB_MODE_UNKNOWN} — the alarm's own line and this PASS reading do not both "
        "name a parsable recorded build and measurement date, so this line retracts the "
        "alarm and NOTHING else: it does not claim the property was re-measured. Check "
        "`Re-verified` in `app/harness/finalizer.py` before trusting P6(b)'s build "
        "attribution.")


def _retract_engine_build_drift(queue: WorkQueue, previous: dict | None,
                                reading: dict) -> None:
    """Watch the condition stop: retire the alarm's records, then say so in the note.

    The cooldown is spent by the condition, not by the clock. `_ENGINE_BUILD_ALERT_INTERVAL_SECONDS`
    exists because a drift persists until somebody re-measures, so repeating it every six
    hours teaches a reader to skip it; once the drift has gone the same argument does not
    apply to the NEXT drift, and an alarm that returns inside the old window would be
    muted by a cooldown earned against a condition that no longer holds. So both rows go
    whether or not the note accepts the line — the flip is a fact about the engine either
    way, and it is stored in `_ENGINE_BUILD_STATE_KEY` above this call either way.

    The note is appended through `app.autonomy.append_daily_alert_line` directly rather than
    back through `_alert`. Same primitive — `_alert` reaches it one hop away, inside
    `discord_alert._survive_the_dropped_alert` — and the hop is what does not fit: that
    wrapper carries the prefix sentence "Scheduler alert not delivered", which is a claim
    about a scheduler alarm and would print over an all-clear, and it applies the dropped-
    alert backoff, which is a rule about REPEATING an alarm and has nothing to say about
    whether a recovery may be written. Committing the vault stays that route's job and
    nobody's here: the alarm line this retracts was committed by the same wrapper that wrote
    it, and the vault has its own committers. The write is synchronous for the reason the
    alarm's is — the fleet-watch loop already appends to this file from inside itself, and
    one bullet of a ~6 KB note is not a second shape.
    """
    # The alarm's line is read before its rows are retired: it is the only record of what the
    # engine was answering when the page went out, and once both rows are gone the mode can
    # only be guessed.
    alarm_line = _eb_wm_get(queue, _ENGINE_BUILD_ALARM_LINE_KEY) or (
        previous.get("line") if isinstance(previous, dict) else None)
    _eb_wm_delete(queue, _ENGINE_BUILD_ALARM_LINE_KEY)
    _eb_wm_delete(queue, _ENGINE_BUILD_ALERT_KEY)
    marker = _daily_note_retraction_marker()
    if marker is None:
        logger.error("engine-build DRIFT resolved to PASS (%s) but no retraction marker is "
                     "loadable, so the alarm line in the daily note stays unretracted — "
                     "re-run scripts/maintenance/engine_build_drift.py to confirm",
                     reading.get("line"))
        return
    body = _engine_build_resolution(marker, alarm_line, reading)
    try:
        from app.autonomy import append_daily_alert_line
        landed = append_daily_alert_line(body)
    except Exception:                                     # noqa: BLE001
        logger.exception("engine-build retraction raised writing to the daily note: %s",
                         body)
        return
    if not landed:
        logger.error("engine-build retraction line was NOT confirmed in today's daily "
                     "note, so the DRIFT alarm above still reads as open: %s", body)


async def _check_engine_build(queue: WorkQueue, *, now=None, runner=None,
                              base_url: str | None = None) -> dict | None:
    """Run the engine-build detector on its cadence; alert a person on a DRIFT.

    Returns the reading when the detector was actually run this call, None when the
    cadence said not yet — the shape the unparseable-task scan above uses, so a caller
    inside the loop can tell "nothing to do" from "nothing found".

    A DRIFT whose NEXT reading is PASS is also retracted, once (#5350): the transition is
    read off the rows that existed before this call overwrote them, so it is durable rather
    than per-process — a restart re-announces nothing. A reading that is not PASS (UNKNOWN
    while the engine restarts, or a run that could not happen) never retracts anything,
    because it does not know whether the build matches; it does not retire the alarm either,
    so the resolution is still owed to the next PASS whenever the engine answers.
    """
    import json

    from app import autonomy
    from workers import maintenance

    now = now or autonomy._utcnow()
    # Read directly rather than through `_last_alert_instant`, for the reason on the
    # key above. An unreadable or absent stamp counts as "never run", which is the side
    # that runs the check rather than the side that never does.
    last = _parse_iso_safe(_eb_wm_get(queue, _ENGINE_BUILD_SCAN_KEY))
    if last is not None and (now - last).total_seconds() < _ENGINE_BUILD_SCAN_SECONDS:
        return None

    loop = asyncio.get_event_loop()
    argv = maintenance.engine_build_argv(base_url=base_url)
    reading = await loop.run_in_executor(
        None, lambda: maintenance.engine_build_verdict(argv, runner=runner))
    # The reading before this one is read HERE, two lines before the stamp overwrites it,
    # because the transition this call may report is a fact about the row that existed when
    # the detector ran. Derived from the row written below it would be a claim about nothing.
    previous = _eb_stored_reading(_eb_wm_get(queue, _ENGINE_BUILD_STATE_KEY))
    # Stamp and reading are written before any alert goes out and whether or not one
    # does: the scan stamp is what makes the next tick wait six hours, and a reading
    # that reached no person is still the last thing the detector said (#2662's
    # ordering, same reason as the stall arm). The same ordering is what lets the
    # retraction below claim the machine-readable verdict is stored before the note is
    # touched (#5350 clause 3).
    _eb_wm_set(queue, _ENGINE_BUILD_SCAN_KEY, now.isoformat())
    _eb_wm_set(queue, _ENGINE_BUILD_STATE_KEY, json.dumps(reading, default=str))

    if reading.get("verdict") != "DRIFT":
        if (reading.get("verdict") == "PASS"
                and _engine_build_alarm_outstanding(queue, previous)):
            _retract_engine_build_drift(queue, previous, reading)
        return reading
    raw_drifted = _eb_wm_get(queue, _ENGINE_BUILD_ALERT_KEY)
    drifted = _parse_iso_safe(raw_drifted) if raw_drifted else None
    if drifted is not None and (
            (now - drifted).total_seconds() < _ENGINE_BUILD_ALERT_INTERVAL_SECONDS):
        return reading
    # Record first, dispatch second (#1704): a send that fails must still spend the
    # cooldown rather than hand the next process a fresh window. The alarm's line goes with
    # the stamp for the same reason and is retired with it (#5350): together they are "a
    # person has been paged about this drift and has not been told it ended", which is what
    # the retraction below consumes, and a re-measurement on the drifted build must still be
    # nameable two scans and one restart later.
    _eb_wm_set(queue, _ENGINE_BUILD_ALARM_LINE_KEY, str(reading.get("line") or ""))
    _eb_wm_set(queue, _ENGINE_BUILD_ALERT_KEY, now.isoformat())
    await _alert(_engine_build_message(reading))
    return reading


# ── #4273: the scheduled reader of the research registry's missing-artifact count ──
#
# `ResearchStore.stats()` has reported `missing_artifacts` ({count, paths}) since #3190's
# read-side half: a `written` row whose note was deleted or moved after `finish` is
# counted there, and nowhere else. Its only readers were the chat tool `research_stats`
# and the CLI, so 11 lost notes sat in the payload until an architecture review happened
# to run `python -m app.research_store stats`; the nightly queue generator (task #65)
# is handed the payload and named the figure in prose on 4 of 27 runs. This arm is the
# deterministic reader: no model, no free worker slot needed, on the same seat as the
# other alarms.
#
# `stats()` has produced a second absence arm since #4272 and this seat has read it since
# #4971: `undurable_notes` ({count, ids}) names a settle whose `_snapshot_note` refused to
# copy the note into the snapshot store. That refusal never raises and never logs
# (`app/research_store.py:640-665` returns `(False, error)` into the row's `extra`), so
# before this arm had a reader the only trace of a failed copy was a payload field nothing
# opened — and the thing it costs is the copy, not the note: with no snapshot the vault's
# working tree is the ONLY copy, which is the store whose loss cost eleven notes (#4388)
# and three more (#4860), recoverable only from `~/lloyd-data/research-note-snapshots`.
# The two arms stay separate because they are findings about different things —
# `missing_artifacts` is about the vault, `undurable_notes` about this store — but they are
# watched by one rule and one record.
#
# The rule is a delta against the previous run, not an absolute floor, and since #4743
# the delta that fires is a path newly naming nothing — NOT a count that rose, and since
# #4971 the same holds of an id. The count hides the case that matters:
# `research_store recover` (#4723) makes a restore routine,
# so one note put back and another lost inside one 6 h window leaves `count` exactly
# level while the path set changes, and only the new path says a note went missing. The
# payload still names paths without the status of the row behind each one, so a reader
# cannot tell a lost `written` note from one of the legacy `archived` corpus rows that
# also names a note — which is why the alarm says "notes missing from disk" and not
# "written notes lost", and why the alarm body has to name the direction the two counts
# actually moved rather than assume a rise (#4743 clause 3). The record is rewritten on
# EVERY run — a fall or a tie included — so the next run compares against this one and a
# note restored by hand does not leave a stale high-water mark behind.

#: Six hours, the engine-build arm's cadence: the thing watched moves when a note is
#: deleted, and the clause bound is a day.
_RESEARCH_ARTIFACT_SCAN_SECONDS = 6 * 3600

#: Its own watermark source, for the reason `_ENGINE_BUILD_WM_SOURCE` gives.
_RESEARCH_ARTIFACT_WM_SOURCE = "fleet-watchdog-research-artifacts"
_RESEARCH_ARTIFACT_SCAN_KEY = "scanned_at"
# ONE record carrying BOTH arms, under the key that predates the widening. Renaming it
# would throw away the record `eac75fb2` wrote and is on `workers.db` right now, which is
# this arm's only baseline — #4971 clause 5 asks that the pre-widening value be READ as the
# baseline, not discarded for want of a better label — so the name is what it is and the
# VALUE is what grew: `missing_artifacts` at the top level exactly as it already lived
# there, `undurable_notes` nested under the same name `stats()` gives it.
_RESEARCH_ARTIFACT_RECORD_KEY = "missing_artifacts"

#: What an absence arm reads as when the payload does not name it. `stats()` always names
#: both (#3085), but a watermark record written before #4971 names only the first and an
#: injected reader may be older still, so both are read with `.get` and never indexed: a
#: `KeyError` here is swallowed two frames out by a handler that logs "the previous record
#: is unreadable" and returns None, which reports a shape bug to the next reader as a
#: registry outage (#4971 clause 5).
_EMPTY_UNDURABLE = {"count": 0, "ids": []}


def _undurable_arm(payload: dict) -> dict:
    """The `undurable_notes` arm of a payload — `stats()`'s, a reader's, or a watermark
    record's — normalised to `{count, ids}`.
    """
    arm = payload.get("undurable_notes") or _EMPTY_UNDURABLE
    return {"count": int(arm.get("count") or 0), "ids": list(arm.get("ids") or [])}


def _research_missing_artifacts() -> dict:
    """Both absence arms the registry produces, through `app.research_store` and nothing else.

    `missing_artifacts` is the top-level `{count, paths}` — the shape the watermark record
    has always kept it in — and `undurable_notes` rides beside it as `{count, ids}`, the
    rows whose snapshot copy refused to land. That refusal never raises and never logs, so
    this field being read is the only way anyone learns; a row here has NO second copy,
    which is why its alarm cannot offer a restore.

    `app.research_store` is the one module that opens `research.db`
    (`architecture/research-pipeline.md` §2); reading the file here would be a second
    opener with its own idea of which rows count. A store that cannot be read raises,
    and the caller records nothing for that run rather than a zero.
    """
    from app import research_store

    stats = research_store.store().stats()
    missing = stats["missing_artifacts"]
    return {"count": int(missing["count"]), "paths": list(missing["paths"]),
            "undurable_notes": _undurable_arm(stats)}


#: The restore route, offered for a missing note and for nothing else: `recover` reads the
#: snapshot directory (#4723), so a row that never got a snapshot has nothing for it to
#: open — advertising it for an undurable id sends a reader to a file that was never
#: written (#4971 clause 4).
#:
#: The last two sentences are the addressee (#5197). The command above was landed as an
#: acceptance clause of #4723 because a person reading an alarm needs it, and on
#: 2026-12-13 an unattended lane read the same sentence, deliberated in its transcript
#: about whether it was allowed, and ran it three times. Printing a command addresses it
#: to whoever reads the alert, so the alert now says who that is — and the command it
#: prints refuses a caller whose session class is unattended, so the sentence and the
#: behaviour agree.
_RESEARCH_RESTORE_HINT = (
    "Each is a topic row whose `artifact_path` no longer "
    "exists (`python -m app.research_store stats` lists them all). To put one back "
    "from the copy taken when its row settled, run `python -m app.research_store "
    "recover <artifact_path>` — it refuses when the note is on disk again and says "
    "so when no copy was ever taken, and only in that last case re-settle the "
    "topic. That command is addressed to the person reading this alert and to no "
    "automated lane: putting a note back writes into the vault working tree, which "
    "#4723 and #4860 reserve to a person, and `recover` refuses a caller whose "
    "session class is unattended (#5197). A lane that received this alert reports "
    "the loss; it does not restore.")


def _research_artifact_message(previous: dict, current: dict,
                               new_paths: list[str],
                               new_ids: list | None = None) -> str:
    """The alarm body: one section per arm that moved, each with the route it actually has.

    #4743: the fire condition is a newly-missing path, and a path can be newly missing
    while the count ties (a restore and a loss in the same window) or falls. The old
    body hardcoded "rose from N to M", so the first swap alarm would have read "rose
    from 3 to 2" — a reader triages the magnitude of an alarm before reading its paths,
    and a body that names the wrong direction is worse than the silence it replaced. So
    the verb is chosen by `current` against `previous`, "rose" only when it truly rose,
    and every branch names both counts and the newly-missing paths. Since #4971 that
    sentence is computed from the `missing_artifacts` counts ALONE even when the undurable
    arm is the bigger finding: the two counts count different things, and a body that mixed
    them would report a rise in notes that are all fine.

    The undurable section is therefore kept apart and given no command to run. Its whole
    point is that no copy exists, so what it says instead is that the vault note is the
    only copy — the sentence that tells a reader to go make one durable.
    """
    new_ids = list(new_ids or [])
    prev, cur = int(previous["count"]), int(current["count"])
    sections: list[str] = []
    if new_paths:
        if cur > prev:
            moved = f"notes missing from disk rose from {prev} to {cur} since the last check"
        elif cur == prev:
            moved = (f"the set of notes missing from disk changed with the count level: "
                     f"{cur} missing now, {prev} at the last check — so at least one note "
                     "stopped being missing and at least one newly is")
        else:
            moved = (f"notes missing from disk fell from {prev} to {cur} since the last "
                     f"check, while {len(new_paths)} note(s) that were present then went "
                     "missing inside the window")
        shown = "\n".join(f"- {p}" for p in new_paths)
        sections.append(f"{moved}. Missing now and not at the last check:\n{shown}\n\n"
                        f"{_RESEARCH_RESTORE_HINT}")
    if new_ids:
        ids = ", ".join(f"#{i}" for i in new_ids)
        unsnapshotted = (
            f"{len(new_ids)} settled row(s) have no snapshot copy: topic id {ids}. For "
            "these `_snapshot_note` refused to copy the note when the row settled, and "
            "that refusal raised nothing and logged nothing, so no copy exists to restore "
            "from — the note in the vault working tree is the only copy, and it is the "
            "copy the two lost cohorts of 2026-11 (4388, 4860) did not have. Re-settling "
            "row from the note while it is still on disk is what makes it durable; "
            "`python -m app.research_store stats` re-lists these ids.")
        if not new_paths:
            unsnapshotted += (f" Notes missing from disk: {cur} now, {prev} at the last "
                              "check, none of them newly missing.")
        sections.append(unsnapshotted)
    return "Research registry: " + "\n\n".join(sections)


# ── #5310: a witness that each research arm actually READ, not merely RAN ──────────
#
# Both research arms — `_check_research_artifacts` below and `_check_research_untracked`
# further below — stamped their own cadence BEFORE the read and swallowed the read's
# failure into a `logger.exception` plus `return None`. The optimistic stamp has to stay
# optimistic: it is the retry throttle, and moving it past the read would make the 240 s
# probe re-sample every ~30 s tick while the vault is already raising, which trades a
# silent watch for a second fault. But an optimistic stamp is also the only field that
# looked like liveness, so an arm whose read raised in every window kept advancing its
# stamp in every window and named none of them, and nothing outside this module read those
# two watermark sources at all.
#
# The cost is not the missing log line — no alarm on this box turns an ERROR line into a
# notification. It is that the payload these arms watch is the ambiguous kind:
# `python -m app.research_store stats` answers `missing_artifacts: {count: 0}` and
# `undurable_notes: {count: 0}` (measured 2026-12-18), and a zero that was measured and a
# zero that never was are the same bytes to every later reader. A staleness reader could
# not be written against the optimistic stamp either: aging `scanned_at` past twice the
# cadence fires on a healthy watch that stamped a second ago and stays silent for the arm
# that has raised out of `ResearchStore.stats()` for a month.
#
# The shape is `workers/dispatch_watch.py`'s, which has held this problem since #3061: two
# stamps, `ATTEMPT_WM_KEY` and `OK_WM_KEY`, the clean one written only by
# `_last_enqueue_check` after a pool call that came back, aged in `status()` against the
# source's own `interval_s`, and `verdict()` consulting the attempt stamp for one purpose
# only — to tell a fault from a downtime. Per arm rather than one process heartbeat,
# because "the seat is dead" and "the seat runs and the read fails" are indistinguishable
# to a heartbeat and need opposite responses. `_check_engine_build` is the in-seat
# precedent for the other half: it records its UNKNOWN verdict rather than recording
# nothing (`_ENGINE_BUILD_STATE_KEY`).
#
# What this still does NOT cover, stated so the next reader does not have to re-derive it:
# an arm that has never completed a read has no clean stamp to age, so it reads
# `unmeasured` and stays silent. That is the conservative side — no alarm without a
# measured last good read to measure FROM — and it is recorded as a finding on #5310
# alongside the sibling gap that a dead `_watch_fleet` seat has no witness at all.

#: The witness keys: the arm's last completed read, its last failed one, and the blind
#: alarm's cooldown. One set per arm, under that arm's OWN watermark source, for the
#: reason `_ENGINE_BUILD_WM_SOURCE` gives. NEW keys on purpose:
#: `_RESEARCH_ARTIFACT_RECORD_KEY` is the baseline the next window diffs itself against,
#: and writing a witness over it would corrupt the very record #4743 and #4971 built the
#: loss alarm on (and `tests/test_research_artifact_watch.py` pins that a failed read
#: leaves it alone).
_RESEARCH_CLEAN_READ_KEY = "last_read_ok_at"
_RESEARCH_FAILED_READ_KEY = "last_read_failed_at"
_RESEARCH_BLIND_ALERT_KEY = "blind_alerted_at"

#: A clean stamp older than this many of the arm's OWN cadences, with its attempt stamp
#: younger than the same multiple, is the arm failing while it runs. Two, not
#: `dispatch_watch.STALL_FACTOR`'s three, because two is the bound the item states — and
#: it is the arm's own clock either way: 12 h to the registry arm, 8 min to the probe,
#: which is the only way one constant can be right on both.
_RESEARCH_BLIND_FACTOR = 2.0

#: How often a still-blind arm re-posts. The condition persists until someone fixes the
#: read, and a 240 s beat that posted every beat would post 216 times a day; an alarm that
#: gets skipped is worse than a late one. Same 24 h the engine-build drift alarm uses
#: (`_ENGINE_BUILD_ALERT_INTERVAL_SECONDS`).
_RESEARCH_BLIND_ALERT_INTERVAL_SECONDS = 24 * 3600

#: The two lines the arms log on a failed read, hoisted to constants because the alarm
#: names them: a reader who is told which line to grep must be given the line the code
#: actually writes, not a paraphrase of it that outlives the code by a rename.
_RESEARCH_ARTIFACT_FAIL_LOG = "research-artifact watch: the registry could not be read"
_RESEARCH_UNTRACKED_FAIL_LOG = "research-untracked probe: the vault could not be sampled"

#: The per-arm action, in the one paragraph of the alarm that differs between them.
_RESEARCH_ARTIFACT_BLIND_ACTION = (
    "Run `python -m app.research_store stats` by hand and read what it raises: the "
    "registry is the fault, and until it is not, neither note-loss alarm can work.")
_RESEARCH_UNTRACKED_BLIND_ACTION = (
    "The read is `git` against the vault plus a `supervisorctl status`; a working tree "
    "that will not be listed or a supervisor that will not answer stops the bracket this "
    "probe exists to write, so check the vault itself before anything else.")


def _rw_stamp_get(queue: WorkQueue, source: str, key: str):
    """One witness stamp as an instant: None if absent, unreadable or unparseable.

    Loud about the read failure, like `_eb_wm_get`. The two callers read that None
    differently and both readings are the side that cannot lose an alarm quietly: the blind
    verdict treats it as "cannot judge" and says nothing, the alert cooldown treats it as
    "never posted" and re-posts an alarm that is still true. Neither invents an instant.
    """
    try:
        return _parse_iso_safe(queue.wm_get(source, key))
    except Exception:
        logger.exception("research watch: watermark %s unreadable under %s", key, source)
        return None


def _rw_stamp_set(queue: WorkQueue, source: str, key: str, value: str) -> None:
    """Write one witness stamp; an unpersisted stamp is logged and the alarm still goes."""
    try:
        queue.wm_set(source, key, value)
    except Exception:
        logger.exception("research watch: watermark %s not persisted under %s",
                         key, source)


def _cadence_words(seconds: float) -> str:
    """A cadence in the unit its arm is spoken in: `6 h`, `4 min`, else the raw seconds."""
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)} h"
    if seconds % 60 == 0:
        return f"{int(seconds // 60)} min"
    return f"{int(seconds)} s"


def _age_words(seconds: float) -> str:
    """An age as hours and minutes, floored — the same reading for both arms' clocks."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def _research_blind_message(*, arm: str, source: str, cadence_seconds: float,
                            fail_log: str, clean, now, unread: int, action: str) -> str:
    """The blind-watch alarm: which arm stopped, when it last worked, and where the cause is.

    Ordered for the only reader this box has. `discord.home_channel` is null with an empty
    token by Alan's standing ruling, so an alert reaches a person solely as
    `message[:1000]` of a daily-note line in `_survive_the_dropped_alert`, which is why the
    arm's name, its last completed read, the window count and the exact log line to grep sit
    above that cut while the watermark keys — for whoever is already in the database — sit
    below it. `tests/test_research_artifact_watch.py` asserts on the slice, not the whole
    string, for the same reason #5250 does.

    The window count is DERIVED, not counted: `unread` is the elapsed span divided by the
    arm's cadence, so the sentence is "at least N windows with no completed read" — true by
    construction, since no read completed after `clean` — and not "N failed reads", which
    two stamps cannot establish. No counter key is added to make the stronger claim
    exact because the two stamps the verdict already reads are what makes it cheap.

    No restore command is printed, unlike the two loss alarms around it: this is not a note
    that is gone, it is the watch that would have said so, and `research_store recover` is
    both the wrong route and — since #5197 — one that refuses the unattended reader who may
    well be the one holding this text.
    """
    return (
        f"Research watch blind: `{arm}` has not completed a read since "
        f"{clean.isoformat()} — {_age_words((now - clean).total_seconds())} — so at "
        f"least {unread} of its own {_cadence_words(cadence_seconds)} windows have gone "
        "by with no completed read.\n\n"
        "Every alarm this arm exists to post has produced nothing across that span, and "
        "what it watches still prints the two zeros that read as good news: an unread "
        "store and a clean one are the same bytes, so the watch is the thing to fix "
        f"rather than the payload. {action} The cause is not lost — the seat logs "
        f"`{fail_log}` with the traceback on every window it fails.\n\n"
        f"The witness is durable queue state under source `{source}`: "
        f"`{_RESEARCH_CLEAN_READ_KEY}` is the last completed read, "
        f"`{_RESEARCH_FAILED_READ_KEY}` the last failed one, and "
        f"`{_RESEARCH_BLIND_ALERT_KEY}` this alarm's own 24 h cooldown. The cadence stamp "
        "is still written before the read, on purpose: it is the retry throttle, and a "
        "watch that re-reads every tick while its store is raising is a second fault "
        "rather than a witness.")


async def _research_arm_witness(queue: WorkQueue, *, arm: str, source: str,
                                attempt_key: str, cadence_seconds: float,
                                fail_log: str, action: str, now) -> dict:
    """Judge one research arm from its two stamps, and post if it has gone blind.

    Called by each arm AFTER its cadence gate and BEFORE it stamps this window's attempt,
    which is the ordering that makes the two verdicts mean what they say: at that moment
    the attempt stamp still holds the PREVIOUS window's ask, so a seat that is running
    shows one cadence of age and a seat that was down for three days shows three days of
    it. Stamping first would make every arm look as though it had just been asked, and a
    restart would read as a blind watch — the false positive this item's fourth clause
    exists to forbid, and the reason `dispatch_watch.verdict` is documented the same way.

    Four verdicts, every one returned by some path. `ok`: the clean stamp is inside twice
    the cadence. `blind`: it is past, the attempt stamp is not, and the arm is asking
    without getting an answer — the alarm. `downtime`: both are past, so nothing was asked
    and there is nothing to report. `unmeasured`: a stamp is missing or will not parse, and
    "cannot judge" is never written as either a clean bill or a fault.

    The cooldown instant is recorded BEFORE the alert is dispatched (#1704's ordering, via
    `_record_alert_instant`): a post that reached no person still spends the cooldown
    rather than handing the next process a fresh window.
    """
    clean = _rw_stamp_get(queue, source, _RESEARCH_CLEAN_READ_KEY)
    attempt = _rw_stamp_get(queue, source, attempt_key)
    window = cadence_seconds * _RESEARCH_BLIND_FACTOR
    base: dict = {"arm": arm, "clean_read_at": clean.isoformat() if clean else None,
                  "alerted": False}
    if clean is None or attempt is None:
        return {**base, "verdict": "unmeasured", "unread_windows": None}

    clean_age = (now - clean).total_seconds()
    attempt_age = (now - attempt).total_seconds()
    if clean_age < window:
        return {**base, "verdict": "ok", "unread_windows": None}
    if attempt_age >= window:
        # Nothing has asked either, so the missing clean return is not a fault at all.
        return {**base, "verdict": "downtime", "unread_windows": None}

    unread = int(clean_age // cadence_seconds)
    last_alert = _rw_stamp_get(queue, source, _RESEARCH_BLIND_ALERT_KEY)
    if (last_alert is not None
            and (now - last_alert).total_seconds()
            < _RESEARCH_BLIND_ALERT_INTERVAL_SECONDS):
        return {**base, "verdict": "blind", "unread_windows": unread, "suppressed": True}

    _rw_stamp_set(queue, source, _RESEARCH_BLIND_ALERT_KEY, now.isoformat())
    await _alert(_research_blind_message(
        arm=arm, source=source, cadence_seconds=cadence_seconds, fail_log=fail_log,
        clean=clean, now=now, unread=unread, action=action))
    return {**base, "verdict": "blind", "unread_windows": unread, "alerted": True}


async def _check_research_artifacts(queue: WorkQueue, *, now=None,
                                    reader=None) -> dict | None:
    """Read both absence arms on their cadence; alert when either gained something new.

    The trigger is `new_paths` or `new_ids` being non-empty — a path missing now, or a row
    with no snapshot copy, that the last record did not name — whatever either count did on
    the way there (#4743's rule, applied to the second arm by #4971). One rule over both
    arms, not two gates: an unchanged or shrinking set of paths AND ids is silence. Returns
    `{"previous", "current", "new_paths", "new_ids", "alerted"}` when the check ran, None
    when the cadence said not yet or the registry could not be read. The first run has no
    baseline: it records what it saw and alerts nothing — and since #4971 that rule is
    per arm, so the first run to read an arm the record never named baselines THAT arm
    while still diffing the one it has always held.

    Whatever the read does, the run leaves a witness (#5310): the cadence gate's stamp
    stays optimistic because it is the retry throttle, and beside it a clean-read stamp
    moves only on a read that returned while a read that raised records its own instant.
    That pair is what `_research_arm_witness` judges, so an arm that has been failing for a
    month says so on the daily note instead of printing the same silence as a clean
    registry.
    """
    import json

    from app import autonomy

    now = now or autonomy._utcnow()
    try:
        last = _parse_iso_safe(queue.wm_get(_RESEARCH_ARTIFACT_WM_SOURCE,
                                            _RESEARCH_ARTIFACT_SCAN_KEY))
    except Exception:
        logger.exception("research-artifact watch: scan stamp unreadable")
        last = None
    if last is not None and (now - last).total_seconds() < _RESEARCH_ARTIFACT_SCAN_SECONDS:
        return None
    # Before this window's attempt stamp, for the reason in `_research_arm_witness`: the
    # verdict needs the PREVIOUS ask's age to tell a blind arm from a seat that was down.
    await _research_arm_witness(
        queue, arm="_check_research_artifacts", source=_RESEARCH_ARTIFACT_WM_SOURCE,
        attempt_key=_RESEARCH_ARTIFACT_SCAN_KEY,
        cadence_seconds=_RESEARCH_ARTIFACT_SCAN_SECONDS,
        fail_log=_RESEARCH_ARTIFACT_FAIL_LOG,
        action=_RESEARCH_ARTIFACT_BLIND_ACTION, now=now)
    try:
        queue.wm_set(_RESEARCH_ARTIFACT_WM_SOURCE, _RESEARCH_ARTIFACT_SCAN_KEY,
                     now.isoformat())
    except Exception:
        logger.exception("research-artifact watch: scan stamp not persisted")

    loop = asyncio.get_event_loop()
    try:
        current = await loop.run_in_executor(None, reader or _research_missing_artifacts)
    except Exception:
        logger.exception(_RESEARCH_ARTIFACT_FAIL_LOG)
        # The failed instant, durably, and no record: the last good `missing_artifacts`
        # reading stays the baseline, and the clean-read stamp stays put so its age says how
        # long the arm has been blind (#5310).
        _rw_stamp_set(queue, _RESEARCH_ARTIFACT_WM_SOURCE, _RESEARCH_FAILED_READ_KEY,
                      now.isoformat())
        return None
    _rw_stamp_set(queue, _RESEARCH_ARTIFACT_WM_SOURCE, _RESEARCH_CLEAN_READ_KEY,
                  now.isoformat())

    # Both arms named, whatever this reader returned: the record is what the next window
    # diffs itself against, and an arm the record omits has no previous value at all, so it
    # could never fire on any later run (#4971 clause 1).
    current = {**current, "undurable_notes": _undurable_arm(current)}

    previous = None
    try:
        raw = queue.wm_get(_RESEARCH_ARTIFACT_WM_SOURCE, _RESEARCH_ARTIFACT_RECORD_KEY)
        previous = json.loads(raw) if raw else None
    except Exception:
        logger.exception("research-artifact watch: the previous record is unreadable; "
                         "treating this run as the first")
        previous = None
    # Rewritten every run, before any alert goes out (#2662's ordering): the next run
    # compares against this one whatever this one finds.
    try:
        queue.wm_set(_RESEARCH_ARTIFACT_WM_SOURCE, _RESEARCH_ARTIFACT_RECORD_KEY,
                     json.dumps({**current, "at": now.isoformat()}))
    except Exception:
        logger.exception("research-artifact watch: record not persisted")

    if not isinstance(previous, dict) or "count" not in previous:
        return {"previous": None, "current": current, "new_paths": [], "new_ids": [],
                "alerted": False}
    before = set(previous.get("paths") or [])
    new_paths = [p for p in current["paths"] if p not in before]
    # An arm the record never named has THIS run as its baseline, not an empty list
    # (#4971 clause 5). A record written before the widening carries no ids at all, and the
    # rows the first post-widening read finds may predate this watch by weeks — reporting
    # them as newly unsnapshotted would be an alarm about the past, and an alarm about the
    # past is how a real one gets skipped. Same rule the missing arm already applies to a
    # registry it has never read; absent is not the same as empty.
    if "undurable_notes" in previous:
        before_ids = set(_undurable_arm(previous)["ids"])
        new_ids = [i for i in current["undurable_notes"]["ids"] if i not in before_ids]
    else:
        new_ids = []
    # One condition, not two (#4743, and the same rule over the second arm for #4971): a
    # newly-named path or id is the finding whether the count rose to it, arrived level
    # with a restore, or fell past it. Silence means BOTH lists are empty — a set
    # unchanged, or a fall made only of notes coming back and copies finally landing.
    fire = bool(new_paths or new_ids)
    if fire:
        await _alert(_research_artifact_message(previous, current, new_paths, new_ids))
    return {"previous": {"count": int(previous["count"]),
                         "paths": list(previous.get("paths") or []),
                         "undurable_notes": _undurable_arm(previous)},
            "current": current, "new_paths": new_paths, "new_ids": new_ids,
            "alerted": fire}


# ── #4865: bracketing a research note that is deleted before it is ever committed ─────
#
# The arm above answers "is a registry row's note gone?" and it can only ever answer
# that hours late, because a 6 h scan is what it is. This one answers a question the
# closed items in the family (4255, 4272, 4273, 4388, 4723, 4743, 4749, 4771) were
# never able to ask: WHEN did the file go, and who had a window then? Two cohorts went
# missing that way — eleven notes (#4388) and three more (#4860) — and both left no
# git trace at all: `git log --all --diff-filter=D -- knowledge/research/` is 0 across
# every ref against 35 tracked deletions elsewhere in the vault, because a note that
# never reached a commit has no object for a deletion to name.
#
# So this step does not detect a loss from the registry; it samples the working tree.
# `app.research_untracked_probe` records what git reports as untracked under
# `knowledge/research/`, and a path that was untracked at the previous sample and is
# absent from disk at this one is bracketed by the two sample timestamps and written
# to `~/lloyd-data/research-untracked-probe/losses.jsonl` with its tracked-ness, the
# vault HEAD sampled at each end, and the Obsidian sync client's state at each end.
# The alert is the loud half of that record; the durable half exists so a reader can
# reconstruct the bracket after the alert scrolls away.
#
# Sampling cadence, and no more: this step cannot name a deleter, only the interval a
# deleter's window has to overlap. Whether the first bracket points at the bidirectional
# sync client, a sweep commit, or something else is a ruling that needs a bracket to
# exist first, and it is left owed — as is arm (b) of the item, closing the window by
# committing the note at settle time, which is deliberately not this change.

#: Four minutes, and the bound is the measurement, not a taste: the exposure of a
#: never-committed note — last write to the sweep commit that first tracks it — was
#: measured over the twelve newest notes in `knowledge/research/` at 2 min 50 s to
#: 1 h 34 min. The beat decides how wide a bracket the probe can offer, so anything
#: longer than the shortest window in that range could report a loss and still not
#: locate it; 6 h, the cadence of the arm above, locates nothing at that scale.
_RESEARCH_UNTRACKED_SAMPLE_SECONDS = 240

#: Its own watermark source and key, for the reason `_ENGINE_BUILD_WM_SOURCE` gives.
#: The sampling gate reads ONLY this key: an arm whose beat is nested inside
#: `_RESEARCH_ARTIFACT_SCAN_SECONDS` would inherit the 6 h skip, and a beat that skips
#: is a beat that reports nothing while looking healthy.
_RESEARCH_UNTRACKED_WM_SOURCE = "fleet-watchdog-research-untracked"
_RESEARCH_UNTRACKED_SAMPLE_KEY = "sampled_at"


def _research_untracked_probe() -> dict:
    """One probe beat, synchronously: it is `run_in_executor` material by construction.

    The whole read lives in `app.research_untracked_probe` — git's untracked set, the
    vault HEAD, `git log -- <path>` for tracked-ness, and `supervisorctl status` for the
    sync client — so this file holds no second definition of what "untracked" or
    "never_tracked" means, and no writer ever points at `~/obsidian`.
    """
    from app import research_untracked_probe

    return research_untracked_probe.run_probe()


def _sync_over_bracket(loss: dict) -> str:
    """What the Obsidian sync client's two sampled states say about one bracket.

    The client is named because it is the one live writer on this box that applies a
    remote-side state to the local tree — `agent-services/bin/start-obsidian-sync.sh`
    records that on 2026-09-10 and 2026-09-12 it "turned two local wipes into two cloud
    wipes" — and a never-committed file deleted that way leaves exactly the signature
    under watch: no object, no deletion, no trace. What this function may say is bounded
    by what a pid and a state word can carry: an unchanged RUNNING pid means the client
    was live across the window, which makes it able, not guilty; a changed pid means its
    restart overlaps the window; an unreadable state means the bracket is not attributable
    to it at all. The three are different sentences and the alert has to pick the right
    one, because "was running the whole time" and "restarted inside it" imply opposite
    things about a restart being the trigger.
    """
    before = loss.get("sync_at_bracket_start") or {}
    after = loss.get("sync_at_bracket_end") or {}
    # The record's own name first: the bracket quotes what was sampled, so the alert
    # should say the program the sample asked about even if the constant moves later.
    program = (before.get("program") or after.get("program")
               or _research_untracked_sync_program())
    unknown = [name for name, s in (("first", before), ("second", after))
               if s.get("state") in (None, "UNKNOWN")]
    if unknown:
        which = " and ".join(f"{n} sample" for n in unknown)
        reason = (after if unknown[-1] == "second" else before).get("reason", "no reason given")
        return (f"{program}: its supervisord state could not be read at the {which} "
                f"({reason}), so this bracket cannot be attributed to the sync client.")
    state_a, state_b = before["state"], after["state"]
    pid_a, pid_b = before.get("pid"), after.get("pid")
    if state_a == state_b == "RUNNING" and pid_a == pid_b:
        return (f"{program}: {state_a} as pid {pid_a} at both samples "
                f"(uptime {before.get('uptime')} then, {after.get('uptime')} at the "
                "second), so the client was live across the whole window and able to "
                "apply a remote-side deletion at any point inside it. That is a "
                "candidate with an open window, not a culprit.")
    if pid_a != pid_b:
        return (f"{program}: {state_a} as pid {pid_a} at the first sample and {state_b} "
                f"as pid {pid_b} at the second, so the program changed process across the "
                f"bracket — a restart overlapping the disappearance.")
    return (f"{program}: {state_a} at the first sample and {state_b} at the second, so it "
            "was not running for at least part of this window.")


def _research_untracked_sync_program() -> str:
    """The watched supervisord program's name, read through the probe's own constant."""
    from app import research_untracked_probe

    return research_untracked_probe.OBSIDIAN_SYNC_PROGRAM


def _research_untracked_loss_block(loss: dict) -> str:
    """One note's bracket, in the form an on-call reader can act on."""
    path = loss.get("path") or "(unknown path)"
    start, end = loss.get("bracket_start"), loss.get("bracket_end")
    span = loss.get("bracket_seconds")
    head_a, head_b = loss.get("head_at_bracket_start"), loss.get("head_at_bracket_end")
    if head_a == head_b:
        moved = (f"Vault HEAD was {head_a} at both samples, so no commit landed inside "
                 "the window either.")
    else:
        moved = (f"Vault HEAD was {head_a} at the first sample and {head_b} at the "
                 "second, so a commit did land inside the window.")
    apart = f" {span} s later," if span is not None else " later,"
    return (
        f"- {path}  ({loss.get('absolute_path')})\n"
        f"  Untracked and on disk at the {start} sample; absent from disk at the "
        f"{end} sample,{apart} so the deletion is bracketed to that interval.\n"
        f"  `git log -- {path}` is empty, so the note NEVER REACHED A COMMIT and there "
        f"is no commit anywhere that names its deletion.\n"
        f"  {moved}\n"
        f"  {_sync_over_bracket(loss)}")


def _research_untracked_loss_message(losses: list[dict]) -> str:
    """The alert, one block per note, with the recovery pointer and the limit of claim.

    Two sentences are load-bearing here. The recovery pointer is included because every
    loss of this class has been recoverable and anonymous — the snapshot copy exists, so
    the reader's first act is `research_store recover`, not archaeology — and since #5197
    the pointer carries its addressee with it, because that pointer was read as an
    instruction by an unattended lane on 2026-12-13 and the act it names is reserved to a
    person. And the
    candidate-not-culprit line is included because the alternative is worse than no
    alert: #4723's triage closed by naming a deleter that turned out to be a file which
    never existed in this repo (`scripts/obsidian_sync.py`), and a message that reads as
    a verdict is how a guess becomes the record.

    Where the recovery pointer sits in the message is load-bearing as well, and is why it
    now comes FIRST, above the per-note blocks rather than after them. The only route on
    which a person ever reads this alert is
    `app/discord_notify._survive_the_dropped_alert`, which writes the body to today's
    daily note as `message[:1000]` (`app/discord_notify.py:519`). Measured on the real
    2026-12-12 payload, a one-note fire is 2181 chars with the literal command at offset
    1182 and its addressee at 1377 — both past the fold, so the line a human reads carried
    neither, which is what the three untracked-loss lines in `memory/2026-12-12.md` show.
    The blocks and the `losses.jsonl` pointer stay below it: they are the evidence, and the
    reader can only use it after being told a copy exists and who may run the restore.
    #5250.
    """
    plural = len(losses) > 1
    head = (f"{len(losses)} research notes deleted from the vault with no git trace"
            if plural else
            "Research note deleted from the vault with no git trace")
    # First, on purpose: see the docstring. `app/discord_notify.py` folds the body at
    # 1000 chars, so anything placed after the per-note blocks is not on the page.
    recoverable = (
        "Each is recoverable: the copy taken when its topic settled is in "
        "`~/lloyd-data/research-note-snapshots/`, so run "
        "`python -m app.research_store recover <artifact_path>` for a path listed below "
        "first — it refuses when the note is on disk again and says so when no copy "
        "was ever taken. Restoring it is an act for the person reading this, not for an "
        "automated lane: the write lands in the vault working tree, which #4723 and "
        "#4860 reserve to a person, and `recover` refuses a caller whose session class "
        "is unattended (#5197). A lane that received this alert reports the loss; it "
        "does not restore.")
    body = "\n\n".join(_research_untracked_loss_block(l) for l in losses)
    return (
        f"{head}\n\n{recoverable}\n\n{body}\n\n"
        f"The bracket, both HEAD shas and the sync state at each end are recorded in "
        f"`~/lloyd-data/research-untracked-probe/losses.jsonl`, and the samples either "
        f"side of it in `samples.jsonl` there.\n\n"
        f"This names a candidate's window, not a culprit: anything with a process "
        f"inside the bracket is in the same position, including whatever commits the "
        f"vault. What is new is that there is a bracket to check against at all — "
        f"before this, 0 deletions of `knowledge/research/` had ever appeared in the "
        f"vault's history across two lost cohorts.")


async def _check_research_untracked(queue: WorkQueue, *, now=None,
                                    probe_runner=None) -> dict | None:
    """Sample the vault's untracked research notes; alert when one went missing untracked.

    Its own gate, its own beat, and deliberately no reference to
    `_RESEARCH_ARTIFACT_SCAN_SECONDS`: the 6 h arm above can be mid-skip while this one
    samples, and that is the point of it. Returns the probe's own record with `alerted`
    added when the beat ran, and None when the beat is not due or the vault could not be
    sampled — a beat that cannot read the vault records no zero, exactly like the arm
    above, because a zero written over a failed read is how a watch starts reporting a
    clean vault it never looked at. What it does record on that beat, since #5310, is the
    failed instant itself: the sentence above was always the intent and had no reader, so
    an arm that raised out of the probe in every window advanced its cadence stamp in every
    window and named none of them. A clean-read stamp that only a returned sample advances
    is the reader — `_research_arm_witness` ages it past two of this probe's 4 min beats
    and posts, which is 8 min: this arm's beat is short enough that the alarm can be, too.

    The alert fires only for a `never_tracked` loss. A path with commit history is a
    `git log` question with an answer already in the vault's history, and the registry
    arm above already alerts on it (#4743) — alerting twice on one loss is how an alarm
    teaches its reader to skip it.
    """
    from app import autonomy
    from app.research_untracked_probe import NEVER_TRACKED

    now = now or autonomy._utcnow()
    try:
        last = _parse_iso_safe(queue.wm_get(_RESEARCH_UNTRACKED_WM_SOURCE,
                                            _RESEARCH_UNTRACKED_SAMPLE_KEY))
    except Exception:
        logger.exception("research-untracked probe: sample stamp unreadable")
        last = None
    if (last is not None
            and (now - last).total_seconds() < _RESEARCH_UNTRACKED_SAMPLE_SECONDS):
        return None
    # Before this window's attempt stamp: see `_research_arm_witness`.
    await _research_arm_witness(
        queue, arm="_check_research_untracked", source=_RESEARCH_UNTRACKED_WM_SOURCE,
        attempt_key=_RESEARCH_UNTRACKED_SAMPLE_KEY,
        cadence_seconds=_RESEARCH_UNTRACKED_SAMPLE_SECONDS,
        fail_log=_RESEARCH_UNTRACKED_FAIL_LOG,
        action=_RESEARCH_UNTRACKED_BLIND_ACTION, now=now)
    try:
        queue.wm_set(_RESEARCH_UNTRACKED_WM_SOURCE, _RESEARCH_UNTRACKED_SAMPLE_KEY,
                     now.isoformat())
    except Exception:
        logger.exception("research-untracked probe: sample stamp not persisted")

    loop = asyncio.get_event_loop()
    try:
        sample = await loop.run_in_executor(None, probe_runner
                                            or _research_untracked_probe)
    except Exception:
        logger.exception(_RESEARCH_UNTRACKED_FAIL_LOG)
        # The failed instant, durably; `sampled_at` says a sample was ASKED and this is
        # what says none was taken (#5310).
        _rw_stamp_set(queue, _RESEARCH_UNTRACKED_WM_SOURCE, _RESEARCH_FAILED_READ_KEY,
                      now.isoformat())
        return None
    _rw_stamp_set(queue, _RESEARCH_UNTRACKED_WM_SOURCE, _RESEARCH_CLEAN_READ_KEY,
                  now.isoformat())

    losses = [l for l in (sample.get("losses") or []) if isinstance(l, dict)]
    never_tracked = [l for l in losses if l.get("tracked") == NEVER_TRACKED]
    if never_tracked:
        await _alert(_research_untracked_loss_message(never_tracked))
    return {**sample, "alerted": bool(never_tracked)}
