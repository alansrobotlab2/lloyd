"""Autonomy scheduler contract (app/autonomy.py + workers).

Pins the fixes from the 2026-09-03 fleet audit, which found ~73 GPU-hours a
week burned on failed runs. Each test names the failure mode it prevents.
"""
import asyncio
import ast
import datetime as dt
import inspect
import json
import logging
import os
import re
import sys
import zoneinfo
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import autonomy  # noqa: E402


def _iso(**delta):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**delta)).isoformat()


# `_state["unparseable_scan_at"]` is compared against `autonomy._utcnow()`, and every
# pinned test here replaces that helper with an instant of its own. This value is a
# year ahead of ANY clock a test here can pin, so a tick whose subject is not the parse
# scan never spends its cadence slot, and never posts about, its fixture fleet.
# "The scan ran this very instant" would do the same ONLY while the clock is the real
# one: #939 replaced the one-shot `startup_checked` flag with a real cadence, so
# "skip the scan" became "the scan is not due yet" — which has to hold on a pinned
# clock too, not by the accident that every pin in this file sits at or before the
# wall clock. Far future, so no pin can make it due.
_SCAN_NOT_DUE = dt.datetime.max.replace(tzinfo=dt.timezone.utc) - dt.timedelta(days=365)


def _scan_not_due():
    """A fresh `unparseable_scan_at` for a test that is about something else."""
    return _SCAN_NOT_DUE


import workers.fleet_watchdog as fw  # noqa: E402  (#1682: where the alarms live now)

#: The `_state` keys #1682 moved to `workers/fleet_watchdog.py`. Seeding is routed BY
#: KEY because a seed that lands in the wrong dict does nothing at all: the test still
#: passes, and the alarm it believes it armed is reading the other module.
_SURVEILLANCE_KEYS = frozenset({
    "unparseable_scan_at", "unparseable_alerted",
    "stall_streak", "stall_alerted_at",
    "nextrun_streak", "nextrun_alerted_at",
    # #1661: the log-only slot a parked-only board writes instead of the alert
    # cooldown. Unlisted here it would be seeded onto the DISPATCH dict, where it
    # does nothing and the test below that depends on the slot staying empty passes
    # for the wrong reason — the exact failure this routing exists to prevent.
    "nextrun_parked_logged_at"})


def seed_state(monkeypatch, **over):
    """Arm the streaks, cooldowns and cadence slots a test needs, each in the module
    that has owned it since #1682.

    Every call site used to write one dict onto `scheduled_task._state`, which is why
    the split had to be routed rather than renamed: the surveillance keys moved, the
    outage accounting did not, and a `stall_streak` seeded onto the dispatch dict is a
    test that passes for the wrong reason.
    """
    import workers.sources.scheduled_task as st
    watch = {k: v for k, v in over.items() if k in _SURVEILLANCE_KEYS}
    disp = {k: v for k, v in over.items() if k not in _SURVEILLANCE_KEYS}
    if watch:
        monkeypatch.setattr(fw, "_state", {**fw._state, **watch})
    if disp:
        monkeypatch.setattr(st, "_state", {**st._state, **disp})


async def scheduler_tick(q, src_cfg: dict) -> None:
    """One scheduler loop pass, in the order `WorkerPool._scheduler_loop` runs it.

    #1682 put the alarms on the loop itself (`_watch_fleet`, before the pass), so the
    call a test used to make once — `enqueue_if_due`, which carried both halves — is
    now only the dispatch half. A test that asserts on an ALERT drives this; a test
    that asserts only on what reached the QUEUE still calls `enqueue_if_due` alone,
    which is #1682's clause 2: the dispatch half on its own raises no alarm and runs
    no scan.
    """
    import workers.sources.scheduled_task as st
    await fw.tick(q)
    await st.enqueue_if_due(q, src_cfg)


def capture_alerts(monkeypatch, alerts: list) -> list:
    """Capture every alert posted, whichever module posts it (#1682).

    Both `_alert`s into ONE list on purpose: the tests here count alerts and name the
    task inside them, and an alarm that changed modules must not be able to escape a
    count by posting through its new home. The outage alarm still posts from the
    source, the rearm notices still post from `autonomy`, the stall alarms post from
    the watchdog.
    """
    import workers.sources.scheduled_task as st

    async def _sink(msg):
        alerts.append(msg)

    monkeypatch.setattr(st, "_alert", _sink)
    monkeypatch.setattr(fw, "_alert", _sink)
    return alerts


@pytest.fixture(autouse=True)
def _isolate_live_engine_build(monkeypatch):
    """Keep the scheduler contract tests off the live engine-drift detector.

    `tick()` runs `_check_engine_build` on a fresh queue. That arm reaches the engine,
    so its answer depends on the build recorded on this machine rather than on the
    fixture board a scheduler test is about. A genuine DRIFT therefore adds an alert
    to tests that count only their own alerts. The arm has its own direct contract
    tests; this file's tests exercise the scheduler and stall alarms, so stand the
    arm down here rather than letting live machine state contaminate their counts.
    """
    async def _no_live_engine_build(*_args, **_kwargs):
        return None

    monkeypatch.setattr(fw, "_check_engine_build", _no_live_engine_build)


@pytest.fixture(autouse=True)
def _scheduler_state_restored():
    """Restore `scheduled_task._state`'s CONTENTS around every test in this file.

    The scan cadence lives in a module-level dict, and `monkeypatch` rebinds module
    attributes — it cannot undo a mutation made inside the dict a pre-existing binding
    points at. So a tick that runs the parse scan without patching `_state` writes
    `unparseable_scan_at` onto the real module dict and leaves it there for whichever
    test runs next, making "does this tick re-scan?" a function of test order rather
    than of the state the test asked for. Restoring the contents makes each test's
    cadence state its own (#939). Verified by neutering this fixture's last two lines:
    a later probe file then reads `unparseable_scan_at` as the instant the file's last
    tick ran instead of the module's `None`.

    #1682 moved the surveillance keys — `stall_streak`, `stall_alerted_at`,
    `nextrun_streak`, `nextrun_alerted_at` and the scan's two — into
    `workers/fleet_watchdog._state`, and the outage accounting stayed behind, so
    BOTH dicts are restored now. Leaving the watchdog's out is exactly the
    order-dependence clause 4 is about: a test that armed a stall streak would hand
    it to whichever test ran next, and an alarm that inherits a streak alerts on a
    tick that confirmed nothing — every streak test in this file green, and none of
    them measuring confirmation.
    """
    import workers.sources.scheduled_task as st
    saved = [{k: (set(v) if isinstance(v, set) else v) for k, v in d.items()}
             for d in (st._state, fw._state)]
    yield
    for live, snap in zip((st._state, fw._state), saved):
        live.clear()
        live.update(snap)


@pytest.fixture
def aut(tmp_path, monkeypatch):
    """Isolated task dir + runs dir, with a resolvable skill file."""
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", tmp_path / "autonomy")
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    autonomy.AUTONOMY_DIR.mkdir()
    skill = tmp_path / "SKILL.md"
    skill.write_text("# test skill\nDo the thing.\n")
    monkeypatch.setattr(autonomy, "_SKILL_FOR_TESTS", str(skill), raising=False)
    monkeypatch.setattr("app.prompt_builder.build_system_prompt", lambda **_kw: "sys", raising=False)
    return autonomy


def write_task(aut, task_id, **fm):
    base = {
        "id": task_id, "name": f"task{task_id}", "type": "autonomy",
        "status": "up_next", "frequency": "daily", "priority": "medium",
        "skill_name": aut._SKILL_FOR_TESTS, "timeout_seconds": 2,
        "max_retries": 3, "failure_count": 0,
    }
    base.update(fm)
    base = {k: v for k, v in base.items() if v is not None}
    path = aut.AUTONOMY_DIR / f"{task_id}-task{task_id}.md"
    path.write_text(f"---\n{yaml.dump(base)}---\n\nbody\n\n## Activity Log\n")
    return path


def read_task(aut, task_id):
    return aut._parse_task_file(aut._find_task_file(task_id))


def fake_run_query(events, delay=0.0):
    async def _rq(messages, options):
        for e in events:
            if delay:
                await asyncio.sleep(delay)
            yield e
    return _rq


RESULT = {"type": "result", "stop_reason": "stop",
          "usage": {"input_tokens": 10, "output_tokens": 5}, "num_turns": 1}
TEXT = {"type": "text_delta", "text": "did the thing"}
TOOLCALL = {"type": "tool_call", "id": "c1", "name": "Bash", "input": {}}


# ── Failure backoff (the retry storm) ────────────────────────────────────────

async def test_timeout_records_failure_and_stops_immediate_retry(aut, monkeypatch):
    """A timed-out task used to be due again on the next 60s tick, forever:
    12 consecutive 600s timeouts on #36 in one night."""
    write_task(aut, 1, timeout_seconds=1)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT], delay=5))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "task"
    t = read_task(aut, 1)
    assert t["status"] == "up_next"
    assert int(t["failure_count"]) == 1
    assert t.get("last_attempt")          # attempt recorded
    assert not t.get("last_run")          # but NOT counted as a completion
    assert aut._in_failure_cooldown(t, dt.datetime.now(dt.timezone.utc))
    assert aut._is_task_due(t, [t]) is False
    runs = list((aut.AUTONOMY_RUNS_DIR / "1").glob("run_*.md"))
    assert len(runs) == 1 and "status: failed" in runs[0].read_text()


async def test_cooldown_grows_and_expires(aut):
    """The ladder doubles per consecutive failure up to one declared period.

    #1086 reshaped the numbers: a step is a fraction of the task's own period,
    so an hourly ladder is 900/1800/3600 where it used to be 600/2400/capped-at
    86400. Written against the frequency-blind ladder this test certified a
    term (`max(interval, 21600)`) that no task could reach at max_retries 3.
    """
    write_task(aut, 1, frequency="hourly", failure_count=1)
    t = read_task(aut, 1)
    assert aut._failure_cooldown_seconds(t) == 900
    t["failure_count"] = 2
    assert aut._failure_cooldown_seconds(t) == 1800
    t["failure_count"] = 99  # capped at one declared period (hourly)
    assert aut._failure_cooldown_seconds(t) == 3600

    # An old failure no longer holds the task back. A daily step is 6h, so the
    # gap has to clear that — 3h would now still be inside the cooldown.
    write_task(aut, 2, failure_count=1, last_attempt=_iso(hours=8))
    t2 = read_task(aut, 2)
    assert aut._in_failure_cooldown(t2, dt.datetime.now(dt.timezone.utc)) is False


async def test_success_resets_failure_count_and_sets_both_timestamps(aut, monkeypatch):
    write_task(aut, 1, failure_count=2, last_attempt=_iso(hours=1))
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT, RESULT]))
    result = await aut.run_task(1)

    assert result["success"] is True
    t = read_task(aut, 1)
    assert int(t["failure_count"]) == 0
    assert t["last_run"] == t["last_attempt"]
    assert aut._in_failure_cooldown(t, dt.datetime.now(dt.timezone.utc)) is False


async def test_max_retries_disables_task_and_alerts_once(aut, monkeypatch):
    """Without a terminal state a broken task burns one timeout per cooldown
    forever. #69 did ~130 consecutive timeouts over two days."""
    calls = []

    async def fake_alert(msg, *a, **k):
        calls.append(msg)

    monkeypatch.setattr("app.discord_notify.discord_alert", fake_alert, raising=False)
    write_task(aut, 1, max_retries=2, failure_count=1, timeout_seconds=1)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT], delay=5))

    result = await aut.run_task(1)
    assert result["disabled"] is True
    t = read_task(aut, 1)
    assert t["status"] == "failed"
    assert len(calls) == 1

    # A disabled task is not dispatched, but stays visible for dependency lookups.
    assert aut._is_task_due(t, [t]) is False
    assert 1 in [int(x["id"]) for x in aut._all_runnable_tasks()]


# ── Frequency-aware retry spacing, and the way out of `failed` (#1086) ───────
#
# Two claims held here:
#   * one retry step is a fraction of the task's OWN declared period, so a
#     weekly job's permitted retries do not all land inside one coffee break;
#   * `status: failed` is a resting state with a way out — one declared period
#     after the disable the scheduler returns the task to `up_next` by itself,
#     writes a `next_run`, and logs the rearm, so a bad half hour costs one
#     cycle instead of ending the schedule until a human edits the file.
#
# The pre-change behaviour is re-readable at commit a7bb8744 (`git show
# a7bb8744:app/autonomy.py`): `_failure_cooldown_seconds` returned 600.0 s at
# failure_count 1 for `weekly`, `daily` and `hourly` alike, and
# `_write_run_record` was never handed the failure count, so no record could
# say which attempt it was. Both claims name that commit rather than a corpus
# this file cannot measure.


def _step(aut, frequency, failure_count):
    return aut._failure_cooldown_seconds(
        {"frequency": frequency, "failure_count": failure_count})


async def test_one_queue_tick_rearms_a_retired_task(aut, monkeypatch, tmp_path):
    """Clause 2 across the process boundary the rearm actually lives behind.

    The rearm is only automatic if the queue source's own tick reaches the scan,
    so this calls the tick — `workers.sources.scheduled_task.enqueue_if_due`, the
    function the pool runs every `tick_interval` seconds — over an isolated task
    dir, and reads the answer off the task files on disk. Nothing here greps
    source text, nothing here calls `recover_stuck_tasks` by hand.

    Before #1086 this tick looked at a `failed` task and walked past it: the
    scan it already called handled only `in_progress`, so the retired schedule
    stayed retired until a human edited the file, and both stall alarms skipped
    it (once for the status, once for the `next_run` the disable clears).

    Task 2 is the non-vacuity half: retired, but its own period has not elapsed,
    so a tick that rearmed everything indiscrimately would fail here instead of
    passing on a rule that is really "always rearm".
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(aut, "_notify_alert_channel",
                        lambda title, message: notices.append((title, message)))

    # `recover_stuck_tasks` reads the wall clock, so the ages are relative to
    # now: one daily period plus, versus six hours of a daily period.
    write_task(aut, 1, frequency="daily", status="failed", failure_count=3,
               last_run=_iso(hours=30), last_attempt=_iso(hours=30))
    write_task(aut, 2, frequency="daily", status="failed", failure_count=3,
               last_run=_iso(hours=30), last_attempt=_iso(hours=6))

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    # Both stall streaks are seeded AT the alerting threshold, not below it, so
    # the `alerts == []` assertion below has a firing condition: on this seed a
    # tick that finds any task grossly overdue or the queue starving alerts on
    # its first pass. Seeded at 0 the counter needed five ticks and the
    # assertion could not fail inside one tick at all — the #1086 review called
    # that documenting intent rather than discriminating, and it was right.
    # The seed was checked by mutation, not by reading: with the rearm writing
    # `next_run` one period in the PAST instead of the future, this assertion
    # fails on the real nextrun stall alarm ("#1 (task1) is 24.0h past its
    # next_run"), so it is a live check on the rearm's next_run and not a
    # tautology about an empty list.
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=fw._STALL_ALARM_TICKS,
               nextrun_streak=fw._STALL_NEXTRUN_TICKS,
               stall_alerted_at=None, nextrun_alerted_at=None)
    alerts: list[str] = []

    async def _record_alert(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)

    q = WorkQueue(tmp_path / "rearm-tick.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    t1, t2 = read_task(aut, 1), read_task(aut, 2)
    assert t1["status"] == "up_next", (
        "the tick must return a retired task to the schedule by itself")
    assert int(t1["failure_count"]) == 0
    assert t1.get("next_run"), (
        "a rearm without next_run is invisible to both stall alarms")
    assert t2["status"] == "failed" and int(t2["failure_count"]) == 3, (
        "one declared period of idleness is the whole rule; a task still inside "
        "its own period must stay resting")

    enqueued = {int(i.payload["task_id"]) for i in
                q.list_items(source="scheduled-task", limit=500)
                if i.state == "queued" and i.payload.get("task_id") is not None}
    assert 1 in enqueued, "the rearmed task is dispatchable on the same tick"
    assert 2 not in enqueued

    assert alerts == [], f"the tick that rearms must not also alarm: {alerts}"
    assert any(aut._rearm_alert_id("1-task1") in m for _t, m in notices), (
        "the rearm reaches the alert channel from inside the tick, so a healed "
        "schedule is distinguishable from an edited one")
    text = (aut.AUTONOMY_DIR / "1-task1.md").read_text()
    assert "AUTO-REARMED" in text, "the tick's rearm is in the Activity Log"
    # Clause 3 asks for a DATED line, so the stamp is pinned and not just the
    # words: one line, written in the task's own Activity Log, carrying the ISO
    # instant `_append_activity_log` puts on every entry. A reworded note keeps
    # this passing; an undated or duplicated one does not.
    rearm_lines = [ln for ln in text.splitlines() if "AUTO-REARMED" in ln]
    assert len(rearm_lines) == 1, f"exactly one rearm line: {rearm_lines}"
    assert re.match(r"^- \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z: AUTO-REARMED",
                    rearm_lines[0]), rearm_lines[0]


def test_first_retry_step_is_a_fraction_of_the_declared_period(aut):
    """`frequency` reached the ladder only through a cap that could not bind
    below failure_count 11, so the period was dead code (#607's spacing half)."""
    weekly = _step(aut, "weekly", 1)
    assert 3600 <= weekly <= 21600, weekly
    hourly = _step(aut, "hourly", 1)
    assert hourly < 3600, hourly
    assert weekly > hourly, "the declared period must reach the ladder"

    # A step never exceeds the task's own period (a retry may not outlive the
    # schedule it is retrying) and never falls below the 10-minute floor. The 6h
    # ceiling bounds the FIRST step only: a later step may double past it (a
    # daily task's second is 12h) because capping every step at 6h would stop
    # the ladder doubling for any task with a period of a day or more, which is
    # the property clause 1 asks to keep.
    for frequency, period in (("hourly", 3600.0), ("every-15min", 900.0),
                              ("daily", 86400.0), ("weekly", 604800.0)):
        for n in (1, 2, 3):
            step = _step(aut, frequency, n)
            assert step <= period, (frequency, n, step)
            assert step >= 600.0, (frequency, n, step)
        assert _step(aut, frequency, 1) <= min(period, 21600.0)

    # Still exponential while there is room below the ceiling.
    assert _step(aut, "hourly", 2) == 2 * _step(aut, "hourly", 1)
    assert _step(aut, "hourly", 3) == 2 * _step(aut, "hourly", 2)
    for n in (1, 2, 3, 4):
        assert _step(aut, "weekly", n + 1) >= _step(aut, "weekly", n)

    # A frequency the parser cannot read yields no period, and with no period
    # the ladder keeps the PRE-#1086 shape (10m doubling under a 6h ceiling)
    # rather than inheriting a daily period it was never given: coercing unknown
    # into daily would hand a `6x-daily` task a 6h first retry, longer than its
    # own cadence. Two live spellings land here: `cron: 0 4 * * *` and
    # `6x-daily` (task #24). Widening the parser is a separate change; what this
    # pins is the two properties that must hold whatever the fallback is: the
    # step is bounded and spaced, and a task that just failed is still HELD
    # BACK. `_in_failure_cooldown` has no "no period ⇒ no cooldown" branch, and
    # that is the storm shape #607 killed — so this is asserted through the gate,
    # not just through the scalar.
    cron = {"frequency": "cron: 0 4 * * *", "failure_count": 1}
    assert aut._frequency_interval_seconds(cron) is None
    # No period ⇒ the pre-#1086 ladder (10m doubling under a 6h ceiling), NOT
    # daily's 6h: an unknown period is not the same fact as a daily one, and
    # `6x-daily` (task #24) plus the spaced `every 15 min` both land here.
    assert _step(aut, "cron: 0 4 * * *", 1) == 600.0
    assert _step(aut, "cron: 0 4 * * *", 2) == 1200.0
    assert _step(aut, "cron: 0 4 * * *", 99) == 21600.0
    assert _step(aut, "cron: 0 4 * * *", 1) < _step(aut, "daily", 1)
    assert _step(aut, "6x-daily", 1) == 600.0
    fired = dt.datetime.now(dt.timezone.utc)
    held = dict(cron, last_attempt=fired.isoformat(),
                last_run=(fired - dt.timedelta(hours=9)).isoformat())
    assert aut._in_failure_cooldown(
        held, fired + dt.timedelta(seconds=30)) is True
    assert aut._in_failure_cooldown(
        held, fired + dt.timedelta(hours=7)) is False

    # The one sub-hour spelling the parser DOES read must not land on the hourly
    # ladder: `every-15min` has a 900 s period, so its step is capped there.
    assert _step(aut, "every-15min", 1) == 600.0
    assert _step(aut, "every-15min", 3) == 900.0


def test_the_declared_period_survives_the_task_file_round_trip(aut):
    """The ladder is computed from a parsed task file, not a literal dict, so
    what a task declares on disk is what must reach it."""
    write_task(aut, 1, frequency="weekly")
    write_task(aut, 2, frequency="hourly")
    weekly = aut._failure_cooldown_seconds(read_task(aut, 1))
    hourly = aut._failure_cooldown_seconds(read_task(aut, 2))
    assert 3600 <= weekly <= 21600, weekly
    assert hourly < 3600, hourly
    assert weekly > hourly


async def test_disabled_task_rearms_itself_at_the_next_declared_period(aut):
    """#78 burned 3 attempts inside ~30 min on 2026-09-09 and stayed `failed`
    until a human edited the file; #85 lost ~21 h the same way on 2026-09-16."""
    write_task(aut, 1, frequency="weekly", status="failed", failure_count=3,
               last_attempt=_iso(hours=6))    # weekly: one period has not passed
    write_task(aut, 2, frequency="daily", status="failed", failure_count=3,
               last_attempt=_iso(hours=30))   # daily: 1.25 periods have passed

    assert sorted(aut.recover_stuck_tasks()) == [2]

    t1, t2 = read_task(aut, 1), read_task(aut, 2)
    assert t1["status"] == "failed"
    assert int(t1["failure_count"]) == 3
    assert t2["status"] == "up_next"
    assert int(t2["failure_count"]) == 0
    # The rearm must write a next_run: a disabled task with no next_run is
    # invisible to both stall alarms (`_next_run_stalled` skips a missing one).
    assert t2.get("next_run")
    # And the rearm is a real return to the schedule: `up_next` is the only
    # status the queue source enqueues, and this is the gate it then passes.
    assert aut._is_task_due(t2, [t2]) is True
    assert aut._is_task_due(t1, [t1]) is False
    assert aut.hold_reason(t1, [t1], now=aut._utcnow()) is not None


async def test_the_rearm_is_logged_and_the_disable_alerts_exactly_once(aut, monkeypatch):
    """The alert is the point of retiring a task; the rearm is the point of not
    retiring it forever. A rearmed task must not start alerting every period."""
    calls = []

    async def fake_alert(msg, *a, **k):
        calls.append(msg)

    notices = []
    # The first positional is the alert TITLE, not a subsystem — `autonomy
    # ._notify_alert_channel(title, message)` — and naming it anything else made
    # the recorded tuple read as if the rearm were routed by subsystem (#1086
    # review advisory).
    monkeypatch.setattr(autonomy, "_notify_alert_channel",
                        lambda title, message: notices.append((title, message)))
    monkeypatch.setattr("app.discord_notify.discord_alert", fake_alert, raising=False)
    write_task(aut, 1, frequency="daily", max_retries=2, failure_count=1,
               timeout_seconds=1)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT], delay=5))

    result = await aut.run_task(1)
    assert result["disabled"] is True
    assert read_task(aut, 1)["status"] == "failed"
    assert len(calls) == 1, "the disable alerts once"
    notices.clear()

    # Age it one declared period and let the ticker do what the ticker does.
    aut._update_task_field(1, last_attempt=_iso(hours=30))
    assert aut.recover_stuck_tasks() == [1]

    text = (aut.AUTONOMY_DIR / "1-task1.md").read_text()
    # The exact marker the rearm writes, not a loose `REARMED` substring that a
    # reworded note could satisfy (#1086 review advisory).
    assert "AUTO-REARMED" in text, "the rearm is recorded in the task's Activity Log"
    # The pairing id is pinned through the message the rearm actually passed to
    # the channel, not by comparing the formatter against a literal: the same
    # string has to appear in the Activity Log line as well, which is what lets a
    # reader pair this rearm with the DISABLED alert that retired the task.
    assert any(aut._rearm_alert_id("1-task1") in m for _s, m in notices), (
        "the rearm reaches the alert channel, so a healed schedule is not "
        "confused with an edited one")
    assert aut._rearm_alert_id("1-task1") in text, (
        "the Activity Log names the same id the alert carries, so the rearm can "
        "be paired with the DISABLED alert that retired the task")
    assert len(calls) == 1, "the rearm sends no DISABLED alert"
    # A re-armed task alerts again only by being disabled again — and for that
    # it must spend a whole retry budget, because the count was reset.
    result2 = await aut.run_task(1)
    assert result2["disabled"] is False
    assert read_task(aut, 1)["status"] == "up_next"
    assert int(read_task(aut, 1)["failure_count"]) == 1
    assert len(calls) == 1, "one alert per retirement, not one per period"


async def test_the_rearm_alert_actually_reaches_the_async_post(aut, monkeypatch):
    """The seam the alert tests above step over, walked end to end.

    The recovery scan that rearms a task is synchronous and
    `app.discord_notify.discord_alert` is async, and the scan runs inside the
    worker pool's own event loop via `run_in_executor` — so it cannot call
    `asyncio.run` on that stack and posts from a detached daemon loop
    (`autonomy._notify_alert_channel`). Patching the notifier, as
    `test_the_rearm_is_logged_and_the_disable_alerts_exactly_once` does, replaces
    that whole boundary: a coroutine that was created and never awaited would post
    nothing and still satisfy it. Here only the transport at the far side is
    replaced, the notifier itself runs, and the started thread is joined — so this
    fails if the post is never awaited, if it is awaited on a loop that is already
    running, or if the title is dropped. The Discord webhook beyond
    `discord_alert` is out of scope here; the seam this pins is sync scan → thread
    → `asyncio.run` → `discord_alert`.
    """
    posted = []

    async def fake_discord_alert(message, title=""):
        posted.append((message, title))

    monkeypatch.setattr("app.discord_notify.discord_alert", fake_discord_alert)

    thread = aut._notify_alert_channel("TITLE", "the rearm message")
    assert thread is not None, "the notifier hands back the Thread it started"
    await asyncio.to_thread(thread.join, 5.0)
    assert not thread.is_alive(), "the detached loop never finished the post"
    assert posted == [("the rearm message", "TITLE")], (
        "the alert must be awaited in that loop with its title intact")


async def test_a_failed_run_record_carries_the_attempt_number(aut, monkeypatch):
    """A record used to say nothing about which attempt it was. `_record_failure`
    already had the count in hand but handed `_write_run_record` only
    `failure_kind` (`git show a7bb8744:app/autonomy.py`, the extra dict in that call),
    which is why #78's five runs on 2026-09-08/09 had to be reassembled by hand
    from five timestamps."""
    started = dt.datetime.now(dt.timezone.utc)
    for n in (1, 2, 3):
        await aut._record_failure(
            {"id": 1, "name": "task1", "frequency": "weekly",
             "max_retries": 5, "failure_count": n - 1},
            1, f"run_1_probe{n}", started.isoformat(), started,
            summary="boom", body="body")

    counts = []
    for n in (1, 2, 3):
        run = (aut.AUTONOMY_RUNS_DIR / "1" / f"run_1_probe{n}.md").read_text()
        fm = yaml.safe_load(run.split("---\n", 2)[1])
        counts.append(fm["failure_count"])
    assert counts == [1, 2, 3], counts

    # And through the real path: one timed-out run records itself as attempt 1.
    write_task(aut, 2, frequency="weekly", timeout_seconds=1)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT], delay=5))
    await aut.run_task(2)
    run = next((aut.AUTONOMY_RUNS_DIR / "2").glob("run_*.md")).read_text()
    assert yaml.safe_load(run.split("---\n", 2)[1])["failure_count"] == 1


# ── Empty responses ──────────────────────────────────────────────────────────

async def test_empty_response_after_work_is_a_task_failure(aut, monkeypatch):
    """An empty response was relabelled '(No response)' and recorded as SUCCESS,
    advancing last_run and unblocking dependents. #79 went dark for a week."""
    write_task(aut, 1)
    monkeypatch.setattr("app.harness.run_query",
                        fake_run_query([TOOLCALL, RESULT]))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "task"
    t = read_task(aut, 1)
    assert int(t["failure_count"]) == 1
    assert not t.get("last_run")


async def test_fast_empty_response_is_infra_and_does_not_escalate(aut, monkeypatch):
    """On 2026-09-01 every task returned empty in ~1s for 11 hours. Counting
    those would have disabled the whole fleet and needed 30 manual re-enables."""
    write_task(aut, 1, failure_count=0)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([RESULT]))
    result = await aut.run_task(1)

    assert result["failure_kind"] == "infra"
    t = read_task(aut, 1)
    assert int(t.get("failure_count") or 0) == 0     # budget untouched
    assert t["status"] == "up_next"                   # not disabled
    assert aut._in_failure_cooldown(t, dt.datetime.now(dt.timezone.utc))


async def test_connection_error_is_infra(aut, monkeypatch):
    write_task(aut, 1)

    def boom(messages, options):
        raise __import__("httpx").ConnectError("all connection attempts failed")

    monkeypatch.setattr("app.harness.run_query", boom)
    result = await aut.run_task(1)
    assert result["failure_kind"] == "infra"
    assert int(read_task(aut, 1).get("failure_count") or 0) == 0


# ── The infra ceiling (#1085) ────────────────────────────────────────────────
# `1d1bbb6` shipped half of a rule: an infra-classified failure must not spend
# the retry budget, "so an outage can't disable the whole fleet". The other half
# — a ceiling on how often one task may retry on that classification — never
# shipped: `_record_failure` incremented `failure_count` only under
# `if kind == "task":`, so `status` stayed `up_next` and `next_run` was
# `last_attempt + 600 s` (the flat `_FAILURE_BACKOFF_BASE`) with nothing ever
# bounding it. The re-dispatch is in the records, not hypothetical:
# `autonomy-runs/52/run_52_20260906_182032.md` completed 18:20:37Z and task #52
# started again at 18:32:09Z — 92 s past the flat cooldown — and that chain, and
# #58's beside it, ended only because the server recovered. The queue cannot cap
# it either: `scheduled_task` reports a failed run in-band, so each re-dispatch
# is a fresh row with `attempts: 0` and `workers/pool.py`'s `max_attempts` is
# never consulted. The only re-gate was `_in_failure_cooldown`, which recomputes
# `n = max(1, 0) = 1` for a task whose budget was never touched.
#
# The five clauses below are the item's acceptance clauses, one test each, plus
# the queue-source seam the hold has to cross to mean anything.


async def _infra_failure(aut, monkeypatch, task_id):
    """One real `run_task` whose turn is a fast empty response: `infra`."""
    monkeypatch.setattr("app.harness.run_query", fake_run_query([RESULT]))
    result = await aut.run_task(task_id)
    assert result["failure_kind"] == "infra", result
    return result


async def test_each_infra_failure_moves_the_ceiling_counter_and_never_the_budget(
        aut, monkeypatch):
    """Clause 1: the counter is a NEW field, persisted, and the retry budget is
    untouched — the property `1d1bbb6` exists to keep.

    Counting infra into `failure_count` would break
    `test_fast_empty_response_is_infra_and_does_not_escalate` and re-put every
    task on the box within one outage's reach of `status: failed`, which is the
    fleet-wide disable that commit was written to prevent.
    """
    write_task(aut, 1, frequency="hourly")

    counts = []
    for _ in range(4):
        await _infra_failure(aut, monkeypatch, 1)
        t = read_task(aut, 1)
        counts.append(int(t["infra_failure_count"]))
        assert int(t.get("failure_count") or 0) == 0, (
            "an infra failure must not spend the retry budget")
        assert t["status"] == "up_next", "nor may it retire the schedule"

    assert counts == [1, 2, 3, 4], counts
    assert "infra_failure_count: 4" in aut._find_task_file(1).read_text(), (
        "the counter lives in the task FILE, so it survives a backend restart; "
        "a process-memory counter resets to 0 on every deploy and bounds nothing")


async def test_infra_failures_a_whole_declared_period_apart_restart_the_count(
        aut, monkeypatch):
    """Clause 1's SECOND condition. "5 consecutive infra failures inside one
    declared period" is two rules, and a success only ever clears the first:
    `_next_infra_failure_count` restarts the window when the previous attempt is
    further back than the task's own period.

    Without that branch a server that hiccups once a week for five weeks is a
    ceiling crossing, and resting a `weekly` task for a whole week on five
    unrelated hiccups is the outage-shaped punishment `1d1bbb6` exists to
    prevent. The success path cannot cover this branch: between hiccups there ARE
    no successful runs to clear anything, only time.

    Task 2 is the control — the same five failures with the window INTACT do
    cross — so a green here cannot come from a counter that never counts.
    """
    write_task(aut, 1, frequency="hourly")
    for _ in range(4):
        await _infra_failure(aut, monkeypatch, 1)
    assert int(read_task(aut, 1)["infra_failure_count"]) == 4

    # The 5th failure lands two hours after the 4th on an HOURLY task: beyond one
    # declared period, so it opens a new window instead of crossing. `run_task`
    # parses the task file at its own start, so this rewind is the `last_attempt`
    # `_next_infra_failure_count` actually reads.
    aut._update_task_field(1, last_attempt=(
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat())
    await _infra_failure(aut, monkeypatch, 1)

    t = read_task(aut, 1)
    assert int(t["infra_failure_count"]) == 1, (
        "this failure is the FIRST of a new period, not the fifth of a stale one")
    assert not t.get("infra_rest_until"), (
        "five hiccups spread across five periods rest nothing")
    assert int(t.get("failure_count") or 0) == 0

    write_task(aut, 2, frequency="hourly")
    for _ in range(5):
        await _infra_failure(aut, monkeypatch, 2)
    t2 = read_task(aut, 2)
    assert t2.get("infra_rest_until"), (
        "the SAME five failures inside one declared period do cross the ceiling")
    assert int(t2["infra_failure_count"]) == 0, "crossing zeroes the counter"


async def test_the_connection_error_route_reaches_the_ceiling_too(
        aut, monkeypatch):
    """Clauses 1 and 3 over the OTHER infra route, the wide one.

    An exception whose type name is in `_INFRA_EXC_NAMES` is classified infra with
    no duration or work bound at all — the item's own triage cites
    `run_52_20260906_183209.md`, an 824-second run with `tool_errors: 6` booked as
    infra purely on `RemoteProtocolError`. Every other ceiling test in this file
    drives the fast-empty-response route, so the classification half that can fire
    after thirteen minutes of real work was never taken to the ceiling. Both routes
    converge on one `_record_failure`; a counter wired to only one of them leaves
    the wider one uncapped, which is the same defect this item is about — a ceiling
    that exists only on the narrow path."""
    def boom(messages, options):
        raise __import__("httpx").ConnectError("all connection attempts failed")

    write_task(aut, 1, frequency="hourly")
    monkeypatch.setattr("app.harness.run_query", boom)
    counts = []
    for _ in range(4):
        result = await aut.run_task(1)
        assert result["failure_kind"] == "infra", result
        counts.append(int(read_task(aut, 1)["infra_failure_count"]))

    assert counts == [1, 2, 3, 4], counts
    # Below the ceiling the ONLY hold is the old flat 600 s cooldown — the very
    # behaviour this item exists to bound, so it is asserted here rather than
    # glossed: clause 3 is a claim about which hold a reader sees, and "not yet
    # the ceiling" only means something if something else is holding it.
    assert aut.hold_reason(read_task(aut, 1), []) == "failure cooldown"
    await aut.run_task(1)

    t = read_task(aut, 1)
    assert t.get("infra_rest_until"), (
        "a lost socket is an infra failure like any other and lands on the same "
        "counter; the long run that dies on the wire is the case that must be "
        "bounded, not reclassified")
    assert int(t["infra_failure_count"]) == 0, "crossing zeroes the counter"
    assert aut._is_task_due(t, []) is False
    assert "infra ceiling" in aut.hold_reason(t, []), (
        "the fifth connection error did not reach the ceiling, so this route is "
        "not sharing the counter with the empty-response route")
    assert int(t.get("failure_count") or 0) == 0, (
        "and it still spends no part of the retry budget")



async def test_a_successful_run_clears_the_infra_counter(aut, monkeypatch):
    """Clause 2: one success zeroes it, so a server that hiccups once an hour
    for a week never accumulates to a ceiling."""
    write_task(aut, 1, frequency="hourly")
    for _ in range(3):
        await _infra_failure(aut, monkeypatch, 1)
    assert int(read_task(aut, 1)["infra_failure_count"]) == 3

    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT, RESULT]))
    result = await aut.run_task(1)
    assert result["success"] is True

    t = read_task(aut, 1)
    assert int(t.get("infra_failure_count") or 0) == 0
    assert not t.get("infra_rest_until"), "a cleared counter takes its rest with it"


async def test_the_fifth_infra_failure_holds_the_task_and_names_the_ceiling(
        aut, monkeypatch):
    """Clause 3: after 5 consecutive infra failures the task is not due, and the
    reason a person sees is the infra ceiling, not the 600 s cooldown.

    The synthetic pair at the bottom is what makes this fail when it should: the
    SAME task one failure short of the ceiling, past its cooldown, is due with
    no hold. Without that half, a hold gate that simply held everything would
    pass.
    """
    write_task(aut, 1, frequency="hourly")
    for _ in range(5):
        await _infra_failure(aut, monkeypatch, 1)

    now = dt.datetime.now(dt.timezone.utc)
    # Rewind the attempt stamp to 20 min before `now`. This is the state that
    # matters: the flat 600 s cooldown (900 s at failure_count 0 on an hourly
    # task) has EXPIRED, so from here on the ceiling is the only thing that can
    # be holding the task — which is exactly the instant the old code
    # re-dispatched. Asserting at the crossing instant instead would pass on the
    # cooldown alone.
    aut._update_task_field(1, last_attempt=(now - dt.timedelta(minutes=20)).isoformat())
    t = read_task(aut, 1)
    assert not aut._in_failure_cooldown(t, now), (
        "the cooldown must be served, or this test proves nothing about the ceiling")
    assert aut._is_task_due(t, [], now=now) is False
    reason = aut.hold_reason(t, [], now=now)
    assert reason and "infra ceiling" in reason, reason
    assert reason != "failure cooldown", (
        "the flat 600 s cooldown is still true of this task and is the WRONG "
        "explanation: it reads as 'retrying shortly', which is the lie #1085 is about")
    assert t["status"] == "up_next"
    assert int(t.get("failure_count") or 0) == 0

    # Non-vacuity: 4 failures, cooldown served, nothing holds it.
    open_case = {"id": 9, "status": "up_next", "frequency": "hourly",
                 "skill_name": "some-skill", "last_run": (now - dt.timedelta(hours=2)).isoformat(),
                 "last_attempt": (now - dt.timedelta(minutes=20)).isoformat(),
                 "infra_failure_count": 4}
    assert aut._is_task_due(open_case, [], now=now) is True
    assert aut.hold_reason(open_case, [], now=now) is None

    held = dict(open_case, infra_rest_until=(now + dt.timedelta(hours=1)).isoformat())
    assert aut._is_task_due(held, [], now=now) is False
    assert "infra ceiling" in aut.hold_reason(held, [], now=now)

    # Both holds live at one instant — the only state that can see which gate is
    # consulted FIRST. Everything above runs after the cooldown was served, so
    # with `hold_reason`'s two gates swapped (`app/autonomy.py:1374-1377`) the string
    # a person reads would silently become "failure cooldown" and every assertion
    # above would still pass. Here the cooldown is genuinely live as well, so the
    # reason is a choice between two explanations that are both TRUE of the task,
    # and the ceiling must win: 900 s reads as "retrying shortly" about a task
    # held for a whole declared period, which is the false reassurance this item
    # exists to remove.
    both_holds = dict(held, last_attempt=(now - dt.timedelta(minutes=2)).isoformat())
    assert aut._in_failure_cooldown(both_holds, now) is True, (
        "the retry cooldown must be live in this fixture, or the ordering is "
        "not being exercised and this block asserts nothing")
    assert "infra ceiling" in aut.hold_reason(both_holds, [], now=now), (
        "the retry cooldown won the explanation. `_is_task_due` refuses the task "
        "either way, so the ORDER of these two gates is observable only here")


async def test_the_infra_rest_ends_at_the_next_declared_period_and_self_resumes(
        aut, monkeypatch):
    """Clause 4: the rest is bounded by the task's own declared period, and the
    task comes back with no human editing the file.

    The windowed half below is the same clause on a task that declares
    `preferred_hours`, where "the next declared period" is the next window hour,
    not the raw frequency — resting an hourly job 10 minutes is not a rest, and
    resting a windowed job until an hour outside its window leaves the board
    showing `outside hours` for a task the ceiling is actually holding.
    """
    write_task(aut, 1, frequency="hourly")
    for _ in range(5):
        await _infra_failure(aut, monkeypatch, 1)

    t = read_task(aut, 1)
    rested_at = aut._parse_iso(t["last_attempt"])
    rest_until = aut._parse_iso(t["next_run"])
    assert rest_until == aut._parse_iso(t["infra_rest_until"]), (
        "`next_run` and the hold must be ONE timestamp, or the stall alarm and "
        "the scheduler report two different resume times")
    assert 3540 < (rest_until - rested_at).total_seconds() < 3660, (
        "hourly, so the rest is one declared period")

    resumed = read_task(aut, 1)
    assert int(resumed["infra_failure_count"]) == 0, (
        "a task that resumes still carrying its ceiling count is one hiccup "
        "from resting again, which is not a bounded rest")
    assert aut._is_task_due(resumed, [], now=rest_until) is True
    assert aut.hold_reason(resumed, [], now=rest_until) is None

    # The windowed shape: hourly, but only allowed to run about three hours from
    # now. Nothing here pins a clock — not the hour the run happens in, and not
    # `_local_hour` either, because pinning the hour the CODE reads while the
    # crossing lands at some other real hour manufactures exactly the straddle
    # bug it was meant to avoid. `ahead` is derived in the test from the crossing
    # stamp the run itself left in the file, so the two arithmetic claims below
    # hold on any clock, at 03:00 and at 15:00 and across an hour boundary. What
    # they now go through is the WALL CLOCK, not `ahead * 3600`: on the two days a
    # year the zone steps, an hour of wall time is not 3600 seconds of real time,
    # and the figure below is the one that reaches the window hour either way
    # (#3660). `test_the_infra_rest_reaches_the_window_hour_across_a_dst_transition`
    # is what stands on the steps themselves, on any date the suite runs.
    window_hour = (dt.datetime.now().hour + 3) % 24
    write_task(aut, 2, frequency="hourly", preferred_hours=[window_hour])
    for _ in range(5):
        await _infra_failure(aut, monkeypatch, 2)
    t2 = read_task(aut, 2)
    crossed2 = aut._parse_iso(t2["last_attempt"]).astimezone()
    resume2 = aut._parse_iso(t2["next_run"])
    ahead = ((window_hour - crossed2.hour) % 24) or 24
    assert ahead >= 2, (
        f"fixture bug, not a code finding: the window has to sit beyond one raw "
        f"period or the test cannot tell the window from the period ({ahead} h)")
    window_rest = (resume2 - aut._parse_iso(t2["last_attempt"])).total_seconds()
    # The wait to the window hour, measured the way a human would: `ahead` hours of
    # WALL time after the crossing. `.timestamp()` is the stdlib's own local-zone
    # reading, which is the module's zone here (this node pins nothing) and is a
    # different route from `_to_local`/`_from_local`, so this stays a cross-check and
    # not a restatement. Off a transition it is exactly `ahead * 3600`, which is what
    # every run of this node before 2026-11-01 saw.
    wall_target = (crossed2.replace(tzinfo=None) + dt.timedelta(hours=ahead))
    assert window_rest == max(3600.0, wall_target.timestamp() - crossed2.timestamp()), (
        f"the rest is the wait to the window's hour, not the raw hourly period — "
        f"a period-only rest would wake the task outside its own window "
        f"(window hour {window_hour}, crossed at {crossed2.isoformat()}, "
        f"{ahead} wall hours out = {wall_target.isoformat()})")
    assert resume2.astimezone().hour == window_hour, (
        "the resume instant lands INSIDE the declared window, which is the whole "
        "reason `_infra_rest_seconds` consults the window and not just the period")
    # At the resume instant the local hour IS the window hour; `_local_hour` reads
    # the wall clock, so the due check needs that hour, not the suite's.
    monkeypatch.setattr(aut, "_local_hour", lambda: window_hour)
    assert aut._is_task_due(read_task(aut, 2), [], now=resume2) is True


def test_the_infra_rest_reaches_the_window_hour_across_a_dst_transition(aut, monkeypatch):
    """#3660: the rest is `ahead` WALL-CLOCK hours, and a wall hour is not 3600 SI
    seconds on a transition day, so a rest computed as `ahead * 3600.0` lands an hour
    off the window it was just derived from — which turns the board's name for the hold
    into `outside hours` for a task the ceiling is actually holding, the exact failure
    mode this helper's own docstring says the window exists to prevent.

    Unlike its sibling above, this node pins the instant, and has to: the sibling
    derives its arithmetic from the stamp the run left in the file, so the two only
    meet a transition on the two days a year the suite happens to run across one. This
    node stands ON both transitions, on whatever date the suite runs, which is what
    makes the bug pinned here a permanently-closed one rather than a twice-yearly
    red-tree item. `_local_tz` is pinned to the zone the incident happened in rather
    inherited from the box, so the expected figures are that zone's published rules and
    not a fact about this machine. `_local_hour` is pinned to the hour OF the pinned
    instant — the same pairing `at()` in test_autonomy_dependency_windows.py makes —
    because pinning an hour the code reads while its instant sits at another hour is
    precisely the straddle bug the sibling warns about.

    The fall-back row is the real crossing this item was filed from: local 00:17:11 PDT
    on 2026-11-01, which is 07:17:11Z, with `preferred_hours: [3]`. The run applied
    3 x 3600 and wrote a resume of 10:17:11Z, whose local hour is 02:17 PST — an hour
    before the window opened.
    """
    la = zoneinfo.ZoneInfo("America/Los_Angeles")

    fallen = dt.datetime(2026, 11, 1, 7, 17, 11, 203203, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(aut, "_local_tz", lambda: la)
    monkeypatch.setattr(aut, "_local_hour", lambda: fallen.astimezone(la).hour)
    assert fallen.astimezone(la).hour == 0 and fallen.astimezone(la).tzname() == "PDT", (
        "fixture bug, not a code finding: the crossing has to sit in the DST offset, "
        f"three wall hours short of the declared hour ({fallen.astimezone(la)})")
    rest = aut._infra_rest_seconds({"frequency": "hourly", "preferred_hours": [3]},
                                   now=fallen)
    assert rest == 14400.0, (
        "00:17 PDT plus three wall hours is 03:17 PST, and the clock handed an hour "
        f"back in between: four hours of real time, not three x 3600 (got {rest} s). "
        "Applied as three x 3600 the resume is 10:17:11Z = 02:17 PST, an hour before "
        "the window opens")
    assert (fallen + dt.timedelta(seconds=rest)).astimezone(la).hour == 3, (
        "the resume instant, read in the zone the window's hours are declared in, is "
        "the window hour — that pair is what the board's `next_run` and the hold's "
        "name are read off")

    # The other direction is worse, not merely symmetric: springing forward makes the
    # same three-hour rest two hours of real time short of its target, so the resume
    # lands an hour PAST a one-hour window and the task is then held to the next
    # occurrence of it — a day of downtime bought by an arithmetic slip.
    risen = dt.datetime(2026, 3, 8, 9, 17, 11, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(aut, "_local_hour", lambda: risen.astimezone(la).hour)
    assert risen.astimezone(la).hour == 1 and risen.astimezone(la).tzname() == "PST", (
        f"fixture bug, not a code finding: {risen.astimezone(la)}")
    risen_rest = aut._infra_rest_seconds({"frequency": "hourly", "preferred_hours": [4]},
                                        now=risen)
    assert risen_rest == 7200.0, (
        "01:17 PST plus three wall hours is 04:17 PDT, which is two hours of real time "
        f"away, not three (got {risen_rest} s). Applied as three x 3600 the resume is "
        "12:17Z = 05:17 PDT, an hour past the window it was computed from")
    assert (risen + dt.timedelta(seconds=risen_rest)).astimezone(la).hour == 4, (
        "same claim on the far side of the year: the resume instant is the window hour")


async def test_crossing_the_infra_ceiling_alerts_once_and_never_sets_failed(
        aut, monkeypatch):
    """Clause 5: one alert on the crossing, and `status: failed` is unreachable
    from an infra failure — even at `max_retries: 1`, where one TASK failure
    would have disabled on the first try.

    Eight failures, not five: the alert is exactly one message per crossing, so
    the three after the ceiling must not post a second one.
    """
    alerts: list[tuple[str, str]] = []

    async def fake_alert(message, title=""):
        alerts.append((title, message))

    monkeypatch.setattr("app.discord_notify.discord_alert", fake_alert,
                        raising=False)
    write_task(aut, 1, frequency="hourly", max_retries=1)
    for _ in range(8):
        await _infra_failure(aut, monkeypatch, 1)

    assert len(alerts) == 1, f"one crossing, one alert: {alerts}"
    assert "infra" in alerts[0][1].lower(), alerts[0]
    t = read_task(aut, 1)
    assert t["status"] == "up_next", "no infra failure reaches status: failed"
    assert int(t.get("failure_count") or 0) == 0


async def test_a_task_at_the_infra_ceiling_is_not_enqueued_by_the_queue_source(
        aut, monkeypatch, tmp_path):
    """The hold across the boundary it has to hold at: the pool's own tick.

    `_is_task_due` is a predicate; the thing that stops burning GPU is
    `workers.sources.scheduled_task.enqueue_if_due` declining to write a queue
    row. This drives the real coroutine over the isolated task dir and reads the
    queue DB back, the same way `test_one_queue_tick_rearms_a_retired_task`
    pins the rearm. Task 2 is the discriminating half: one failure short of the
    ceiling, past its cooldown, it IS enqueued on the same tick — so a green
    here cannot come from a source that enqueues nothing.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    write_task(aut, 1, frequency="hourly")
    for _ in range(5):
        await _infra_failure(aut, monkeypatch, 1)
    # Rewind the attempt stamp so the flat cooldown has expired while the rest
    # has not. Enqueued at the crossing instant, task 1 would be held by the
    # cooldown alone and this test would pass on code that has no ceiling.
    aut._update_task_field(1, last_attempt=_iso(minutes=20))
    assert not aut._in_failure_cooldown(read_task(aut, 1),
                                        dt.datetime.now(dt.timezone.utc))
    # Same shape, one failure short, cooldown already served.
    write_task(aut, 2, frequency="hourly", last_attempt=_iso(minutes=20),
               infra_failure_count=4)
    # The stall scan's positive control. "No alert" and "the scan never ran" are
    # the same observation, and this file's own history says which one to
    # exclude: #1121 found the next-run alarm reporting zero stalls while #68 sat
    # ~50 cycles past its own `next_run`. #3 is `paused` five periods behind,
    # the exact status-plus-staleness shape that widening was for — `paused` so
    # it is never due and so never joins the queue set that task 1 and 2 are
    # being judged on.
    write_task(aut, 3, frequency="hourly", status="paused",
               next_run=_iso(hours=5), last_run=_iso(hours=6))

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=fw._STALL_ALARM_TICKS,
               nextrun_streak=fw._STALL_NEXTRUN_TICKS,
               stall_alerted_at=None, nextrun_alerted_at=None)
    alerts: list[str] = []

    async def _record_alert(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)

    q = WorkQueue(tmp_path / "ceiling.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    enqueued = {int(i.payload["task_id"]) for i in
                q.list_items(source="scheduled-task", limit=500)
                if i.state == "queued" and i.payload.get("task_id") is not None}
    assert 1 not in enqueued, "the ceilinged task must not reach the queue"
    assert 2 in enqueued, enqueued
    # The reason the stall scan below cannot see this task: its `next_run` is the
    # resume instant, so it is in the FUTURE for the whole rest. Stamp the hold
    # instant here instead and the scan is blind only until a period elapses,
    # which is a bug no tick on this tick can observe — so pin the stamp itself.
    assert dt.datetime.now(dt.timezone.utc) < dt.datetime.fromisoformat(
        read_task(aut, 1)["next_run"]), "a resting task's next_run must be its resume"
    # A ceiling is not a stall — and the control is what makes that sayable. The
    # scan runs over the same board in the same tick, so #3 reads as stalled
    # while task 1, whose `next_run` is the resume instant, must not. A bare
    # `alerts == []` would have passed just as happily on a scan that found
    # nothing at all, which is the exact failure #1121 was filed for.
    stalled_ids = {int(e["id"]) for e in fw._next_run_stalled(q)}
    assert 3 in stalled_ids, (
        "positive control broken: the next-run scan did not flag the task that "
        "really is five periods past `next_run`, so anything this test goes on "
        "to say about task 1 is an observation of a scan that never ran")
    assert 1 not in stalled_ids, (
        "a task resting on the ceiling reads as stalled. Its `next_run` is the "
        "resume instant for exactly this reason — the hold and the stall alarm "
        "have to read one timestamp, or every resting task posts an alert")
    joined = "\n".join(alerts)
    assert "#3 (" in joined, (
        f"the control was flagged but nothing was posted, so the alert seam is "
        f"untested: {alerts}")
    assert "(task1)" not in joined, f"a resting task is resting, not stalled: {alerts}"


# ── Cancellation and timeout interaction with the pool ───────────────────────

async def test_cancellation_writes_a_run_record_and_reraises(aut, monkeypatch):
    """The pool cancels via asyncio.wait_for; CancelledError is a BaseException,
    so the run used to vanish with no record and the task stuck in_progress."""
    write_task(aut, 1, timeout_seconds=30)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT], delay=5))

    task = asyncio.create_task(aut.run_task(1))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    runs = list((aut.AUTONOMY_RUNS_DIR / "1").glob("run_*.md"))
    assert len(runs) == 1
    assert "cancelled" in runs[0].read_text()
    assert read_task(aut, 1)["status"] == "up_next"   # not left in_progress


async def test_effective_timeout_stays_under_the_pool_cap(aut, monkeypatch):
    """Equal caps let the pool win the race, producing no run record at all."""
    write_task(aut, 1, timeout_seconds=1800)
    seen = {}

    async def _rq(messages, options):
        seen["ran"] = True
        yield TEXT
        yield RESULT

    monkeypatch.setattr("app.harness.run_query", _rq)
    await aut.run_task(1, max_duration=1800)
    assert seen["ran"]
    run = next((aut.AUTONOMY_RUNS_DIR / "1").glob("run_*.md")).read_text()
    assert "status: success" in run


# ── Concurrency ──────────────────────────────────────────────────────────────

async def test_in_progress_task_is_not_dispatched_or_re_run(aut, monkeypatch):
    """Two runs of #38 once started 9 seconds apart and interleaved."""
    write_task(aut, 1, status="in_progress", timeout_seconds=600,
               updated=_iso(seconds=5))
    t = read_task(aut, 1)
    assert aut._is_task_due(t, [t]) is False

    def must_not_run(messages, options):
        raise AssertionError("run_query called for an in-progress task")

    monkeypatch.setattr("app.harness.run_query", must_not_run)
    result = await aut.run_task(1)
    assert result.get("skipped") is True
    assert not (aut.AUTONOMY_RUNS_DIR / "1").exists()


async def test_stale_in_progress_is_recovered(aut):
    write_task(aut, 1, status="in_progress", timeout_seconds=60,
               updated=_iso(hours=2))
    assert aut.recover_stuck_tasks() == [1]
    assert read_task(aut, 1)["status"] == "up_next"


# ── Dependencies ─────────────────────────────────────────────────────────────

async def test_failed_upstream_does_not_satisfy_a_dependent(aut):
    """A phantom success on an upstream used to unblock its dependents."""
    write_task(aut, 1, last_run=_iso(days=2), last_attempt=_iso(minutes=5),
               failure_count=1)
    write_task(aut, 2, depends_on=1, last_run=_iso(days=2))
    tasks = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(tasks[1], tasks) is False


async def test_stale_bypass_hours_lets_a_dependent_run(aut):
    """Documented as the 'fail forward' principle; nothing read the field."""
    write_task(aut, 1, last_run=_iso(days=3))
    write_task(aut, 2, depends_on=1, last_run=_iso(days=2), stale_bypass_hours=36)
    tasks = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(tasks[1], tasks) is True

    write_task(aut, 3, depends_on=1, last_run=_iso(days=2))  # no bypass
    tasks = [read_task(aut, 1), read_task(aut, 3)]
    assert aut._is_dependency_met(tasks[1], tasks) is False


async def test_stale_bypass_waits_for_a_running_upstream(aut):
    write_task(aut, 1, status="in_progress", last_run=_iso(days=3),
               updated=_iso(minutes=1))
    write_task(aut, 2, depends_on=1, last_run=_iso(days=2), stale_bypass_hours=36)
    tasks = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(tasks[1], tasks) is False


# ── The never-ran bypass (#814) ──────────────────────────────────────────────

def _never_ran_bypass_lines(caplog) -> list[str]:
    """Every WARNING on `lloyd-autonomy` reporting the never-ran bypass.

    Filtered on the phrase rather than counted off `caplog.records`, so a test
    cannot be greened by some unrelated warning the fixture happens to raise. The
    filter is also its own positive control: `_warn_fail_closed`'s text ("…which
    dispatch does not run") shares no substring with "never run", so a zero here
    means the bypass did not speak, not that the pattern was wrong.
    """
    return [r.getMessage() for r in caplog.records
            if r.name == "lloyd-autonomy"
            and r.levelno >= logging.WARNING
            and "never run" in r.getMessage().lower()]


def test_a_bypass_past_an_upstream_that_never_run_still_dispatches_and_says_so(
        aut, monkeypatch, caplog):
    """Clause 1. The verdict is unchanged; the silence is what goes.

    Upstream #1 exists and has NEVER run (`last_run` empty — a fresh, renamed or
    never-succeeded task); dependent #2 carries `stale_bypass_hours: 36`. This
    branch compares the window against nothing, so it forwards and dispatch
    proceeds — the documented purpose of the field, and what #870 pinned with
    `assert met[6] is True`. What #814 adds is that the pass is now announced
    exactly once, naming the upstream and saying it has never run: the dependent
    was consuming an artifact nobody had ever produced and no surface said so —
    `hold_reason` answers None for this pair, which clause 2 pins.

    The gate is asked twice on purpose. Dispatch re-answers it every 60 s tick,
    and a warning that prints 1,440 times a day is read by nobody, so "exactly
    one" here is one per (dependent, upstream) episode, not one per call.
    """
    _pin(aut, monkeypatch)
    monkeypatch.setattr(autonomy, "_never_ran_bypass_warned", {})
    caplog.set_level("WARNING", logger="lloyd-autonomy")
    write_task(aut, 1, last_run="")                             # never ran
    write_task(aut, 2, depends_on=1, stale_bypass_hours=36,
               last_run=(PIN - dt.timedelta(days=2)).isoformat())
    board = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(board[1], board, now=PIN) is True, (
        "the never-ran fail-forward moved: #814 chose to keep the verdict and "
        "make it visible, not to change it")
    assert aut._is_task_due(board[1], board, now=PIN) is True, (
        "the gate says met but dispatch still will not run the dependent")
    lines = _never_ran_bypass_lines(caplog)
    assert len(lines) == 1, (
        f"expected exactly one never-ran bypass warning across two gate "
        f"evaluations of the same pair, got {lines}")
    assert "#1" in lines[0], f"the warning must name the upstream: {lines[0]}"
    assert "#2" in lines[0], f"the warning must name the dependent: {lines[0]}"


def test_a_never_run_upstream_without_a_bypass_holds_and_names_itself(
        aut, monkeypatch, caplog):
    """Clause 2. Same board minus the window: held, said out loud, and silent.

    This is the control for clause 1 — without it, `len(lines) == 1` would also
    pass on a fixture that warns for the bare "my upstream is new" reason. No
    `stale_bypass_hours` means no bypass and no bypass warning; the hold is
    visible where a bypass cannot be, because `hold_reason` is exactly for the
    case that IS held.
    """
    _pin(aut, monkeypatch)
    monkeypatch.setattr(autonomy, "_never_ran_bypass_warned", {})
    caplog.set_level("WARNING", logger="lloyd-autonomy")
    write_task(aut, 1, last_run="")                             # never ran
    write_task(aut, 2, depends_on=1,
               last_run=(PIN - dt.timedelta(days=2)).isoformat())
    board = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(board[1], board, now=PIN) is False
    assert aut.hold_reason(board[1], board, now=PIN) == "waiting on #1"
    assert _never_ran_bypass_lines(caplog) == [], (
        "a dependent that is held must not also be reported as bypassing")


def test_a_never_run_upstream_that_is_in_progress_still_holds_its_dependent(
        aut, monkeypatch):
    """Clause 3. The ORDER of two checks in `_dependency_bypassed` is load-bearing.

    `test_stale_bypass_waits_for_a_running_upstream` above gives its upstream a
    `last_run` three days back, so it exercises the elapsed-time branch. The
    combination pinned here — running AND never-ran, the state an upstream is in
    while it runs its FIRST cycle — was unpinned, and holds only because the
    `in_progress` check sits above the `dep_last_run is None` return. Swap those
    two lines and every dependent of a first-time-running upstream dispatches
    against an artifact being written right now, with a green suite.
    """
    _pin(aut, monkeypatch)
    write_task(aut, 1, status="in_progress", last_run="", updated=_iso(minutes=1))
    write_task(aut, 2, depends_on=1, stale_bypass_hours=36,
               last_run=(PIN - dt.timedelta(days=2)).isoformat())
    board = [read_task(aut, 1), read_task(aut, 2)]
    assert aut._is_dependency_met(board[1], board, now=PIN) is False, (
        "an upstream running its first-ever run is an artifact in progress, not "
        "a missing one; the in_progress guard has to stay above the never-ran "
        "bypass")


def test_the_bypass_helper_names_the_dependent_and_states_the_never_ran_rule():
    """Clause 4. Whose field is this — in the signature and in the prose.

    `stale_bypass_hours: 36` sat on #38, an upstream root whose own `depends_on`
    is null and which is therefore read by nothing, while the code read the
    DEPENDENT — because the first parameter was named `task` and this docstring
    named upstreams. The #38→#42 edge had no fail-forward path at all, and a
    completed 12,700-byte report blocked the nightly chain ~10 h on
    2026-09-10/11. Both halves of the ambiguity are pinned: the parameter is
    `dependent`, and the docstring says in words that the window is the
    dependent's field and that the never-ran branch has no elapsed-time
    condition — the sentence the next reader needs before "bypass" reads as
    "it waited its turn".
    """
    params = list(inspect.signature(autonomy._dependency_bypassed).parameters)
    assert params[0] == "dependent", (
        f"the first parameter reads as the upstream again ({params[0]!r}); the "
        "2026-09-10/11 stall was caused by exactly that ambiguity")
    doc = (autonomy._dependency_bypassed.__doc__ or "").lower()
    assert "read from the dependent" in doc, (
        "the docstring stopped saying whose field this is")
    assert "never from the upstream" in doc, doc
    assert "no elapsed-time condition" in doc, (
        "the docstring stopped saying the never-ran branch measures nothing")
    assert "has never run" in doc, doc


# ── Schedule windows ─────────────────────────────────────────────────────────

async def test_scheduled_at_derives_the_preferred_hour(aut, monkeypatch):
    """#60 set scheduled_at 04:30 and #81 documented 05:00; both were ignored
    because preferred_hours was null, and #81 ran at 17:57."""
    write_task(aut, 1, scheduled_at="04:30:00")
    t = read_task(aut, 1)
    assert aut._effective_preferred_hours(t) == [4]

    monkeypatch.setattr(aut, "_local_hour", lambda: 4)
    assert aut._is_preferred_hour(t) is True
    monkeypatch.setattr(aut, "_local_hour", lambda: 17)
    assert aut._is_preferred_hour(t) is False

    # An explicit list still wins, and a cron string yields no window.
    write_task(aut, 2, scheduled_at="04:30:00", preferred_hours=[9])
    assert aut._effective_preferred_hours(read_task(aut, 2)) == [9]
    write_task(aut, 3, scheduled_at="0 4 * * 0")
    assert aut._effective_preferred_hours(read_task(aut, 3)) is None


async def test_window_slack_prevents_a_skipped_day(aut, monkeypatch):
    """last_run is a completion time, so due-time drifts later by the run's own
    duration each cycle until it steps outside a one-hour window."""
    monkeypatch.setattr(aut, "_local_hour", lambda: 4)
    write_task(aut, 1, preferred_hours=[4], last_run=_iso(hours=23, minutes=20))
    t = read_task(aut, 1)
    assert aut._is_task_due(t, [t]) is True

    write_task(aut, 2, last_run=_iso(hours=23, minutes=20))  # no window, no slack
    t2 = read_task(aut, 2)
    assert aut._is_task_due(t2, [t2]) is False


# ── Silent-failure detector ──────────────────────────────────────────────────

def test_expected_error_patterns_suppress_known_indicators():
    """#48's dry-run is REQUIRED to raise FileNotFoundError while the graph is
    missing: 33 false positives in a week taught everyone to ignore the flag."""
    text = "Dry-run: rc=1, FileNotFoundError: _relationships.json — expected."
    assert autonomy._detect_silent_failures(text)
    assert autonomy._detect_silent_failures(text, ["FileNotFoundError"]) == []
    # Unrelated indicators still fire.
    other = "Traceback (most recent call last): boom"
    assert autonomy._detect_silent_failures(other, ["FileNotFoundError"])


def test_detector_default_behaviour_unchanged():
    assert autonomy._detect_silent_failures("exit code 3") 
    assert autonomy._detect_silent_failures("all good") == []
    assert autonomy._detect_silent_failures("") == []


# ── Frontmatter preservation ─────────────────────────────────────────────────

async def test_update_preserves_unknown_keys(aut):
    """Both writers rebuilt frontmatter from a fixed key list, silently
    destroying tags, stale_bypass_hours, expected_error_patterns and segment."""
    write_task(aut, 1, tags=["a", "b"], segment="autonomy",
               stale_bypass_hours=36, expected_error_patterns=["Foo"])
    aut._update_task_field(1, status="paused")
    t = read_task(aut, 1)
    assert t["tags"] == ["a", "b"]
    assert t["segment"] == "autonomy"
    assert float(t["stale_bypass_hours"]) == 36
    assert t["expected_error_patterns"] == ["Foo"]
    assert t["status"] == "paused"


# ── Health aggregation ───────────────────────────────────────────────────────

def test_compute_health_reclassifies_historical_phantom_successes():
    """Empty runs were written as status=success; the health view must not
    inherit that lie, and must attribute rows whose task_id is NULL."""
    # Newest first, matching list_runs_joined's ORDER BY completed_at DESC.
    rows = [
        # pool timeout: no task_id column, only the queue payload
        {"task_id": None, "queue_payload_json": json.dumps({"task_id": 1}),
         "status": "failed", "duration_seconds": 1800.0,
         "summary": "TimeoutError: exceeded max_duration_seconds=1800",
         "response_json": "", "meta_json": json.dumps({"pool_timeout": True}),
         "completed_at": "2026-09-03T12:00:00+00:00"},
        {"task_id": "1", "status": "success", "duration_seconds": 0.6,
         "summary": "(No response)", "response_json": "(No response)",
         "meta_json": None, "completed_at": "2026-09-03T11:00:00+00:00"},
        {"task_id": "1", "status": "success", "duration_seconds": 100.0,
         "summary": "ok", "response_json": "did work", "meta_json": None,
         "completed_at": "2026-09-03T10:00:00+00:00"},
    ]
    tasks = [{"id": 1, "name": "t1", "status": "up_next", "failure_count": 2}]
    h = autonomy.compute_health(rows, tasks, 7)
    t = h["tasks"][0]

    assert t["task_id"] == "1"
    assert t["runs"] == 3
    assert t["successes"] == 1
    assert t["failures"] == 2          # the empty "success" counts as a failure
    assert t["empty"] == 1
    assert t["timeouts"] == 1
    # Both most-recent runs failed; the streak stops at the older success.
    assert t["consecutive_failures"] == 2
    assert t["wasted_hours"] == pytest.approx(0.5, abs=0.01)
    assert h["fleet"]["runs"] == 3 and h["fleet"]["failures"] == 2


def test_compute_health_counts_an_interrupted_run_as_a_timeout():
    """#1137 clause 4. A run killed by a restart or a pool cancel is written by
    the boot-time recovery sweep with `status='interrupted'` and no timeout meta
    — it never reached a timeout, the process holding it died. Classifying
    timeouts only from `meta.timeout`/`pool_timeout`/summary text is what made
    every one of them invisible: the fleet reported zero timeouts and zero
    wasted hours while items were re-queued from scratch.

    The interrupted row is a failure as well as a timeout, so its wall clock
    lands in `wasted_hours`, which is the field that exists to catch it."""
    rows = [
        {"task_id": "39", "status": "interrupted", "duration_seconds": 900.0,
         "summary": "recovered: no live owner at pool start", "response_json": "",
         "meta_json": None, "completed_at": "2026-09-20T00:00:00+00:00"},
        {"task_id": "39", "status": "success", "duration_seconds": 100.0,
         "summary": "ok", "response_json": "did work", "meta_json": None,
         "completed_at": "2026-09-20T01:00:00+00:00"},
    ]
    tasks = [{"id": 39, "name": "t39", "status": "up_next"}]
    h = autonomy.compute_health(rows, tasks, 7)
    t = h["tasks"][0]

    assert t["timeouts"] == 1, "the killed run is not counted as a timeout"
    assert t["wasted_hours"] == pytest.approx(0.25, abs=0.01), (
        "the killed run's 900 s is not in wasted_hours")
    assert t["runs"] == 2 and t["successes"] == 1 and t["failures"] == 1
    assert t["fail_rate"] == pytest.approx(0.5)
    # The timeout is visible at fleet level too — that is the number the report
    # and the autonomy_health tool answer with.
    assert h["fleet"]["timeout_runs"] == 1
    assert h["fleet"]["wasted_hours"] == pytest.approx(0.25, abs=0.01)


def test_compute_health_counts_silent_and_lists_disabled_tasks():
    rows = [{"task_id": "5", "status": "success", "duration_seconds": 8.0,
             "summary": "[SILENT]", "response_json": "[SILENT]",
             "meta_json": json.dumps({"silent": True, "stop_reason": "stop"}),
             "completed_at": "2026-09-03T10:00:00+00:00"}]
    tasks = [{"id": 5, "name": "t5", "status": "up_next"},
             {"id": 9, "name": "t9", "status": "failed"},
             {"id": 8, "name": "t8", "status": "paused"}]
    h = autonomy.compute_health(rows, tasks, 7)
    assert h["tasks"][0]["silent"] == 1
    assert h["tasks"][0]["silent_rate"] == 1.0
    assert h["fleet"]["failed_tasks"] == ["9"]
    assert h["fleet"]["paused_tasks"] == ["8"]
    assert {t["task_id"] for t in h["idle_tasks"]} == {"9", "8"}


# ── Worker pool contract ─────────────────────────────────────────────────────

async def test_pool_timeout_records_the_task_id(tmp_path, monkeypatch):
    """pool.record_run omitted task_id on the timeout path, so 237 rows /
    73.6 GPU-hours were unattributable to any task."""
    from workers.queue import WorkQueue
    from workers.pool import WorkerPool
    import workers.sources as sources

    q = WorkQueue(tmp_path / "w.db")

    class FakeSource:
        NAME = "scheduled-task"

        @staticmethod
        async def enqueue_if_due(queue, cfg):
            return None

        @staticmethod
        async def execute(item):
            await asyncio.sleep(10)

    monkeypatch.setitem(sources.SOURCE_REGISTRY, "scheduled-task", FakeSource)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"scheduled-task": {"max_duration_seconds": 1}})
    q.enqueue(source="scheduled-task", kind="run", payload={"task_id": 7})

    pool = WorkerPool(q, slots=1)
    pool._running = True
    worker = asyncio.create_task(pool._worker_loop("worker-0"))
    await asyncio.sleep(2.5)
    pool._running = False
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    runs = q.list_runs(source="scheduled-task")
    assert runs and runs[0]["status"] == "failed"
    assert runs[0]["task_id"] == "7"
    assert json.loads(runs[0]["meta_json"])["pool_timeout"] is True


async def test_pool_honours_in_band_failure_without_queue_retry(tmp_path, monkeypatch):
    """Raising sent the item back through the queue's retry path, so one
    timeout became up to max_attempts full re-runs before the scheduler's own
    cooldown was consulted."""
    from workers.queue import WorkQueue
    from workers.pool import WorkerPool
    import workers.sources as sources

    q = WorkQueue(tmp_path / "w.db")

    class FakeSource:
        NAME = "scheduled-task"

        @staticmethod
        async def enqueue_if_due(queue, cfg):
            return None

        @staticmethod
        async def execute(item):
            return {"status": "failed", "summary": "timed out after 900s",
                    "task_id": "36", "meta": {"timeout": True}}

    monkeypatch.setitem(sources.SOURCE_REGISTRY, "scheduled-task", FakeSource)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"scheduled-task": {"max_duration_seconds": 60}})
    qid = q.enqueue(source="scheduled-task", kind="run", payload={"task_id": 36})

    pool = WorkerPool(q, slots=1)
    pool._running = True
    worker = asyncio.create_task(pool._worker_loop("worker-0"))
    await asyncio.sleep(1.0)
    pool._running = False
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    runs = q.list_runs(source="scheduled-task")
    assert runs and runs[0]["status"] == "failed" and runs[0]["task_id"] == "36"
    item = q.get(qid)
    assert item.state == "completed"   # not requeued
    assert item.attempts == 1


# ── secondary_enabled switch ─────────────────────────────────────────────────

def test_secondary_routes_to_primary_when_disabled(monkeypatch):
    """server.py stops the secondary process whenever secondary_enabled is
    false, so a task pinned to `secondary` must fall back rather than aim at a
    dead port. Everything else already used this helper; autonomy did not."""
    from app.config import CONFIG, resolve_model_alias
    from workers.sources.scheduled_task import _model_health_url

    monkeypatch.setitem(CONFIG, "secondary_enabled", False)
    assert resolve_model_alias("secondary") == "primary"
    assert _model_health_url("secondary").endswith("8096/health")

    monkeypatch.setitem(CONFIG, "secondary_enabled", True)
    assert resolve_model_alias("secondary") == "secondary"
    assert _model_health_url("secondary").endswith("8091/health")
    # primary is unaffected either way
    assert _model_health_url("primary").endswith("8096/health")


# ── #870: one reproducible dependency gate, one resolution input ─────────────
#
# The gate read `datetime.datetime.now` twice inside its own body and its two
# callers handed it two different task sets — dispatch the status-filtered
# runnable set, the Mission Control board every parsed task. So the gate was not
# a function of its inputs (nothing could ask "would this have been due at
# instant T?") and the two surfaces could print opposite answers for one task in
# one second. Every test below pins the instant through the ONE module-level
# clock helper, `autonomy._utcnow`, and never touches a stdlib datetime
# attribute.
#
# Red-for-the-right-reason, measured by checking out the base commit's source and
# re-running this section: most of these tests exercise API that did not exist
# (`now=`, `dependency_resolution_set`), so pre-fix they die on a TypeError or
# AttributeError, which is the honest outcome for new-API coverage.
# `test_paused_upstream_never_both_holds_and_dispatches` is the one written
# against only the old surface — it builds the board the way the endpoint built
# it before #870 — so pre-fix it fails on the disagreement assertion itself.

PIN = dt.datetime(2026, 9, 11, 12, 0, 0, tzinfo=dt.timezone.utc)
# Six hours after the upstream of `_stale_pair` last ran, i.e. inside that
# dependent's 12 h half-interval bound, where `PIN` is two days outside it. Used
# only to give one test two instants that the gate must answer differently.
AUX = PIN - dt.timedelta(days=2) + dt.timedelta(hours=6)


def _pin(aut, monkeypatch, when=PIN):
    """Replace the single module-level clock helper. Clause 2: one helper, and
    no patching of a stdlib `datetime` attribute anywhere in this section.

    The patch is STRICT on purpose. It used to pass `raising=False` so that a
    missing helper could not be the thing that failed a behavioural test — which
    also meant renaming `_utcnow` would have silently turned every pin in this
    section into a no-op, leaving one AST call-check as the only witness. A pin
    that pins nothing is worse than a failure, so the helper's existence is
    asserted here and a rename fails loudly, in every test in the section,
    naming the helper.
    """
    assert callable(getattr(aut, "_utcnow", None)), (
        "autonomy._utcnow is gone or not callable: the dependency gate's clock "
        "has no single indirection to pin, so no instant can be pinned")
    monkeypatch.setattr(aut, "_utcnow", lambda: when)
    return when


def _stale_pair(aut, up_status="paused", up_age_days=2, dep_age_days=3):
    """The reproduction from the item: upstream `paused` and 2 days stale,
    dependent `up_next` and 3 days stale, both `daily`."""
    write_task(aut, 1, status=up_status,
               last_run=(PIN - dt.timedelta(days=up_age_days)).isoformat())
    write_task(aut, 2, depends_on=1,
               last_run=(PIN - dt.timedelta(days=dep_age_days)).isoformat())


async def test_gate_is_a_function_of_its_inputs(aut, monkeypatch):
    """Clause 1. Two calls, the same two task dicts, the same pinned instant →
    the same value. Before #813 the gate built its own `now` twice, so this
    question could not even be asked, let alone answered twice the same way.

    The fixture straddles the freshness bound on purpose, because the first
    version of this test did not: all three of its calls landed on `False`, so a
    gate that ignored `now=` and read the module clock regardless would have
    passed it. Same two dicts, two instants, two answers here — `PIN` puts the
    upstream 2 days behind a 12 h half-interval bound (not met), while `AUX`, 42 h
    earlier, sits 6 h behind that same bound and after the dependent's own run
    (met). So the parameter is doing the work, and the helper is the only thing
    that supplies it when it is absent.

    The upstream is `up_next`, not the section default of `paused`: #558 made a
    parked upstream hold at EVERY instant, so with a parked one all three calls
    return False and the test would pass without the `now=` parameter doing
    anything. The straddle needs an upstream the gate is willing to consider."""
    _pin(aut, monkeypatch, when=AUX)
    _stale_pair(aut, up_status="up_next")
    tasks = [read_task(aut, 1), read_task(aut, 2)]
    first = aut._is_dependency_met(tasks[1], tasks, now=PIN)
    second = aut._is_dependency_met(tasks[1], tasks, now=PIN)
    assert first is False and second is False
    # Same dicts, the module clock's instant: a DIFFERENT answer, which is what
    # shows `now=` is honoured rather than decorative — and that when it is
    # absent the pinned helper, not the wall clock, is what the gate reads.
    assert aut._is_dependency_met(tasks[1], tasks) is True
    # Re-pin to the instant the explicit calls used and the helper reproduces
    # them exactly: reproducible across runs, not merely across calls.
    _pin(aut, monkeypatch, when=PIN)
    assert aut._is_dependency_met(tasks[1], tasks) is first
    # The two in-body wall-clock reads are gone; one indirection replaced them.
    # Read the CALLS, not the text: `_utcnow`'s own docstring quotes the literal,
    # and a source-text assertion would fail on someone rewording a comment.
    # #1538 split the gate in two — `_is_dependency_met` is the boolean projection
    # and `_dependency_refusal` holds the body that reads the instant — so walk
    # both, which keeps the rule over the whole dependency path instead of over
    # one name.
    calls: list[str] = []
    for fn in (aut._is_dependency_met, aut._dependency_refusal):
        tree = ast.parse(inspect.getsource(fn))
        calls += [ast.unparse(node.func) for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and node.func is not None]
    assert "datetime.datetime.now" not in calls, calls
    assert "_utcnow" in calls, calls


async def test_freshness_bound_asserted_from_both_sides(aut, monkeypatch):
    """Clause 3. A daily dependent's bound is `interval / 2` = 43200 s. One
    second inside the bound the dependency is met; one second outside it is not.
    A real-clock test cannot make that claim — the case sat exactly on a moving
    line, which is the flake #813 names."""
    _pin(aut, monkeypatch)
    inside = PIN - dt.timedelta(seconds=43200 - 1)    # 43199 s: inside
    outside = PIN - dt.timedelta(seconds=43200 + 1)   # 43201 s: outside
    stale = (PIN - dt.timedelta(days=3)).isoformat()
    write_task(aut, 1, last_run=inside.isoformat())
    write_task(aut, 3, last_run=outside.isoformat())
    write_task(aut, 2, depends_on=1, last_run=stale)
    write_task(aut, 4, depends_on=3, last_run=stale)
    board = [read_task(aut, i) for i in (1, 2, 3, 4)]
    by = {int(t["id"]): t for t in board}
    assert aut._is_dependency_met(by[2], board, now=PIN) is True
    assert aut._is_dependency_met(by[4], board, now=PIN) is False


@pytest.mark.parametrize("up_status", [
    "up_next", "in_progress", "failed", "paused", "draft", None])
async def test_board_and_scheduler_agree_for_every_upstream_status(
        aut, monkeypatch, up_status):
    """Clause 4. Every upstream status class, and the case where the
    `depends_on` id has no file at all: the board's hold reason and the
    scheduler's due decision must give one verdict, at one instant.

    What is pinned is the AGREEMENT — every row holds or none of them is
    believed. The expected column for the absent id moved on 2026-09-19: this row
    used to record `expect_held = False` with a note that the fail-open answer
    was #558's to move, and #558 moved it. Alan's ruling on the reopened item is
    that a `depends_on` naming no task file HOLDS its dependent (clause 3), so
    the no-file row now expects the hold for the same reason the `paused` and
    `draft` rows do. `test_the_rung_that_decides_a_dependent_is_the_rung_that_
    decides_a_run` in tests/test_autonomy_dependency_fail_closed.py is where the
    verdict itself is pinned, status by status; this test only refuses to let the
    two surfaces disagree about it."""
    _pin(aut, monkeypatch)
    if up_status is None:                       # depends_on points at nothing
        write_task(aut, 2, depends_on=1,
                   last_run=(PIN - dt.timedelta(days=3)).isoformat())
    else:
        _stale_pair(aut, up_status=up_status)
    # In every row the upstream either cannot run (#558) or ran 2 days ago — and
    # the dependent is daily, so the half-interval freshness bound is 12 h and
    # that is 40x past. Not met either way, and `stale_bypass_hours` is unset, so
    # nothing forwards past it.
    board = list(aut.dependency_resolution_set())
    due = [int(t["id"]) for t in aut.get_due_tasks(now=PIN)]
    dep = next(t for t in board if int(t["id"]) == 2)
    held = aut.hold_reason(dep, board, now=PIN)
    assert (2 in due) is not (held is not None), (
        f"upstream {up_status!r}: board said {held!r}, scheduler due={2 in due}")
    assert held == "waiting on #1" and 2 not in due, (
        f"upstream {up_status!r}: the scheduler dispatched a dependent whose "
        f"upstream cannot produce its input (board said {held!r})")


async def test_paused_upstream_never_both_holds_and_dispatches(aut, monkeypatch):
    """Clause 5 — the check that opens the item, and the one test in this
    section written against ONLY the pre-#870 surface so it can fail on the
    behaviour rather than on a missing function: the board's set is assembled the
    way the endpoint assembled it (`every parsed task file, whatever its status`)
    and passed in positionally. Pre-fix, run against the base commit's
    app/autonomy.py, the assertion below fires: the scheduler returned the dependent
    — a `paused` upstream was invisible to the set dispatch resolved against, so
    the lookup missed it and read as satisfied — while the same call stack
    returned `waiting on #1` for it. Verified that way, not asserted."""
    _pin(aut, monkeypatch)
    _stale_pair(aut)                            # upstream paused, 2 days stale
    board = [t for t in (aut._parse_task_file(p)
                         for p in sorted(aut.AUTONOMY_DIR.glob("*.md"))) if t]
    due = [int(t["id"]) for t in aut.get_due_tasks()]
    dep = next(t for t in board if int(t["id"]) == 2)
    held = aut.hold_reason(dep, board)
    assert not (held == "waiting on #1" and 2 in due), (
        f"board and scheduler disagreed at one instant: board={held!r}, "
        f"get_due_tasks={due}")
    # Positive control, in the same test, because the assertion above is
    # negative and would equally pass on a fixture where nothing is EVER due —
    # the shape that makes a green reproduction test prove nothing. Repair the
    # upstream (back to `up_next`, and 1 h old, inside the 12 h bound) and the
    # same two calls must now agree the other way: dispatched, and held by
    # nothing. The dependent is daily and last ran 3 days ago, so its own
    # interval is long past and the interval is not what is being tested here.
    write_task(aut, 1, last_run=(PIN - dt.timedelta(hours=1)).isoformat())
    board = [t for t in (aut._parse_task_file(p)
                         for p in sorted(aut.AUTONOMY_DIR.glob("*.md"))) if t]
    due = [int(t["id"]) for t in aut.get_due_tasks()]
    dep = next(t for t in board if int(t["id"]) == 2)
    held = aut.hold_reason(dep, board)
    assert 2 in due, f"repaired upstream, still not dispatched: held={held!r}, due={due}"
    assert held is None, f"dispatched while the board still holds it: {held!r}"


async def test_the_stall_alarm_shares_the_one_verdict(aut, monkeypatch, tmp_path):
    """Clause 4/5 across the worker seam. `_grossly_overdue` is the gate's third
    caller and the only one that runs in the worker pool process rather than the
    backend; it handed `_is_task_due` the runnable set to resolve `depends_on`
    with, so a `paused` upstream was invisible to the alarm exactly as it was to
    dispatch, and an unheld-dependent-forever read as a broken dispatch path.
    This calls the worker-side function itself, not a copy of its logic."""
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _grossly_overdue

    _pin(aut, monkeypatch)
    _stale_pair(aut)                              # upstream paused, 2 days stale
    # A genuinely stalled task, so the alarm returning nothing cannot pass this
    # test by being broken: hourly, last ran 10 days ago, nothing holding it.
    write_task(aut, 3, frequency="hourly",
               last_run=(PIN - dt.timedelta(days=10)).isoformat())
    q = WorkQueue(tmp_path / "w.db")

    # A bound pair, either side of `_STALL_INTERVAL_MULT * interval` (2.5 x 3600
    # = 9000 s) by one second. Both tasks are due; only the magnitude differs.
    # This is what pins the POOL's clock rather than assuming it: the alarm used
    # to read `_dt.datetime.now` locally for this comparison, and the real clock
    # is hours past PIN here, so both tasks would report overdue and the
    # one-second-outside case could only pass if the instant is the pinned one.
    bound = 9000
    write_task(aut, 4, frequency="hourly",
               last_run=(PIN - dt.timedelta(seconds=bound + 1)).isoformat())
    write_task(aut, 5, frequency="hourly",
               last_run=(PIN - dt.timedelta(seconds=bound - 1)).isoformat())

    alarm = _grossly_overdue(q)
    due = [int(t["id"]) for t in aut.get_due_tasks()]
    assert 3 in alarm, "the alarm stopped reporting a genuinely stalled task"
    assert 4 in alarm and 5 not in alarm, (
        f"the alarm is not answering at the pinned instant: "
        f"9001 s past reports={4 in alarm}, 8999 s past reports={5 in alarm}")
    assert 2 not in due and 2 not in alarm, (
        f"dispatch says due={2 in due} while the stall alarm says "
        f"{2 in alarm} — one gate, two answers")


async def test_both_gate_branches_under_one_pinned_instant(aut, monkeypatch):
    """Clause 7. The never-ran branch and the ran-but-stale branch, each with
    and without the `stale_bypass_hours` fail-forward, evaluated at ONE instant.

    The bypass pairs matter most: they differ only in how far `now` is from the
    upstream's `last_run`, and `now` used to be recomputed inside
    `_is_dependency_met` before being handed to `_dependency_bypassed` — which
    already took it as a parameter. If the instant were not the pinned one, the
    30-hour case would read ~40 hours against the real clock and both halves of
    each pair would come out True."""
    _pin(aut, monkeypatch)
    stale = (PIN - dt.timedelta(days=3)).isoformat()
    write_task(aut, 1, last_run="")                                     # never ran
    write_task(aut, 3, last_run=(PIN - dt.timedelta(hours=40)).isoformat())  # stale
    write_task(aut, 5, last_run=(PIN - dt.timedelta(hours=30)).isoformat())  # stale
    write_task(aut, 2, depends_on=1, last_run=stale)                    # no bypass
    write_task(aut=aut, task_id=6, depends_on=1, last_run=stale, stale_bypass_hours=36)
    write_task(aut, 4, depends_on=3, last_run=stale)                    # no bypass
    write_task(aut=aut, task_id=7, depends_on=3, last_run=stale, stale_bypass_hours=36)
    write_task(aut=aut, task_id=8, depends_on=5, last_run=stale, stale_bypass_hours=36)
    board = list(aut.dependency_resolution_set())
    by = {int(t["id"]): t for t in board}
    met = {d: aut._is_dependency_met(by[d], board, now=PIN) for d in (2, 4, 6, 7, 8)}
    # Never ran, no bypass window: not met, and the dependent waits.
    assert met[2] is False
    # Never ran, bypass set: the documented fail-forward answer is met.
    assert met[6] is True
    # Ran but stale past the half-interval bound, no bypass: not met.
    assert met[4] is False
    # Ran 40 h ago against a 36 h window: stale enough to forward. Met.
    assert met[7] is True
    # Ran 30 h ago against the same 36 h window: inside it. Not met. This is the
    # half that only holds if the evaluation used the pinned instant.
    assert met[8] is False


async def test_one_pool_tick_enqueues_exactly_what_the_board_calls_unheld(
        aut, monkeypatch, tmp_path):
    """#870 across the process seam: the worker's real tick, not a copy of it.

    Dispatch has three surfaces. `get_due_tasks` and the board endpoint are
    asserted against each other above; the third is the worker pool, whose
    `enqueue_if_due` imports `autonomy` inside the worker module, runs
    `get_due_tasks()` on an executor thread (scheduled_task.py:235) and writes
    the queue rows. Asserting the shared verdict only of an in-process function
    leaves the production claim — the pool enqueues what the board calls unheld —
    untested, so this drives the REAL coroutine against a real WorkQueue at one
    pinned instant. Only its out-of-process probes are stubbed: the vLLM health
    socket, the startup file scan and the Discord alert. `_state` is module-global
    and is reset so the tick cannot inherit an earlier test's stall streak and
    alert its way into a false failure.

    Every task here is past its OWN interval on purpose: `hold_reason` answers "is
    anything holding this" and has no "not due yet" branch, so `blocked is None`
    and "due" coincide only once nothing is sitting inside its window (#3 is
    every-15min and 20 min old, past its 900 s interval and still inside #4's
    hourly half-interval bound of 1800 s; #4 is hourly and 3 days old).
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    _stale_pair(aut)                              # #1 paused 2 d, #2 waits on it
    write_task(aut, 3, frequency="every-15min",
               last_run=(PIN - dt.timedelta(minutes=20)).isoformat())
    write_task(aut, 4, depends_on=3,
               last_run=(PIN - dt.timedelta(days=3)).isoformat())

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None)

    async def _no_alert(msg):
        raise AssertionError(f"a clean tick alerted: {msg}")

    monkeypatch.setattr(st, "_alert", _no_alert)
    monkeypatch.setattr(fw, "_alert", _no_alert)

    q = WorkQueue(tmp_path / "tick.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    enqueued = {str(i.payload.get("task_id")) for i in
                q.list_items(source="scheduled-task", limit=500)
                if i.state == "queued" and i.payload.get("task_id") is not None}
    board = list(aut.dependency_resolution_set())
    held = {str(t["id"]): aut.hold_reason(t, board, now=PIN) for t in board}
    unheld = {tid for tid, why in held.items() if why is None}
    assert enqueued == unheld, (
        f"one tick enqueued {sorted(enqueued)} while the board at the same "
        f"instant calls unheld {sorted(unheld)} (hold reasons: {held})")
    # Non-vacuous in both directions: the reproduction sits on the held side and
    # a satisfied dependent really reached the queue, so neither an empty queue
    # nor an always-enqueueing one can pass this.
    assert held["2"] == "waiting on #1" and "2" not in enqueued
    assert held["4"] is None and "4" in enqueued


# ── #421: a next_run-keyed stall assertion beside the due-ness alarm ─────────
#
# `_grossly_overdue` is the fleet's only stall detector and it is keyed on
# DUE-ness and on `last_run`, so its own three filters exclude the three shapes
# that actually went silent for 41 h (#51) and 60 h (#40) on 2026-09-07/08: a
# task blocked by an upstream whose run was never recorded is never DUE, a task
# that has never run has no `last_run`, and a task whose queue row is
# re-created every cycle reads as "starved for capacity, not stalled". The
# assertion added beside it is keyed on the task's own `next_run` and consults
# none of those three inputs, so it sees all of them. Every test in this section
# drives a SYNTHESIZED fleet: the live board currently has zero tasks past
# `next_run`, so a production-shaped test could not fail on the defect.

def _next_run_fleet(aut, *, control: bool = True):
    """Six tasks, one per shape, all `daily`, all read at the pinned `PIN`.

    `control=False` leaves out task 902, the one shape the OLD alarm does
    return. Tick-level tests need that: they assert an exact alert count, and
    the noisy alarm would otherwise add its own message on the same tick and
    make the count about two alarms instead of one.

    Ids are in the 900s so nothing here can collide with a real task id.
    `next_run` is the only field the new assertion reads; `last_run`, `status`
    and `depends_on` are set to the values that make each shape invisible to
    `_grossly_overdue`, and the same fleet is asserted against that alarm in the
    same test — so clause 6 ('the exclusions remain') cannot pass by being
    unexercised.
    """
    day = dt.timedelta(days=1)
    # Shape 1 (clause 1): `depends_on` an upstream 5 days stale against a 12 h
    # half-interval bound, so `_is_task_due` says False and the noisy alarm's
    # due-ness filter drops it before it can ever be counted.
    write_task(aut, 950, status="paused",
               last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN + 2 * day).isoformat())
    write_task(aut, 900, depends_on=950,
               last_run=(PIN - 6 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())
    # Shape 2 (clause 2): never ran, so `last_run` is null and the noisy
    # alarm's `if not last: continue` skips it outright.
    write_task(aut, 901, last_run=None,
               next_run=(PIN - 2 * day).isoformat())
    # Shape 3 (clause 3): a live queue row, added by the caller — the noisy
    # alarm's `if str(id) in active: continue` skips it.
    write_task(aut, 903, last_run=(PIN - 3 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())
    # Control (clause 6): due, 5 days grossly overdue, dependency-free, no
    # queue row — the one shape the noisy alarm does return, and still must.
    if control:
        write_task(aut, 902, last_run=(PIN - 5 * day).isoformat(),
                   next_run=(PIN - 4 * day).isoformat())
    # Clause 4: the one-interval bound, one second either side, each with an
    # ordinary `last_run` one period before its `next_run`. Only a pinned clock
    # can put a case 1 s from a one-day line, so these two pin the instant too.
    write_task(aut, 904,
               last_run=(PIN - dt.timedelta(seconds=2 * 86400 - 1)).isoformat(),
               next_run=(PIN - dt.timedelta(seconds=86400 - 1)).isoformat())
    write_task(aut, 905,
               last_run=(PIN - dt.timedelta(seconds=2 * 86400 + 1)).isoformat(),
               next_run=(PIN - dt.timedelta(seconds=86400 + 1)).isoformat())


def test_the_next_run_assertion_sees_the_three_shapes_the_stall_alarm_excludes(
        aut, monkeypatch, tmp_path):
    """Clauses 1, 2, 3, 4 and 6 on one synthesized board.

    Clause 6 is asserted here rather than in its own test on purpose: the old
    alarm is graded on the SAME fleet as the new one, so the three exclusions
    and the control are all exercised in the same breath as the new keys."""
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _grossly_overdue, _next_run_stalled

    _pin(aut, monkeypatch)
    _next_run_fleet(aut)
    q = WorkQueue(tmp_path / "nextrun.db")
    q.enqueue(source="scheduled-task", kind="run",
              payload={"task_id": 903, "name": "task903"},
              priority=30, dedup_key="scheduled-task:903")

    # Clause 6, first and unqualified: the noisy alarm is unchanged, down to
    # the three exclusions this item says to leave alone.
    assert _grossly_overdue(q) == [902], (
        "the existing alarm changed: it must still return the due, grossly "
        "overdue, dependency-free, queue-row-free control and nothing else")

    flagged = {e["id"]: e for e in _next_run_stalled(q)}
    for missing in (900, 901, 903):
        assert missing in flagged, f"shape {missing} is still invisible to the alarm"
    assert 902 in flagged, "the noisy alarm's own case disappeared from the new one"
    # Clause 4, and with it the pinned instant: 86399 s past `next_run` is
    # inside one period, 86401 s is past it.
    assert 904 not in flagged, "flagged a task less than one period past next_run"
    assert 905 in flagged, (
        "did not flag a task one second past one period — the bound is not "
        "answering at the pinned instant")
    # Clause 1's second half, stated as the clause states it: the task is
    # flagged EVEN THOUGH the scheduler's own due gate rejects it. If the
    # fixture ever stops being that case, this assertion says so instead of
    # letting the clause above pass vacuously.
    board = list(aut.dependency_resolution_set())
    t900 = next(t for t in board if int(t["id"]) == 900)
    assert aut._is_task_due(t900, board, now=PIN) is False, (
        "the fixture is no longer a dependency-blocked case, so the clause "
        "about _is_task_due returning False is not being tested")
    # Clause 3's second half: the queue-row shape is flagged with its queue
    # state carried, not silently merged with the un-queued ones.
    assert flagged[903]["queued"] is True and flagged[900]["queued"] is False


async def test_the_next_run_alert_carries_the_hold_reason_and_fires_low_frequency(
        aut, monkeypatch, tmp_path):
    """Clauses 1, 2 and 5 across the executor seam, plus the low-frequency half.

    Drives the real `enqueue_if_due` coroutine tick after tick the way the pool
    calls it, stubbing only what leaves the process: the vLLM health socket and
    the Discord alert. "Low-frequency" is part of the acceptance contract — the
    alarm this one must not disturb needs 5 ticks and a 6 h cooldown, so the
    quieter one is asserted to confirm across ticks and to respect its own
    cooldown, not assumed to."""
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    # No control task: task 902 is the one shape the noisy alarm returns, and
    # this test counts alerts, so leaving it in would make the expected count a
    # sum of two alarms. Its own alarm is pinned unchanged by
    # test_the_stall_alarm_shares_the_one_verdict and again in the test above.
    _next_run_fleet(aut, control=False)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)
    q = WorkQueue(tmp_path / "nextrun-tick.db")
    ticks = fw._STALL_NEXTRUN_TICKS

    for _ in range(ticks - 1):
        await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert not alerts, (
        f"alerted on tick {len(alerts)} of {ticks} — the new assertion does not "
        f"confirm across ticks the way the alarm beside it does")
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, f"expected exactly one alert on tick {ticks}, got {len(alerts)}"
    for _ in range(ticks):
        await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        "re-alerted inside its own cooldown — that is the noisy alarm's failure")

    msg = alerts[0]
    # The count above is only about the NEW alarm if the old one stayed silent
    # on this fleet — assert that rather than trusting `control=False`.
    assert all("Autonomy scheduler may be stalled" not in m for m in alerts), alerts
    # Clause 5: the message carries the string `autonomy.hold_reason` returns,
    # not a paraphrase, so a change to that function surfaces here.
    board = list(aut.dependency_resolution_set())
    t900 = next(t for t in board if int(t["id"]) == 900)
    reason = aut.hold_reason(t900, board, now=PIN)
    assert reason == "waiting on #950", f"fixture drifted: hold reason is {reason!r}"
    assert "900" in msg and reason in msg, f"task 900 flagged without its reason: {msg}"
    # The never-ran task is held by nothing, so it must say so instead of
    # printing an empty reason: a stall message nobody can act on is the defect
    # this item is about.
    assert "901" in msg and "nothing holds it" in msg, (
        f"never-run task flagged without an actionable reason: {msg}")


async def test_the_pool_reaches_the_next_run_assertion_through_the_registry(
        aut, monkeypatch, tmp_path):
    """The seam the code graph cannot see, crossed for real.

    `graph_affected(enqueue_if_due)` returns ZERO dependents: the pool never
    names this function, it dispatches `source.enqueue_if_due(...)` by attribute
    off `SOURCE_REGISTRY` (workers/pool.py:572). Every assertion made by calling
    the coroutine directly is therefore an assertion about a caller production
    does not have. This registers the real module and lets the real scheduler
    loop find it.

    The streak is seeded one tick short because the pool's loop is 60 s a tick
    and a test may not wait five minutes — carrying state across ticks is
    exactly what the module-global `_state` does between real ticks. Nothing in
    this fleet is due, so the pool's worker loop has nothing to claim and
    `run_task` is never reached; the assertion that the queue stayed empty is
    what proves that, and it is also what makes driving a real pool safe here."""
    from workers.queue import WorkQueue
    # `from workers import sources`: the patch below WRAPS the registry's own entry, so
    # this has to name the same registry dict `workers/pool.py:953` imports by name
    # inside `_scheduler_pass` and indexes with `entry["enqueue_if_due"]`.
    from workers import sources
    import workers.sources.scheduled_task as st
    from workers.pool import WorkerPool

    _pin(aut, monkeypatch)
    day = dt.timedelta(days=1)
    write_task(aut, 950, status="paused",
               last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN + 2 * day).isoformat())
    write_task(aut, 900, depends_on=950,
               last_run=(PIN - 6 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=fw._STALL_NEXTRUN_TICKS - 1,
               nextrun_alerted_at=None)
    alerts: list[str] = []
    registry_calls: list[int] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)
    # Count the call on the object the registry holds, because the pool reaches the
    # coroutine by ATTRIBUTE off that object (`pool.py:963`,
    # `await source.enqueue_if_due(...)`) inside a `try` that swallows everything: a
    # registry entry that resolved to the wrong thing, or an attribute that is not
    # awaitable, leaves no trace. Until #1682 the alert below proved the dispatch
    # anyway — the alarm lived inside the call — so nothing else witnessed this seam,
    # and that is the only reason the counted call is here now.
    real_enqueue = st.enqueue_if_due

    async def _counting_enqueue(queue, src_cfg):
        registry_calls.append(1)
        await real_enqueue(queue, src_cfg)

    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {"scheduled-task": st},
                        raising=False)
    monkeypatch.setattr(st, "enqueue_if_due", _counting_enqueue)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {
        "scheduled-task": {"enabled": True, "interval_seconds": 0,
                           "max_duration_seconds": 60}}, raising=False)

    q = WorkQueue(tmp_path / "pool.db")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        for _ in range(300):
            if alerts and registry_calls:
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()

    assert registry_calls, (
        "the pool's scheduler loop never dispatched the scheduled-task source through "
        "its `SOURCE_REGISTRY` entry — #1108's bug, which is what this test exists to "
        "catch, and which the alert below stopped witnessing when #1682 moved the "
        "alarms onto the loop's own seat in front of the per-source `try`")
    assert alerts, ("the pool's own scheduler loop never reached the next_run "
                    "assertion — it would be dead code in production")
    assert "900" in alerts[0] and "waiting on #950" in alerts[0], alerts[0]
    assert not q.list_items(source="scheduled-task", limit=50), (
        "a dependency-blocked task reached the queue; this test would then "
        "have executed it")


# ── #1121: the stall scan must see the statuses that stop a task ─────────────
#
# `_next_run_stalled` iterated the whole resolution set and then dropped every
# task whose status was not `up_next`, so `draft`, `paused` and `failed` — the
# statuses that STOP a task — were invisible to the one mechanism built to catch
# a stall. #68 `Email & Calendar Triage` (frequency `every-15min`, the fleet's
# highest-volume task) went dark on an unattributed `up_next -> draft` flip while
# that alarm reported zero stalls; measured 2026-09-18 on the live board it sits
# 42.1 h past its own `next_run`, a gap_ratio of 168 periods, and the shipped
# scan returns `[]`. `autonomy_health` had no elapsed-time field at all, so the
# same call scored #68 `runs 30 / successes 30 / fail_rate 0.0` over a 1-day
# window and listed it in no failure, idle or gap list.
#
# Both halves now read one predicate, `autonomy.next_run_gap`, so the alert and
# the fleet report cannot call the same board two different things.

def _status_fleet(aut):
    """Six tasks, one per shape, all read at the pinned `PIN`. Ids in the 900s.

    906/907 are the case the filter swallowed: a `draft` task shaped like #68
    and a `paused` task, each far past its own `next_run`. 908 is clause 5's
    control — `up_next`, on cadence, half a period past `next_run`, and flagged
    nowhere. 909/910 are the two never-run shapes clause 4 must tell apart: a
    daily job three periods overdue and a weekly job whose `next_run` is still
    five days off. 911 is a `draft` task that is NOT overdue, because a
    deliberate stop is not itself a stall and the widening must not say it is.
    902 is the noisy alarm's own control, reused from `_next_run_fleet` with the
    same stamps, so clause 5's "unchanged" is asserted against a case that is
    known to fire rather than against an empty list."""
    day = dt.timedelta(days=1)
    write_task(aut, 906, status="draft", frequency="every-15min",
               last_run=(PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=12, minutes=15)).isoformat())
    write_task(aut, 907, status="paused",
               last_run=(PIN - 3 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())
    write_task(aut, 908, frequency="hourly",
               last_run=(PIN - dt.timedelta(minutes=40)).isoformat(),
               next_run=(PIN - dt.timedelta(minutes=30)).isoformat())
    write_task(aut, 909, last_run=None, next_run=(PIN - 3 * day).isoformat())
    write_task(aut, 910, frequency="weekly", last_run=None,
               next_run=(PIN + 5 * day).isoformat())
    write_task(aut, 911, status="draft", frequency="weekly",
               last_run=(PIN - 2 * day).isoformat(),
               next_run=(PIN + 5 * day).isoformat())
    write_task(aut, 902, last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN - 4 * day).isoformat())


def test_the_stall_scan_flags_a_draft_task_and_names_its_status(
        aut, monkeypatch, tmp_path):
    """Clauses 1 and 5, plus the never-run shapes clause 4 has to separate.

    Pre-fix this fails on the first assertion: 906 and 907 were dropped by the
    status filter, so the flagged set was {902, 909} and a board containing only
    non-`up_next` tasks returned `[]` — which is exactly what the shipped alarm
    returned for the live board while #68 was ~168 periods late."""
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _grossly_overdue, _next_run_stalled

    _pin(aut, monkeypatch)
    _status_fleet(aut)
    q = WorkQueue(tmp_path / "status-stall.db")

    flagged = {e["id"]: e for e in _next_run_stalled(q)}
    assert flagged[906]["status"] == "draft", (
        "a draft task more than one period past its next_run is still invisible "
        "to the stall scan — the filter this item exists to remove")
    assert flagged[906]["hold"] == "draft", (
        "the carried reason is not the string autonomy.hold_reason returns for a "
        f"draft task: {flagged[906]['hold']!r}")
    assert flagged[907]["status"] == flagged[907]["hold"] == "paused"
    assert {906, 907, 909, 902} <= set(flagged), (
        f"stall set is {sorted(flagged)} — every shape the scan should see must "
        "be in it")

    # Clause 4's two never-run shapes, separated at the row level: the daily job
    # that has never run is 3 periods past and IS flagged; the weekly job that
    # has never run is 0.0 and is not. `never_run` is True for both, so it is the
    # gap_ratio that tells an overdue job from one that was never due.
    assert flagged[909]["gap_ratio"] == pytest.approx(3.0, abs=0.01)
    assert 910 not in flagged, "flagged a weekly task whose next_run is ahead"
    assert 911 not in flagged, ("flagged a draft task that is not past its own "
                                "next_run — a deliberate stop is not a stall")

    # Clause 5, both directions in one line: widening the scan must not move the
    # due-ness alarm. It still returns its own control 902, and only 902 —
    # `draft`/`paused` are outside `_all_runnable_tasks`, the hourly control is
    # inside its interval, and neither never-run task has a `last_run`.
    assert _grossly_overdue(q) == [902], (
        "the widened scan leaked into the noisy alarm")

    # And the same predicate the scan used, read directly: the bound is still
    # STRICTLY one interval, so 908 (half a period) is nowhere near it.
    board = list(aut.dependency_resolution_set())
    t908 = next(t for t in board if int(t["id"]) == 908)
    assert aut.next_run_gap(t908, now=PIN)["past_next_run"] is False
    assert 908 not in flagged, "flagged an up_next task less than one period late"


async def test_the_widened_alert_names_the_draft_task_and_its_status(
        aut, monkeypatch, tmp_path):
    """Clause 2 across the executor seam, on a board nothing else can flag.

    Only the #68-shaped draft task on the board, so the flagged set is entirely
    non-`up_next`: pre-fix this test gets zero alerts on every tick and the
    message it does not produce obviously cannot name a status. The count phrase
    is asserted too, because the alert used to read `N up_next task(s)`
    unconditionally — an alert that misdescribes its own contents is the same
    defect one level up."""
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    write_task(aut, 906, status="draft", frequency="every-15min",
               last_run=(PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=12, minutes=15)).isoformat())
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)
    q = WorkQueue(tmp_path / "draft-alert.db")
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await scheduler_tick(q, {"max_duration_seconds": 1800})

    assert len(alerts) == 1, f"expected one alert on the confirm tick, got {alerts}"
    msg = alerts[0]
    assert "#906" in msg, f"the draft task is not named in the alert: {msg}"
    assert "held: draft" in msg, (
        f"the alert does not carry the status as its reason: {msg}")
    assert msg.startswith("1 draft task(s)"), (
        f"the count line does not describe the statuses it flagged: {msg}")
    assert "up_next task(s)" not in msg, (
        f"the message still asserts the old scope while flagging a draft task: {msg}")
    assert "Autonomy scheduler may be stalled" not in msg, (
        "the due-ness alarm fired on a board with no runnable task")


def test_next_run_gap_is_the_single_predicate_both_surfaces_share(aut, monkeypatch):
    """The arithmetic both #1121 halves read, at its three bounds.

    `gap_ratio` is measured against `last_run` — the reference the item's clause
    3 names — and the stall bound against `next_run`, because a last_run-based
    ratio crosses 1.0 the moment a task becomes due: measured on the live board
    2026-09-18, the healthy nightly task #51 reads gap_ratio 1.01 on that
    reference while #68 reads 169.4, so `gap_ratio > 1` as an alarm would fire on
    every on-cadence job. This test pins that the two are NOT conflated."""
    _pin(aut, monkeypatch)
    day = dt.timedelta(days=1)
    write_task(aut, 920, frequency="daily",
               last_run=(PIN - dt.timedelta(hours=25)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=1)).isoformat())
    write_task(aut, 921, frequency="weekly",
               last_run=(PIN - 2 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())
    write_task(aut, 922, frequency="bogus",
               last_run=(PIN - 9 * day).isoformat())
    board = {int(t["id"]): t for t in aut.dependency_resolution_set()}

    g920 = aut.next_run_gap(board[920], now=PIN)
    assert g920["expected_interval_seconds"] == 86400
    assert g920["hours_since_last_run"] == pytest.approx(25.0, abs=0.01)
    assert g920["gap_ratio"] == pytest.approx(25 / 24, abs=0.01)
    # One hour past next_run against a one-day period: inside the bound, so a
    # task on cadence inside its own window is never a stall. That is the
    # difference between this alarm and the noisy one.
    assert g920["past_next_run"] is False, (
        "the stall bound moved off the strict one-interval next_run test")
    assert g920["never_run"] is False

    # Two days past `next_run` against a SEVEN-day period is still inside one
    # period, so the widened scan does not flag it. This is the bound clause 5
    # leans on: widening which statuses are scanned did not widen how late a task
    # has to be, and a weekly job cannot be made to look stalled by a bad week.
    g921 = aut.next_run_gap(board[921], now=PIN)
    assert g921["past_next_run"] is False, (
        "flagged a weekly task 2 days past next_run — the bound is one full "
        "interval, not one calendar day")
    assert g921["gap_ratio"] == pytest.approx(2 / 7, abs=0.01)

    # A frequency the parser does not know yields no verdict, not a healthy one:
    # a denominator of None must never become a 0.0 gap.
    g922 = aut.next_run_gap(board[922], now=PIN)
    assert g922["gap_ratio"] is None and g922["past_next_run"] is False
    assert g922["hours_since_last_run"] == pytest.approx(216.0, abs=0.01)


def test_health_reports_the_real_68_gap_alongside_a_passing_fail_rate(aut, monkeypatch):
    """Clauses 3 and 4 on #68's real row shape: 30 successes in the window, dark
    for half of it.

    `compute_health` is given `now=` so the elapsed arithmetic is askable at a
    chosen instant instead of at whatever wall clock the suite runs on. The
    window contains only successes — that is the whole point: `fail_rate 0.0`
    must not be able to cover a task that has stopped running, which is what the
    2026-09-17 `autonomy_health(days=1)` call did to #68."""
    _pin(aut, monkeypatch)
    minutes = dt.timedelta(minutes=15)
    write_task(aut, 968, status="draft", name="Email Calendar Triage",
               frequency="every-15min",
               last_run=(PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=12, minutes=15)).isoformat())
    rows = [{"task_id": "968", "status": "success", "duration_seconds": 60.0,
             "summary": "ok", "response_json": "did work", "meta_json": None,
             # The 30 runs sit BEFORE the 12.5 h dark period, the way #68's did:
             # the window holds only successes, then the task stops, and the
             # window still cannot see the stopping.
             "completed_at": (PIN - dt.timedelta(hours=13) - i * minutes).isoformat()}
            for i in range(30)]
    tasks = list(aut.dependency_resolution_set())
    h = autonomy.compute_health(rows, tasks, 1, now=PIN)

    row = next(t for t in h["tasks"] if t["task_id"] == "968")
    assert row["runs"] == 30 and row["fail_rate"] == 0.0, (
        "the fixture stopped being the passing-rate case")
    assert row["expected_interval_seconds"] == 900
    assert row["hours_since_last_run"] == pytest.approx(12.5, abs=0.01)
    assert row["gap_ratio"] >= 40, (
        f"gap_ratio {row['gap_ratio']} is not the ≥ 40 the item's clause 3 "
        "requires for a 12.5 h gap at every-15min")
    assert row["never_run"] is False

    stalled = {s["task_id"]: s for s in h["stalled"]}
    assert "968" in stalled, (
        f"a task 50 periods past its next_run is absent from the stalled list: "
        f"{sorted(stalled)}")
    assert stalled["968"]["fail_rate"] == 0.0 and stalled["968"]["runs_in_window"] == 30, (
        "the stalled entry was filtered out by a passing rate rather than carried "
        "alongside it")
    assert stalled["968"]["hold"] == "draft"
    assert stalled["968"]["gap_ratio"] == row["gap_ratio"], (
        "the stalled entry and the per-task row computed the same task's gap "
        "differently — the two surfaces must read one predicate")

    # Window-independence, asserted rather than asserted-by-construction: an
    # identical task with NO rows in the window carries the same gap fields.
    write_task(aut, 969, status="draft", frequency="every-15min",
               last_run=(PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=12, minutes=15)).isoformat())
    h2 = autonomy.compute_health(rows, list(aut.dependency_resolution_set()), 1, now=PIN)
    idle = next(t for t in h2["idle_tasks"] if t["task_id"] == "969")
    assert idle["runs"] == 0
    assert (idle["hours_since_last_run"], idle["gap_ratio"]) == (
        row["hours_since_last_run"], row["gap_ratio"]), (
        "the gap fields depend on how many rows fell in the window; they must "
        "come from the task's own stamps")


def test_health_distinguishes_a_never_run_overdue_task_from_a_weekly_one_not_due(
        aut, monkeypatch):
    """Clause 4's second half: `run_count: 0` alone cannot say which of the two
    shapes it is, so both fields have to be on the row."""
    _pin(aut, monkeypatch)
    day = dt.timedelta(days=1)
    write_task(aut, 909, last_run=None, next_run=(PIN - 3 * day).isoformat())
    write_task(aut, 910, frequency="weekly", last_run=None,
               next_run=(PIN + 5 * day).isoformat())
    h = autonomy.compute_health([], list(aut.dependency_resolution_set()), 1, now=PIN)

    rows = {t["task_id"]: t for t in h["idle_tasks"]}
    assert rows["909"]["never_run"] is True and rows["910"]["never_run"] is True
    assert rows["909"]["gap_ratio"] == pytest.approx(3.0, abs=0.01)
    assert rows["910"]["gap_ratio"] == 0.0, (
        "a weekly task whose next_run is still ahead read as late")
    assert rows["909"]["hours_since_last_run"] is None, (
        "never-ran reported an elapsed time it cannot know")
    stalled = {s["task_id"] for s in h["stalled"]}
    assert stalled == {"909"}, (
        f"stalled set {sorted(stalled)} does not separate an overdue never-run "
        "daily task from a weekly task that was never due")


def test_the_health_payload_keeps_every_key_today_s_consumers_read(aut, monkeypatch):
    """Clause 5 on #1401: the clamp fields are added, nothing is renamed or re-typed.

    Three readers take this payload apart today — `web/src/api.ts:1251`,
    `agent_mcp/autonomy.py:418-440` and the arch-review prompt at
    `workers/sources/arch_review.py:873-874` — and the item's clause 3 says they
    keep working unchanged. `old_fleet_keys` is the fleet block's shape as
    measured on live state on 2026-09-23 before the change, so the containment
    assertion is containment against a real snapshot, not against a wish: the
    two clamp keys are allowed in, and any other difference fails naming itself.

    The other half of the clause is that dispatch never reads this payload, so
    `compute_health` has to stay callable exactly as it was called — three
    positional arguments, no new required parameter — and produce the same key
    set whether or not the caller knows about `oldest_input`.
    """
    _pin(aut, monkeypatch)
    write_task(aut, 970, frequency="daily",
               last_run=(PIN - dt.timedelta(hours=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=30)).isoformat())
    write_task(aut, 971, frequency="weekly", last_run=None,
               next_run=(PIN + dt.timedelta(days=3)).isoformat())
    rows = [{"task_id": "970", "status": "success", "duration_seconds": 60.0,
             "summary": "ok", "response_json": "did work", "meta_json": None,
             "completed_at": (PIN - dt.timedelta(hours=2)).isoformat()}]
    old_fleet_keys = {
        "runs", "failures", "fail_rate", "gpu_hours", "wasted_hours",
        "empty_runs", "timeout_runs", "claims_checked", "claims_verified",
        "claims_refuted", "claims_insufficient", "runs_with_bundle",
        "runs_without_bundle", "refuted_or_insufficient_rate", "active_tasks",
        "failed_tasks", "paused_tasks",
    }
    old_task_keys = {"task_id", "runs", "failures", "fail_rate", "silent_rate",
                     "gpu_hours", "wasted_hours", "last_run", "never_run",
                     "gap_ratio", "hours_since_last_run", "expected_interval_seconds"}

    h = autonomy.compute_health(rows, list(aut.dependency_resolution_set()), 1, now=PIN)

    assert old_fleet_keys <= set(h["fleet"]), (
        f"the fleet block lost {sorted(old_fleet_keys - set(h['fleet']))}")
    # Six keys have been let in since that snapshot, each by a named decision
    # rather than silently: #1401's two clamp keys, #713's
    # `evidence_unevaluable_reason` — the sentence explaining a null
    # `refuted_or_insufficient_rate` — #1807's `task_failures` /
    # `infra_failures`, which split `failures` by who owns it, and #2619's
    # `script_alarm_runs`. `failures` and `fail_rate` are untouched by that
    # split, so every consumer reading the headline number reads the same number
    # as before; the two new keys exist because a fleet reporting `failures: 25`
    # cannot say whether 25 tasks are broken or the box was down, and the second
    # is what a 13-second `ToolDiscoveryError` in a landing window started being
    # counted as. `script_alarm_runs` joins for the reason the first five cannot
    # cover: a nightly whose own script exited 2 three nights running
    # (knowledge-health 2026-10-10..12) leaves `failures`, `fail_rate`,
    # `silent_rate` and `consecutive_failures` all clean, because the runner
    # records the TURN and the exit code died inside it — so containment here is
    # what keeps that blind spot from being added by the same route as a
    # rename. The new key is additive and every pre-snapshot key keeps its
    # meaning, which is the property clause 5 of #1401 actually defends.
    # The fleet rate stopped being its own sum (#713) precisely so it could not
    # disagree with the artifact rollup, and a null a consumer cannot explain is
    # the trap #1401 exists to close. Anything else this set grows by fails here
    # naming itself, which is what the containment assertion is for.
    #
    # #4664's `max_turns_runs` joins on #2619's argument, not a new one: a run the
    # harness cut off at its turn cap is recorded `success` whenever its task
    # declares no `output_artifact` (#3596/#3623, unchanged), so #74's two cap
    # deaths left `failures`, `timeout_runs` and `empty_runs` at their clean values
    # and the watchdog read a clean night. Clause 1 of that item is exactly this
    # growth — "the `fleet` block carries a `max_turns_runs` key summed from the
    # per-task rows … while `failures`, `timeout_runs` and `empty_runs` keep the
    # values they have today" — and the sum is asserted one node above this file's
    # route half, in `tests/test_autonomy_health_stall_api.py`. Additive again: no
    # pre-snapshot key changed its meaning, so the three readers clause 5 protects
    # read their own numbers unchanged.
    assert set(h["fleet"]) - old_fleet_keys == {
        "oldest_input", "window_clamped_to_hours", "evidence_unevaluable_reason",
        "task_failures", "infra_failures", "script_alarm_runs",
        "max_turns_runs",
        # #4920: the dead-surface count, admitted for the reason the four above were:
        # a run booked `success` whose every tool call was refused
        # `server '…' not open` had no column anywhere, so task #94's 2026-12-06
        # 13.7 s dispatch — two refused calls, "Task #94 did not run." — was a
        # visibly clean fleet night. It is NOT part of #1807's split: these rows are
        # successes, so they are in `failures` never at all, and folding them into
        # `infra_failures` would silently re-cut #1085's ceiling.
        "tool_surface_unavailable_runs",
        # #5029: monitor-mode runs whose source was unchanged, so no session
        # opened. Successes, additive like the two above: no pre-snapshot key
        # changed meaning, and without it a watcher that skips most days reads as
        # a task that ran and did nothing.
        "no_change_runs"}, (
        f"the fleet block gained {sorted(set(h['fleet']) - old_fleet_keys)} — "
        "the clause permits the two clamp keys, #713's unevaluable reason, "
        "#1807's infra/task split, #2619's script_alarm_runs, #4664's "
        "max_turns_runs, #4920's tool_surface_unavailable_runs and #5029's "
        "no_change_runs")
    assert isinstance(h["fleet"]["runs"], int)
    assert isinstance(h["fleet"]["fail_rate"], float)
    assert h["fleet"]["runs"] == sum(t["runs"] for t in h["tasks"]), (
        "the fleet count stopped being the sum of the per-task counts. Measured "
        "on live state 2026-09-23: fleet.runs == 23 == sum(tasks[].runs), with "
        "the idle rows contributing nothing — that is why nulling an idle rate "
        "could not move the headline number")

    ran = next(t for t in h["tasks"] if t["task_id"] == "970")
    assert old_task_keys <= set(ran), (
        f"the per-task row lost {sorted(old_task_keys - set(ran))}")
    assert ran["fail_rate"] == 0.0 and ran["silent_rate"] == 0.0, (
        "a row WITH runs lost the numeric rates clause 4 says it keeps")

    idle = next(t for t in h["idle_tasks"] if t["task_id"] == "971")
    assert idle["fail_rate"] is None and idle["silent_rate"] is None
    assert idle["never_run"] is True and "last_run" in idle, (
        "the idle row's own stamps are the reason it is on the board; the "
        "change nulls a rate it cannot compute, not the history it has")

    stalled = {s["task_id"]: s for s in h["stalled"]}
    assert "970" in stalled, "a task 30 h past next_run at daily is missing from stalled"
    assert stalled["970"]["fail_rate"] == 0.0 and stalled["970"]["runs_in_window"] == 1
    assert {"hold", "gap_ratio", "hours_past_next_run"} <= set(stalled["970"])

    same = autonomy.compute_health(rows, list(aut.dependency_resolution_set()), 1)
    assert set(same["fleet"]) == set(h["fleet"]), (
        "the payload's key set depends on whether the caller passed "
        "`oldest_input`, so a caller that has not been updated sees a different "
        "shape than one that has")


# ── #832: a declared output artifact is evidence for run status ───────────────
#
# Five recorded runs (2026-09-11 #38, 09-14 #57, 09-16 #39, 09-17 #39 twice)
# share one shape: the agent loop ended on a tool call, so the
# terminal assistant block was empty; run status was derived from that block
# alone; and the deliverable the run had actually written disagreed. Advancing
# `last_run` on a recorded failure never happened, so `_is_dependency_met` —
# which consumes only `last_run` — saw a dead upstream, and the dependent waited
# for a duplicate GPU run.


def _query_ending_on_a_tool_call(artifact, nbytes):
    """Stand-in agent loop: one tool call, the artifact landing on disk, then a
    turn-capped result with NO text — the shape of all five instances:
    `stop_reason: max_turns`, `empty: true`, `saw_tool_call: true`, work done.

    The artifact is written *inside* the run, between the tool call and the
    result, because the property under test is "this run wrote it": a file the
    fixture stamped before the run started is the opposite property (clause 4's
    stale case) and must be refused.
    """
    async def _rq(messages, options):
        yield {"type": "tool_call", "id": "c1", "name": "Write", "input": {}}
        if artifact is not None and nbytes:
            # The run must not be instantaneous: with `started_at ==
            # completed_at`, the assertions that `last_run` equals the run's
            # COMPLETION and that it equals its START become one assertion, and
            # a recorder that stamps the start would pass the completion test.
            # 20 ms separates the two stamps by more than the clock's grain.
            await asyncio.sleep(0.02)
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(b"x" * nbytes)
        yield {"type": "tool_result", "call_id": "c1", "content": "written"}
        yield {"type": "result", "stop_reason": "max_turns", "num_turns": 61,
               "usage": {"output_tokens": 52579}}
    return _rq


async def _run_empty_terminal(aut, monkeypatch, tmp_path, *, task_id=39,
                              declared=None, artifact=None, nbytes=4096,
                              failure_count=0, **fm):
    """Write task `task_id`, run it to an empty terminal text, return its result.

    `declared` is the task's `output_artifact` front-matter value (None = it
    declares nothing); `artifact` the file it actually leaves behind (None =
    nothing); `nbytes` that file's size; `failure_count` the retry state the task
    is in when the run starts — seeded non-zero wherever the assertion is about
    the counter being RESET, because seeding 0 makes "it went to 0" undecidable.
    """
    monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False,
                        raising=False)
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
    write_task(aut, task_id, timeout_seconds=300, failure_count=failure_count,
               **({"output_artifact": str(declared)} if declared else {}), **fm)
    monkeypatch.setattr("app.harness.run_query",
                        _query_ending_on_a_tool_call(artifact, nbytes))
    return await aut.run_task(task_id)


def _one_record(aut, task_id):
    """(front matter, whole file) for the single run record written."""
    files = list((aut.AUTONOMY_RUNS_DIR / str(task_id)).glob("run_*.md"))
    assert len(files) == 1, [p.name for p in files]
    text = files[0].read_text(encoding="utf-8")
    head, fm, body = text.split("---\n", 2)
    assert head == ""
    return yaml.safe_load(fm), body


async def test_an_empty_terminal_run_with_a_fresh_artifact_advances_last_run(
        aut, monkeypatch, tmp_path):
    """Clause 1. The 2026-09-17 replay: #39 ran 615.7 s over 61 turns, wrote its
    complete knowledge write (8,918 B), and ended with no terminal text. It was
    recorded `failed`, `last_run` stayed a day old, and the chain waited on a
    retry that happened to sign off with prose.
    """
    art = tmp_path / "artifacts" / "knowledge-write-2026-09-17.md"
    # Seeded at 2 because `2 -> 0` is a fact about the recorder while `0 -> 0`
    # is a fact about the fixture: the artifact path never increments the
    # counter, so a task starting at 0 would still read 0 with the reset deleted.
    # 2 is also the state that matters — two prior failures is two wasted GPU
    # runs spent on the same phantom, which is what this clause stops spending.
    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=39,
                                    declared=art, artifact=art, nbytes=8918,
                                    failure_count=2)

    assert out["success"] is True
    task = read_task(aut, 39)
    assert task["status"] == "up_next"
    assert int(task["failure_count"]) == 0, (
        "a run that produced its deliverable must not spend the retry budget; "
        "the task came in at failure_count 2 and must leave at 0")
    # `last_run` is the run's OWN completion stamp, byte for byte — not a
    # timestamp bracketed around the call, which a wall-clock check cannot tell
    # apart from a recorder that stamped the run's start instead.
    fm, _body = _one_record(aut, 39)
    assert task["last_run"] == fm["completed_at"], (
        "the task file must carry the same completion instant the run record "
        f"does: record completed_at={fm['completed_at']!r}, "
        f"task last_run={task['last_run']!r}")
    # Control for the line above: the fixture's run has a real duration, so
    # `last_run == completed_at` is NOT also satisfied by stamping started_at.
    assert fm["started_at"] != fm["completed_at"], (
        "fixture is a zero-length run; equality with completed_at would prove "
        "nothing about a recorder that stamped the start")
    assert task["last_run"] != fm["started_at"], (
        f"last_run carries the run's start {fm['started_at']!r}, not its end")
    # The artifact the status rests on landed INSIDE that span, which is the
    # property that makes it evidence for THIS run rather than for last night's.
    modified = dt.datetime.fromisoformat(fm["output_artifact"]["modified_at"])
    assert (dt.datetime.fromisoformat(fm["started_at"]) <= modified
            <= dt.datetime.fromisoformat(fm["completed_at"])), (
        f"artifact mtime {modified} is outside the run "
        f"{fm['started_at']} .. {fm['completed_at']}")
    # Cadence resumes from the completion, exactly as on a text-confirmed run.
    last_run = dt.datetime.fromisoformat(task["last_run"])
    nxt = dt.datetime.fromisoformat(task["next_run"])
    assert (nxt - last_run).total_seconds() == pytest.approx(86400, abs=2)


async def test_an_artifact_backed_success_clears_the_infra_ceiling_state_too(
        aut, monkeypatch, tmp_path):
    """#1085 clause 2, second writer: this path resets the retry budget on its
    own, so it has to clear the infra pair on its own.

    `run_task`'s text-confirmed write is not the only thing that lands a success.
    A run with no terminal text and a fresh declared artifact writes the same
    `status: up_next, failure_count: 0` from the artifact branch and never reaches
    that write, so a counter seeded here would survive a period of clean running.
    Seeded at 4 rather than 0 for the reason the test above seeds 2: 4 -> 0 is a
    fact about this writer, while 0 -> 0 passes with the clear deleted.

    And the leftover state is not inert. Every success stamps `last_attempt` to
    its own completion, which is inside the counting window by construction, so a
    count of 4 carried across a clean stretch makes the NEXT single infra failure
    the fifth in-window one — the task rests for a whole declared period on one
    hiccup, which is the opposite of what the ceiling is for.
    """
    art = tmp_path / "artifacts" / "nightly-note.md"
    await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=41,
                              declared=art, artifact=art, nbytes=4096,
                              infra_failure_count=4)

    task = read_task(aut, 41)
    assert task["status"] == "up_next"
    assert int(task["infra_failure_count"]) == 0, (
        "the consecutive-infra counter survived a successful run, leaving the "
        "task one infra hiccup away from a rest it has not earned")
    assert not task.get("infra_rest_until")


async def test_the_artifact_backed_record_names_its_evidence_and_the_text_path_does_not(
        aut, monkeypatch, tmp_path):
    """Clause 2. A status decided from an artifact has to say so — the artifact,
    its size, and that the terminal text was empty — and it must stay
    distinguishable from the ordinary text-confirmed success, which gains no
    such field.
    """
    art = tmp_path / "artifacts" / "signals-latest.md"
    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=38,
                                   declared=art, artifact=art, nbytes=31229)
    fm, body = _one_record(aut, 38)

    assert fm["status"] == "success"
    assert fm["empty"] is True, "the empty terminal text stays on the record"
    assert fm["status_basis"] == "artifact"
    assert out["meta"]["status_basis"] == "artifact"
    assert fm["output_artifact"]["path"] == str(art)
    assert fm["output_artifact"]["bytes"] == 31229
    assert "31229" in fm["summary"] and "signals-latest.md" in fm["summary"], fm["summary"]
    assert "signals-latest.md" in body
    assert "failure_kind" not in fm, "an artifact-backed run is not a failure row"

    # The text-confirmed path is untouched, even for a task that declares an
    # artifact: a run that says what it did needs no second witness.
    art2 = tmp_path / "artifacts" / "knowledge-handoff-2026-09-18.md"
    monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False,
                        raising=False)
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
    write_task(aut, 42, timeout_seconds=300, output_artifact=str(art2))
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT, RESULT]))
    ok = await aut.run_task(42)
    assert ok["success"] is True and ok["status"] == "success"
    fm2, _ = _one_record(aut, 42)
    assert "status_basis" not in fm2, fm2
    assert "output_artifact" not in fm2, fm2
    assert "empty" not in fm2 or fm2["empty"] is False


async def test_the_dependent_is_due_in_the_same_cycle_as_an_artifact_backed_upstream(
        aut, monkeypatch, tmp_path):
    """Clause 3: the gate consumes `last_run` and nothing else, so the fix has to
    reach it through the recorder. #40 depends on #39 and deliberately carries no
    `stale_bypass_hours` — the pre-fix shape of #42 — so the only thing that can
    make it due is an upstream stamp. The control below is the same run with a
    stub artifact: the dependent must NOT be let through.
    """
    good = tmp_path / "artifacts" / "knowledge-write-2026-09-17.md"
    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=39,
                                    declared=good, artifact=good, nbytes=8918)
    assert out["status"] == "success"
    write_task(aut, 40, depends_on=39, timeout_seconds=300)

    board = list(aut.dependency_resolution_set())
    dep = next(t for t in board if str(t["id"]) == "40")
    assert aut._is_dependency_met(dep, board) is True, (
        "an artifact-backed upstream left the dependent gated — the recorder "
        "did not advance the field the gate reads")
    assert aut._is_task_due(dep, board) is True, (
        "the dependent would have waited for #39's duplicate retry, which is "
        "the cost #832 was filed for")

    # Control: an upstream whose declared artifact is the 69-byte 09-16 stub
    # still fails, and its dependent still waits.
    stub = tmp_path / "stub" / "knowledge-write-2026-09-16.md"
    await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=41,
                              declared=stub, artifact=stub, nbytes=69)
    write_task(aut, 43, depends_on=41, timeout_seconds=300)
    board = list(aut.dependency_resolution_set())
    dep2 = next(t for t in board if str(t["id"]) == "43")
    assert aut._is_dependency_met(dep2, board) is False
    assert aut._is_task_due(dep2, board) is False


@pytest.mark.parametrize("shape", ["none-declared", "missing", "stub", "stale"])
async def test_an_empty_terminal_run_with_no_qualifying_artifact_still_fails(
        aut, monkeypatch, tmp_path, shape):
    """Clause 4 — what the gate exists to catch: the ~180 phantom successes of
    2026-09-01 and #79's dark week, where an empty window was recorded a success
    and `last_run` advanced for work that never happened. An empty-terminal run
    with nothing declared, nothing on disk, a 69-byte stub
    (`knowledge-write-2026-09-16.md` is exactly that size), or a file older than
    the run's start is still `failure_kind: task` and still leaves `last_run`
    absent, so the dependent waits for a real upstream.
    """
    declared = tmp_path / "artifacts" / "knowledge-write-2026-09-17.md"
    artifact, nbytes = declared, 4096
    if shape == "none-declared":
        declared = None
    elif shape == "missing":
        artifact = None
    elif shape == "stub":
        nbytes = 69
    elif shape == "stale":
        # Yesterday's file, 4096 bytes and complete: the run wrote nothing, the
        # mtime predates its start. Size is not the disqualifier here — age is,
        # which is why the file has to exist and be full-size.
        artifact = None
        declared.parent.mkdir(parents=True, exist_ok=True)
        declared.write_bytes(b"x" * 4096)
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=9)
        os.utime(declared, (old.timestamp(), old.timestamp()))

    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=39,
                                    declared=declared, artifact=artifact,
                                    nbytes=nbytes)

    assert out["success"] is False, shape
    assert out["failure_kind"] == "task", shape
    fm, _ = _one_record(aut, 39)
    assert fm["status"] == "failed", shape
    assert fm["empty"] is True, shape
    assert "status_basis" not in fm, shape
    task = read_task(aut, 39)
    assert not task.get("last_run"), (
        f"{shape}: last_run advanced on a run with no qualifying artifact")
    assert int(task["failure_count"]) == 1, shape


def test_the_declared_artifact_macro_resolves_to_the_local_or_utc_run_date(tmp_path):
    """#39/#40/#42 declare `output_artifact` with `{date}`. #42's handoff lands at
    ~22:15 local, which is already the NEXT day in UTC, so the resolver has to try
    both dates of the run's start instant and take whichever file qualifies —
    otherwise the mechanism exists and never fires on the chain it was built for.
    """
    started = dt.datetime(2026, 9, 17, 5, 14, tzinfo=dt.timezone.utc)  # 09-16 22:14 local
    root = tmp_path / "reflection"
    root.mkdir()
    template = str(root / "knowledge-handoff-{date}.md")
    task = {"output_artifact": template}

    local_day = started.astimezone().strftime("%Y-%m-%d")
    utc_day = started.strftime("%Y-%m-%d")

    local = root / f"knowledge-handoff-{local_day}.md"
    local.write_bytes(b"y" * 24027)
    # Written at the instant the run started: qualifying, and dated by LOCAL day.
    os.utime(local, (started.timestamp(), started.timestamp()))
    ev = autonomy._declared_artifact_evidence(task, started)
    assert ev is not None
    assert ev["path"] == str(local) and ev["bytes"] == 24027

    # And the UTC-dated form qualifies on its own, for a job that names that one.
    local.unlink()
    utc = root / f"knowledge-handoff-{utc_day}.md"
    utc.write_bytes(b"z" * 30000)
    os.utime(utc, (started.timestamp() + 60,) * 2)
    ev2 = autonomy._declared_artifact_evidence(task, started)
    assert ev2 is not None and ev2["path"] == str(utc), ev2

    # No qualifying file at either date: no evidence, not a guess.
    utc.unlink()
    assert autonomy._declared_artifact_evidence(task, started) is None
    # A task that declares nothing is never artifact-backed.
    assert autonomy._declared_artifact_evidence({}, started) is None


def test_an_artifact_backed_run_is_not_counted_as_a_failure_in_health(aut):
    """The two surfaces must agree: `compute_health` reclassified every empty
    response into a failure so the 2026-09-01 phantom successes could not read as
    successes, and it reads run rows, not the task file. A run the scheduler now
    counts as delivered must not be counted as a failure by the health report —
    and every OTHER empty row, including the pre-meta_json phantoms, still is.
    """
    def row(task_id, **meta):
        return {"task_id": task_id, "status": "success", "summary": "s",
                "response_json": "text", "duration_seconds": 600.0,
                "completed_at": _iso(hours=1),
                "meta_json": json.dumps(meta) if meta else ""}

    rows = [row("39", empty=True, status_basis="artifact",
                output_artifact={"path": "/x/knowledge-write-2026-09-17.md",
                                 "bytes": 8918}),
            row("41", empty=True, failure_kind="task"),
            {"task_id": "79", "status": "success", "summary": "(No response)",
             "response_json": "(No response)", "duration_seconds": 0.6,
             "completed_at": _iso(hours=2), "meta_json": ""}]
    h = autonomy.compute_health(rows, [], 1, now=dt.datetime.now(dt.timezone.utc))
    by = {t["task_id"]: t for t in h["tasks"]}

    assert by["39"]["successes"] == 1 and by["39"]["failures"] == 0, (
        "the scheduler recorded this run as delivered; the health report "
        "calling the same row a failure is two surfaces disagreeing")
    assert by["39"]["wasted_hours"] == 0.0, (
        "a run that wrote its artifact is not GPU burned for nothing")
    assert by["39"]["empty"] == 1, (
        "`empty` stays the SHAPE signal — the terminal block really was empty — "
        "only the verdict changed")
    assert by["79"]["failures"] == 1 and by["79"]["empty"] == 1, (
        "a pre-meta_json phantom success must stay classified as a failure")
    assert by["41"]["failures"] == 1, (
        "an empty row with no `status_basis` is untouched: 2026-09-18's "
        "empty-terminal failure still counts as one")


async def test_the_artifact_backed_result_survives_the_pool_status_boundary(
        aut, monkeypatch, tmp_path):
    """The status string is a process boundary, not a local label. `run_task`'s
    dict reaches `workers/pool.normalize_result` (`workers/sources/
    scheduled_task.py:413`, then the pool's own call), which validates `status`
    against the closed set `RUN_STATUSES` and, for anything outside it, logs
    "source scheduled-task returned unknown status" and rewrites the value
    (`pool.py:135-141`). An invented `"artifact_success"` would therefore have
    been renamed on its way into `workers/queue.runs`, leaving one run carrying
    one status in `autonomy-runs/` and a different one in the queue table, and
    logging a warning about a source that was reporting correctly. The status has
    to arrive already valid; the basis rides along in `meta`, which
    `normalize_result` copies verbatim. So the real pool function gets the real
    result, not my summary of it.
    """
    from types import SimpleNamespace
    from workers.pool import RUN_STATUSES, normalize_result

    art = tmp_path / "artifacts" / "signals-latest.md"
    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=38,
                                    declared=art, artifact=art, nbytes=31229)
    assert out["meta"]["status_basis"] == "artifact"
    assert out["status"] in RUN_STATUSES, (
        f"status {out['status']!r} is outside the pool's closed set, so the pool "
        "would rewrite it and the two tables would disagree about this run")

    item = SimpleNamespace(source="scheduled-task", kind="task",
                           payload={"task_id": "38"})
    norm = normalize_result(item, out)
    assert norm["status"] == "success", norm["status"]
    assert norm["meta"]["status_basis"] == "artifact", (
        "normalize_result copies meta, so the basis has to survive into the row")


async def test_the_artifact_evidence_survives_the_queue_meta_json_round_trip(
        aut, monkeypatch, tmp_path):
    """The other boundary: `status_basis` and the NESTED `output_artifact` dict
    are the only things the health exemption keys on, and they reach the health
    report as a string. `pool.py:683` writes `json.dumps(meta, default=str)`,
    `queue.list_runs_joined` returns that column, and `compute_health`
    `json.loads` it (`app/autonomy.py:1904`). A nested dict serialising to a non-dict on
    the far side would silently drop the exemption and reclassify the run back to
    a failure, so the round trip is run for real with the bytes the recorder
    actually produced.
    """
    art = tmp_path / "artifacts" / "knowledge-write-2026-09-18.md"
    out = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=39,
                                    declared=art, artifact=art, nbytes=9000)

    blob = json.dumps(out["meta"], default=str)        # pool.py:683
    meta = json.loads(blob)                            # app/autonomy.py:1904
    assert isinstance(meta.get("output_artifact"), dict), blob
    assert meta["output_artifact"]["bytes"] == 9000, meta
    assert meta["status_basis"] == "artifact"

    row = {"task_id": "39", "status": "success", "summary": "s",
           "response_json": "", "duration_seconds": 600.0,
           "completed_at": _iso(hours=1), "meta_json": blob}
    h = autonomy.compute_health([row], [], 1, now=dt.datetime.now(dt.timezone.utc))
    t = {x["task_id"]: x for x in h["tasks"]}["39"]
    assert t["failures"] == 0 and t["successes"] == 1, (
        "the exemption died in serialisation: the row reads as a failure again")


async def test_the_artifact_evidence_survives_the_real_execute_adapter(
        aut, monkeypatch, tmp_path):
    """Clause 2, across the boundary a hand-typed dict cannot reach.

    `workers/sources/scheduled_task.execute()` (line 377) builds the dict the
    queue stores from a HAND-WRITTEN whitelist — `status`, `summary`, `task_id`,
    `artifact_path`, `response`, `meta`, and `claims` only when the result has it
    — and that literal is exactly where the evidence pilot's `claims` was severed
    for 4,922 runs (#945, whose own test file says the same thing at
    tests/test_worker_evidence.py:456-460). `workers/pool.normalize_result` is the
    hop AFTER it, so a test that hands `normalize_result` a dict shaped like
    `execute()`'s output asserts on its own input and never touches the whitelist.

    So this drives the real `execute()` on a real `run_task` result — the queue
    row's `meta_json`, which is the surface a dashboard filtering on
    `status_basis` actually reads, is written from that dict and from nothing
    else. Stubbed: the model loop, the vllm probe, the Discord notifier, and the
    second `run_task` call (its own record is already on disk from this test's
    run, so re-running would add a file for no claim). Everything between
    `execute()` and `run_task` is the shipped code.
    """
    import app.discord_notify as discord_notify
    import workers.sources.scheduled_task as scheduled_task
    from workers.queue import QueueItem

    art = tmp_path / "artifacts" / "knowledge-handoff-2026-09-19.md"
    real = await _run_empty_terminal(aut, monkeypatch, tmp_path, task_id=39,
                                     declared=art, artifact=art, nbytes=30237)
    assert real["meta"]["status_basis"] == "artifact", real["meta"]

    async def _already_ran(task_id, **kw):
        return real
    monkeypatch.setattr(autonomy, "run_task", _already_ran)
    monkeypatch.setattr(scheduled_task, "_vllm_healthy", lambda *a, **k: True)

    async def _no_notify(*_a, **_k):
        return None
    monkeypatch.setattr(discord_notify, "_discord_notify_task_complete", _no_notify)

    item = QueueItem(id=1, source="scheduled-task", kind="autonomy", priority=50,
                     payload={"task_id": "39"}, dedup_key=None, state="running",
                     attempts=1, enqueued_at="", claimed_at=None, claimed_by=None,
                     completed_at=None, error=None)
    out = await scheduled_task.execute(item)

    assert out["status"] == "success", out
    # Clause 2's two distinguishing fields survive the whitelist, with the byte
    # count and not just the path: that number is half the evidence.
    assert out["meta"]["status_basis"] == "artifact"
    assert out["meta"]["output_artifact"] == real["meta"]["output_artifact"]
    assert out["meta"]["output_artifact"]["bytes"] == 30237
    assert out["meta"]["empty"] is True
    assert out["task_id"] == "39"
    assert out["artifact_path"].endswith(
        f"autonomy-runs/39/{real['run_id']}.md"), out["artifact_path"]
    # #39 is in EVIDENCE_PILOT_TASK_IDS and an empty-terminal run emits no
    # claims, so `execute()` must still COPY the key: its presence is the pool's
    # pilot-scope switch, and dropping it here would repeat #945 for precisely the
    # runs this change makes newly classifiable.
    assert "claims" in out, "execute() dropped the pilot's claims key again"
    assert out["claims"] == []
    # And through the NEXT hop as well, on the object the adapter really produced
    # rather than one typed to match it: `meta` is unwhitelisted there.
    from workers.pool import normalize_result
    norm = normalize_result(item, out)
    assert norm["status"] == "success"
    assert norm["meta"]["output_artifact"]["bytes"] == 30237


@pytest.mark.asyncio
async def test_a_parked_upstream_keeps_its_dependent_out_of_the_queue(
        aut, monkeypatch, tmp_path):
    """A parked upstream means the dependent is never ENQUEUED, not enqueued-then-skipped.

    #558's hold is asserted against `get_due_tasks` in
    tests/test_autonomy_dependency_fail_closed.py. This pins the trip THROUGH the
    worker pool, which is where a task is actually stopped: `enqueue_if_due`
    computes due-ness on the pool's default executor — a different thread, with
    `autonomy` imported inside the worker module rather than this test's — and
    then applies its own model-health and open-item filters before `enqueue`. A
    dependent of a parked upstream has to be absent from that loop entirely: a
    source that enqueued first and second-guessed later would still take a worker
    slot and still write a run record, which is the 2026-09-08 shape exactly
    (#39/#40 ran at 06:00Z while #42 sat paused; #42's handoff landed at 06:10Z).
    The queue mouth is where the fix has to be seen biting, not the board.

    The health probe is stubbed so the tick reaches the enqueue loop; the real
    `WorkQueue` is used so `enqueue` is really called. The control half at the end
    is what turns the empty first half into a verdict rather than an artifact of a
    tick that never got that far.
    """
    import workers.sources.scheduled_task as st
    from workers.queue import WorkQueue

    enqueued: list[str] = []

    def _capture(_self, **kw):
        # `enqueue_if_due` calls it all-keyword: source/kind/payload/priority/
        # dedup_key, with the task id in payload. Reading the dedup key rather
        # than a positional keeps this honest about the real call shape.
        enqueued.append(str(kw["dedup_key"]).rsplit(":", 1)[-1])
        return 1

    monkeypatch.setattr(st.WorkQueue, "enqueue", _capture)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    monkeypatch.setattr(autonomy, "_local_hour", lambda: 2)

    # The upstream's last run sits INSIDE the freshness bound (6 h of a daily
    # interval's 12 h half), so the only thing holding #2 is its status. A stale
    # upstream would hold the dependent through the freshness rule instead, and
    # the test would be pinning the wrong mechanism.
    write_task(aut, 1, status="paused", last_run=_iso(hours=6))
    write_task(aut, 2, depends_on=1, preferred_hours=[2], last_run=_iso(days=3))

    await st.enqueue_if_due(WorkQueue(tmp_path / "parked.db"),
                            {"max_duration_seconds": 1800})
    held = list(enqueued)
    assert "2" not in held, (
        f"queue was handed {held}: a dependent of a paused upstream reached the "
        "worker pool. The hold has to hold at the enqueue mouth and not only on "
        "the board — that is where a slot is spent and a run record written.")

    # Control, same harness, same tick: flip ONLY the upstream status, and #2 must
    # now be enqueued. Without it, the empty list above could equally mean the
    # tick never reached the enqueue loop (health gate, open-item cap, a fixture
    # that is simply not due) — the false negative this file exists to prevent.
    enqueued.clear()
    write_task(aut, 1, status="up_next", last_run=_iso(hours=6))
    await st.enqueue_if_due(WorkQueue(tmp_path / "unparked.db"),
                            {"max_duration_seconds": 1800})
    assert "2" in enqueued, (
        f"nothing enqueued even with a runnable upstream ({enqueued}): the fixture "
        "was never due, so the assertion above proves nothing")


# ── #938: a model-server outage pauses dispatch, it does not pause watching ───
#
# `enqueue_if_due` probed the primary model server first and `return`ed on a
# failure, which put the vLLM gate ABOVE both stall detectors. With the engine
# down, `_grossly_overdue`, `_queue_starving` and `_next_run_stalled` were each
# called ZERO times — measured over 8 consecutive ticks on 2026-09-20 — with 0
# `_alert` calls and exactly one `logger.warning` line total, deduped for the
# whole outage by `_state["vllm_down_logged"]`. Nothing in the fleet's OWN
# watchdogs covered the gap: `agent-services/guardian/policy.py` WATCHED names
# only `lloyd-backend`/`lloyd-mcp`, and the vault tasks that do probe the model
# server are autonomy tasks dispatched through this very gate, so the monitor
# died with the thing it monitors. At `tick_interval: 60` a 3-day outage is
# ~4300 ticks and one log line.
#
# That was the whole picture until #1359 shipped a co-watcher that runs OUTSIDE
# this gate: `workers/service_probe.py`, driven from the pool's scheduler loop,
# announces `LLM Primary is not serving: :8096 closed` once its grace elapses.
# So the model server is watched from two places now, and what NEITHER one
# writes is a guardian ledger row for an engine outage — the probe announces
# (journal + toast) and this gate logs plus alerts to discord (#1683, pinned by
# `test_the_unwatched_model_server_claim_names_the_probe_and_the_ledger_gap`).
#
# And no ledger row is the SETTLED ruling (#1683, ruled closed by owed-check on
# 2026-09-28), not a question the next session re-opens. The reason is what a row
# would cost, not whether an outage deserves one: the only route to a guardian
# ledger row is `notify.alert`, which also rewrites ALERT.md with `write_text`
# (last-writer-wins) and can file a backlog task, so an engine outage would
# clobber a live rollback's record to buy a telemetry line. #1744 is the node
# below holding those three sentences to the ruling, so they cannot rot back into
# calling it open.
#
# Every other stall test in this file forces the gate OPEN
# (`_vllm_healthy` → True), so the outage path had no coverage and the suite
# could not see the detectors going un-called. These tests are the inverse: the
# gate is CLOSED, and the assertion is that the detectors are still CALLED.

def _outage_fleet(aut):
    """Four `daily` tasks, read at the pinned `PIN`, that tell the four shapes
    apart with an outage in progress. Ids in the 900s so nothing collides.

    912 is the control and the only one worth an alert: `up_next`,
    dependency-free, 5 days since `last_run` against a 1-day interval — past
    the 2.5x bound — 5 days past its own `next_run`, and no queue row. Dispatch
    had a job to do here and did not do it, which is the shape the noisy alarm
    was built for and still must return with the model server down.
    913 is the healthy on-cadence task: `up_next`, 2 days since `last_run`
    against a 1-day interval, so it IS due (past the half-interval freshness
    bound) and yet inside the 2.5x multiple, and its `next_run` is exactly one
    period behind `last_run`, so it is exactly one period past it and the strict
    `> one interval` bound leaves it alone too. It is excluded by the multiple
    and by the period, by nothing else — an outage must not make a task that ran
    on schedule look stalled.
    914 is `draft` and 5 days stale — grossly overdue in every other respect,
    and excluded by status, because a deliberate stop is not a stall.
    915 is `up_next` and 5 days stale and gets a live queue row from the caller:
    starved for capacity, not stalled, and excluded by the queue-row rule.
    """
    day = dt.timedelta(days=1)
    write_task(aut, 912, last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN - 5 * day).isoformat())
    write_task(aut, 913,
               last_run=(PIN - 2 * day).isoformat(),
               next_run=(PIN - day).isoformat())
    write_task(aut, 914, status="draft",
               last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN - 5 * day).isoformat())
    write_task(aut, 915, last_run=(PIN - 5 * day).isoformat(),
               next_run=(PIN - 5 * day).isoformat())


def _seed_queue_row(q, task_id):
    """A live `queued` row for one task, fresh enough that `_queue_starving`
    reads 0.0 and cannot add its own clause to the alert text."""
    q.enqueue(source="scheduled-task", kind="run",
              payload={"task_id": task_id, "name": f"task{task_id}"},
              priority=30, dedup_key=f"scheduled-task:{task_id}")


def _clean_outage_state(monkeypatch, st=None, **over):
    """Zero both stall streaks and all outage accounting — each in the module that has
    kept it since #1682 — so no tick here inherits another test's streak, cooldown or
    outage, and nothing here leaks into either module copy afterwards.

    The `st` the callers pass is accepted and ignored on purpose: routing is by KEY
    (`seed_state`), so the module an older call site names is no longer the one that
    holds the streaks being zeroed, and honouring the argument would put the
    surveillance keys back on the dispatch dict, which is the bug the routing exists
    to prevent.
    """
    clean = {"unparseable_scan_at": _scan_not_due(),
             "stall_streak": 0, "stall_alerted_at": None,
             "nextrun_streak": 0, "nextrun_alerted_at": None,
             "vllm_down_logged": False, "vllm_down_since": None,
             "vllm_down_alerted": False}
    clean.update(over)          # a caller's override wins over the zeroed default
    seed_state(monkeypatch, **clean)


async def test_a_closed_health_gate_still_evaluates_every_stall_detector(
        aut, monkeypatch, tmp_path):
    """Clause 1, across the executor seam: ONE tick with the model server down.

    The health probe is the only thing stubbed besides the alert, so the tick is
    the real coroutine, the real `WorkQueue`, the real detector bodies run on
    executor threads. Each detector is wrapped rather than replaced, so the call
    count is the assertion and the returned verdict is still the real one. Pre-fix
    this fails on the first assertion: the gate returned before all three.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    _outage_fleet(aut)

    q = WorkQueue(tmp_path / "closed-gate.db")
    _seed_queue_row(q, 915)

    calls = {"grossly": 0, "starving": 0, "nextrun": 0}
    real = (fw._grossly_overdue, fw._queue_starving, fw._next_run_stalled)

    def _spy_grossly(queue):
        calls["grossly"] += 1
        return real[0](queue)

    def _spy_starving(queue, max_duration):
        calls["starving"] += 1
        return real[1](queue, max_duration)

    def _spy_nextrun(queue):
        calls["nextrun"] += 1
        return real[2](queue)

    monkeypatch.setattr(fw, "_grossly_overdue", _spy_grossly)
    monkeypatch.setattr(fw, "_queue_starving", _spy_starving)
    monkeypatch.setattr(fw, "_next_run_stalled", _spy_nextrun)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(monkeypatch)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)

    await scheduler_tick(q, {"max_duration_seconds": 1800})

    assert calls["grossly"] >= 1, (
        "the due-ness stall detector was never called on a tick with the model "
        "server down: the outage silenced the alarm built for the 2026-05-28 "
        "silent stall, which is the whole defect")
    assert calls["nextrun"] >= 1, (
        "the next_run stall detector was never called on a tick with the model "
        "server down — it is the quieter alarm built for the 41 h and 60 h "
        "stalls, so its blindness is the costly half")
    assert calls["starving"] >= 1, (
        "`_queue_starving` was never called, so a dead worker pool is invisible "
        "for the length of an outage")
    # The verdicts themselves still come from the real detectors, on the pinned
    # instant, with the gate shut: 912 grossly overdue, and nothing new reached
    # the queue.
    assert real[0](q) == [912], "the control fleet stopped being the noisy alarm's case"
    assert {str(i.payload.get("task_id")) for i in
            q.list_items(source="scheduled-task", limit=500)} == {"915"}, (
        "a closed health gate still enqueued work; clause 4 is about exactly this")
    # One tick is 0 s of outage, so nothing is due an alert yet: neither a stall
    # streak of 1 nor the transition itself may shout.
    assert alerts == [], f"the first down tick alerted: {alerts}"


async def test_the_stall_alarm_alerts_through_an_outage_and_keeps_its_exclusions(
        aut, monkeypatch, tmp_path):
    """Clauses 2 and 3: the noisy alarm fires with the engine DOWN, and the three
    exclusions survive the move.

    `_STALL_NEXTRUN_TICKS` equals `_STALL_ALARM_TICKS`, so on tick 5 the
    next_run alarm would otherwise alert on the same tick and the count would be
    about two alarms. Its cooldown is seeded as just-fired — its real clock, not
    the pinned one, since that alarm measures wall time — which is the same
    state production is in whenever it has alerted in the last day. What is
    measured here is the alarm #938 moved, and the assertion below that no
    message mentions `next_run` is what proves the count stayed about one.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    _outage_fleet(aut)

    q = WorkQueue(tmp_path / "outage-stall.db")
    _seed_queue_row(q, 915)

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(
        monkeypatch,
        nextrun_alerted_at=dt.datetime.now(dt.timezone.utc))
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)

    ticks = fw._STALL_ALARM_TICKS
    for _ in range(ticks - 1):
        await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert alerts == [], (
        f"alerted on tick {len(alerts)} of {ticks}: the moved alarm stopped "
        "confirming across consecutive ticks")
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    stalled_alerts = [m for m in alerts if "autonomy scheduler may be stalled" in m]
    assert len(stalled_alerts) == 1, (
        f"no stall alert after {ticks} ticks with the model server down: {alerts}")
    assert len(alerts) == 1, f"a second alert came in on the same tick: {alerts}"
    assert all("next_run" not in m for m in alerts), (
        "the count above is not about one alarm: " + repr(alerts))

    msg = stalled_alerts[0]
    # Clause 2: the id dispatch skipped is named.
    assert "912" in msg, f"the grossly overdue task is not named: {msg}"
    # Clause 3, as the alarm's own three exclusions.
    assert "913" not in msg, (
        f"flagged a task inside {fw._STALL_INTERVAL_MULT}x its interval: {msg}")
    assert "914" not in msg, f"flagged the deliberately stopped task: {msg}"
    assert "915" not in msg, f"flagged the task with a live queue row: {msg}"
    board = list(aut.dependency_resolution_set())
    t913 = next(t for t in board if int(t["id"]) == 913)
    assert aut._is_task_due(t913, board, now=PIN) is True, (
        "the fixture is no longer a due-but-within-2.5x case, so the exclusion "
        "above is not testing the multiple")
    assert "915" in {str(t) for t in fw._active_task_ids(q)}, (
        "the queue-row fixture lost its live row, so that exclusion tested nothing")
    assert fw._grossly_overdue(q) == [912], (
        "the detector's own exclusions drifted from the message's")

    # And it stays one alert: the 6 h cooldown is load-bearing, since this alarm
    # alerted 100 times in 6 days before it was added.
    for _ in range(ticks):
        await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"re-alerted inside the cooldown: {len(alerts)} alerts — that noise is "
        "why the cooldown exists")


async def test_dispatch_stays_paused_while_the_outage_is_being_watched(
        aut, monkeypatch, tmp_path):
    """Clause 4: with the model server unhealthy, `enqueue_if_due` enqueues
    NOTHING for a due task, so the gate keeps its skip-rather-than-retry-loop
    purpose. The control on the next tick flips only the health probe, which is
    what turns the empty list into a verdict instead of an artifact of a tick
    that never reached the enqueue loop.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _pin(aut, monkeypatch)
    day = dt.timedelta(days=1)
    write_task(aut, 912, last_run=(PIN - 3 * day).isoformat(),
               next_run=(PIN - 2 * day).isoformat())

    enqueued: list[str] = []

    def _capture(_self, **kw):
        enqueued.append(str(kw["payload"]["task_id"]))
        return 1

    monkeypatch.setattr(st.WorkQueue, "enqueue", _capture)
    health = {"ok": False}
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: health["ok"])
    _clean_outage_state(monkeypatch)
    alerts: list[str] = []

    async def _capture_alert(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)

    q = WorkQueue(tmp_path / "paused.db")
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert enqueued == [], (
        f"the queue was handed {enqueued} with the model server down: the gate "
        "moved below the detectors must still stop dispatch, or every due task "
        "becomes a ConnectError retry loop")

    health["ok"] = True
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert enqueued == ["912"], (
        f"control tick enqueued {enqueued} with the model server healthy: the "
        "fixture is not the shape this clause is about, so the empty list above "
        "says nothing about the gate. Nothing but the probe result differs "
        "between the two ticks, and the assertion below says so in dispatch's "
        "own words.")
    board = list(aut.dependency_resolution_set())
    t912 = next(t for t in board if int(t["id"]) == 912)
    assert aut.hold_reason(t912, board, now=PIN) is None, (
        "the control's meaning is inverted: `hold_reason` says something holds "
        "this task, so an empty queue on the first tick would be correct "
        "behaviour and clause 4 would be vacuous")
    assert alerts == [], (
        f"recovery alerted: {alerts} — only a sustained outage is an alert")


async def test_a_sustained_outage_alerts_once_and_a_later_outage_alerts_again(
        aut, monkeypatch, tmp_path):
    """Clause 5, on an empty board so the only possible alert is the outage's.

    The elapsed time is driven through `_state["vllm_down_since"]` rather than by
    sleeping: the quantity under test is "how long has this uninterrupted run of
    unhealthy ticks been going", and the tick that crosses the constant is the
    tick that must alert. The constant itself is asserted inside the contract
    band the clause states, so a threshold drift fails here and not in review.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    assert 30 * 60 <= st._VLLM_DOWN_ALERT_SECONDS <= 6 * 3600, (
        f"outage alert threshold is {st._VLLM_DOWN_ALERT_SECONDS}s, outside the "
        "30 min to 6 h the clause allows")

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(monkeypatch)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)
    q = WorkQueue(tmp_path / "outage-alert.db")
    threshold = st._VLLM_DOWN_ALERT_SECONDS

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert alerts == [], "the first unhealthy tick alerted, before any downtime elapsed"
    assert st._state["vllm_down_since"] is not None, (
        "the outage has no start instant, so its duration can never be measured")

    # Cross the threshold on the next tick: the outage began before it.
    st._state["vllm_down_since"] = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=threshold + 120))
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, f"no outage alert past {threshold}s: {alerts}"
    msg = alerts[0]
    assert "model server" in msg and st._VLLM_HEALTH_URL in msg, (
        f"the outage alert does not name the model server: {msg}")

    for _ in range(3):
        await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"a 3-day outage at `tick_interval: 60` would produce {len(alerts)} "
        "alerts — one per outage is the contract")

    # Recovery clears the accounting, so the NEXT outage is its own incident.
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, f"recovery alerted: {alerts}"
    assert st._state["vllm_down_since"] is None and (
        st._state["vllm_down_alerted"] is False), (
        "recovery left the outage accounting behind, so a later outage inherits "
        "this one's silence")

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, "a fresh outage alerted immediately"
    st._state["vllm_down_since"] = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=threshold + 120))
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 2, (
        f"the second outage never alerted: {alerts} — a fleet that has been "
        "through one outage must not be deaf to the next")


# ── #1683: one outage is measured once, on the service probe's streak ─────────
#
# `workers/service_probe.py` (#1359) and this gate both watch :8096, on two
# independent timers, and neither referenced the other: at 30 min the probe
# announced the closed port (journal + toast) and at 45 min the gate alerted on
# discord, two unrelated sentences about one outage. These tests pin the merged
# measurement — the gate's elapsed minutes come from the probe's streak, its
# alert quotes the probe's earlier line, and the gate keeps its own timer ONLY
# as the fallback for the case where the probe cannot see anything at all.

def _shared_probe_in_outage(monkeypatch, minutes: int):
    """A real `ServiceProbe` driven to `minutes` of closed :8096 under a fake
    clock, installed as the process-wide instance the dispatch gate reads.

    The streak comes out of `ServiceProbe.tick` itself — nothing writes a number
    into the gate's state — so the minutes the gate reports are the probe's own
    measurement, and the announcement the alert quotes is the string the probe
    really announced. Returns the probe and its (title, body, level) calls.
    """
    from workers import service_probe as sp

    t = [1000.0]
    calls: list[tuple[str, str, str]] = []
    probe = sp.ServiceProbe(
        announce=lambda *a: calls.append(a) or {"desktop": True},
        clock=lambda: t[0])
    monkeypatch.setattr(sp, "_shared", probe)
    services = {sp.PRIMARY_ENGINE: ("LLM Primary", 8096)}
    procs = {sp.PRIMARY_ENGINE: {"name": sp.PRIMARY_ENGINE,
                                 "statename": "RUNNING"}}
    for _ in range(minutes):
        probe.tick(services, procs, lambda port: False)
        t[0] += 60
    return probe, calls


async def test_the_outage_alert_measures_the_outage_on_the_probe_streak(
        aut, monkeypatch, tmp_path):
    """Clauses 1 and 2, across the pool→gate seam, on an empty board.

    The gate's OWN outage accounting is at zero — this is the first unhealthy
    tick — while the probe has held :8096 closed for 90 minutes. So any elapsed
    time in the alert can only have come from the probe, and 90 is a number the
    gate's tick counter cannot reach on tick one. Pre-fix this fails on the very
    first assertion (the gate's own 45-minute timer had to elapse first) and on
    the quote (nothing here knew the probe had already spoken).
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    probe, calls = _shared_probe_in_outage(monkeypatch, 90)
    assert calls, "the fixture's probe never announced the outage to be quoted"
    announced_title = calls[0][0]

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(monkeypatch, st)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    monkeypatch.setattr(st, "_alert", _capture)
    q = WorkQueue(tmp_path / "probe-measured.db")

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"90 minutes of closed :8096 on the probe's streak raised no outage "
        f"alert on the first unhealthy tick: {alerts}")
    msg = alerts[0]
    assert "model server" in msg and st._VLLM_HEALTH_URL in msg, (
        f"the outage alert does not name the model server: {msg}")
    assert "90 min" in msg, (
        f"the alert does not state the outage length the probe measured "
        f"(90 min on its :8096 streak): {msg}")
    assert announced_title in msg, (
        f"the alert does not name the service probe's announcement for :8096 "
        f"({announced_title!r}): {msg}")
    assert ":8096" in msg, f"the alert does not name the port: {msg}"
    assert st._state["vllm_down_alerted"] is True, (
        "the outage alert fired without marking THIS outage alerted, so the "
        "next tick raises it again")

    for _ in range(3):
        await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"one uninterrupted outage raised {len(alerts)} alerts — one per outage "
        "is the contract, and the probe's streak only grows")


async def test_the_outage_alert_falls_back_to_its_own_ticks_without_a_streak(
        aut, monkeypatch, tmp_path):
    """Clause 2's second half: a probe that cannot see is not a mute button.

    `run_probe` returns before touching a streak when supervisord is unreachable,
    which is precisely the moment the probe has no opinion and the gate is the
    only thing left measuring the outage. So the fallback is the gate's own
    uninterrupted run of unhealthy ticks, and the alert says which measurement it
    used rather than quietly reporting a number whose source is unknown.
    """
    from workers.queue import WorkQueue
    from workers import service_probe as sp
    import workers.sources.scheduled_task as st

    monkeypatch.setattr(sp, "_shared", sp.ServiceProbe())   # no streak at all
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(monkeypatch, st)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    monkeypatch.setattr(st, "_alert", _capture)
    q = WorkQueue(tmp_path / "probe-blind.db")
    threshold = st._VLLM_DOWN_ALERT_SECONDS

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert alerts == [], "the first unhealthy tick alerted before any downtime"

    st._state["vllm_down_since"] = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=threshold + 120))
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        "with no probe streak the gate fell silent on a 47-minute outage — the "
        "case the fallback exists for is the one that went unreported")
    msg = alerts[0]
    assert "47 min" in msg, (
        f"the fallback alert does not report the gate's own 47-minute "
        f"measurement: {msg}")
    assert "service probe" in msg.lower() and "no streak" in msg.lower(), (
        f"the alert does not say it fell back because the probe holds no "
        f"streak: {msg}")


def test_the_unwatched_model_server_claim_names_the_probe_and_the_ledger_gap():
    """Clause 5, on the prose a fresh session reads before it decides whether
    the coverage gap still exists.

    The claim that nothing else watches the model server was true when it was
    written (`3890de7c9`, 2026-09-20) and false from #1359 (2026-09-24) onwards.
    It sat in three places a reader trusts: the comment above
    `_VLLM_DOWN_ALERT_SECONDS`, `_note_vllm_outage`'s docstring, and this file's
    outage header — the last being exactly where the next session looks for
    coverage rationale. The negative assertion needs its positive control, so
    both halves are here: the sentence is gone, AND each of the three names
    `workers/service_probe.py` as the co-watcher and states that an engine
    outage writes no ledger row.

    #1744 added the other half of the same rot. Each of those sentences went on
    to call the no-ledger-row fact an open question, and owed-check ruled it
    closed on 2026-09-28: no guardian ledger row for an engine outage, by
    design, because the only route to a row is `notify.alert` — which also
    rewrites ALERT.md last-writer-wins and can file a backlog task, so an outage
    would clobber a live rollback's record to buy a telemetry line. So every
    place now has to state the ruling AND its reason and stop calling it open,
    which is why the scan is four places, not three: #1744 clause 3 names
    `workers/service_probe.py`'s own module docstring. The header target is the
    note block alone — each assertion below names the literal it demands, so a
    target wide enough to include the assertions would be satisfied by its own
    source, which is the vacuity this file's #938 note is written to avoid.
    """
    import inspect
    from pathlib import Path
    import workers.sources.scheduled_task as st
    import workers.service_probe as sp

    src = inspect.getsource(st)
    doc = st._note_vllm_outage.__doc__ or ""
    probe_doc = sp.__doc__ or ""
    here = Path(__file__).read_text(encoding="utf-8")
    head = here[:here.index("# ── The run record vetoes")]
    block = head[head.index("# ── #938:"):]
    header = block[:block.index("\ndef ")]

    def flat(text: str) -> str:
        """Whitespace-normalised prose: every sentence here wraps in its source,
        and a phrase check on raw text lets a re-flow of the same claim pass."""
        return " ".join(text.lower().split())

    # The forbidden sentences are assembled rather than written out, because two
    # of the scans below read this file: a test that contained the sentence it
    # forbids could never pass, which is the same trap as a forbid that forbids
    # itself.
    claim = "no other " + "watcher"
    still_open = "open " + "ruling"
    for_person = "ruling for a " + "person"
    for label, text in (("scheduled_task.py", src),
                        ("_note_vllm_outage's docstring", doc),
                        ("workers/service_probe.py's header", probe_doc),
                        ("this file's outage header", here)):
        assert claim not in flat(text), (
            f"{label} still asserts that nothing else watches the model server")

    # #1744: owed-check closed the ledger question on 2026-09-28. Prose that
    # still calls it open is stale prose, and stale prose is what a later session
    # re-files as a gap (#1683 is the ruling; #1744 is this pin).
    for label, text in (("scheduled_task.py", src),
                        ("_note_vllm_outage's docstring", doc),
                        ("workers/service_probe.py's header", probe_doc),
                        ("this file's outage header", here)):
        low = flat(text)
        assert still_open not in low, (
            f"{label} is back to calling the no-ledger-row decision an open "
            "question — owed-check ruled it closed on 2026-09-28")
        assert for_person not in low, (
            f"{label} hands the ruling to a person instead of recording the one "
            "that was made (#1744)")

    for label, text in (("scheduled_task.py", src),
                        ("_note_vllm_outage's docstring", doc),
                        ("workers/service_probe.py's header", probe_doc),
                        ("this file's outage header", header)):
        low = flat(text)
        assert "workers/service_probe.py" in low, (
            f"{label} does not name the co-watcher #1359 added")
        assert "ledger row" in low, (
            f"{label} does not state that neither surface writes a ledger row "
            "for an engine outage")
        # The ruling, and the reason that settles it (#1744 clause 3/4). A place
        # that says "settled" without the mechanism is one the next reader re-
        # opens anyway, so both halves are demanded.
        assert "settled ruling" in low, (
            f"{label} does not say the no-ledger-row decision is a settled "
            "ruling, so the next reader re-opens what owed-check closed")
        for reason in ("notify.alert", "alert.md", "last-writer-wins",
                       "backlog task", "clobber"):
            assert reason in low, (
                f"{label} states the ruling but not what settles it — "
                f"{reason!r} is missing, and the reason is that the only route "
                "to a guardian ledger row is `notify.alert`, which also rewrites "
                "ALERT.md last-writer-wins and can file a backlog task")


# ── #4468: a probe holding no streak has to say WHY it holds none ──────────────
#
# The `outage is None` branch of `_vllm_outage_sentence` explained the probe's
# silence with two causes joined by "or", and a service sitting STOPPED in
# supervisord matches neither: the supervisor answers while a program is stopped,
# and a stopped engine's port is closed. What it did match — a deliberate stop,
# which `ServiceProbe.tick` ends a streak over and announces nothing about ON
# PURPOSE (tests/test_service_probe.py::test_a_deliberate_stop_is_not_an_outage
# pins that silence as intended) — was the one cause never printed, so #4468 is
# filed on two deliberate stops of the primary that paused the whole fleet on a
# sentence naming two things that were false. `workers/service_probe.py` now
# records WHICH state it measured at the instant it drops the streak, because
# `streaks.pop` discards the observation with the streak and this gate keeps no
# supervisor read of its own. Each node below seeds one state through the probe's
# own `tick`/`run_probe` and drives the real gate to its alert, so a cause no
# measurement produced cannot reach the line.

def _shared_probe_left_without_streak(monkeypatch, state, port_open: bool):
    """A real `ServiceProbe` ticked into a NO-streak state and installed as the
    process-wide instance the dispatch gate reads.

    Nothing writes a cause into the probe or the gate by hand: the record the
    alert later quotes is the one `ServiceProbe.tick` made while judging the
    program, with `state=None` meaning supervisord answered with no such program
    in its table. Returns the probe and its (title, body, level) announce calls.
    """
    from workers import service_probe as sp

    t = [1000.0]
    calls: list[tuple[str, str, str]] = []
    probe = sp.ServiceProbe(
        announce=lambda *a: calls.append(a) or {"desktop": True},
        clock=lambda: t[0])
    monkeypatch.setattr(sp, "_shared", probe)
    services = {sp.PRIMARY_ENGINE: ("LLM Primary", 8096)}
    procs = ({} if state is None else
             {sp.PRIMARY_ENGINE: {"name": sp.PRIMARY_ENGINE, "statename": state}})
    open_it = lambda port: port_open  # noqa: E731
    for _ in range(3):
        probe.tick(services, procs, open_it)
        t[0] += 60
    return probe, calls


def _shared_probe_with_supervisord_down(monkeypatch):
    """The other way a probe ends up with no streak: `run_probe` never reaches
    `tick` at all, because the supervisor socket cannot be read.

    The real `app.supervisor_client.infra_services()` supplies the table this
    records against — the same one the tick would have judged — so the cause is
    booked by the same route production takes, not by a fixture's assumption.
    """
    from app import supervisor_client as sc
    from workers import service_probe as sp

    def _down():
        raise sc.SupervisordUnreachable("no socket")

    monkeypatch.setattr(sc, "_supervisor_all", _down)
    calls: list[tuple[str, str, str]] = []
    probe = sp.ServiceProbe(
        announce=lambda *a: calls.append(a) or {"desktop": True},
        clock=lambda: 1000.0)
    monkeypatch.setattr(sp, "_shared", probe)
    assert sp.run_probe(probe) == [], (
        "a dead supervisor socket stopped being a skipped tick, so whatever the "
        "alert now says about it is a claim about a tick that did not happen")
    return probe, calls


async def _alert_after_47_min_of_no_health(monkeypatch, tmp_path, tag: str):
    """Drive the real gate to its outage alert with the probe holding no streak.

    The gate's own timer is aged exactly as the fallback node above ages it — 45-
    minute threshold plus 120 s, so the line reports 47 min — which leaves the
    probe's recorded state as the ONLY difference between the four cases these
    tests run. Returns the captured alerts and the queue, so a caller can keep
    ticking and count how many alerts one uninterrupted outage produces.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    _clean_outage_state(monkeypatch, st)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    monkeypatch.setattr(st, "_alert", _capture)
    q = WorkQueue(tmp_path / f"no-streak-{tag}.db")

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert alerts == [], (
        "the first unhealthy tick raised an outage alert before any downtime had "
        "elapsed, so the counts below are measuring nothing")
    st._state["vllm_down_since"] = (
        dt.datetime.now(dt.timezone.utc)
        - dt.timedelta(seconds=st._VLLM_DOWN_ALERT_SECONDS + 120))
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    return alerts, q


def _other_no_streak_clauses(cause: str) -> list[str]:
    """The clause every OTHER no-streak state contributes. Absent from the alert,
    those absences are the clause that neither unmeasured cause is claimed — read
    off the table rather than from a hand-copied phrase, so a rewording cannot
    make the assertion vacuous.
    """
    import workers.sources.scheduled_task as st

    return [text for key, text in st._NO_STREAK_CLAUSES.items() if key != cause]


async def test_a_stopped_primary_makes_the_no_streak_alert_say_so(
        aut, monkeypatch, tmp_path):
    """Clauses 2 and 4 on the shape that actually fired: STOPPED, no streak.

    The probe is driven there by its own `tick`, and its silence is asserted first
    — the probe still announces nothing about a deliberate stop, so everything the
    alert says about the stop has to come from this gate. Pre-fix this fails on the
    first `assert`: the line printed two causes and neither was the stop.
    """
    from workers import service_probe as sp

    probe, calls = _shared_probe_left_without_streak(monkeypatch, "STOPPED",
                                                     port_open=False)
    assert calls == [], (
        "the fixture's probe announced the deliberate stop, which #1359's rule it "
        "must not: then the alert would have something to quote and this node "
        "would be testing the wrong instrument")
    assert probe.streaks == {}
    assert probe.no_streak_cause(sp.PRIMARY_ENGINE) == sp.NO_STREAK_PROGRAM_STOPPED

    alerts, q = await _alert_after_47_min_of_no_health(monkeypatch, tmp_path,
                                                        "stopped")
    assert len(alerts) == 1, (
        f"a 47-minute outage with the primary STOPPED raised {alerts}: the gate "
        "went silent on the case that fired twice in the field")
    msg = alerts[0]
    assert "STOPPED in supervisord" in msg, (
        f"the alert does not name the state supervisord reported: {msg}")
    assert "deliberate" in msg and "not a crash" in msg, (
        f"the alert does not say the stop was deliberate rather than a crash, so "
        f"a reader still goes looking for a fault: {msg}")
    assert "47 min" in msg, (
        f"the alert no longer reports the gate's own 47-minute measurement: {msg}")
    for other in _other_no_streak_clauses(sp.NO_STREAK_PROGRAM_STOPPED):
        assert other not in msg, (
            f"the alert also claims {other!r}, which is a second cause and one "
            f"this probe did not measure: {msg}")
    # The retired line itself, assembled so this file does not contain the string
    # whose absence it pins — the same trap the #1683/#1744 scan above dodges.
    assert ("or the port " + "never closed") not in msg, (
        f"the retired two-cause sentence is back: {msg}")

    # Clause 4 on the same outage: further unhealthy ticks add nothing.
    import workers.sources.scheduled_task as st

    for _ in range(3):
        await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"one uninterrupted STOPPED outage raised {len(alerts)} alerts across 4 "
        "ticks — one per outage is still the contract (#938)")


async def test_an_unreachable_supervisord_is_named_as_the_cause_it_measured(
        aut, monkeypatch, tmp_path):
    """Clause 3, first edge: the tick that never happened is its own sentence.

    This is the case the gate's fallback was BUILT for, so its wording was already
    half right and still had to stop offering the other half as an alternative.
    """
    from workers import service_probe as sp

    probe, calls = _shared_probe_with_supervisord_down(monkeypatch)
    assert calls == [] and probe.streaks == {}, (
        "a skipped tick produced announcements or a streak, so the probe is no "
        "longer the instrument these nodes assume it is")
    assert probe.no_streak_cause(sp.PRIMARY_ENGINE) == (
        sp.NO_STREAK_SUPERVISOR_UNREACHABLE), (
        "the skipped tick recorded no reason, which is the hole #4468 is about: "
        "the gate would have to guess again")

    alerts, _q = await _alert_after_47_min_of_no_health(monkeypatch, tmp_path,
                                                        "unreachable")
    assert len(alerts) == 1, f"no alert on a 47-minute outage: {alerts}"
    msg = alerts[0]
    assert "supervisord was unreachable" in msg, (
        f"the alert does not name the unreachable supervisor as its cause: {msg}")
    assert "47 min" in msg, (
        f"the alert no longer reports the gate's own 47-minute measurement: {msg}")
    for other in _other_no_streak_clauses(sp.NO_STREAK_SUPERVISOR_UNREACHABLE):
        assert other not in msg, (
            f"the alert also claims {other!r} beside the cause it measured: {msg}")


async def test_an_answering_port_is_named_as_the_cause_it_measured(
        aut, monkeypatch, tmp_path):
    """Clause 3, second edge: /health dead on an OPEN socket.

    The wedged-vLLM shape is the reason this gate's own timer is not dead code
    (#1683), and it is the one no-streak case where the port is emphatically not
    closed — so naming a closed port here would be the false half again.
    """
    from workers import service_probe as sp

    probe, calls = _shared_probe_left_without_streak(monkeypatch, "RUNNING",
                                                     port_open=True)
    assert calls == [] and probe.streaks == {}
    assert probe.no_streak_cause(sp.PRIMARY_ENGINE) == sp.NO_STREAK_PORT_ANSWERING

    alerts, _q = await _alert_after_47_min_of_no_health(monkeypatch, tmp_path,
                                                        "answering")
    assert len(alerts) == 1, f"no alert on a 47-minute outage: {alerts}"
    msg = alerts[0]
    assert "port is answering" in msg, (
        f"the alert does not name the answering port as its cause: {msg}")
    assert "47 min" in msg, (
        f"the alert no longer reports the gate's own 47-minute measurement: {msg}")
    assert "closed-port streak" not in msg, (
        f"the alert quotes a closed-port streak for a service whose port is "
        f"answering: {msg}")
    for other in _other_no_streak_clauses(sp.NO_STREAK_PORT_ANSWERING):
        assert other not in msg, (
            f"the alert also claims {other!r} beside the cause it measured: {msg}")


def test_every_no_streak_state_has_exactly_one_clause_and_no_disjunction():
    """Clause 1, on the table itself rather than one rendered case at a time.

    The gate owes a sentence of its own to each of the four answers
    `ServiceProbe.no_streak_cause` can give — `program_stopped`,
    `port_answering`, `supervisord_unreachable` and `no_observation`, the last
    one meaning nothing looked at the service at all. The three checks below are
    what makes the branch a
    measurement rather than a wording: every state has a clause, no two states
    share one (a shared clause is a disjunction wearing a different hat), and no
    clause reaches for a second cause with "or"/"nor" — a disjunction is exactly
    what made each false half unfalsifiable from the line alone.
    """
    import inspect
    import re

    from workers import service_probe as sp
    import workers.sources.scheduled_task as st

    clauses = st._NO_STREAK_CLAUSES
    assert set(clauses) == set(sp.NO_STREAK_STATES), (
        f"the gate's clause table covers {sorted(clauses)} but the probe can "
        f"answer {sorted(sp.NO_STREAK_STATES)} — a state without a clause is a "
        "back to a guess, and #4468 is about guessing")
    texts = list(clauses.values())
    assert all(t.strip() for t in texts), f"an empty clause: {clauses}"
    assert len(set(texts)) == len(texts), (
        f"two states share one clause, so the alert cannot say which was "
        f"measured: {clauses}")
    for state, text in clauses.items():
        assert not re.search(r"\b(or|nor)\b", text), (
            f"the clause for {state!r} offers a disjunction — {text!r} — which is "
            "the defect #4468 was filed against, in prose that now looks measured")

    # And the branch reads the table instead of carrying its own wording: the
    # retired sentence must be gone from the module, not merely unused. Its own
    # literal is assembled rather than written out, because a file that contains
    # the string it forbids can never pass the check.
    retired = ("or the port " + "never closed")
    assert retired not in inspect.getsource(st), (
        "the retired two-cause disjunction is still in scheduled_task.py")


# ── The run record vetoes a second dispatch of a period that already ran ──────
# #1296. An arch-review stray sweep reverted task #82's completion stamp 48 s
# after the run finished, so `last_run` stayed on 2026-09-19, elapsed read a full
# 24 h on the next tick, and the same nightly job dispatched again 27 s after it
# finished. Every gate that existed read the task file, and the task file is in
# the vault — the thing that got rewritten. These tests pin the one verdict that
# consults a second, gitignored account: the run record.

STALE_19 = "2026-09-19T13:07:31.589361+00:00"
RUN_20_DONE = "2026-09-20T13:07:04.862230+00:00"
REDISPATCH_20 = dt.datetime(2026, 9, 20, 13, 8, 17, 549634, tzinfo=dt.timezone.utc)


def _record(aut, task_id, run_id, *, status, completed_at, started_at=None):
    """A run record on disk, in the exact shape `run_task` writes: `---`
    delimited front matter then the body. Without the delimiters the loader
    under test never sees front matter, so the fixture would test nothing."""
    d = aut.AUTONOMY_RUNS_DIR / str(task_id)
    d.mkdir(parents=True, exist_ok=True)
    fm = {"run_id": run_id, "task_id": task_id, "status": status,
          "completed_at": completed_at}
    if started_at:
        fm["started_at"] = started_at
    (d / f"{run_id}.md").write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\nreport\n",
        encoding="utf-8")


def test_a_stale_last_run_cannot_re_dispatch_a_task_the_record_says_succeeded(
        aut, monkeypatch):
    """The 2026-09-20 window for task #82, with the timestamps as recorded.

    `last_run`/`next_run` are the values the vault held after the sweep reverted
    the stamp; the record's times are `run_82_20260920_130244.md`'s own; `now` is
    the instant queue row 8514 was enqueued. At that instant elapsed-since-
    `last_run` is 86,446 s against an 82,800 s interval minus the 3,600 s window
    slack, so the elapsed gate calls it due and only the record can refuse.

    The second half is the clause's other edge: 23 h 59 m later the same record
    must NOT hold it. A guard that kept refusing would be a worse failure than
    the duplicate it prevents.
    """
    _pin(aut, monkeypatch, REDISPATCH_20)
    monkeypatch.setattr(aut, "_local_hour", lambda: 6)  # hour 06 local, UTC-7
    write_task(aut, 82, name="Nightly Retrieval Eval", frequency="daily",
               skill_name="retrieval-eval", status="up_next",
               preferred_hours=[6], last_run=STALE_19, next_run=STALE_19)
    task = read_task(aut, 82)
    _record(aut, 82, "run_82_20260920_130244", status="success",
            completed_at=RUN_20_DONE, started_at="2026-09-20T13:02:44.476948+00:00")

    assert aut._already_ran_this_period(task, now=REDISPATCH_20) == "run_82_20260920_130244"
    assert aut._is_task_due(task, [task], now=REDISPATCH_20) is False
    # And the board says why, in the same vocabulary. A reverted stamp with the
    # window open is otherwise indistinguishable from a scheduler that silently
    # skipped a night.
    assert aut.hold_reason(task, [task], now=REDISPATCH_20) == aut.RUN_SUCCESS_HOLD

    # Expiry: past the guard's hold, the same never-repaired file must dispatch.
    later = REDISPATCH_20 + dt.timedelta(hours=23, minutes=59)
    assert aut._already_ran_this_period(task, now=later) == ""
    assert aut._is_task_due(task, [task], now=later) is True


def test_the_guard_holds_exactly_as_long_as_the_intact_stamp_would(
        aut, monkeypatch):
    """The guard must substitute for the lost stamp and never delay past it.

    A run that COMPLETED at S makes the elapsed gate grant due-ness at
    S + interval - slack (the slack the windowed task is given, because
    completion time drifts the cycle later every night otherwise). The guard
    refuses while `now < S + interval - slack` — the same instant, to the second.
    Two ticks either side of it: refused at 13:08:17Z on the 20th, due at
    12:08:17Z on the 21st — one second past S + (86,400 − 3,600) =
    2026-09-21T12:07:04.862230Z — and the healthy path would have dispatched at
    that same moment. That identity is what makes the guard safe to add to
    every dispatch path; a period anchored on `last_run` or `next_run` instead —
    both vault writes, both reverted by this very defect — would hold a task
    inside one stale period forever and silence it outright.
    """
    _pin(aut, monkeypatch, REDISPATCH_20)
    monkeypatch.setattr(aut, "_local_hour", lambda: 6)
    write_task(aut, 76, name="Queue Health Check", frequency="daily",
               skill_name="queue-health-check", status="up_next",
               preferred_hours=[6], last_run=STALE_19)
    task = read_task(aut, 76)
    _record(aut, 76, "run_76_20260920_130244", status="success",
            completed_at=RUN_20_DONE)

    assert aut._is_task_due(task, [task], now=REDISPATCH_20) is False

    # S + (interval - slack) = 2026-09-20T13:07:04.862230Z + 82,800 s =
    # 2026-09-21T12:07:04.862230Z. The first tick strictly after it dispatches.
    past_hold = dt.datetime(2026, 9, 21, 12, 8, 17, tzinfo=dt.timezone.utc)
    assert aut._is_task_due(task, [task], now=past_hold) is True


def test_a_failed_run_record_does_not_refuse_the_next_dispatch(aut, monkeypatch):
    """The guard reads `status`, not the existence of a record.

    Same instant, same stale `last_run`, one field different: a failed run stays
    eligible, or the guard would silently retire every task that had one bad
    night. `last_failure_at` is absent, so the failure-cooldown gate is not what
    keeps it eligible either.
    """
    _pin(aut, monkeypatch, REDISPATCH_20)
    monkeypatch.setattr(aut, "_local_hour", lambda: 6)
    write_task(aut, 82, frequency="daily", skill_name="retrieval-eval",
               status="up_next", preferred_hours=[6], last_run=STALE_19)
    task = read_task(aut, 82)
    _record(aut, 82, "run_82_20260920_130244", status="failed",
            completed_at=RUN_20_DONE)

    assert aut._already_ran_this_period(task, now=REDISPATCH_20) == ""
    assert aut._is_task_due(task, [task], now=REDISPATCH_20) is True
    assert aut.hold_reason(task, [task], now=REDISPATCH_20) is None


def test_a_task_with_no_declared_period_is_never_vetoed_by_a_record(aut, monkeypatch):
    """No `frequency`, no `runs_per_day` → no defensible window → no veto.

    A success of unknown age would otherwise silence the job forever, which is a
    worse failure than the duplicate. Such a task is not due either — the cadence
    gate refuses it first (`hold_reason` answers "no frequency") — so what this
    pins is that the guard is inert, not load-bearing, in that shape.
    """
    _pin(aut, monkeypatch, REDISPATCH_20)
    write_task(aut, 55, skill_name="some-skill", status="up_next",
               frequency=None)   # `write_task` drops keys whose value is None
    task = read_task(aut, 55)
    _record(aut, 55, "run_55_20260920_120000", status="success",
            completed_at="2026-09-20T12:00:10+00:00")

    assert aut._run_period_start(task, now=REDISPATCH_20) is None
    assert aut._already_ran_this_period(task, now=REDISPATCH_20) == ""


@pytest.mark.asyncio
async def test_a_succeeded_run_cannot_be_enqueued_twice_in_one_night(
        aut, tmp_path, monkeypatch):
    """The harm the item predicted, refused by the DISPATCHER (clause 4).

    Task #82 writes one `eval/baselines/nightly-<date>-*.json` per night.
    `scripts/eval_trend_stats.load_window` returns one `Night` per FILE — sorted by
    each file's own `ran_at`, never deduplicated by date — and the caller pairs
    consecutive rows, so a second file for one night is accepted by `join_ids`
    (same query ids) and becomes a night→itself transition in the series, while
    the row count that stands for "how many nights" overstates by one. On
    2026-09-20 only judgment stopped that: the second dispatch spent 259 s and
    2,254,592 tokens of a primary engine turn to conclude "this is a duplicate
    dispatch, I won't re-run", and the fleet default is that a run follows its
    skill.

    The instant is the real clock, not a pinned one, so this holds whatever `TZ`
    pytest runs under. The run itself is the real `autonomy.run_task` with
    `app.harness.run_query` patched to the canned `stop` stream — the same call
    `scheduled_task.execute` makes — so both accounts the guard reads are written
    by production code: the vault stamp AND the run record. Nothing here touches
    `eval/baselines/`; the only writer of a second baseline that has to be
    stopped is the dispatcher handing the job a second turn.
    """
    import workers.sources.scheduled_task as st
    from workers.queue import WorkQueue

    q = WorkQueue(tmp_path / "workers.db")
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    # The stall alarms live in this module and notify through autonomy; the
    # queue rows are what this test reads, and no Discord message is owed here.
    monkeypatch.setattr(aut, "_notify_alert_channel", lambda *a, **k: None)
    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT, RESULT]))
    write_task(aut, 102, name="Nightly Retrieval Eval", frequency="daily",
               skill_name="retrieval-eval", status="up_next",
               timeout_seconds=120)

    async def tick():
        """One scheduler tick, then close what it enqueued.

        Draining matters: an item left in `queued` would dedup-collide on
        `scheduled-task:102` and the NEXT tick would enqueue nothing for a reason
        that has nothing to do with the guard — the test would pass on plumbing.
        """
        await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
        rows = [i for i in q.list_items(source="scheduled-task", limit=500)
                if i.state == "queued" and i.payload.get("task_id") == 102]
        for i in rows:
            q.mark_completed(i.id)
        return rows

    # Tick 1: no run record, no stamp — the first run must be dispatched.
    assert len(await tick()) == 1, (
        "a first-ever run must still be dispatched — the guard's subject is the "
        "second one, not the first")
    result = await aut.run_task(102)
    assert result["success"] is True
    assert read_task(aut, 102)["last_run"], "the success stamped the task file"
    assert len(list((aut.AUTONOMY_RUNS_DIR / "102").glob("run_*.md"))) == 1

    # Tick 2: the stamp survived, so the elapsed gate alone refuses.
    assert await tick() == []

    # Tick 3: the stamp is gone — what an arch-review stray sweep actually
    # leaves behind. The run record is now the only thing between this task and a
    # second `nightly-<date>-*.json` for the same night.
    stripped = dict(read_task(aut, 102))
    for key in ("last_run", "last_attempt", "next_run"):
        stripped.pop(key, None)
    (aut.AUTONOMY_DIR / "102-task102.md").write_text(
        f"---\n{yaml.dump(stripped, default_flow_style=False)}---\n"
        f"{stripped.get('body', '')}", encoding="utf-8")
    board = [read_task(aut, 102)]

    assert await tick() == [], (
        "a reverted `last_run` re-dispatched a task whose run record reports "
        "`status: success` — that second turn is what would have written the "
        "second same-night baseline")
    assert board[0].get("last_run") is None, "the file is still the reverted one"
    assert aut.hold_reason(board[0], board) == aut.RUN_SUCCESS_HOLD, (
        "the board must name the veto, or the skipped dispatch reads as a "
        "scheduler that silently dropped the job")
    assert len(list((aut.AUTONOMY_RUNS_DIR / "102").glob("run_*.md"))) == 1, (
        "one run record, one night")


# ── `model:` validated against the configured slots (#1209) ──────────────────
#
# Task #85 dispatched on 2026-09-16 carrying `model: eco`, an alias
# `config.yaml` never defined, and burned three sub-second vLLM 404s before the
# row disabled itself. Every one of those refusals was avoidable with one
# membership test against `models:` — and the three that were spent were spent
# because the 404 was booked as a task failure, so the check below refuses
# BEFORE any engine call and BEFORE `failure_count` moves.

_CONFIGURED_MODELS = {"primary": {"alias": "primary"},
                      "secondary": {"alias": "secondary"}}


def _stub_engine(monkeypatch):
    """Replace the engine with a recorder; return the list of attempted calls.

    `MODEL_CONFIGS` is pinned to two slots so the refusal text names
    `primary, secondary` as a property of this fixture and not of whatever the
    live config.yaml happens to define the day someone adds a third model.
    """
    calls = []

    async def _rq(messages, options):
        calls.append(options)
        yield TEXT
        yield RESULT

    import app.harness as harness
    monkeypatch.setattr(harness, "run_query", _rq)
    monkeypatch.setattr("app.config.MODEL_CONFIGS", _CONFIGURED_MODELS, raising=False)
    return calls


def _stub_sessions(monkeypatch):
    created = []
    monkeypatch.setattr("app.sessions_io.create_session",
                        lambda sid, **_kw: created.append(sid), raising=False)
    return created


async def test_a_model_that_is_not_a_configured_slot_refuses_before_the_engine(aut, monkeypatch):
    """Clause 1: `model: eco` cannot dispatch, and the refusal says why.

    The proof of "before the engine" is that the engine was never reached — the
    recorder stays empty and no run record exists, so there is no vLLM 404
    artifact for the next reader to find, which is what the acceptance check
    asks must stop happening. `create_session` is asserted too: a dispatch that
    was refused must not leave a phantom session row behind either.
    """
    calls = _stub_engine(monkeypatch)
    sessions = _stub_sessions(monkeypatch)
    write_task(aut, 1, model="eco")

    result = await aut.run_task(1)

    assert result["success"] is False
    text = result["error"]
    assert "eco" in text, f"the refusal must name the offending value, got: {text}"
    assert "primary" in text and "secondary" in text, (
        f"the refusal must name the slots that DO exist, got: {text}")
    assert calls == [], "a refused dispatch must not reach the engine at all"
    assert sessions == [], "a refused dispatch must not create a session either"
    assert list(aut.AUTONOMY_RUNS_DIR.rglob("run_*.md")) == [], (
        "a refused dispatch writes no run record — the #1209 artifact was a "
        "404 in a run record nobody read")


async def test_a_configured_model_or_the_default_fallback_still_dispatches(
        aut, monkeypatch, tmp_path):
    """Clause 2: the validator refuses typos, never a working dispatch.

    Three shapes must all still run: a slot key (`primary`), a declared alias
    (`secondary`), and no `model:` at all, which falls back to the `model.default`
    of the config file `run_task` reads.

    The third case is why this test carries its own `config.yaml`. Pointing
    `LLOYD_HOME` at a fixture config whose `model.default` is `secondary` — a
    real slot, and NOT this box's default, which is `primary` — is what makes the
    assertion falsifiable: measured against the live default, a fallback that
    hardcoded the string `"primary"` would have passed the first version of this
    test, because the fixture and the box happened to agree. `secondary_enabled`
    is forced on for the same reason: `resolve_model_alias` rewrites
    `secondary`→`primary` when that switch is off, and with it off every case
    below collapses onto `primary` and neither the slot lookup nor the fallback
    has any observable content. That rewrite predates this check and is unchanged
    by it — pinned separately at
    `test_a_secondary_task_still_falls_back_when_the_secondary_slot_is_off`.
    """
    from app.config import CONFIG

    cfg = tmp_path / "config.yaml"
    cfg.write_text("agent:\n  max_turns: 60\nmodel:\n  default: secondary\n")
    monkeypatch.setattr(autonomy, "LLOYD_HOME", tmp_path)
    monkeypatch.setitem(CONFIG, "secondary_enabled", True)

    for model, expected in (("primary", "primary"),
                            ("secondary", "secondary"),
                            # Unset: must land on THIS file's default, not the
                            # box's, and not on a literal.
                            (None, "secondary")):
        calls = _stub_engine(monkeypatch)
        write_task(aut, 1, model=model)

        result = await aut.run_task(1)

        assert result["success"] is True, (
            f"model={model!r} was refused; only an unconfigured NAME may be")
        assert len(calls) == 1, f"model={model!r} must reach the engine once"
        handed = getattr(calls[0], "model", None)
        assert handed in _CONFIGURED_MODELS, (
            f"the engine was handed {handed!r}, which is not a configured slot")
        assert handed == expected, (
            f"model={model!r}: expected the engine to be handed {expected!r}, "
            f"got {handed!r}")


async def test_the_unset_model_lands_on_the_default_this_box_boots_with(
        aut, monkeypatch):
    """Clause 2's literal: `model.default: primary`, read off the tracked file.

    The test above proves the fallback is READ from a config file; this one proves
    what the shipped one says, because the clause is stated in terms of `primary`
    and a fixture cannot stand in for the file `run_task` opens when
    `LLOYD_HOME` is unpatched — which is the state production runs in. Both halves
    are checked: that `config.yaml` really carries `model.default: primary` (it is
    a tracked, human-editable file, so the premise is measured, not assumed), and
    that an unset `model:` therefore hands the engine `primary` rather than the
    empty string `resolve_model_alias` would otherwise pass through.

    If a person ever repoints the default, this fails and names the file — the
    clause's wording then needs the same edit, which is the point of pinning it.
    """
    import yaml as _yaml
    from app.config import CONFIG

    shipped = _yaml.safe_load(
        (autonomy.LLOYD_HOME / "config.yaml").read_text()) or {}
    default = (shipped.get("model") or {}).get("default")
    assert default == "primary", (
        f"clause 2 is written against `model.default: primary`; "
        f"{autonomy.LLOYD_HOME / 'config.yaml'} now says {default!r}")
    assert default in _CONFIGURED_MODELS, "and the default is itself a real slot"
    assert (CONFIG.get("model") or {}).get("default") == default, (
        "the file this process actually booted with says the same thing")

    calls = _stub_engine(monkeypatch)
    write_task(aut, 1, model=None)

    result = await aut.run_task(1)

    assert result["success"] is True, "an unset model is the default path, not a refusal"
    assert len(calls) == 1
    assert getattr(calls[0], "model", None) == "primary"


async def test_a_secondary_task_still_falls_back_when_the_secondary_slot_is_off(
        aut, monkeypatch):
    """The pre-existing `secondary_enabled` rewrite survives the new validator.

    `resolve_model_alias` turns `secondary` into `primary` when the switch is
    off, and it runs BEFORE the membership test. With both `primary` and
    `secondary` configured the rewritten value is a configured slot either way,
    so this dispatch must not be refused — a validator that ran first, or that
    checked the file's raw string instead of the resolved one, would refuse a
    task that has always worked.
    """
    from app.config import CONFIG

    monkeypatch.setitem(CONFIG, "secondary_enabled", False)
    calls = _stub_engine(monkeypatch)
    write_task(aut, 1, model="secondary")

    result = await aut.run_task(1)

    assert result["success"] is True, "a switched-off secondary falls back; it does not refuse"
    assert len(calls) == 1
    assert getattr(calls[0], "model", None) == "primary"


async def test_a_refusal_leaves_one_line_in_the_task_file_it_refuses(aut, monkeypatch):
    """The refusal is durable where a person reads, not only in a log line.

    `run_task` returns a `skipped` queue row and logs at error level; the review
    rung of the previous round named the gap — "the refusal is loud but not
    durable", and clause 3 forbids the obvious remedy of moving the row. The task
    file's own Activity Log is the durable surface that already works on this box
    (it is where #85's `DISABLED after 3 consecutive failures` line landed), so
    the refusal gets one line there naming the value and the real slots. Once
    per (task, model): a refusal does not consume the retry budget, so the same
    typo is refused again on the next tick and the next, and a curated file that
    grows a line per tick is a file nobody reads.
    """
    monkeypatch.setattr(autonomy, "_model_refusal_logged", set())
    _stub_engine(monkeypatch)
    _stub_sessions(monkeypatch)
    path = write_task(aut, 1, model="eco")

    await aut.run_task(1)
    lines = [ln for ln in path.read_text().splitlines()
             if "not a configured alias" in ln]
    assert len(lines) == 1, f"one durable line for the first refusal, got {lines}"
    assert "eco" in lines[0] and "primary" in lines[0] and "secondary" in lines[0]

    await aut.run_task(1)
    await aut.run_task(1)
    lines = [ln for ln in path.read_text().splitlines()
             if "not a configured alias" in ln]
    assert len(lines) == 1, (
        f"the second and third refusal must not repeat the note, got {lines}")
    # And clause 3 again from the other side: the note is a body append, so no
    # front-matter field moved to carry it.
    assert int(read_task(aut, 1)["failure_count"]) == 0

# ---------------------------------------------------------------------------
# #3517 — the gate decides a `model:` pin, and decides it before the health wait
#
# The site is `workers/sources/scheduled_task.py`, and the defect was that its
# per-model gate could not tell two things apart: a model config DOES define, whose
# endpoint is in `base_url:` rather than `env.ANTHROPIC_BASE_URL`, and a pin naming no
# model at all. Both resolved to the PRIMARY's health URL, so the first was gated on a
# server its runs never touch and the second was waved through and refused later by the
# engine (`#1209`'s `_model_dispatch_refusal`, which writes no run record — the queue
# row was the only trace that a dispatch was even attempted). Clause 4, the
# config-unreadable leg that keeps falling back to the literal, is pinned in
# `tests/test_workers_sources.py` beside the #1684 test for it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_model_pin_is_decided_at_the_gate_before_the_health_wait(
        aut, monkeypatch, tmp_path):
    """Clauses 1-3 at one seat: the typo is skipped, the endpoint is its own.

    Pins live in task files, which is where the gate reads them: `get_due_tasks`
    returns the fields a tick needs for due-ness and has never carried a `model:` key,
    so a due dict with one in it would be testing a key production does not send.
    """
    from app import config as cfg
    from workers.queue import QueueItem, WorkQueue
    from workers.sources import scheduled_task

    write_task(aut, 91, name="good", model="primary")
    write_task(aut, 92, name="typo", model="secodary")
    monkeypatch.setattr(aut, "recover_stuck_tasks", lambda *a, **k: [])
    monkeypatch.setattr(
        aut, "get_due_tasks", lambda *a, **k: [
            {"id": 91, "name": "task91", "priority": "medium"},
            {"id": 92, "name": "task92", "priority": "medium"}])

    # A `secondary` that declares its endpoint ONLY as `base_url:`, with the
    # secondary switch on so the alias is not rewritten to primary.
    (tmp_path / "config.yaml").write_text(
        "model:\n  default: primary\n"
        "models:\n"
        "  primary:\n    alias: primary\n"
        "    env:\n      ANTHROPIC_BASE_URL: http://127.0.0.1:8096\n"
        "  secondary:\n    alias: secondary\n"
        "    base_url: http://127.0.0.1:9993\n"
        "    env:\n      ANTHROPIC_API_KEY: no-key-required\n",
        encoding="utf-8")
    monkeypatch.setattr(aut, "LLOYD_HOME", tmp_path)
    monkeypatch.setitem(cfg.MODEL_CONFIGS, "secondary",
                        {"alias": "secondary",
                         "base_url": "http://127.0.0.1:9993",
                         "env": {"ANTHROPIC_API_KEY": "no-key-required"}})
    monkeypatch.setitem(cfg.CONFIG, "secondary_enabled", True)

    monkeypatch.setattr(scheduled_task, "_vllm_healthy", lambda *a, **k: True)
    q = WorkQueue(tmp_path / "pin-gate.db")
    await scheduled_task.enqueue_if_due(q, {"max_enqueue_per_tick": 5})

    enqueued = sorted(r.payload.get("task_id")
                      for r in q.list_items(source="scheduled-task"))
    assert enqueued == [91], (
        f"the queue holds {enqueued}: a pin config does not define was enqueued, or "
        "the refusal took the valid one with it")

    assert scheduled_task._model_health_url("secondary") == (
        "http://127.0.0.1:9993/health"), (
        "a configured model whose endpoint is only in base_url was resolved to "
        f"{scheduled_task._model_health_url('secondary')}")
    assert scheduled_task._model_health_url("primary") == (
        "http://127.0.0.1:8096/health")

    def _tripwire(*_a, **_k):
        raise AssertionError("the pre-flight probed a server for an unresolvable pin")

    monkeypatch.setattr(scheduled_task, "_vllm_healthy", _tripwire)
    item = QueueItem(id=1, source="scheduled-task", kind="run", priority=50,
                     payload={"task_id": "92"}, dedup_key=None, state="running",
                     attempts=1, enqueued_at="", claimed_at=None, claimed_by=None,
                     completed_at=None, error=None)
    out = await scheduled_task.execute(item)
    assert out["status"] == "skipped", out
    assert "secodary" in out["skipped"], out
    assert "secodary" in out["summary"], (
        "`summary` is the key `normalize_result` lifts into the runs row's error "
        f"column, so the refusal has to be in it to be readable afterwards: {out}")
    assert "http://" not in out["skipped"], (
        f"the refusal names a server rather than the pin: {out['skipped']}")
    assert out["refusal"] == "unconfigured_model", (
        "the gate and the engine must stamp one class, so one query finds both")



async def test_the_refusal_survives_the_real_execute_adapter(
        aut, monkeypatch, tmp_path):
    """The refusal reaches the board as a skipped row that says why — across the seam.

    `workers/sources/scheduled_task.execute()` builds the dict the queue stores
    from a HAND-WRITTEN whitelist (`status`, `summary`, `task_id`,
    `artifact_path`, `response`, `meta`, `claims`), and `workers/pool.
    normalize_result` is the hop after it. A test that hands `normalize_result` a
    dict shaped like `execute()`'s output asserts on its own input and never
    touches either (#945 severed the pilot's `claims` exactly there, for 4,922
    rows). So this drives the real `run_task` refusal through the real
    `execute()` into the real `normalize_result`.

    The outcome the pool's own docstring is written to prevent is the one being
    refused here: `{"skipped": reason}` with no status was recorded as a SUCCESS
    for all 22 runs of `automod-regression`, so "a check that never ran" read as
    "a check that ran and found nothing". For #1209 the same misread would be
    worse — a task that cannot dispatch at all would read as a green night.

    Stubbed only what is not this claim: the model loop, the vLLM health probe
    `execute()` waits on before it dispatches, and the Discord completion
    notifier. Everything between `run_task` and `normalize_result` is shipped
    code.
    """
    import workers.sources.scheduled_task as scheduled_task
    from workers.pool import normalize_result
    from workers.queue import QueueItem

    calls = _stub_engine(monkeypatch)
    _stub_sessions(monkeypatch)
    write_task(aut, 1, name="Nightly Secondary Routing Eval", model="eco")
    monkeypatch.setattr(scheduled_task, "_vllm_healthy", lambda *a, **k: True)
    # #3517 put a gate refusal in front of this: the same pin now stops in `execute`'s
    # pre-flight, so `run_task` is never reached and the stub below never speaks.
    # Pinned off deliberately — what this node exists to prove is that the ENGINE's
    # refusal survives the adapter's whitelist, and that is unchanged. The gate's own
    # answer for this pin is pinned by
    # `test_a_model_pin_is_decided_at_the_gate_before_the_health_wait` below.
    monkeypatch.setattr(scheduled_task, "_model_pin_refusal",
                        lambda *_a, **_k: None)

    async def _no_notify(*_a, **_k):
        return None
    monkeypatch.setattr("app.discord_notify._discord_notify_task_complete", _no_notify)

    item = QueueItem(id=1, source="scheduled-task", kind="run", priority=50,
                     payload={"task_id": "1"}, dedup_key=None, state="running",
                     attempts=1, enqueued_at="", claimed_at=None, claimed_by=None,
                     completed_at=None, error=None)
    out = await scheduled_task.execute(item)

    assert out["status"] == "skipped", out
    assert "eco" in out["summary"] and "primary" in out["summary"], out
    assert calls == [], "crossing the seam must not smuggle in an engine call"

    norm = normalize_result(item, out)
    assert norm["status"] == "skipped", (
        "a refused dispatch must not be the pool's default `success`")
    assert "eco" in norm["summary"] and "not a configured alias" in norm["summary"], (
        f"the row a human reads must carry the refusal, got: {norm['summary']!r}")
    assert norm["artifact_path"] == "", (
        "no run record exists, so the row must not point at one")


async def test_an_unknown_model_refusal_does_not_spend_the_retry_budget(aut, monkeypatch):
    """Clause 3: one typo in one field cannot disable a schedule.

    The 09-16 refusals were booked as `failure_kind: task`, so three of them
    hit `max_retries: 3` and nulled `next_run`. This task starts one failure
    short of that line with the SAME bad model: if the refusal were recorded as
    a failure, the file would read `status: failed` afterwards. Every field
    that a failure would move is compared against its own before-value, so the
    test fails on a refusal that writes any of them.
    """
    _stub_engine(monkeypatch)
    write_task(aut, 1, model="eco", failure_count=2, max_retries=3)
    before = read_task(aut, 1)

    result = await aut.run_task(1)

    assert result["success"] is False
    assert result.get("disabled") is not True
    after = read_task(aut, 1)
    assert int(after["failure_count"]) == 2, "a config refusal is not a retry"
    for field in ("status", "failure_count", "next_run", "last_attempt", "last_run"):
        assert after.get(field) == before.get(field), (
            f"`{field}` moved on a refused dispatch: {before.get(field)!r} -> "
            f"{after.get(field)!r}")


# ── #939: the unparseable-file scan is a cadence, not a startup one-shot ───────
#
# `_unparseable_task_files` re-reads every task file from scratch, but
# `enqueue_if_due` called it behind one flag set on the first tick, so the
# scheduler's answer to "can I parse every task file?" stayed the answer from the
# moment it booted. A file that became unparseable afterwards — a half-written
# file from a crashed vault sync, a bulk edit truncated before its closing `---`
# fence — stopped being dispatched and nothing said so. Neither stall alarm can
# cover it: `_grossly_overdue` iterates `_all_runnable_tasks` and
# `_next_run_stalled` iterates `dependency_resolution_set()`, both built from
# files that ALREADY parse, so a file parsing to `None` is absent from their input
# as well as from the dispatch list. Restarts re-ran the scan, and an automod
# round under observation can defer a restart for a day, so "until the next
# restart" is not a short window.
#
# These tests step the clock forward instead of waiting out uptime. The corruption
# is a real file write into the fixture's `AUTONOMY_DIR`, and the scan is the real
# one running on a real executor thread, so an alert here can exist only if the
# scheduler genuinely lost a task. What is stubbed is what leaves the process: the
# model-server probe and the Discord post. Real delivery to the channel for a
# mid-uptime corruption is a person's check on a live file, not something to
# simulate here.
#
# The clause each node pins, so a reader grading the item need not search for the
# mapping (item #939's acceptance clauses, in their own order):
#   1  test_the_unparseable_scan_runs_again_on_a_bounded_cadence
#   2  test_a_file_that_turns_unparseable_mid_uptime_alerts_exactly_once
#   3  test_the_unparseable_alert_follows_transitions_not_scans

def _unparseable_fleet(aut):
    """One healthy `daily` task, and its file path for a test to corrupt.

    Freshly run and a full period from its own `next_run`, so at the pinned
    instant it is neither 2.5x overdue nor past its next_run: the alert count in
    this section belongs to the unparseable scan alone, and neither stall alarm
    adds a clause to it.
    """
    write_task(aut, 771, last_run=PIN.isoformat(),
               next_run=(PIN + dt.timedelta(days=1)).isoformat())
    return aut.AUTONOMY_DIR / "771-task771.md"


def _clean_unparseable_state(monkeypatch):
    """`_state` with the scan never run and no file already alerted on, and both stall
    streaks plus the outage accounting at zero, so a tick here inherits neither another
    test's cadence nor its cooldown. Routed BY KEY (#1682): the scan's two slots are
    the watchdog's to keep, the outage's three are not."""
    seed_state(monkeypatch,
               unparseable_scan_at=None, unparseable_alerted=set(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None,
               **{"vllm_down_logged": False, "vllm_down_since": None,
                  "vllm_down_alerted": False})


def _watch_alerts(monkeypatch, st):
    """Stub the two things that leave the process — the model-server health probe
    and the Discord post — and hand back the list the alerts land in.

    The health probe is the source's (#938 put the gate on the dispatch path and #1682
    left it there); the post is captured from BOTH modules, because #1682 moved the
    stall alarms and left the outage alarm where it was, and a scan test that read only
    one of the two posts would call a noisy fleet a silent one.
    """
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    alerts: list[str] = []
    return capture_alerts(monkeypatch, alerts)


def _unparseable_clock(aut, monkeypatch, st):
    """Pin the scheduler's clock at `PIN` and return a step of one scan cadence.

    The cadence is measured in scheduler uptime, which a test may not wait out:
    at the pool's 60 s tick, a 30-minute interval is 30 minutes of wall clock.
    `autonomy._utcnow` is the one instant this scan and both stall detectors read,
    so stepping it steps uptime, and no stdlib `datetime` attribute is touched.

    The interval is asserted to exist rather than simply read: declaring one is
    what makes this a cadence, so on the pre-fix source the failure names the
    defect instead of dying on an attribute lookup.
    """
    # Read from the module that owns the scan since #1682: the interval travelling
    # with the code that reads it is part of what the move is for.
    assert getattr(fw, "_UNPARSEABLE_SCAN_SECONDS", None) is not None, (
        "the scan declares no re-run interval, so it is still the one that runs on "
        "the first tick and never again: there is no cadence to step")
    now = [_pin(aut, monkeypatch)]

    def step():
        now[0] = now[0] + dt.timedelta(seconds=fw._UNPARSEABLE_SCAN_SECONDS)
        _pin(aut, monkeypatch, when=now[0])

    return step


def _corrupt(path):
    """Make a task file unparseable the way it happens for real: the file exists
    and is named like a task, but has no front matter to parse.

    This is the class `autonomy._parse_task_file` returns `None` for, which is the
    class this scan exists for. Mangled YAML is the other class and it is not here:
    since 5da3c01 it comes back as a degraded dict (`_yaml_broken: True`) and keeps
    being dispatched, so it does not belong in this alert.
    """
    path.write_text("")


async def test_the_unparseable_scan_runs_again_on_a_bounded_cadence(
        aut, monkeypatch, tmp_path):
    """Clause 1: the scan re-runs inside the tick, at most once per interval.

    The spy wraps the real helper instead of replacing it, so what is counted is
    the real directory scan on the real executor thread. The middle tick at the
    SAME instant is the non-vacuity half: a scan that simply ran on every tick
    would satisfy "more than once" while making the alert a per-minute broadcast,
    so the count has to hold at one there. Pre-fix the flag is set on the first
    tick and the count is 1 for every tick after it, at any clock.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    _unparseable_fleet(aut)
    step = _unparseable_clock(aut, monkeypatch, st)
    _clean_unparseable_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch, st)

    scans: list[int] = []
    real = fw._unparseable_task_files

    def _spy():
        scans.append(1)
        return real()

    monkeypatch.setattr(fw, "_unparseable_task_files", _spy)

    q = WorkQueue(tmp_path / "cadence.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(scans) == 1, (
        f"the first tick ran the scan {len(scans)} times: a boot that never "
        f"checks its task files at all is not the defect being fixed")

    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(scans) == 1, (
        "the scan ran twice with no uptime between the ticks, so there is no "
        "cadence and the alert would fire every tick instead")

    assert fw._UNPARSEABLE_SCAN_SECONDS <= 3600, (
        f"a cadence of {fw._UNPARSEABLE_SCAN_SECONDS}s cannot deliver a check "
        f"within the one-hour bound the acceptance clause sets")

    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(scans) == 2, (
        f"after one interval of scheduler uptime the scan had run {len(scans)} "
        f"time(s): the one-shot flag is still in force, which is the whole defect "
        f"— a file corrupted after the first tick is never seen again")
    assert alerts == [], f"a healthy fleet produced an alert: {alerts}"


async def test_a_file_that_turns_unparseable_mid_uptime_alerts_exactly_once(
        aut, monkeypatch, tmp_path):
    """Clause 2: no restart, one alert, naming the file, across the real parse boundary.

    Two ticks of one running scheduler with a file corrupted on disk between them.
    The scan parses that file with the real `autonomy._parse_task_file` on an
    executor thread, so the only way the assertion is met is if the scheduler
    actually noticed it lost a task. Pre-fix `alerts` is empty: the second tick
    never scans.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    path = _unparseable_fleet(aut)
    step = _unparseable_clock(aut, monkeypatch, st)
    _clean_unparseable_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch, st)

    q = WorkQueue(tmp_path / "mid-uptime.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert alerts == [], f"the boot scan alerted on a healthy fleet: {alerts}"

    _corrupt(path)
    assert aut._parse_task_file(path) is None, (
        "the corruption stopped parsing to None: this test is no longer exercising "
        "the class the scan exists for")

    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    assert len(alerts) == 1, (
        f"a file that became unparseable after boot produced {len(alerts)} "
        f"alert(s): the scheduler dropped a task in silence, which is the "
        f"2026-05-28 failure this scan was written against. {alerts}")
    assert path.name in alerts[0], (
        f"the alert does not name the file a reader would have to fix: {alerts[0]}")
    assert "unparseable" in alerts[0], alerts[0]


async def test_the_unparseable_alert_follows_transitions_not_scans(
        aut, monkeypatch, tmp_path):
    """Clause 3: one alert per change of state, in both directions, forever.

    Walks a file through broken → unchanged → healed → broken again on one running
    scheduler. An unchanged bad set must not re-alert, or the alert becomes a
    broadcast every interval and reads as noise; a healed file must be reported as
    recovered and dropped from the alerted set, or a later re-corruption is silent
    — the retraction asymmetry, which is how a resolved incident survives as an
    instruction to act. Pre-fix the walk stops at the first arrow.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    path = _unparseable_fleet(aut)
    intact = path.read_text()
    step = _unparseable_clock(aut, monkeypatch, st)
    _clean_unparseable_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch, st)

    q = WorkQueue(tmp_path / "transitions.db")
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    _corrupt(path)
    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, f"corruption did not alert exactly once: {alerts}"

    # Still broken, one interval later: named once, and not again.
    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 1, (
        f"an unchanged bad set re-alerted on a later check: {alerts}. The alert "
        f"is keyed on the transition, not on the scan")

    # Healed: the recovery is said, and the file leaves the alerted set.
    path.write_text(intact)
    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 2, (
        f"a file that parses again was not reported as recovered: {alerts}")
    assert "parseable again" in alerts[1] and path.name in alerts[1], alerts[1]
    assert path.name not in fw._state["unparseable_alerted"], (
        "the recovered file stayed in the alerted set, so the next corruption "
        "would be silently swallowed")

    # Broken again: the same file must be able to raise an alert a second time.
    _corrupt(path)
    step()
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert len(alerts) == 3, (
        f"a re-corruption after a recovery was silent: {alerts}. Recovery that "
        f"does not re-arm the alert is the retraction asymmetry, and the second "
        f"outage is the one that never gets reported")
    assert path.name in alerts[2] and "unparseable" in alerts[2], alerts[2]


# ── #5237: the dispatch-time write cannot be read half-written by this scan ──────
#
# The scan above and the scheduler's write of the task it is dispatching are one
# process racing itself: `_scan_unparseable_task_files` parses every task file on
# an executor thread hung off the pool's scheduler loop — the loop that dispatches —
# and `_update_task_field` writes that same task's file from the dispatch
# coroutine, in `status=in_progress`, at the moment of dispatch. A
# truncate-then-write there is an empty file for the length of the write, and an
# empty file is `len(parts) < 3` at app/autonomy.py, which returns `None` BEFORE
# the graduated YAML recovery — and `None` is exactly what
# `_unparseable_task_files` counts. The alarm therefore named the task being
# dispatched as unparseable and INVISIBLE:
# `~/obsidian/memory/2026-12-15.md` carries the injury at 22:06 PST and the
# retraction at 22:37 PST for `42-nightly-reflection-knowledge-analysis.md`, the
# same 31-minute pair `2026-11-22.md` recorded for
# `39-nightly-reflection-knowledge-write.md`. Self-healing, which is why it read as
# a mystery rather than as a bug; the fix is the primitive that already existed
# unused two modules away, `atomic_write_text`.
#
# The clause each node pins (item #5237's acceptance clauses):
#   1  test_no_task_file_write_in_app_autonomy_truncates_its_target
#   2  test_the_watchdog_scan_never_reads_a_task_file_mid_dispatch_write
#   3  test_an_in_flight_atomic_temp_is_never_reported_unparseable
#   4  the two #939 transition nodes above, UNCHANGED: a file corrupted on disk
#      still alerts on the first scan that sees it. Arm (ii) — a
#      consecutive-scan agreement gate — is deliberately NOT implemented: it would
#      delay a genuine corruption report by one `_UNPARSEABLE_SCAN_SECONDS`.

#: How long a write's window is held open by the seam below. A real 500-byte task
#: file truncates for microseconds, which a test cannot aim at; a slow disk or a
#: scheduler under load holds the same window open for far longer, and that is the
#: condition being reproduced, not an artificial one.
_TORN_WRITE_WINDOW_S = 0.35


def _slow_writer_open_targets(targets: list[Path], armed: list):
    """An `open` seam that holds a truncating write's window open over SEVERAL files.

    Installed on BOTH `builtins.open` and `io.open`: `atomic_write_text` calls the
    builtin, but `pathlib.Path.write_text` goes through `io.open`, and patching
    only one would slow the fix and let the pre-fix primitive run at full speed —
    a seam that cannot see the bug is a seam that certifies nothing.

    Symmetric once installed: `Path.write_text` truncates the TARGET at open and
    `atomic_write_text` truncates a sibling TEMP named `<target>.<pid>.tmp` at
    open, so delaying every write-mode open whose file is named off `target`
    stretches both shapes by the same amount. The seam cannot rescue the fix or
    hand it a pass — it only lengthens the instant a reader may fall into — and
    the node that installs it runs a control write that MUST tear, so a dead seam
    fails that node instead of silently certifying the fix.

    One shared `armed` counter across every target, so a node with two writers
    racing one reader cannot pass on the writer that happened not to be armed.
    """
    import time

    real_open = open
    names = [t.name for t in targets]

    def _open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        name = Path(getattr(handle, "name", "")).name
        if "w" in mode and any(name.startswith(n) for n in names) and armed[0] > 0:
            armed[0] -= 1
            time.sleep(_TORN_WRITE_WINDOW_S)
        return handle

    return _open


def _slow_writer_open(target: Path, armed: list):
    """The single-target shape of the seam above — one measurement, both nodes."""
    return _slow_writer_open_targets([target], armed)


def test_no_task_file_write_in_app_autonomy_truncates_its_target():
    """Clause 1: every task-file write in the module is an atomic replace.

    Asserted the way the item's two probes read, off the module's own source text:
    zero bare `write_text(` calls (the truncate-then-write), at least four
    `atomic_write_text(` call lines, and one of the latter inside each of the four
    functions that used to hold a site — `_update_task_field` (the dispatch-time
    write), `_append_activity_log`, `_write_run_record` and
    `append_daily_alert_line`. Per-function rather than module-total, because a
    module that grew one atomic writer and kept three bare ones would satisfy a
    count of four and still alert on the task it was dispatching.
    """
    src = Path(inspect.getsourcefile(autonomy)).read_text(encoding="utf-8")
    lines = src.splitlines()

    bare = [ln for ln in lines if re.search(r"[^_]write_text\(", ln)]
    assert bare == [], (
        f"app/autonomy.py is back to truncate-then-write in {len(bare)} place(s): "
        f"{bare} — a reader on the watchdog's executor thread can land inside the "
        f"window and read a short file, which parses to None and is alerted as an "
        f"invisible task")

    atomic = [ln for ln in lines if "atomic_write_text(" in ln]
    assert len(atomic) >= 4, (
        f"only {len(atomic)} atomic write call line(s) in app/autonomy.py; the four "
        f"task-file sites are `_update_task_field`, `_append_activity_log`, "
        f"`_write_run_record` and `append_daily_alert_line`")

    for fn in (autonomy._update_task_field, autonomy._append_activity_log,
               autonomy._write_run_record, autonomy.append_daily_alert_line):
        body = inspect.getsource(fn)
        assert "atomic_write_text(" in body, (
            f"{fn.__name__} writes without atomic_write_text, so a scan running on "
            f"the scheduler's executor thread can read it half-written")


def test_an_in_flight_atomic_temp_is_never_reported_unparseable(aut):
    r"""Clause 3: arm (i)'s own temp cannot become the next false alarm.

    The temp `atomic_write_text` creates ends `.tmp` in both of its shapes —
    `<task>.md.<pid>.tmp` beside the target, or `<task>.md.<key>.<pid>.tmp` in the
    off-tree scratch dir when the target is inside the vault
    (`app/atomic_io.py::_tmp_path`) — and `_unparseable_task_files` walks
    `glob("*.md")`, so an in-flight temp is invisible to it either way. The stray
    below is named off a REAL task file, so it also passes the scan's other filter,
    the `\d+-` prefix that skips `_config.md` and the report files — the `.md` glob
    is the only thing standing between arm (i)'s temp and the daily note. That is
    the question the triage asked before widening anything, and it stays the answer
    here rather than in a comment: the stray is written UNPARSEABLE on purpose
    (front matter opened, never closed — the class `_parse_task_file` returns
    `None` for), so a glob that ever grew to catch it would be caught by this
    node, not by the daily note. A genuinely broken `.md` sits beside it and MUST
    still be named, which is what makes "the tmp is absent" a result rather than
    an empty scan.
    """
    healthy = write_task(aut, 774)
    broken = write_task(aut, 775)
    broken.write_text("---\nid: 775\nname: task775\n", encoding="utf-8")
    stray = aut.AUTONOMY_DIR / f"{healthy.name}.{os.getpid()}.tmp"
    stray.write_text("---\nid: 774\nname: task774\n", encoding="utf-8")

    assert aut._parse_task_file(broken) is None, (
        "the .md fixture stopped parsing to None, so this node proves nothing about "
        "what the scan reports")
    assert aut._parse_task_file(stray) is None, (
        "the stray temp is not of the unparseable class, so naming it or not is not "
        "a result — it has to be a file the scan WOULD report if it globbed it")

    bad = fw._unparseable_task_files()
    assert broken.name in bad, (
        f"a corrupt task file was not reported: {bad}. The scan went blind")
    assert stray.name not in bad, (
        f"the atomic writer's in-flight temp was reported unparseable: {bad}. The "
        f"fix would have manufactured the false alarm it exists to remove")
    assert all(n.endswith(".md") for n in bad), (
        f"the scan named a non-`.md` file: {bad} — its glob no longer excludes the "
        f"temps the writers leave behind")


async def test_the_watchdog_scan_never_reads_a_task_file_mid_dispatch_write(
        aut, monkeypatch):
    """Clause 2: the real scan, on a real executor thread, against the real writer.

    `AUTONOMY_DIR` is the fixture's scratch fleet, so the scan is the shipped
    `_unparseable_task_files` pointed at a directory rather than at a mock. The
    reader loop runs `_parse_task_file` AND `_unparseable_task_files` on an
    executor thread — the shape `_scan_unparseable_task_files` uses at
    `workers/fleet_watchdog.py` — while another thread runs the shipped
    `_update_task_field` on that same file, the way the dispatch coroutine does.
    Between them is the `open` seam (`_slow_writer_open`, on `builtins.open` and
    `io.open`) that holds each write's window open for `_TORN_WRITE_WINDOW_S`, so
    the reader has a real window to fall into. The node then runs its own control:
    one plain `Path.write_text` through the same seam, which MUST be observed as a
    tear. Phase 1 is the phase that fails pre-fix — the target sits empty for
    `_TORN_WRITE_WINDOW_S` and the reader says so — and a reader too dull to notice
    the control fails that assertion instead, so neither a dead seam nor a sleeping
    thread can hand this node a pass.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = write_task(aut, 773, status="in_progress")
    armed = [4]
    seam = _slow_writer_open(path, armed)
    monkeypatch.setattr("builtins.open", seam)
    monkeypatch.setattr("io.open", seam)

    # Torn observations are CAPPED and counted separately: inside one held-open
    # window this reader spins tens of thousands of times (measured here on the
    # unfixed writer: 72,726 torn observations across the four writes), so an
    # uncapped list is too big to interpolate into the failure message that is this
    # node's whole output. `tears[0]` is the measurement, `torn` is a sample.
    torn: list[str] = []
    tears = [0]
    stop = threading.Event()
    reads = [0]
    # Bound before the try: an exception inside it must not arrive as a NameError
    # over the reading of these two.
    phase1_tears, control_tore = 0, False

    def _note(reason: str) -> None:
        tears[0] += 1
        if len(torn) < 6:
            torn.append(reason)

    def _reader():
        while not stop.is_set():
            reads[0] += 1
            try:
                parts = path.read_text(encoding="utf-8").split("---\n", 2)
            except OSError as exc:
                _note(f"read failed: {exc}")
                continue
            if len(parts) < 3:
                _note(f"short read: {len(parts)} split(s) on a task file")
            if aut._parse_task_file(path) is None:
                _note("_parse_task_file returned None mid-write")
            # The shipped scan, not just the parser: it is the scan's report that
            # becomes the daily-note alarm. It globs the whole fleet, so it runs
            # every 4th pass rather than every one.
            if reads[0] % 4 == 0 and path.name in fw._unparseable_task_files():
                _note(f"_unparseable_task_files named {path.name}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        scan = asyncio.get_running_loop().run_in_executor(pool, _reader)
        # `try/finally`, not a straight line: the reader only exits on `stop`, and
        # `ThreadPoolExecutor.__exit__` joins it. A failing assertion that jumped
        # over `stop.set()` would leave the executor waiting on a thread that has
        # no reason to stop — so the pre-fix version of this node hung instead of
        # reporting, measured here on 2026-12-16 when the node was run against the
        # unfixed writer. Every assertion's failure now still reaches the reader's
        # shutdown.
        try:
            # Phase 1 — the shipped writer. Four dispatch-time writes of the file
            # the scheduler is claiming, each with its window held open, none of
            # them allowed to be observable. This is the phase that fails pre-fix.
            for i in range(4):
                aut._update_task_field(
                    773, status="in_progress",
                    updated=f"2026-12-16T06:0{i}:00+00:00")
            # Read BEFORE the control, or the control's own tear is charged to
            # phase 1 and the fixed writer fails on the witness the node built to
            # prove the seam works.
            phase1_tears = tears[0]
            # Control — the primitive the fix removed, called directly here. It
            # MUST be observed tearing, or the reader above never looked. It runs
            # inside the same try so a failed phase 1 still leaves the seam
            # proven; the assertions below are what report.
            armed[0] = 1
            control_at = tears[0]
            path.write_text("---\nid: 773\nname: task773\n---\n\nbody\n",
                            encoding="utf-8")
            control_tore = tears[0] > control_at
        finally:
            stop.set()
            await scan

    assert armed[0] == 0, (
        "the writer's window was never held open, so the reader had nothing to "
        "fall into and phase 1 proves nothing")
    assert reads[0] > 0, "the reader never ran, so there was no scan to race"
    assert control_tore, (
        "the plain truncate-then-write was NOT observed as a tear, so the seam is "
        "dead and phase 1 certified nothing")
    assert phase1_tears == 0, (
        f"{phase1_tears} torn observation(s), first few: {torn}. The watchdog's scan "
        f"read a dispatch-time write half-written — and a short task file parses to "
        f"None, which is what the fleet watchdog alerts as 'unparseable and "
        f"INVISIBLE to the scheduler' about the very task it is dispatching")
    assert aut._parse_task_file(path) is not None, (
        "the control left the file unreadable — the node's own fixture is broken")


# ── #5292: the two fleet writers OUTSIDE the dispatch path are atomic too ─────────
#
# The three nodes above cover `app/autonomy.py` — the writer the dispatcher runs.
# A task file reaches disk by two other routes, and the reader is in NEITHER of
# their processes: `agent_mcp/autonomy._write_task_file` is the `autonomy_write_task`
# MCP tool, in the agent_mcp server, and `app/routers/autonomy._autonomy_write_file`
# is the Mission Control save, in the backend, while `_unparseable_task_files` runs
# on the pool's executor thread (`workers/pool.py` awaits `fleet_watchdog.tick`, and
# the scan is `run_in_executor(None, _unparseable_task_files)`). An in-process lock
# would therefore exclude nothing across that boundary, which is why #5292 asked for
# the same primitive #5237 used and, deliberately, for no lock at all. Both writers
# are read-modify-write overlays that can set `status` and `updated`, so a torn read
# here is the same false alarm #5237 removed, arriving through a different door.
#
# `_write_config` (the `autonomy/_config.md` writer, same module as the MCP task
# write) is routed through the same helper for call-shape consistency, and it is
# worth being exact about what that buys: `_unparseable_task_files` filters on
# `re.match(r"\d+-", p.name)`, so `_config.md` is NOT in the scan's blast radius and
# no node below claims it is. Its degraded read is `_read_config` answering `{}`.
#
# The clause each node pins (item #5292's acceptance clauses):
#   1  test_no_task_file_write_in_a_non_dispatch_fleet_writer_truncates_its_target
#   2  test_the_fleet_writer_swaps_pass_scratch_dir_for_their_target_and_no_fsync
#   3  test_the_watchdog_scan_never_reads_a_task_file_mid_fleet_writer_write
#   4  test_a_temp_left_by_either_fleet_writer_is_never_reported_unparseable
#   5  tests/test_autonomy_config_write.py::
#         test_the_config_write_is_an_atomic_replace_and_keeps_its_prose_tail
#      plus the four behaviour suites that already exist and must not move:
#      test_autonomy_task_write_timestamp.py, test_autonomy_write_refuses_broken_
#      frontmatter.py, test_autonomy_task_membership_at_filing.py, test_mcp_layer.py


def _bare_write_text_call_lines(src: str) -> list[str]:
    """Every truncate-then-write call line in `src`, spelled the way the item's
    after-state grep spells it: `write_text(` with no identifier character in
    front, so `atomic_write_text(` — the primitive that replaced it — is excluded
    by its own leading underscore rather than by this function being told to skip
    it. One measurement for both source-pin nodes (#5237's and #5292's), because
    two spellings of the same prohibition is how one of them drifts.
    """
    return [ln for ln in src.splitlines()
            if re.search(r"(^|[^_[:alnum:]])write_text\(", ln)]


def test_no_task_file_write_in_a_non_dispatch_fleet_writer_truncates_its_target():
    """Clause 1: the dispatch-writer source-pin above, extended over the two
    modules it does not cover.

    Same predicate as
    `test_no_task_file_write_in_app_autonomy_truncates_its_target` — zero bare
    `write_text(` lines in the module's own text, the exact count of
    `atomic_write_text(` call lines, and one inside each function that holds a
    site — applied to `agent_mcp/autonomy.py` (`_write_task_file`, `_write_config`)
    and `app/routers/autonomy.py` (`_autonomy_write_file`). Per-function rather than
    module-total for the same reason #5237 gave: a module that grew one atomic
    writer and kept a bare one would satisfy a count and still alert on the task it
    just wrote. The counts are exact rather than `>=` because the item's after-state
    check reads 2 and 1, and a third bare call hiding behind a passing `>=` is the
    regression this file exists to catch.
    """
    import agent_mcp.autonomy as MCP
    import app.routers.autonomy as ROUTER

    for label, module, n_atomic, functions in (
            ("agent_mcp/autonomy.py", MCP, 2,
             (MCP._write_task_file, MCP._write_config)),
            ("app/routers/autonomy.py", ROUTER, 1,
             (ROUTER._autonomy_write_file,))):
        src = Path(inspect.getsourcefile(module)).read_text(encoding="utf-8")

        bare = _bare_write_text_call_lines(src)
        assert bare == [], (
            f"{label} is back to truncate-then-write in {len(bare)} place(s): {bare} "
            f"— the fleet watchdog's executor thread reads that file from another "
            f"process, and a short read parses to None, which it alerts as an "
            f"'unparseable and INVISIBLE' task")

        atomic = [ln for ln in src.splitlines() if "atomic_write_text(" in ln]
        assert len(atomic) == n_atomic, (
            f"{label} has {len(atomic)} atomic write call line(s), expected exactly "
            f"{n_atomic} — the item's after-state check is `git grep -c "
            f"'atomic_write_text('` reading {n_atomic} for this file")

        for fn in functions:
            assert "atomic_write_text(" in inspect.getsource(fn), (
                f"{label}::{fn.__name__} writes without atomic_write_text, so the "
                f"scan on the pool's executor thread can read it half-written")


def test_the_fleet_writer_swaps_pass_scratch_dir_for_their_target_and_no_fsync():
    """Clause 2: the three replacement calls take the scratch temp and no lock.

    Read off the AST of each function rather than off a grep, because the three
    things the clause binds are structural: the call is `atomic_write_text`, its
    only keyword is `tmp_dir`, that keyword's value is `scratch_dir_for` applied to
    the SAME expression the call is writing to (a temp that belongs to some other
    path is not a temp for this one), and `fsync` is absent so the signature
    default (`app/atomic_io.py`, `fsync: bool = False`) holds as the four
    dispatch-path sites leave it. `scratch_dir_for` answers the off-tree scratch
    dir only for a vault target and None otherwise, so the argument is what makes
    each site behave correctly on both — and the module-level check below is the
    other half of the clause: neither file may acquire `commit_lock`/`locked_file`,
    because the writer that needs ordering is in another process and a lock it
    cannot take would only add a deadlock surface to a fix that does not use one.
    """
    import agent_mcp.autonomy as MCP
    import app.routers.autonomy as ROUTER

    for fn in (MCP._write_task_file, MCP._write_config,
               ROUTER._autonomy_write_file):
        tree = ast.parse(inspect.getsource(fn))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", None) == "atomic_write_text"]
        assert len(calls) == 1, (
            f"{fn.__name__} holds {len(calls)} atomic_write_text call(s); it is one "
            f"task-file (or config-file) write, so a second one is a second target "
            f"this node says nothing about")
        call = calls[0]
        assert len(call.args) == 2, (
            f"{fn.__name__}'s write must pass the target and the text positionally, "
            f"got {len(call.args)}")
        target = call.args[0]
        keywords = {k.arg: k.value for k in call.keywords}
        assert set(keywords) == {"tmp_dir"}, (
            f"{fn.__name__} passes {sorted(keywords)}; the clause is `tmp_dir` only "
            f"— no `fsync` (the signature default is False), no `encoding` override")
        tmp_dir = keywords["tmp_dir"]
        assert (isinstance(tmp_dir, ast.Call)
                and getattr(tmp_dir.func, "id", None) == "scratch_dir_for"
                and len(tmp_dir.args) == 1
                and not tmp_dir.keywords), (
            f"{fn.__name__}'s tmp_dir is not `scratch_dir_for(<target>)`, so the "
            f"temp's home is undecided at the call site")
        assert ast.dump(tmp_dir.args[0]) == ast.dump(target), (
            f"{fn.__name__} derives its temp's home from a different expression than "
            f"the file it writes — a stray would land wherever the other path lives")

    for module in (MCP, ROUTER):
        src = Path(inspect.getsourcefile(module)).read_text(encoding="utf-8")
        for lock in ("commit_lock", "locked_file"):
            assert lock not in src, (
                f"{module.__name__} now mentions {lock}; #5292 says add no lock — "
                f"the racing reader is in another process and this file's writers "
                f"are atomic replaces, which is what covers it")


async def test_the_watchdog_scan_never_reads_a_task_file_mid_fleet_writer_write(
        aut, monkeypatch):
    """Clause 3: the real scan against both OUTSIDE-the-dispatch-path writers.

    `#5237`'s node above races the scan with `app/autonomy._update_task_field`;
    this one is the same race with the two writers that live in other processes.
    Each module's own fleet-dir constant is pointed at the fixture's scratch fleet
    — `agent_mcp.autonomy.AUTONOMY_DIR` and `app.routers.autonomy._AUTONOMY_DIR`
    are both resolved at import from `vault_root()`, so patching
    `app.autonomy.AUTONOMY_DIR` alone (which the scan reads) would have the writers
    editing the live vault while the reader watched a scratch directory: a node
    that passed by never touching the same file. The reader loop runs
    `_parse_task_file` AND the shipped `_unparseable_task_files` on an executor
    thread, which is the shape `workers/fleet_watchdog.py` uses, while two writer
    threads call the shipped `_write_task_file` and `_autonomy_write_file` on their
    own task files. Between them the `open` seam holds each write's window open for
    `_TORN_WRITE_WINDOW_S`, and the node's own control — one plain
    `Path.write_text` through the same seam — MUST be observed tearing, so neither
    a dead seam nor a sleeping reader can hand phase 1 a pass.

    Both writers take the UPDATE path (the task file already exists), which is the
    read-modify-write overlay that can set `status`/`updated`, and keeps a create's
    architecture-membership journal row out of the test.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import agent_mcp.autonomy as MCP
    import app.routers.autonomy as ROUTER

    fleet = aut.AUTONOMY_DIR
    monkeypatch.setattr(MCP, "AUTONOMY_DIR", fleet)
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", fleet)

    mcp_task = write_task(aut, 781, status="up_next")
    http_task = write_task(aut, 782, status="up_next")

    armed = [4]
    seam = _slow_writer_open_targets([mcp_task, http_task], armed)
    monkeypatch.setattr("builtins.open", seam)
    monkeypatch.setattr("io.open", seam)

    torn: list[str] = []
    tears = [0]
    stop = threading.Event()
    reads = [0]
    ended: dict[Path, str] = {}
    phase1_tears, control_tore = 0, False

    def _note(reason: str) -> None:
        tears[0] += 1
        if len(torn) < 6:
            torn.append(reason)

    def _reader():
        while not stop.is_set():
            reads[0] += 1
            for p in (mcp_task, http_task):
                try:
                    parts = p.read_text(encoding="utf-8").split("---\n", 2)
                except OSError as exc:
                    _note(f"read failed on {p.name}: {exc}")
                    continue
                if len(parts) < 3:
                    _note(f"short read: {len(parts)} split(s) on {p.name}")
                if aut._parse_task_file(p) is None:
                    _note(f"_parse_task_file returned None for {p.name} mid-write")
            if reads[0] % 4 == 0:
                named = set(fw._unparseable_task_files())
                for p in (mcp_task, http_task):
                    if p.name in named:
                        _note(f"_unparseable_task_files named {p.name}")

    def _mcp_writer():
        for i in range(2):
            MCP._write_task_file({"id": 781, "name": "task781",
                                  "status": "in_progress",
                                  "updated": f"2026-12-17T09:0{i}:00+00:00"})

    def _http_writer():
        for i in range(2):
            ROUTER._autonomy_write_file({"id": 782, "name": "task782",
                                         "status": "in_progress",
                                         "updated": f"2026-12-17T09:1{i}:00+00:00"})

    with ThreadPoolExecutor(max_workers=3) as pool:
        scan = asyncio.get_running_loop().run_in_executor(pool, _reader)
        # try/finally for the reason #5237's node records: the reader only exits on
        # `stop`, and `ThreadPoolExecutor.__exit__` joins it, so an assertion that
        # jumped past `stop.set()` would hang the node instead of reporting.
        try:
            done = [pool.submit(_mcp_writer), pool.submit(_http_writer)]
            for fut in done:
                fut.result(timeout=120)
            phase1_tears = tears[0]
            # The writers' end state, read HERE: the control below deliberately
            # truncates one of these files, so reading it after would assert
            # against bytes this node wrote itself.
            ended = {p: p.read_text(encoding="utf-8")
                     for p in (mcp_task, http_task)}
            # Control, read BEFORE it: the primitive the fix removed, called
            # directly, and it must be seen tearing or the reader never looked.
            armed[0] = 1
            control_at = tears[0]
            mcp_task.write_text("---\nid: 781\nname: task781\n---\n\nbody\n",
                                encoding="utf-8")
            control_tore = tears[0] > control_at
        finally:
            stop.set()
            await scan

    assert armed[0] == 0, (
        "the writers' windows were never held open, so the reader had nothing to "
        "fall into and phase 1 proves nothing")
    assert reads[0] > 0, "the reader never ran, so there was no scan to race"
    assert control_tore, (
        "the plain truncate-then-write was NOT observed as a tear, so the seam is "
        "dead and phase 1 certified nothing")
    assert phase1_tears == 0, (
        f"{phase1_tears} torn observation(s), first few: {torn}. The watchdog's scan "
        f"read one of the two out-of-process writers half-written — and a short task "
        f"file parses to None, which the fleet watchdog alerts as 'unparseable and "
        f"INVISIBLE to the scheduler' about a task nothing is dispatching")
    for p, ended in ended.items():
        assert "status: in_progress" in ended, (
            f"{p.name} never carries the writer's update, so phase 1 may not have "
            f"written it at all — the node would be measuring an idle file")
        assert aut._parse_task_file(p) is not None, (
            "a task file the writers left unreadable — the node's own fixture broke")


def test_a_temp_left_by_either_fleet_writer_is_never_reported_unparseable(
        aut, monkeypatch):
    r"""Clause 4: a writer killed mid-write leaves a stray, and the scan must not
    read it as a broken task.

    Two shapes, because `atomic_write_text` has two homes for its temp:
    `<target>.<hash>.<pid>.tmp` in the off-tree scratch dir (`app/atomic_io.py::
    _tmp_path`, what a vault target gets — here forced INSIDE the fleet directory so
    the temp's NAME is what excludes it and not the fact that it happens to sit in
    another tree), and `<target>.<pid>.tmp` beside the target, which is both the
    non-vault answer of `scratch_dir_for` and the shape the EXDEV sibling fallback
    re-calls `_tmp_path(path, None)` to produce.

    Each stray is produced by the shipped writer, not hand-named: `os.replace` is
    failed once, which is precisely the crash-after-the-write the leftover exists
    to model. The bytes inside it are then replaced with the torn shape
    (front matter opened, never closed) so the stray is of the class
    `_parse_task_file` returns `None` for — otherwise "the scan did not name it"
    would be a tautology about a file the scan would pass anyway. A genuinely
    broken `.md` sits beside it and MUST still be named, which is what makes the
    result a result rather than an empty scan, and every name the scan does return
    has to end `.md`.
    """
    import errno

    import agent_mcp.autonomy as MCP
    import app.routers.autonomy as ROUTER

    fleet = aut.AUTONOMY_DIR
    monkeypatch.setattr(MCP, "AUTONOMY_DIR", fleet)
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", fleet)

    task = write_task(aut, 783)
    broken = write_task(aut, 784)
    broken.write_text("---\nid: 784\nname: task784\n", encoding="utf-8")
    assert aut._parse_task_file(broken) is None, (
        "the .md control stopped parsing to None, so the scan's silence below would "
        "prove nothing about what it reports")

    torn_bytes = "---\nid: 783\nname: task783\n"

    for label, write, use_scratch in (
            ("the MCP writer (scratch temp)", MCP._write_task_file, True),
            ("the MCP writer (sibling temp)", MCP._write_task_file, False),
            ("the HTTP writer (scratch temp)", ROUTER._autonomy_write_file, True),
            ("the HTTP writer (sibling temp)", ROUTER._autonomy_write_file, False)):
        for stray in fleet.glob("*.tmp"):
            stray.unlink()
        # The scratch home is forced into the fleet dir; None is what
        # `scratch_dir_for` answers for a non-vault target and, after a cross-device
        # rename fails, the home the EXDEV fallback uses by re-calling
        # `_tmp_path(path, None)` — the same name shape either way.
        monkeypatch.setattr(MCP, "scratch_dir_for",
                            (lambda _p: fleet) if use_scratch else (lambda _p: None),
                            raising=False)
        monkeypatch.setattr(ROUTER, "scratch_dir_for",
                            (lambda _p: fleet) if use_scratch else (lambda _p: None),
                            raising=False)

        real_replace = os.replace
        seen: list[str] = []

        def _fail_once(src, dst, **kw):
            seen.append(Path(src).name)
            if len(seen) == 1:
                # EXDEV with a scratch home exercises the fallback branch itself;
                # a sibling temp has no fallback, so any error is the crash.
                raise OSError(errno.EXDEV if use_scratch else errno.EACCES,
                              "injected mid-write failure")
            return real_replace(src, dst, **kw)

        monkeypatch.setattr("os.replace", _fail_once)
        try:
            write({"id": 783, "name": "task783", "status": "in_progress"})
        except OSError as exc:
            assert getattr(exc, "errno", None) in (errno.EXDEV, errno.EACCES), exc
        monkeypatch.setattr("os.replace", real_replace)

        strays = sorted(p for p in fleet.glob("*.tmp"))
        assert len(strays) == 1, (
            f"{label} left {len(strays)} temp(s) {[s.name for s in strays]}; the "
            f"injected mid-write failure did not produce the one stray this node is "
            f"about — with no stray on disk the assertions below are vacuous")
        stray = strays[0]
        assert stray.name.startswith(task.name), (
            f"{label}'s temp {stray.name} is not named off the task file, so the "
            f"scan's `\\d+-` filter and not its `.md` glob is what is being tested")
        stray.write_text(torn_bytes, encoding="utf-8")
        assert aut._parse_task_file(stray) is None, (
            f"the stray {stray.name} is not of the unparseable class, so naming it "
            f"or not is not a result")

        bad = fw._unparseable_task_files()
        assert broken.name in bad, (
            f"a corrupt task file was not reported under {label}: {bad}. The scan "
            f"went blind and every assertion below would pass on an empty list")
        assert stray.name not in bad, (
            f"{label}'s leftover temp {stray.name} was reported unparseable: {bad}. "
            f"The atomic writer would have manufactured the false alarm it exists to "
            f"remove — a torn temp is exactly the bytes a killed writer leaves")
        assert all(n.endswith(".md") for n in bad), (
            f"the scan named a non-`.md` file under {label}: {bad} — its glob no "
            f"longer excludes the temps the writers leave behind")


# ── #1669: this branch's delivery is followed to the surface a person reads ──────
#
# The two branches above — `_scan_unparseable_task_files`'s fault message and its
# recovery — had never printed on this box. Measured 2026-09-27: "unparseable and
# INVISIBLE" and "parseable again and back" appear 0 times in
# `~/lloyd-data/logs/server.err*` (positive control "more than one period past their own
# next_run", the alarm beside it that posts through the same `_alert`: 166 hits in the
# same file set) and 0 times in `~/obsidian/memory/*.md` (control "Scheduler alert not
# delivered": 7 lines, all in `memory/2026-09-27.md`). Each test of those branches
# captured the alert through `_watch_alerts`, which stubs `_alert`, so coverage stopped
# one call short of the observable and the branch's own delivery had never run anywhere.
#
# The observable is the daily note, not Discord: `discord.home_channel` is null with an
# empty token on this box, which is Alan's standing decision (app/discord_notify.py:473-
# 476), so `_survive_the_dropped_alert`'s fallback is the transport's only branch here.
# The check that closes the residual is therefore a real scheduler tick whose alert is
# followed all the way into `memory/<today>.md`, with only the two things that leave the
# process stubbed — the model-server health probe and Discord's HTTP transport.
#
# `tests/test_autonomy_failure_alert.py` proves that drop branch starting from a direct
# `discord_alert` call. What the walk below adds, and what all three nodes pin, is the
# from-the-scheduler half: an alarm that never reached `discord_alert` because the
# `_alert` above it was stubbed is exactly the gap #1669 is about.
#
# The clause each node pins, so a reader grading the item need not search for it:
#   1  test_a_corrupted_task_file_is_reported_on_the_daily_note
#   2  test_a_healed_task_file_is_reported_on_the_daily_note_too
#   3  test_both_parse_alert_lines_carry_the_undelivered_prose

#: `_survive_the_dropped_alert` (app/discord_notify.py:468-469) heads every body it appends
#: with the literal `**Scheduler alert not delivered**` (`app/discord_notify.py:518`),
#: quoted here rather than paraphrased: the delivery-failure prose every scheduler alarm
#: shares, which tells a note line that travelled the transport from one written directly.
_UNDELIVERED_PROSE = "Scheduler alert not delivered"

#: `append_daily_alert_line`'s entry format (app/autonomy.py:3081): `- HH:MM %Z — <body>`
#: in America/Los_Angeles. Asserted as a shape, never as a timestamp.
_NOTE_BULLET = re.compile(r"^- \d{2}:\d{2} \S+ — ")


def _note_alert_lines() -> list[str]:
    """Today's daily-note bullets, front matter stripped.

    The front matter comes off first because a fresh note's `tags:` block is itself a
    set of `- ` lines, and counting those would make an untouched note look like it had
    already reported an alarm. Read through `LLOYD_DAILY_NOTE_DIR` — the variable
    `autonomy._daily_note_dir()` consults at call time — and the filename globbed rather
    than computed, so a run crossing midnight in the writer's timezone cannot read as a
    missing alert.
    """
    note_dir = Path(os.environ["LLOYD_DAILY_NOTE_DIR"])
    lines: list[str] = []
    for path in sorted(note_dir.glob("*.md")):
        text = path.read_text()
        if text.startswith("---\n"):
            _, _, text = text.partition("\n---\n")
        lines.extend(ln for ln in text.splitlines() if ln.startswith("- "))
    return lines


async def _walk_a_task_file_through_unparseable(aut, monkeypatch, tmp_path):
    """Break one task file and heal it, ticking the real scheduler across each step.

    Nothing about the alert is stubbed. The route a line takes is the production one:
    `fleet_watchdog.tick` takes the scan slot → `_scan_unparseable_task_files` parses the
    real fixture directory on a real executor thread → `fleet_watchdog._alert` →
    `app.discord_notify.discord_alert` → `_survive_the_dropped_alert` →
    `autonomy.append_daily_alert_line` → a file under `LLOYD_DAILY_NOTE_DIR`, which is
    this test's `tmp_path`. The stubs are the two the section above already names as
    what leaves the process: the source's `_vllm_healthy` probe, and `httpx.AsyncClient`,
    Discord's transport — that last one recording rather than vanishing, so an alarm that
    reached the socket instead of the note shows up as a post and cannot pass green.

    `discord.home_channel` is pinned null rather than inherited from the live config, so
    the fallback branch is the thing under test on any machine that runs the suite, and
    not an accident of this box.

    Two ticks in the walk must produce nothing, each for its own reason: the first scans
    a healthy board, which is what makes the fault line below attributable to the
    corruption rather than to boot, and the tick after the heal at the SAME instant stays
    silent because the scan is a cadence — which is what turns "one further interval
    passes" in clause 2 into a step this test takes instead of a phrase.

    Returns the task file, the lines added at each of the four steps, and the posts that
    reached the transport.
    """
    import httpx

    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st

    notes = tmp_path / "notes"
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setattr("app.discord_notify.CONFIG",
                        {"discord": {"home_channel": None, "token": ""}},
                        raising=False)

    posted: list[str] = []

    class _RefusedSend:
        """`httpx.AsyncClient` with the socket taken out."""

        def __init__(self, *_a, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **kwargs):
            posted.append(str(kwargs.get("json")))
            return None

    monkeypatch.setattr(httpx, "AsyncClient", _RefusedSend)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)

    path = _unparseable_fleet(aut)
    intact = path.read_text()
    step = _unparseable_clock(aut, monkeypatch, st)
    _clean_unparseable_state(monkeypatch)
    cfg = {"max_duration_seconds": 1800}
    q = WorkQueue(tmp_path / "delivery.db")

    await scheduler_tick(q, cfg)
    healthy = _note_alert_lines()

    _corrupt(path)
    step()
    await scheduler_tick(q, cfg)
    after_fault = _note_alert_lines()

    path.write_text(intact)
    await scheduler_tick(q, cfg)          # healed, but the scan is not due yet
    after_heal = _note_alert_lines()

    step()
    await scheduler_tick(q, cfg)          # one further interval: the recovery is due
    after_recovery = _note_alert_lines()

    return {
        "path": path,
        "healthy": healthy,
        "fault": after_fault[len(healthy):],
        "heal_without_a_slot": after_heal[len(after_fault):],
        "recovery": after_recovery[len(after_heal):],
        "all": after_recovery,
        "posted": posted,
    }


async def test_a_corrupted_task_file_is_reported_on_the_daily_note(
        aut, monkeypatch, tmp_path):
    """Clause 1: the fault branch's line reaches the note, and names the file.

    A tick taken after the file on disk stops parsing appends exactly one bullet, and
    that bullet names the file and says "unparseable" — the two things a reader needs to
    act on it. Nothing else in the fixture fleet is late, and the tick over the healthy
    board appended nothing, so the line is this corruption's and not the sum of whatever
    else the tick had to say.

    This is the alarm that has never fired on this box in either direction, so the
    positive half matters as much as the absence above it: if the branch had no route to
    a person, the walk below stops at an empty note rather than passing.
    """
    walk = await _walk_a_task_file_through_unparseable(aut, monkeypatch, tmp_path)

    assert walk["healthy"] == [], (
        "a healthy fixture board already reached the note, so a line appearing later "
        f"proves nothing about the corruption: {walk['healthy']}")
    assert len(walk["fault"]) == 1, (
        f"corrupting one task file appended {len(walk['fault'])} note lines, not one: "
        f"{walk['fault']}")
    line = walk["fault"][0]
    assert walk["path"].name in line, (
        "the line has to name the file a person can go and look at: "
        f"expected {walk['path'].name!r} in {line!r}")
    assert "unparseable" in line, (
        f"the line must use the word the alarm was written for: {line!r}")
    assert _NOTE_BULLET.match(line), (
        "the line is not in `append_daily_alert_line`'s own entry format, so it did not "
        f"come from the writer every scheduler alarm shares: {line!r}")


async def test_a_healed_task_file_is_reported_on_the_daily_note_too(
        aut, monkeypatch, tmp_path):
    """Clause 2: the recovery branch reaches the same surface, one interval later.

    The same walk, one step further: once the file parses again and the scan's cadence
    slot comes round, a second bullet appears naming the file and saying "parseable
    again". Without it the note records the injury and never the repair, which is the
    asymmetry that leaves a resolved incident surviving as an instruction to act.

    The intervening tick is part of the clause, not stage dressing: the file was already
    healed before that tick ran and still produced no line, because the scan had not
    taken a slot. So "one further interval passes" is a step the walk takes and the test
    measures, not a word in a docstring.
    """
    walk = await _walk_a_task_file_through_unparseable(aut, monkeypatch, tmp_path)

    assert len(walk["fault"]) == 1, (
        "the fault line is missing, so there is no recovery to compare against: "
        f"{walk['fault']}")
    assert walk["heal_without_a_slot"] == [], (
        "a healed file was reported the instant it parsed, before the scan's interval "
        f"came round — the cadence is gone: {walk['heal_without_a_slot']}")
    assert len(walk["recovery"]) == 1, (
        f"one further interval after the file parsed again, {len(walk['recovery'])} "
        f"note lines appeared, not one: {walk['recovery']}")
    line = walk["recovery"][0]
    assert walk["path"].name in line, (
        f"the recovery names no file, so nobody knows which alarm it retracts: {line!r}")
    assert "parseable again" in line, (
        f"the recovery branch's own words are how a reader tells it from a new fault: "
        f"{line!r}")
    assert _NOTE_BULLET.match(line), (
        f"the recovery line did not come from the shared writer: {line!r}")


async def test_both_parse_alert_lines_carry_the_undelivered_prose(
        aut, monkeypatch, tmp_path):
    """Clause 3: both lines say the transport refused them, and the socket stayed shut.

    Two claims, one per direction of the walk. Each line carries "Scheduler alert not
    delivered" and the reason `_missing_transport_halves` builds for a null
    `home_channel` — the prose the other scheduler alarms carry — and zero posts reached
    `httpx.AsyncClient`. Together those are what prove the route rather than the
    destination: a branch that wrote to the note directly, or posted to Discord and
    skipped the note, fails here while the wording tests above could still pass.
    """
    walk = await _walk_a_task_file_through_unparseable(aut, monkeypatch, tmp_path)

    lines = walk["fault"] + walk["recovery"]
    assert len(lines) == 2, (
        "both directions of the walk are needed to check both lines: "
        f"fault={walk['fault']} recovery={walk['recovery']}")
    for line in lines:
        assert _UNDELIVERED_PROSE in line, (
            f"a note line that does not say it was undelivered is indistinguishable "
            f"from one someone chose to write here: {line!r}")
        assert "discord.home_channel is unset" in line, (
            "the reason must name the missing half of the transport, as every other "
            f"scheduler alarm's line does: {line!r}")
        assert "⚠️ Autonomy health alert" in line, (
            "the title is how a reader sorts which alarm this was: "
            f"{line!r}")
    assert walk["posted"] == [], (
        "an alert reached Discord's transport, so the note lines above are not "
        f"evidence of the fallback route: {walk['posted']}")


# ---------------------------------------------------------------------------
# #815: the frequency domain is one constant, and a task outside it says so
# ---------------------------------------------------------------------------


def test_frequency_domain_is_one_module_constant():
    """`FREQUENCY_INTERVALS` is what `_frequency_interval_seconds` answers from,
    so a consumer (the linter, a solver model) enumerates it instead of
    restating the four words — the inline `freq_map` it replaced was the
    second private copy of that vocabulary."""
    assert set(autonomy.FREQUENCY_INTERVALS) == {"hourly", "every-15min", "daily", "weekly"}
    for word, seconds in autonomy.FREQUENCY_INTERVALS.items():
        assert autonomy._frequency_interval_seconds({"frequency": word}) == seconds
        assert autonomy._frequency_interval_seconds({"frequency": word.upper()}) == seconds
    assert autonomy._frequency_interval_seconds({"frequency": "every-90min"}) is None
    assert autonomy._frequency_interval_seconds({"frequency": "6x-daily"}) is None
    # runs_per_day is read first, which is the only reason #24 dispatches.
    assert autonomy._frequency_interval_seconds(
        {"frequency": "6x-daily", "runs_per_day": 6}) == 14400.0
    src = inspect.getsource(autonomy._frequency_interval_seconds)
    assert "FREQUENCY_INTERVALS" in src and "freq_map" not in src


def test_an_up_next_task_outside_the_domain_warns_once_per_process(
        aut, monkeypatch, caplog):
    """Mirrors the no-skill warning: before #815 this path returned False in
    silence, so deleting #24's `runs_per_day` would have parked a nightly
    pipeline with nothing in the log."""
    monkeypatch.setattr(autonomy, "_no_frequency_warned", set())
    task = {"id": "24", "name": "data-pipeline", "status": "up_next",
            "skill_name": "some-skill", "frequency": "6x-daily"}
    caplog.set_level("WARNING", logger="lloyd-autonomy")
    assert autonomy._is_task_due(task, [task]) is False
    assert autonomy._is_task_due(task, [task]) is False
    lines = [r.getMessage() for r in caplog.records if "6x-daily" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "#24" in lines[0] and "runs_per_day" in lines[0] and "NEVER run" in lines[0]
    assert "every-15min" in lines[0], "the warning names the recognised domain"
    # The same task with runs_per_day resolves an interval and never warns.
    caplog.clear()
    monkeypatch.setattr(autonomy, "_no_frequency_warned", set())
    assert autonomy._frequency_interval_seconds({**task, "runs_per_day": 6}) == 14400.0
    autonomy._is_task_due({**task, "runs_per_day": 6}, [task])
    assert not [r for r in caplog.records if "6x-daily" in r.getMessage()]


def test_task_30_resolves_one_declared_period_not_a_third_of_one():
    """#2445 clause 1, read off the file that actually dispatches.

    `~/obsidian/autonomy/30-intelligence-pipeline-scan-score.md` carried
    `frequency: daily` beside `runs_per_day: 3`, and `_frequency_interval_seconds`
    answers from `runs_per_day` first ("runs_per_day wins",
    architecture/autonomy.md:600), so the resolved interval was 28800.0 s — the
    ~8 h cadence behind exactly 3 successes on every one of the eight UTC days
    2026-10-01..2026-10-08 in `~/lloyd-data/workers.db`. That value shipped in
    the vault's own baseline commit `05ce35ae` (2026-08-22), so the pair had
    contradicted itself for 47 days and no test had ever compared the two.

    Live and unmarked, like `test_the_live_board_suppresses_the_task_alan_parked_and_says_so`
    further down this file: the fact under test is a line in a task file on this
    box, and a `live_vault` mark would deselect the only check that catches this
    regressing. The scheduler rewrites that file's run stamps on every dispatch
    but never its `frequency` or `runs_per_day`, which are the two lines read here.
    """
    path = autonomy._find_task_file(30)
    assert path is not None and path.is_file(), (
        f"the scheduler's own lookup does not resolve id 30 to a file (got {path}),"
        " so the assertions below would be reading nothing")
    task = autonomy._parse_task_file(path)
    assert task, f"{path.name} parsed to nothing, so this proves nothing"
    assert str(task.get("frequency")).strip().lower() == "daily", (
        "task #30 is not the `daily` job this clause is about, so the interval "
        f"below is not the one #2445 asked for: frequency={task.get('frequency')!r}")
    resolved = autonomy._frequency_interval_seconds(task)
    assert resolved == 86400.0, (
        f"task #30 resolves {resolved} s, not one 86400 s period: its "
        f"`frequency` ({task.get('frequency')!r}) and `runs_per_day` "
        f"({task.get('runs_per_day')!r}) disagree again, and runs_per_day is the "
        "field the scheduler obeys")


# ── #1550: a held pool must not read as a stalled scheduler ──────────────────
#
# On 2026-09-24 an operator paused the worker pool at 19:16 local and it stayed
# paused for 16.5 h, straight through the 22:00-04:00 nightly window. Queue rows
# enqueued on time and sat unclaimed — queue row 510 enqueued 05:00:19Z and was
# claimed at 18:44:52.78Z, one second after the resume line at 18:44:51.495 — and
# the fleet's alarm printed `autonomy scheduler may be stalled: oldest claimable
# queue item is 637 min old` (again at 06:55, 07:17 and 11:11, reaching 791 min).
# That sentence names the scheduler, which was healthy, and not the one thing that
# was true: a person had the pool by hand. The pause is durable and has no TTL, so
# the alarm is the whole mitigation; before #1550 nothing read it at all.


def _age_a_row(q, *, age_min: int) -> int:
    """One queued scheduled-task row, aged `age_min` minutes, and its id.

    Aged with raw SQL because the row's age IS the fixture and the queue stamps
    `enqueued_at` with the wall clock on every public write. 990 min is #1550's
    row 510: old enough to clear the 3 x `max_duration_seconds` starving threshold
    (90 min) by eleven times over.
    """
    import sqlite3
    row_id = q.enqueue(source="scheduled-task", kind="autonomy-task",
                       payload={"task_id": 510})
    aged = (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(minutes=age_min)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (aged, row_id))
        conn.commit()
    return row_id


def _age_an_operator_pause(q, *, hours: float) -> str:
    """Pause the pool the way an operator does, then age the persisted row.

    `WorkerPool.pause` is the only writer of `(_pool, operator_paused)`, so the
    pause is real; only its TIMESTAMP is wound back, because the fixture is a
    pause that has been held for hours and `wm_set` stamps `updated_at` with the
    wall clock. Returns the instant left in the watermark — the same string the
    alert has to quote.
    """
    import sqlite3
    from workers.pool import WorkerPool, PAUSE_WM_SOURCE, PAUSE_WM_KEY
    WorkerPool(q, slots=1).pause(True)
    since = (dt.datetime.now(dt.timezone.utc)
             - dt.timedelta(hours=hours)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? "
                     "WHERE source=? AND key=?", (since, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
        conn.commit()
    return since


async def _starve_alerts(aut, monkeypatch, tmp_path, q):
    """One real tick over a starving queue, from a fresh alarm process's point of
    view; returns the alerts it posted.

    Only what leaves the process is stubbed — the vLLM health socket and the
    Discord post — exactly as the stall-alarm tests above do. The task dir is the
    `aut` fixture's empty one, so neither `overdue` nor the `next_run` scan can
    contribute a part to the message, and the alert under test is the starving
    clause alone.

    "Fresh alarm process" now means both halves of the due-ness instant cleared, and
    that is #2662's doing: `seed_state` below resets `_state["stall_alerted_at"]`, but
    the instant's cooldown since #2662 also lives in the queue's own watermark table,
    which outlives the process. A caller ticking the SAME queue twice — as
    `test_a_starving_queue_with_no_pause_alerts_byte_identically` does, to compare the
    never-paused sentence with the lifted-pause one — would otherwise have its second
    round held by the first round's alert, which is precisely the hold this instant now
    installs, and a helper that hands back "a board with no prior alert" has to mean
    it. Cleared through the queue's public API, the same API the alarm reads.
    """
    import workers.sources.scheduled_task as st
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=fw._STALL_ALARM_TICKS, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None)
    q.wm_delete(fw.NAME, fw._STALL_WM_KEY)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    capture_alerts(monkeypatch, alerts)
    await scheduler_tick(q, {"max_duration_seconds": 1800})
    return alerts


async def test_the_stall_alarm_names_an_engaged_operator_pause_and_its_age(
        aut, monkeypatch, tmp_path):
    """Clause 1: the alert attributes a starving queue to the held pool.

    990 minutes of a queued row plus 16.5 hours of an operator pause is #1550's
    2026-09-24/25 hold re-played, and today's message for it is the age-only
    sentence. The fix has to keep the age (it is the symptom a reader acts on) and
    add who is holding the pool, for how long, and since when.
    """
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "pause-starve.db")
    _age_a_row(q, age_min=990)
    since = _age_an_operator_pause(q, hours=16.5)

    alerts = await _starve_alerts(aut, monkeypatch, tmp_path, q)

    assert len(alerts) == 1, alerts
    msg = alerts[0]
    assert "oldest claimable queue item is 990 min old" in msg, (
        f"the age of the starving row is no longer in the alert: {msg}")
    assert "operator" in msg, f"the alert does not name who holds the pool: {msg}"
    assert "16.5 h" in msg, f"the alert does not state how long it is held: {msg}"
    assert since in msg, f"the alert does not quote the pause instant: {msg}"
    assert msg.startswith("autonomy scheduler may be stalled: "), msg


async def test_a_starving_queue_with_no_pause_alerts_byte_identically(
        aut, monkeypatch, tmp_path):
    """Clause 3: the no-pause alert is today's string, character for character.

    Byte-identical is the point: `agent-services/guardian/detect.py:336` watches
    this sentence, and a pause clause that leaked into the unpaused case would
    both break that watch and accuse an innocent operator. The second half is the
    resumed pool — the watermark row still exists and says "0", which is the live
    state of `workers.db` right now, so row existence must not read as a pause.
    """
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "nopause-starve.db")

    alerts = await _starve_alerts(aut, monkeypatch, tmp_path, q)
    assert alerts == [], "a queue with no aged row must not alarm"
    _age_a_row(q, age_min=990)
    alerts = await _starve_alerts(aut, monkeypatch, tmp_path, q)
    assert alerts == ["autonomy scheduler may be stalled: "
                      "oldest claimable queue item is 990 min old"], (
        f"the unpaused alert changed: {alerts}")

    # The resumed case: a pause was taken and lifted, so the row is there with
    # value "0" and an `updated_at` older than the queue row beside it.
    _age_an_operator_pause(q, hours=16.5)
    from workers.pool import WorkerPool
    WorkerPool(q, slots=1).pause(False)
    alerts = await _starve_alerts(aut, monkeypatch, tmp_path, q)
    assert alerts == ["autonomy scheduler may be stalled: "
                      "oldest claimable queue item is 990 min old"], (
        f"a lifted pause still reached the alert, so it reads on the row rather "
        f"than its value: {alerts}")


# ── #1592: a declared park comes out of the next_run alert, and says so ───────
#
# The widening above is correct and the box contains a counterexample to acting on
# it blindly: #68 sat 258.3 h — nearly eleven days — past its own `next_run` on
# 2026-09-27, which the shipped alarm named twice that morning, because Alan
# parked it on 2026-09-17 and ruled that nobody restore it or re-file an item to
# re-enable it. Once the alarm had a destination a person reads (#1592's other
# half), that row became the first thing the new surface would show — so the scan
# needs a suppression, and the suppression needs to be legible, or it is the same
# silence #1121 was filed about with a count attached.

def _parked_fleet(aut):
    """Three tasks, all `draft`, all a quarter of a year late, differing only in
    what their own file says about it. Ids in the 920s.

    The discrimination has to be exact, so the fleet is as alike as the shapes
    allow: every task here is `draft` and far past `next_run`, which is precisely
    the state #1121 widened the scan to see. If a suppression could be derived from
    that state it would swallow all three and the widening would be gone in one
    line, a few below the test that pins it. What separates them is a `parked:` key
    in the front matter and nothing else:

      920 — declares the park in its own file. Comes out of the alert message.
      921 — says nothing, which is what an accidental `up_next -> draft` flip looks
            like, and stays named: the shape #68's ~50 dark cycles were.
      922 — declares `parked: false`, the explicit no. Also stays named, because a
            key that answers "not parked" must not behave like a key that is absent
            in one direction and like a park in the other.
    """
    late = PIN - dt.timedelta(days=90)
    write_task(aut, 920, status="draft", frequency="every-15min",
               last_run=late.isoformat(), next_run=late.isoformat(),
               parked="Alan parked this task on purpose on 2026-09-17")
    write_task(aut, 921, status="draft", frequency="every-15min",
               last_run=late.isoformat(), next_run=late.isoformat())
    write_task(aut, 922, status="draft", frequency="every-15min",
               last_run=late.isoformat(), next_run=late.isoformat(),
               parked=False)


async def test_the_parked_suppression_is_read_from_the_task_file(aut, monkeypatch,
                                                                tmp_path):
    """Clauses 3 and 4, at the seam that matters: a file on disk to an alert string.

    Written as a file and parsed back through `_parse_task_file`, not as a dict,
    because the declaration's whole job is to survive the round trip from a human
    editing front matter to the tick that builds the alert. A `parked:` key the
    reader drops would leave every test here green while #68 kept crying wolf on the
    live board — which is the failure `agent_mcp/_shared.AUTONOMY_TASK_FIELDS`
    exists to prevent, and why `test_the_parked_field_is_read_by_the_recoverer`
    below is the same claim from the other side.
    """
    from workers.fleet_watchdog import _next_run_stalled

    _pin(aut, monkeypatch)
    _parked_fleet(aut)
    flagged = {e["id"]: e for e in _next_run_stalled(
        __import__("workers.queue", fromlist=["WorkQueue"]).WorkQueue(
            tmp_path / "parked.db"))}

    assert set(flagged) == {920, 921, 922}, (
        "the scan itself is not supposed to filter these — a task missing from the "
        f"list is indistinguishable from one the gap predicate never saw: {sorted(flagged)}")
    assert flagged[920]["parked"], (
        "the declaration did not survive the parse, so no message-level suppression "
        f"can be trusted: {flagged[920]!r}")
    assert flagged[921]["parked"] == "" and flagged[922]["parked"] == "", (
        "an undeclared task and one that declares `parked: false` both read as "
        f"parked: {flagged[921]['parked']!r} / {flagged[922]['parked']!r}")


def test_the_alert_drops_a_declared_park_and_keeps_naming_the_undeclared_one(
        aut, monkeypatch, tmp_path):
    """Clause 3, on the string a person actually reads.

    #921 is the assertion that keeps this honest: a suppression implemented by
    skipping every non-`up_next` task would pass a parked-only board and quietly
    undo #1121, so the same message has to name the identical task that said nothing
    about itself."""
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _next_run_stalled, _nextrun_alert_message

    _pin(aut, monkeypatch)
    _parked_fleet(aut)
    msg = _nextrun_alert_message(
        _next_run_stalled(WorkQueue(tmp_path / "parked-msg.db")))

    assert "#920" not in msg, (
        f"a task that declares its own park is still named in the alert: {msg!r}")
    assert "#921 (task921)" in msg, (
        "the undeclared draft task went missing — the widening is what this "
        f"suppression must leave intact: {msg!r}")
    assert "#922 (task922)" in msg, (
        f"`parked: false` suppressed a task that declared the opposite: {msg!r}")
    assert msg.startswith("2 draft task(s) more than one period past their own "
                         "next_run, which the due-ness stall alarm cannot see: "), (
        "the count and the statuses are the pre-suppression sentence and must stay "
        f"byte-identical for the two tasks still counted: {msg!r}")


def test_the_alert_reports_a_suppressed_park_instead_of_going_silent(
        aut, monkeypatch, tmp_path):
    """Clause 4: zero stalls and all-stalls-parked must not be one message.

    The asymmetry that makes this clause worth pinning: a suppression REMOVES a
    named task from an alarm whose absence is the signal, so after the first use of
    the suppression a reader can no longer tell "the fleet is prompt" from "the
    fleet is late and every late task talked itself out of the alert" — which is the
    state #68 was actually in for ~50 cycles. A count is the cheapest marker that
    keeps them apart, and it has to be there even when it is the whole message.
    """
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _next_run_stalled, _nextrun_alert_message

    _pin(aut, monkeypatch)
    _parked_fleet(aut)
    q = WorkQueue(tmp_path / "parked-count.db")
    msg = _nextrun_alert_message(_next_run_stalled(q))

    assert "1 task(s) suppressed as declared parked" in msg, (
        f"the message suppressed a park and said nothing about it: {msg!r}")
    assert "`parked:`" in msg, (
        f"the count must say where the declaration lives, or a reader cannot act on "
        f"it: {msg!r}")

    # And the case the count exists for: a board whose ONLY late task is parked. The
    # trigger is still the scan's list, parks included, so that board still gets this
    # message — since #1661 what changed is where the message goes: the alert route is
    # skipped and the same string is logged, so the distinction asserted here is the
    # one the log record carries. See
    # test_a_parked_only_board_is_logged_and_not_posted for the route itself.
    parked_only = _nextrun_alert_message(
        [e for e in _next_run_stalled(q) if e["id"] == 920])
    assert "0 task(s) more than one period past" in parked_only, (
        f"a parked-only board stopped producing a message at all: {parked_only!r}")
    assert "1 task(s) suppressed as declared parked" in parked_only, (
        f"the count vanished with the names it was counting: {parked_only!r}")
    assert parked_only != _nextrun_alert_message([]), (
        "a board of nothing but declared parks and a board with nothing late "
        f"produce the same sentence: {parked_only!r}")


#: The logger `workers/fleet_watchdog.py` writes to (`logger = getLogger(...)` at its
#: top). Named here so a record is matched against the emitting logger and not against
#: whatever else the tick's own executor threads happened to log.
_FW_LOGGER = "lloyd-workers.fleet_watchdog"


def _spy_the_alert_route(monkeypatch) -> list:
    """Capture what reaches `discord_alert`, the one call that reaches a person.

    Spied one level below `capture_alerts`, which stubs the watchdog's own `_alert`:
    #1661 is about whether the alarm arrives at all, and the route it must not arrive
    at runs `fleet_watchdog._alert` → `app.discord_notify.discord_alert` → the
    daily-note fallback that writes `memory/<date>.md`. Stubbing `_alert` would leave
    that whole tail unexercised, and a change that moved the suppression a level
    deeper — or a `_alert` that began posting by itself — would pass it green.
    `discord_alert` is imported INSIDE `_alert`, so patching the module attribute is
    the attribute the call actually resolves on its tick.
    """
    from app import discord_notify

    posted: list[str] = []

    async def _spy(message, *args, **kwargs):
        posted.append(message)

    monkeypatch.setattr(discord_notify, "discord_alert", _spy)
    return posted


def _parked_only_board(aut):
    """The live board's shape: exactly one late task, and it declares its own park.

    `_parked_fleet` writes three late tasks, two of which say nothing about
    themselves — those are the ones the message must keep naming. Pulling 921 and 922
    inside their own period leaves one flagged task, #920, which is what #68's
    `parked:` declaration makes the real fleet right now, and the reason the note line
    is permanent rather than transient.
    """
    late = PIN - dt.timedelta(days=90)
    for task_id in (921, 922):
        write_task(aut, task_id, status="draft", frequency="every-15min",
                   last_run=late.isoformat(),
                   next_run=(PIN + dt.timedelta(days=1)).isoformat())


async def test_a_parked_only_board_is_logged_and_not_posted(
        aut, monkeypatch, tmp_path, caplog):
    """#1661 clauses 1 and 2, across the seam the item is actually about.

    A tick whose `next_run` scan flags nothing but tasks that declare their own park
    must not reach the alert route: `discord_alert` is never called, so the
    `_survive_the_dropped_alert` fallback never opens the daily note and writes no
    line. That is the whole item — #68 sits parked under a standing ruling, so this
    board is the fleet's steady state and the line returned on every restart.

    What is suppressed is the route, not the finding. The scan's confirmation is still
    written to the log, carrying the message `_nextrun_alert_message` builds for this
    board, and that message is still not the one a healthy board produces — clause 2,
    asserted here at the surface the record exists for rather than only at the string
    builder: "nothing is late" and "everything late was parked" stay two sentences in
    the log, which is the silence #1121 was filed about.

    The alert watermark is asserted empty, not assumed so. A route suppression that
    wrote `nextrun_alerted_at` on its way past would spend a day of cooldown on a park
    and mute the first genuinely late task for 24 h — the suppression would have
    bought silence of exactly the wrong kind.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st
    from workers.fleet_watchdog import (_next_run_stalled, _nextrun_alert_message,
                                        _parked_note)

    _pin(aut, monkeypatch)
    _parked_fleet(aut)
    _parked_only_board(aut)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None,
               nextrun_parked_logged_at=None)
    posted = _spy_the_alert_route(monkeypatch)
    caplog.set_level("WARNING", logger=_FW_LOGGER)

    q = WorkQueue(tmp_path / "parked-only-route.db")
    # Two non-vacuity controls before any tick: the board really is the parked-only
    # shape (one flagged task, and it declares a park), and the NOISY due-ness alarm
    # sees none of it, so a post below is attributable to this alarm and not a sum.
    flagged = _next_run_stalled(q)
    assert [(e["id"], bool(_parked_note(e))) for e in flagged] == [(920, True)], (
        "the board is not parked-only, so the absence asserted below could be an "
        f"absence of any late task at all: {[(e['id'], e['parked']) for e in flagged]}")
    assert fw._grossly_overdue(q) == [], (
        "the due-ness alarm also sees this board, so a zero post count here would "
        "say nothing about the nextrun alarm")

    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await scheduler_tick(q, {"max_duration_seconds": 1800})

    assert posted == [], (
        f"a board whose every late task declares its own park reached the alert "
        f"route on tick {fw._STALL_NEXTRUN_TICKS}: {posted}. That route ends in the "
        "daily note, so this is the line #1661 exists to stop")
    assert fw._state["nextrun_alerted_at"] is None, (
        "the parked-only board consumed the alert cooldown it never used, so the "
        "next genuinely late task would be silent for a day")

    logged = [r.getMessage() for r in caplog.records
              if r.name == _FW_LOGGER and "declared parks only" in r.getMessage()]
    assert len(logged) == 1, (
        f"the scan looked, found only declared parks, and left nothing in the log — "
        f"a suppressed route must not read as a scan that never ran: {logged}")
    assert _nextrun_alert_message(flagged) in logged[0], (
        f"the log record is not the message the route would have carried, so the "
        f"alert and the log can drift apart: {logged[0]!r}")
    assert "0 task(s) more than one period past" in logged[0], logged[0]
    assert "1 task(s) suppressed as declared parked" in logged[0], logged[0]


async def test_the_first_genuinely_late_task_alerts_the_tick_after_a_parked_board(
        aut, monkeypatch, tmp_path):
    """#1661 clause 3, on the same ticks, and the half clause 1 must not cost.

    The same board until one task that says nothing about itself goes late. The alert
    must then arrive on that tick — the parked-only ticks before it may not have spent
    its cooldown — and the text must be today's sentence byte for byte: the same head
    with the status-named count, the named task, and the suppression tail still
    attached. Suppressing the park is licence to drop it from the count, never to
    reword the sentence about the task that really is late.
    """
    from workers.queue import WorkQueue
    import workers.sources.scheduled_task as st
    from workers.fleet_watchdog import _next_run_stalled, _nextrun_alert_message

    _pin(aut, monkeypatch)
    _parked_fleet(aut)
    _parked_only_board(aut)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    seed_state(monkeypatch, unparseable_scan_at=_scan_not_due(),
               stall_streak=0, stall_alerted_at=None,
               nextrun_streak=0, nextrun_alerted_at=None,
               nextrun_parked_logged_at=None)
    posted = _spy_the_alert_route(monkeypatch)

    q = WorkQueue(tmp_path / "parked-then-late.db")
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await scheduler_tick(q, {"max_duration_seconds": 1800})
    assert posted == [], (
        f"the parked-only phase posted, so the tick below is not the first real "
        f"alert: {posted}")

    # #921 goes late: no `parked:` key in its file, which is precisely the shape of
    # the accidental `up_next -> draft` flip #1121 was filed for.
    write_task(aut, 921, status="draft", frequency="every-15min",
               last_run=(PIN - dt.timedelta(days=90)).isoformat(),
               next_run=(PIN - dt.timedelta(days=90)).isoformat())
    await scheduler_tick(q, {"max_duration_seconds": 1800})

    assert len(posted) == 1, (
        f"a non-parked task one period past its own next_run posted "
        f"{len(posted)} alert(s) on the tick it appeared — the parked-only ticks "
        f"before it must not spend the cooldown: {posted}")
    # The route posts what the builder returns, unaltered…
    assert posted[0] == _nextrun_alert_message(_next_run_stalled(q)), posted[0]
    # …and the builder's sentence is still the one readers match on: head with the
    # status-named count, then the named task, then the tail counting the park.
    assert posted[0].startswith(
        "1 draft task(s) more than one period past their own next_run, which the "
        "due-ness stall alarm cannot see: #921 (task921) is "), posted[0]
    assert posted[0].endswith(
        " | 1 task(s) suppressed as declared parked in their own file (`parked:`) "
        "and not counted above"), posted[0]


def test_the_parked_field_is_read_by_the_recoverer(aut):
    """The declaration has to survive the parser's LAST layer, not just its first.

    A task file whose front matter is broken YAML — here the unquoted-colon breakage
    `tests/test_autonomy_fallback_field_parity.py` documents as the classic
    agent-written one — is read by the regex fallback, which returns only the names
    in `agent_mcp._shared.AUTONOMY_TASK_FIELDS`. A `parked:` key absent from that
    tuple is dropped exactly when the file is already damaged, which is the moment a
    park is most likely to be re-labelled by whoever repairs it — and the alarm would
    then name a task Alan parked, on the surface the fix was built to keep quiet."""
    path = aut.AUTONOMY_DIR / "923-task923.md"
    path.write_text("""---
id: 923
name: parked: recovery: canary
status: draft
frequency: every-15min
parked: Alan parked this task on purpose on 2026-09-17
---

body

## Activity Log
""", encoding="utf-8")

    task = aut._parse_task_file(path)
    assert task["id"] == 923, "the file did not parse at all, so this proves nothing"
    assert aut.parked_declaration(task) == (
        "Alan parked this task on purpose on 2026-09-17"), (
        "the recoverer dropped the declaration: "
        "add `parked` to AUTONOMY_TASK_FIELDS or a damaged file un-parks its task")


# The live board, not a synthesized one. `tests/test_autonomy_slot_arm_guard.py`
# reads the same directory to pin that no live task names a switched-off engine; the
# park is the same kind of fact — a human decision written in a task file, whose
# whole job is to be true of the box this suite runs on.
VAULT_AUTONOMY_DIR = Path.home() / "obsidian" / "autonomy"
MIN_LIVE_TASK_FILES = 20


def test_the_live_board_suppresses_the_task_alan_parked_and_says_so(tmp_path):
    """Clause 5, end to end on the real fleet: #68 stays parked and stops being news.

    `~/obsidian/autonomy/68-morning-brief-triage.md` carries Alan's 2026-09-17
    ruling — do not restore it to `up_next`, do not re-file an item to re-enable it —
    and `status: draft` is the ruling's own state, which this change must not touch:
    suppressing the alarm is not the same act as un-parking the task, and a round
    that flipped `draft` to silence the alert would have done the one thing the
    ruling forbids.

    Three assertions, each with a different failure it exists to catch. A missing
    `parked:` key is the clause failing. `status` no longer `draft` is the ruling
    broken. And #68 absent from the scan altogether means the gap predicate stopped
    applying, so the suppression has no subject and this test is about a board that
    no longer exists — a stale green, which is the reason it is asserted rather than
    assumed.
    """
    from workers.queue import WorkQueue
    from workers.fleet_watchdog import _next_run_stalled, _nextrun_alert_message

    files = list(VAULT_AUTONOMY_DIR.glob("*.md"))
    assert len(files) > MIN_LIVE_TASK_FILES, (
        f"only {len(files)} task files under {VAULT_AUTONOMY_DIR}: that is a "
        "denominator failure, not evidence that nothing needed suppressing")

    live = {int(e["id"]): e for e in _next_run_stalled(WorkQueue(tmp_path / "live.db"))}
    assert 68 in live, (
        "#68 is no longer more than one period past its own next_run, so the live "
        "premise of this test is gone: re-read the stall scan before trusting the "
        "two assertions below")
    assert live[68]["status"] == "draft", (
        "#68's status changed from the parked ruling's `draft` — suppressing an "
        f"alarm is not un-parking a task: {live[68]['status']!r}")
    assert live[68]["parked"], (
        "#68's file declares no park, so the alarm names a task Alan parked on "
        "purpose: add the `parked:` key the 2026-09-17 ruling recorded")

    msg = _nextrun_alert_message(list(live.values()))
    assert "#68" not in msg, (
        f"the live alert still names the deliberately-parked task: {msg!r}")
    assert "suppressed as declared parked" in msg, (
        f"the live scan suppressed a park without saying so: {msg!r}")


# ── #2417: a chain is named when the link holding it is late or dead ──────────
#
# The nightly chain of 2026-10-08: #38's run died at 05:04:09Z, #42/#39/#40 went
# ~6.2 h / 3.4 h / 2.7 h late as a block, and `_next_run_stalled` stayed silent
# because its yardstick is one whole declared period (24 h for these) while its line
# said nothing about #38 beyond `waiting on #38`. The seeds below use that chain's own
# instants so every number in an assertion here is the incident's, and `CHAIN_WHEN` is
# the half-hour after the report read the board (11:10Z, every row still `up_next`).

#: The pinned `now` for this section: 11:15Z, 6 h 15 m after the upstream died.
CHAIN_WHEN = dt.datetime(2026, 10, 8, 11, 15, tzinfo=dt.timezone.utc)
#: #38's dead run, `~/lloyd-data/autonomy-runs/38/run_38_20261008_050013.md`.
UP_FAILED_AT = "2026-10-08T05:04:09+00:00"


def _late_chain(aut, *, dep_hours_late=3.0, up_status="failed",
                up_completed=UP_FAILED_AT,
                up_next_run="2026-10-08T05:00:00+00:00"):
    """The 2026-10-08 chain, seeded: `daily` upstream #38, `daily` dependent #42.

    Both are `daily`, so one period is 24 h and a dependent 3 h past its own
    `next_run` is a row the general bound has not reached — which is the whole
    premise. `up_status` is the status of #38's NEWEST run record and `up_next_run`
    its own stamp: the two facts #2417's door reads. The healthy chain is
    `up_status="success"` with a `next_run` in the future, because completing a run
    advances the stamp — that pair is what must stay unflagged, or the tightening
    re-creates the noise #2342 was written to retire.
    """
    write_task(aut, 38, last_run="2026-10-07T05:04:09+00:00", next_run=up_next_run)
    _record(aut, 38, "run_38_20261008_050013", status=up_status,
            completed_at=up_completed)
    write_task(aut, 42, depends_on=38, last_run="2026-10-07T05:30:00+00:00",
               next_run=(CHAIN_WHEN - dt.timedelta(hours=dep_hours_late)).isoformat())


def _chain_flagged(aut, tmp_path, db="chain.db"):
    """The scan's own verdict on whatever board is seeded, keyed by task id."""
    from workers.queue import WorkQueue
    return {int(e["id"]): e for e in fw._next_run_stalled(WorkQueue(tmp_path / db))}


def test_newest_run_record_names_a_failure_the_success_reader_cannot_see(aut):
    """The new reader #2417 clause 2 needs, and the gap it exists to fill.

    `newest_successful_run` filters to `success` before it sorts, so a dead task and
    a task with no records at all are the same `(None, "")` — measured, not inferred:
    the assertion below is the one that used to be the whole premise. `newest_run_record`
    is the same walk with the filter lifted, and the three assertions are the three
    answers it can give that the old one cannot: a failure by name and instant, the
    newest record when a retry did land, and `("", None, "")` for a task with nothing
    readable rather than a verdict invented from an absent directory.
    """
    _record(aut, 38, "run_38_20261008_050013", status="failed",
            completed_at=UP_FAILED_AT)

    status, when, run_id = aut.newest_run_record(38)
    assert status == "failed" and run_id == "run_38_20261008_050013", (
        f"the failure was not named: {status!r} / {run_id!r}")
    assert when is not None and when.isoformat() == UP_FAILED_AT, (
        f"the failure's own instant did not survive the read: {when!r}")
    assert aut.newest_successful_run(38) == (None, ""), (
        "the premise is gone: if the success reader can now see this record, the "
        f"second reader is redundant — {aut.newest_successful_run(38)!r}")

    _record(aut, 38, "run_38_20261008_110445", status="success",
            completed_at="2026-10-08T11:13:16+00:00")
    assert aut.newest_run_record(38)[0] == "success", (
        "a retry that landed is still the newest record, so an alarm must not keep "
        "naming the failure it replaced")
    assert aut.newest_successful_run(38) == (
        when.replace(year=2026, month=10, day=8, hour=11, minute=13, second=16),
        "run_38_20261008_110445"), "the success reader must still work unchanged"

    assert aut.newest_run_record(999) == ("", None, ""), (
        "no records must read as no answer, not as a failure to report")


def test_a_dependent_three_hours_behind_a_failed_upstream_is_flagged(
        aut, monkeypatch, tmp_path):
    """Clauses 1 and 2: late behind a dead upstream, reported at 3 h, chain named.

    This is the 2026-10-08 board at 11:15Z. Before #2417 the scan returned nothing at
    all for it — the row is inside one period, so `past_next_run` is False — and at 25
    h it returned the bare `held: waiting on #38`, which is a sentence about dispatch
    and not about the run that died six hours earlier. Both halves are asserted here
    as one string, because the clause and the admission are one change: an entry that
    arrives without naming its upstream tells a reader to go debug three schedulers
    instead of opening one run record.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    _late_chain(aut)
    flagged = _chain_flagged(aut, tmp_path)

    assert 42 in flagged, (
        "a dependent 3 h past its own next_run behind an upstream whose newest run "
        f"record is `failed` was not reported: {sorted(flagged)}")
    assert flagged[42]["hours"] == 3.0, (
        f"the elapsed figure is not the chain's: {flagged[42]['hours']!r}")
    assert flagged[42]["past_period"] is False, (
        "this row must have come through #2417's door, not the general bound — if "
        "the bound admitted it, the bound moved")
    assert flagged[42]["blocked_by"]["upstream_id"] == 38, (
        f"the entry does not carry its upstream: {flagged[42]['blocked_by']!r}")
    assert fw._stall_line(flagged[42]) == (
        "#42 (task42) is 3.0h past its next_run — held: waiting on #38, "
        "blocked-by #38, which failed at 2026-10-08T05:04:09Z and is 6.2h past "
        "its own next_run"
    ), f"the alert sentence is not the one #2417 asked for: {fw._stall_line(flagged[42])!r}"


def test_a_dependent_behind_an_upstream_that_ran_on_time_stays_unflagged(
        aut, monkeypatch, tmp_path):
    """Clause 3: the same late dependent, a healthy upstream, and no alert.

    The test has teeth in one direction only, and it is the direction that matters:
    the dependent is 3 h late here exactly as in the test above — asserted rather than
    assumed, because a board that quietly stopped being late would pass this on an
    empty scan and prove nothing. What differs is the upstream: a `success` newest
    record and a `next_run` six hours in the future, which is what a chain that ran on
    time actually looks like. A door that fired here would be #2342's noise back —
    every nightly job named for the hours of the day it is politely waiting.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    _late_chain(aut, up_status="success", up_completed="2026-10-08T05:17:09+00:00",
                up_next_run="2026-10-09T05:00:00+00:00")

    dep = aut._parse_task_file(aut._find_task_file(42))
    gap = aut.next_run_gap(dep, now=CHAIN_WHEN)
    assert gap["hours_past_next_run"] == 3.0 and gap["past_next_run"] is False, (
        f"the board is not the shape clause 3 describes: {gap!r}")
    assert aut.newest_successful_run(38)[0] is not None, (
        "the upstream's newest record is not readable as a success, so the silence "
        "below would be the dead-upstream case in disguise")

    flagged = _chain_flagged(aut, tmp_path)
    assert flagged == {}, (
        "a dependency-held row late behind a HEALTHY upstream was reported, which is "
        f"the false-alarm class #2342 retired: {sorted(flagged)}")


def test_the_general_one_period_bound_is_untouched_for_a_task_with_no_upstream(
        aut, monkeypatch, tmp_path):
    """Clause 4: the bound #421 set still decides the rows with no chain to name.

    #51 is 3 h late and #52 is 25 h late, both `up_next`, `daily`, and neither has a
    `depends_on`. Only #52 may be flagged, and #52's line must be exactly what it was
    before this round: an unheld row with no upstream must not acquire a `blocked-by`
    clause out of a change that is about chains.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    write_task(aut, 51, last_run=(CHAIN_WHEN - dt.timedelta(hours=4)).isoformat(),
               next_run=(CHAIN_WHEN - dt.timedelta(hours=3)).isoformat())
    write_task(aut, 52, last_run=(CHAIN_WHEN - dt.timedelta(hours=26)).isoformat(),
               next_run=(CHAIN_WHEN - dt.timedelta(hours=25)).isoformat())
    flagged = _chain_flagged(aut, tmp_path)

    assert 51 not in flagged, (
        "the one-period bound moved: a lone daily task 3 h late with nothing "
        "upstream is exactly the false stall #2342 removed")
    assert 52 in flagged and flagged[52]["past_period"] is True, (
        f"the bound stopped admitting a 25 h stall: {sorted(flagged)}")
    assert fw._stall_line(flagged[52]) == (
        "#52 (task52) is 25.0h past its next_run — nothing holds it; dispatch did "
        "not enqueue it"
    ), f"an unheld row gained words it should not have: {fw._stall_line(flagged[52])!r}"


def test_the_two_2342_line_shapes_stay_as_they_were_and_carry_no_chain(
        aut, monkeypatch, tmp_path):
    """Clause 5: the bookkeeping and unstamped sentences are unchanged, chain-free.

    Both rows here sit behind the dead #38 on purpose: `blocked_by` is populated for
    the first one, so the assertion that its line carries no `blocked-by` is a live
    discrimination and not a tautology. #2342's finding for that row is that the
    ROW's bookkeeping is the defect — a completion the vault never recorded — and
    bolting a second cause onto that sentence would leave the reader choosing which
    one the alarm meant. The unstamped row cannot be measured at all, so it never
    reaches the door and must print the same words it has always printed.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    _late_chain(aut)
    # #42 is 25 h past its stamp AND has a success record newer than its own
    # `last_run`: the lost-completion shape, admitted by the bound.
    write_task(aut, 42, depends_on=38, last_run="2026-10-06T05:00:00+00:00",
               next_run=(CHAIN_WHEN - dt.timedelta(hours=25)).isoformat())
    _record(aut, 42, "run_42_20261008_083000", status="success",
            completed_at="2026-10-08T08:30:00+00:00")
    # #77 has no `next_run` key at all and a success record: #96's shape.
    write_task(aut, 77, depends_on=38, last_run="2026-10-06T05:00:00+00:00",
               next_run=None)
    _record(aut, 77, "run_77_20261008_060000", status="success",
            completed_at="2026-10-08T06:00:00+00:00")
    flagged = _chain_flagged(aut, tmp_path, db="shapes.db")

    assert {42, 77} <= set(flagged), (
        f"neither #2342 shape reached the alert, so the strings below are ungraded: "
        f"{sorted(flagged)}")
    assert flagged[42]["blocked_by"], (
        "the lost-completion row has no upstream data attached, so the assertion "
        "below that its line names none is not testing anything")
    line42 = fw._stall_line(flagged[42])
    assert line42.startswith(
        "#42 (task42) row bookkeeping lost a completion: run record "
        "run_42_20261008_083000 succeeded at 2026-10-08T08:30:00+00:00, "
        "after the row's last_run 2026-10-06T05:00:00+00:00"), line42
    assert "blocked-by" not in line42, line42

    line77 = fw._stall_line(flagged[77])
    assert line77.startswith(
        "#77 (task77) has no next_run on its row while run record "
        "run_77_20261008_060000 says it succeeded at 2026-10-08T06:00:00+00:00"
    ), line77
    assert "blocked-by" not in line77, line77


def test_the_alert_head_counts_a_short_late_row_separately_from_the_bound(
        aut, monkeypatch, tmp_path):
    """The head sentence claims what the code measured, now across three doors.

    #1121's and #2342's rule in one line: a message that says "N tasks more than one
    period past their own next_run" may only count tasks that are. #2417 admits rows
    inside the period, so the first count has to read 0 here and the late row has to
    be counted by a clause that describes it — otherwise the change would ship the
    misdescribing alert as a side effect of fixing a silent one.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    _late_chain(aut)
    msg = fw._nextrun_alert_message(list(_chain_flagged(aut, tmp_path, "head.db").values()))

    assert msg.startswith(
        "0 up_next task(s) more than one period past their own next_run, which the "
        "due-ness stall alarm cannot see | 1 task(s) past their own next_run by "
        "less than one period, which that bound cannot reach, held behind an "
        "upstream that is itself past its next_run or whose newest run record is "
        "not a success: "
    ), f"the head misdescribes or fails to describe its own rows: {msg!r}"
    assert "blocked-by #38" in msg, msg


# ── #2695: a chain that is mid-run is not a chain that is late ────────────────
#
# The nightly chain of 2026-10-08 through 10-13: `autonomy/38` → `42` → `39`/`40`, all
# `daily`, each dependent declaring `stale_bypass_hours: 36`. Every morning the tick
# lands at 05:02-05:04Z, which is inside #38's own run (it launches 05:00:10-05:00:58
# and completes 05:05:18-05:09:06, `~/lloyd-data/autonomy-runs/38/`), and a completion
# is what moves `next_run` — so at the tick #38's stamp is minutes behind and #42's is
# minutes behind too. `_upstream_block`'s stamp disjunct was `up_hours > 0`, so the
# chain was admitted on every one of those six mornings and the alert said #42 was
# "held: waiting on #38 (inside its 36 h stale_bypass window: #38 ran 23.9 h ago),
# blocked-by #38, which is 0.1h past its own next_run" about a run that finished eight
# minutes later. The instant is `~/obsidian/memory/2026-10-13.md:28`, written 05:04Z;
# the chain completed anyway 12 min after its own `next_run`
# (`~/lloyd-data/autonomy-runs/42/run_42_20261014_050642.md`).

#: The tick's instant: 05:04Z, four minutes after #38 launches.
NIGHT_TICK = dt.datetime(2026, 10, 14, 5, 4, tzinfo=dt.timezone.utc)
#: #38's previous completion, 23.9 h before that tick — the figure the alert printed.
NIGHT_UP_LAST_RUN = NIGHT_TICK - dt.timedelta(hours=23, minutes=54)


def _mid_flight_chain(aut, *, up_minutes_past=4, dep_minutes_past=6):
    """The nightly board as the watchdog actually sees it, seeded at `NIGHT_TICK`.

    #38 is `daily` with a `success` newest run record — it is NOT broken — and its own
    `next_run` is `up_minutes_past` behind, which is what it means for a run to still
    be going. #42 is `daily`, `up_next`, `depends_on: 38`, `stale_bypass_hours: 36`,
    and `dep_minutes_past` behind its own stamp, so the one-period bound has not
    reached it and #2417's door is the only thing that could name it.
    """
    write_task(aut, 38, last_run=NIGHT_UP_LAST_RUN.isoformat(),
               next_run=(NIGHT_TICK
                         - dt.timedelta(minutes=up_minutes_past)).isoformat())
    _record(aut, 38, "run_38_20261013_050021", status="success",
            completed_at=NIGHT_UP_LAST_RUN.isoformat())
    write_task(aut, 42, depends_on=38, stale_bypass_hours=36,
               last_run=(NIGHT_TICK - dt.timedelta(hours=23,
                                                   minutes=30)).isoformat(),
               next_run=(NIGHT_TICK
                         - dt.timedelta(minutes=dep_minutes_past)).isoformat())


def _chain_door(aut, monkeypatch):
    """#2417's door, read directly, for #42 on whatever board is seeded.

    Read through `_upstream_block` rather than only through the scan, because the scan
    of a suppressed board is empty and an empty scan is also what a board produces when
    the door was never consulted. This answers the question the grace is about: was the
    upstream's stamp behind, and did the door open anyway?
    """
    _pin(aut, monkeypatch, when=NIGHT_TICK)
    dep = aut._parse_task_file(aut._find_task_file(42))
    gap = aut.next_run_gap(dep, now=NIGHT_TICK)
    assert gap["hours_past_next_run"] is not None and gap["past_next_run"] is False, (
        f"the dependent is not the shape #2417's door is keyed on: {gap!r}")
    return fw._upstream_block(dep, gap, aut.dependency_resolution_set(), NIGHT_TICK)


def test_a_dependent_behind_an_upstream_still_running_its_daily_slot_is_not_flagged(
        aut, monkeypatch, tmp_path):
    """#2695 clause 1: minutes of stamp behind a `success` record is arithmetic, not a hold.

    The morning board, at the tick. The door has to answer `late_or_dead: False` even
    though the upstream's stamp is 4 min behind, because a run in progress is the
    ordinary state of a `daily` task at its own launch minute and the watchdog's tick
    is in that window every single day — six mornings of the alert are the premise, not
    a hypothetical. Then the scan names nobody, so the message a person would have
    received contains neither the short-row clause nor the `inside its 36 h
    stale_bypass window` detail, which is the line that reached
    `~/obsidian/memory/2026-10-08.md:26` through `2026-10-13.md:28`.

    The assertions on the door's own fields are what keep the empty scan honest: the
    board IS late by minutes, the upstream's record IS a success, so the silence below
    is the grace answering and not a fixture that stopped being late.
    """
    _mid_flight_chain(aut)
    blocked = _chain_door(aut, monkeypatch)

    assert blocked["upstream_status"] == "success" and blocked["upstream_run"], (
        f"the fixture's upstream is not mid-run behind a clean record: {blocked!r}")
    assert 0.06 <= blocked["upstream_hours_past"] <= 0.07, (
        "the upstream's stamp is not the minutes-behind the nightly tick actually "
        f"finds: {blocked['upstream_hours_past']!r}")
    assert blocked["late_or_dead"] is False, (
        "the door named a chain whose upstream is four minutes into a run that is "
        f"going fine: {blocked!r}")

    flagged = _chain_flagged(aut, tmp_path)
    assert flagged == {}, (
        "a dependent minutes late behind an upstream that is still running its daily "
        f"slot was reported — the nightly line #2695 is about: {sorted(flagged)}")
    msg = fw._nextrun_alert_message(list(flagged.values()))
    for phrase in ("less than one period", "inside its 36 h stale_bypass window"):
        assert phrase not in msg, (
            f"the alert a person receives still says {phrase!r}: {msg!r}")


def test_a_failed_upstream_opens_the_door_at_minutes_of_lateness_too(
        aut, monkeypatch, tmp_path):
    """#2695 clause 2: the grace is on the stamp disjunct only, and the record disjunct is untouched.

    Same board, same 3 h late dependent, and #38's newest run record says `failed`
    while its stamp is only 20 min behind — inside `_NEXTRUN_UPSTREAM_GRACE_HOURS`. A
    grace that reached this disjunct would re-ship the silence #2417 was filed for, so
    the row must arrive and the sentence must be #2417's own: the failure named, and
    the minutes appended because there are some.

    Beside it, the incident fixture at its 6.2 h: the sentence
    `test_a_dependent_three_hours_behind_a_failed_upstream_is_flagged` pins byte for
    byte is re-asserted here rather than trusted, because that node is the reason this
    grace may not widen to the record disjunct and a change that quietly moved its
    numbers would otherwise be green on both.
    """
    _pin(aut, monkeypatch, when=CHAIN_WHEN)
    _late_chain(aut, up_status="failed",
                up_next_run="2026-10-08T10:55:00+00:00")
    flagged = _chain_flagged(aut, tmp_path, "graced-failure.db")
    assert 42 in flagged, (
        "a dependent behind a FAILED upstream was suppressed because the upstream's "
        f"stamp was only 20 min behind: {sorted(flagged)}")
    assert fw._stall_line(flagged[42]) == (
        "#42 (task42) is 3.0h past its next_run — held: waiting on #38, "
        "blocked-by #38, which failed at 2026-10-08T05:04:09Z and is 0.3h past "
        "its own next_run"
    ), f"the grace reached the record disjunct: {fw._stall_line(flagged[42])!r}"

    _late_chain(aut)     # the 2026-10-08 incident board again, 6.2 h on the stamp
    incident = _chain_flagged(aut, tmp_path, "incident.db")
    assert fw._stall_line(incident[42]) == (
        "#42 (task42) is 3.0h past its next_run — held: waiting on #38, "
        "blocked-by #38, which failed at 2026-10-08T05:04:09Z and is 6.2h past "
        "its own next_run"
    ), f"#2417's own sentence moved: {fw._stall_line(incident[42])!r}"


def test_a_success_upstream_past_the_grace_still_names_its_chain(
        aut, monkeypatch, tmp_path):
    """#2695 clause 3, widened by #2950: the bound is an hour, and both edges moved.

    One number moves — #38's stamp goes from 4 min to 75 min behind, so it is late by
    more than it is running — and everything else is the board above. Seventy-five and
    not the 45 this node carried: 45 min is inside the hour #2695's ruling decreed, and
    the node that pins a bound has to sit outside it. The row must come through #2417's
    door (`past_period` False, so the one-period bound did not move), and the sentence
    must still carry the detail the suppressed case was stripped of: `held: waiting on
    #38 (inside its 36 h stale_bypass window: #38 ran 23.9 h ago)` plus the blocked-by
    clause, 1.2 h being what the alarm's one-decimal formatter says of 75 minutes. A
    grace that suppressed this too would be the same alarm with a longer fuse, and the
    genuinely-slipped night #2695's acceptance asks about would never be reported at all.

    The reading below it is the pin that the constant moved rather than drifted: 45 min,
    the figure this node used to stand on, is now the grace's own territory —
    `late_or_dead` False on the same board — and neither number means anything unless
    `_NEXTRUN_UPSTREAM_GRACE_HOURS` is the 1.0 #2695's ruling set it to, so that is
    asserted before either reading is taken.
    """
    assert fw._NEXTRUN_UPSTREAM_GRACE_HOURS == 1.0, (
        "the two fixtures below are chosen against a one-hour bound; at any other width "
        "they are grading an arithmetic this file no longer contains: "
        f"{fw._NEXTRUN_UPSTREAM_GRACE_HOURS!r}")

    _mid_flight_chain(aut, up_minutes_past=45)
    graced = _chain_door(aut, monkeypatch)
    assert (graced["late_or_dead"], graced["upstream_status"]) == (False, "success"), (
        "45 minutes past a `success` upstream's own next_run still opened the door, so "
        f"the bound is not the hour the constant claims: {graced!r}")
    assert 0.74 <= graced["upstream_hours_past"] <= 0.76, (
        f"the reading inside the widened grace is not 45 min: "
        f"{graced['upstream_hours_past']!r}")

    _mid_flight_chain(aut, up_minutes_past=75)
    blocked = _chain_door(aut, monkeypatch)
    assert blocked["late_or_dead"] is True and blocked["upstream_status"] == "success", (
        "75 minutes past a `success` upstream's own next_run did not open the door: "
        f"{blocked!r}")

    flagged = _chain_flagged(aut, tmp_path)
    assert 42 in flagged and flagged[42]["past_period"] is False, (
        "the row did not come through #2417's door: "
        f"{ {k: flagged[k].get('past_period') for k in flagged} }")
    assert fw._stall_line(flagged[42]) == (
        "#42 (task42) is 0.1h past its next_run — held: waiting on #38 (inside its "
        "36 h stale_bypass window: #38 ran 23.9 h ago), blocked-by #38, which is "
        "1.2h past its own next_run"
    ), f"the genuine hold is not the line it was: {fw._stall_line(flagged[42])!r}"
    msg = fw._nextrun_alert_message(list(flagged.values()))
    assert "less than one period" in msg, (
        f"the head stopped describing a row inside its period: {msg!r}")


# ── A preferred_hours occurrence lost under an operator pause (#2552) ────────
#
# The datum, from `workers.db` and `~/lloyd-data/autonomy-runs/`: the pool was
# operator-held from 2026-10-09T17:57:57.490185+00:00 to 2026-10-10T14:49:34.633275
# +00:00. Task #30, `preferred_hours: []`, ran at 15:01:02Z — 11.5 minutes after the
# release, on the queue row it had accumulated during the hold. Tasks #42, #39 and #40
# each lost the night: no queue row, no `run_*_20261010_*`, no
# `memory/learnings/2026-10-10.md`. The difference is that `preferred_hours` gates
# ENQUEUE, so a hold on claims starves a windowed task's whole occurrence and costs a
# windowless task one late start.
#
# Local time here is UTC-7, so the chain's window [22,23,0,1,2,3,4] opened
# 2026-10-09T22:00 local = 2026-10-10T05:00Z and closed 2026-10-10T12:00Z. The pin
# `_local_hour -> 8` is 15:00Z: two hours past the close, still inside the hold, which
# is exactly when #38 finished (2026-10-10T15:06:24Z) and when the release came.

#: 15:10Z on 2026-10-10 — after every window in the chain had closed, before the
#: queue could drain, local hour 8.
_LOSS_NOW = dt.datetime(2026, 10, 10, 15, 10, tzinfo=dt.timezone.utc)
#: The persisted `(_pool, operator_paused).updated_at`, verbatim.
_HOLD_SINCE = "2026-10-09T17:57:57.490185+00:00"
#: The first out-of-window instant on which a task that completed at 12:05Z has its
#: elapsed gate open again (window opening 05:00Z + one period − 1 h slack), and
#: still inside the 24 h the catch-up grant stays valid for. Local hour 21.
_SPEND_NOW = dt.datetime(2026, 10, 11, 4, 30, tzinfo=dt.timezone.utc)
#: #38's out-of-window completion, from `run_38_20261010_150624`'s successor: the
#: queue row enqueued 05:00:37Z (in window) was claimed 14:49:35Z and finished 15:06Z.
_UP_DONE = "2026-10-10T15:06:24.113065+00:00"
_WINDOW = [22, 23, 0, 1, 2, 3, 4]
#: The offset every instant above is quoted in, pinned rather than assumed:
#: `preferred_hours` are machine-local hours and `autonomy._local_tz()` answers
#: with the zone of whatever box runs the suite, so unpinning it would make which
#: occurrence is lost — and so the `window_lost:42:…` key asserted below — a
#: function of the machine rather than of the fixture.
_INCIDENT_TZ = dt.timezone(dt.timedelta(hours=-7), "UTC-7")


def _held_window_chain(aut, monkeypatch, tmp_path, *, held=True):
    """The 2026-10-10 board, queue and clock; returns the queue.

    #38 has completed out of window during the hold and #42 — `daily`, same window,
    `depends_on: 38` — has not run since 2026-10-08. `held=False` is clause 2's
    fixture: the same board and the same pinned clock with no operator pause on the
    queue at all.

    The store is redirected by patching `workers.queue.configured_db_path`, the path
    accessor `window_loss_rows` calls, and NOT `autonomy.window_loss_rows` itself: the
    ledger then reaches `get_due_tasks()` through the same read production performs,
    so the row is a row in the store the engine opens rather than a value a test handed
    the function under test. Redirected at all because bare, that accessor names the
    LIVE `~/lloyd-data/workers.db`, and a test that read the real fleet's ledger would
    pass or fail on what the operator did last night rather than on the fixture.
    """
    import sqlite3

    from workers import pool as pool_mod
    from workers.queue import WorkQueue

    write_task(aut, 38, last_run=_UP_DONE, next_run="2026-10-11T05:00:00+00:00",
               preferred_hours=_WINDOW)
    write_task(aut, 42, depends_on=38, preferred_hours=_WINDOW,
               last_run="2026-10-08T09:18:03+00:00",
               next_run="2026-10-09T09:18:03+00:00")
    monkeypatch.setattr(aut, "_local_hour", lambda: 8)
    monkeypatch.setattr(aut, "_local_tz", lambda: _INCIDENT_TZ)
    _pin(aut, monkeypatch, when=_LOSS_NOW)

    q = WorkQueue(str(tmp_path / "workers.db"))
    if held:
        q.wm_set(pool_mod.PAUSE_WM_SOURCE, pool_mod.PAUSE_WM_KEY, "1")
        conn = sqlite3.connect(str(tmp_path / "workers.db"))
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (_HOLD_SINCE, pool_mod.PAUSE_WM_SOURCE, pool_mod.PAUSE_WM_KEY))
        conn.commit()
        conn.close()
    monkeypatch.setattr("workers.queue.configured_db_path",
                        lambda: tmp_path / "workers.db")
    return q


def _chain_task(aut, task_id):
    return read_task(aut, task_id)


def _chain_hold_reason(aut, task_id=42):
    res = aut.dependency_resolution_set()
    return aut.hold_reason([t for t in res if t.get("id") == task_id][0],
                           res, now=_LOSS_NOW)


def test_a_window_closed_under_a_hold_catches_up_after_the_ledger_names_it(
        aut, monkeypatch, tmp_path):
    """Clause 1's two halves: the loss, then the dispatch that recovers it.

    Before the ledger exists the answer is the 2026-10-10 answer, reproduced: #42 is
    not due and the board says `outside hours 00-04,22-23` — measured on the base
    tree with this same fixture, so the first assertion is the reproduction and not a
    set-up detail. After one watchdog tick records the occurrence as lost under the
    hold, `get_due_tasks` returns it.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    assert aut._is_preferred_hour(_chain_task(aut, 42)) is False
    assert _chain_hold_reason(aut) == "outside hours 00-04,22-23"
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == []

    losses = fw._window_losses(q)
    assert [row["task_id"] for row in losses] == [42], losses

    due = [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)]
    assert due == [42], (
        "the catch-up did not reach the scan: the ledger row exists but the hours "
        "gate still refuses, which is the 2026-10-10 loss again")
    assert _chain_hold_reason(aut) is None, (
        "`get_due_tasks` dispatched #42 while the board still said it was held: the "
        "two surfaces disagreeing is #870's failure, not a passing clause")


async def test_the_catch_up_dispatch_writes_its_normal_run_record(
        aut, monkeypatch, tmp_path):
    """Clause 1's second sentence: the recovery is a run, with a run record.

    Nothing about the catch-up is a special execution path — `run_task` has no hours
    gate and never had one, which is why queue 7786 (#38) ran 2.8 h after its own
    window closed. So the catch-up writes the same `run_*.md` the nightly chain's own
    downstream leg reads, and #39/#40's `depends_on: 38`-shaped freshness question is
    answered by a real completion rather than by an empty directory.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    fw._window_losses(q)
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == [42]

    monkeypatch.setattr("app.harness.run_query", fake_run_query([TEXT, RESULT]))
    result = await aut.run_task(42)
    assert result["success"] is True, result

    runs = list((aut.AUTONOMY_RUNS_DIR / "42").glob("run_*.md"))
    assert len(runs) == 1, f"expected one run record, got {[r.name for r in runs]}"
    assert "status: success" in runs[0].read_text(), runs[0].read_text()[:200]
    assert read_task(aut, 42).get("last_run"), "the completion stamp is what spends it"


def test_the_catch_up_is_spent_by_the_run_it_caught_up(aut, monkeypatch, tmp_path):
    """Clause 3. One catch-up, spent against the stamp every other gate already reads.

    There is no second "already caught up" flag to fall out of sync with the first:
    `run_task` writes `last_run`, and the authorisation is the row whose close is
    NEWER than that stamp. So after the catch-up completes, a second scan of the same
    out-of-window period does not return the task, while the durable record itself
    stays on the board — it is history, and clause 4 needs it to survive the very run
    that spends the grant.

    The second scan is at `_SPEND_NOW`, not at the moment of the run, so the spend is
    the ONLY thing that can refuse: the three measurement lines below establish that
    at that instant the elapsed gate is satisfied, the occurrence is still inside the
    period the grant expires on, and the window is still shut. A scan taken an hour
    after the catch-up would be refused by the elapsed gate alone, and would leave
    this test green with the authorisation still standing.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    fw._window_losses(q)
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == [42]

    # The catch-up completes 5 min after the occurrence closed, and the scan below
    # is the first out-of-window tick on which its elapsed gate is open again.
    write_task(aut, 42, depends_on=38, preferred_hours=_WINDOW,
               last_run="2026-10-10T12:05:00+00:00",
               next_run="2026-10-11T05:00:00+00:00")
    monkeypatch.setattr(aut, "_local_hour", lambda: 21)   # 04:30Z at UTC-7
    t42 = _chain_task(aut, 42)
    occ_close = dt.datetime.fromisoformat("2026-10-10T12:00:00+00:00")
    assert _SPEND_NOW >= aut._elapsed_due_at(
        t42, aut._parse_iso(t42["last_run"])), (
        "the elapsed gate is what refuses at this instant, so the assertions below "
        "could not see a standing grant")
    assert ((_SPEND_NOW - occ_close).total_seconds()
            <= aut._frequency_interval_seconds(t42)), (
        "the occurrence has aged past the task's own period, so the grant's expiry "
        "would be refusing here instead of its being spent")
    assert aut._is_preferred_hour(t42) is False, (
        "the window is open at this instant, so nothing here is out of window")

    assert aut.window_catch_up_row(t42, now=_SPEND_NOW) is None, (
        "the grant outlived the run it authorised")
    assert [t["id"] for t in aut.get_due_tasks(now=_SPEND_NOW)] == [], (
        "the out-of-window grant is standing, not spent: the same lost occurrence "
        "would be run again on the next 60 s tick")
    # The exact-list form is kept rather than relaxed to a membership test, and it now
    # names BOTH rows the source holds: #4304 writes a once-per-occurrence marker
    # BESIDE the loss row (never a field inside its payload, which is the row
    # `window_catch_up_row` returns and this test's own assertions read), so this is
    # still the proof that the record outlives the catch-up and also the pin on the
    # marker's key shape.
    assert sorted(q.wm_keys(aut.WINDOW_LOSS_WM_SOURCE)) == [
        "window_caught_up_logged:42:2026-10-09T22:00",
        "window_lost:42:2026-10-09T22:00"], (
        "the record must outlive the catch-up, and the marker that keeps its sentence "
        "to one line must be beside it under the same source (#4304)")
    # The key list above used to be the whole proof that the dispatch source holds
    # ONLY loss rows; with the marker beside them it cannot say that any more, so the
    # claim moves to the reader that has to make the distinction: exactly one task is
    # still a lost occurrence on this source, and the marker row is not a second grant.
    assert list(aut.window_loss_rows(queue=q)) == [42], (
        "the marker row is being read as a lost occurrence, which is a second "
        "out-of-window grant no block ever starved (#4304)")


def test_a_windowed_task_with_no_dependency_catches_up_on_the_loss_row(
        aut, monkeypatch, tmp_path):
    """#2552's ruling pinned at the grant: the ROW authorises, not `depends_on`.

    Every other fixture in this section declares `depends_on: 38`, because the
    occurrence lost on 2026-10-10 belonged to the nightly chain (#42 waiting on #38).
    The ruling that came out of it — the out-of-window catch-up is keyed on the
    witnessed loss row and on nothing else — was therefore pinned only by tasks that
    happened to have a dependency. Adding a `depends_on` term to `window_catch_up_row`
    would have left all three existing catch nodes green, which is the shape of a
    test that cannot fail.

    So the task here is a lone `daily` `up_next` job with a real window, no
    `depends_on` key in its front matter, and no upstream task file on the board for
    it to be waiting on. The body runs refusal first and grant second, in that order:
    the same task at the same pinned instant with the ledger EMPTY, which is the
    2026-10-10 answer reproduced — the hours gate holds (clause 2) — and then with one
    witnessed row seeded, which is where the grant has to answer (clause 1). The row
    is seeded directly with `q.wm_set` rather than by a `fleet_watchdog` tick — the
    recorder has its own tests, and a tick here would leave it ambiguous which of the
    two mechanisms produced the pass.

    Window, clock and stamps are the incident's own values, pinned the same way the
    chain's are: local hour 8 at UTC-7, i.e. 15:10Z, two hours after the window closed.

    Clause 3 is the front-matter assertion below; clause 4 is that this node is the
    only thing the diff adds, so the three catch nodes above it are the ones that
    already existed and `pytest tests/test_autonomy_scheduler.py -q -k catch` selects
    all four.
    """
    from workers.queue import WorkQueue

    task_path = write_task(aut, 99, preferred_hours=_WINDOW,
                           last_run="2026-10-08T09:18:03+00:00",
                           next_run="2026-10-09T09:18:03+00:00")
    monkeypatch.setattr(aut, "_local_hour", lambda: 8)
    monkeypatch.setattr(aut, "_local_tz", lambda: _INCIDENT_TZ)
    _pin(aut, monkeypatch, when=_LOSS_NOW)
    q = WorkQueue(str(tmp_path / "workers.db"))
    monkeypatch.setattr("workers.queue.configured_db_path",
                        lambda: tmp_path / "workers.db")

    # Clause 3: the fixture is the no-dependency shape, so this node cannot drift
    # into being a second copy of the chain fixtures above. Checked on the FILE, not
    # only on the parsed dict — a key the loader invented would be caught by the
    # second assertion, and a key the writer kept would be caught by the first.
    assert "depends_on" not in yaml.safe_load(task_path.read_text().split("---\n")[1]), (
        "the task file now carries a depends_on, so this node is exercising the "
        "dependency shape it exists to rule out")
    t99 = read_task(aut, 99)
    assert "depends_on" not in t99, (
        "the scheduler's own parse of the file produced a dependency the front matter "
        "does not declare, so the two assertions above are not the same fact")

    window_open = dt.datetime.fromisoformat("2026-10-10T05:00:00+00:00")
    window_close = dt.datetime.fromisoformat("2026-10-10T12:00:00+00:00")
    assert aut._is_preferred_hour(t99) is False, (
        "the window is open at the pinned instant, so the refusal below is not an "
        "out-of-window refusal at all")
    assert aut._parse_iso(t99["last_run"]) < window_close, (
        "the task's stamp post-dates the lost occurrence's close, which is the spend "
        "predicate `window_catch_up_row` applies, so the spend rather than the missing "
        "row would be what refuses in the first half")

    # Clause 2, and the node's FIRST half: no witnessed loss, and the hours gate
    # holds exactly as it did before #2552 — the answer the board actually gave on
    # 2026-10-10.
    assert q.wm_keys(aut.WINDOW_LOSS_WM_SOURCE) == [], (
        "the fixture's ledger is not empty, so the None below proves nothing")
    assert aut.window_catch_up_row(t99, now=_LOSS_NOW) is None
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == []
    assert _chain_hold_reason(aut, 99) == "outside hours 00-04,22-23"

    # Clause 1, and the node's SECOND half: one witnessed block covering the
    # occurrence, and the same task is dispatched out of window. Nothing about it has
    # a dependency to hold on to.
    q.wm_set(aut.WINDOW_LOSS_WM_SOURCE, "window_lost:99:2026-10-09T22:00",
             json.dumps({"task_id": 99, "window_hours": "00-04,22-23",
                         "window_open": "2026-10-10T05:00:00+00:00",
                         "window_close": "2026-10-10T12:00:00+00:00",
                         "pause_since": _HOLD_SINCE,
                         "recorded_at": _LOSS_NOW.isoformat()}))
    assert aut._parse_iso(_HOLD_SINCE) < window_open, (
        "the pause named by the row does not reach back across the window's opening, "
        "so this is not a block that covered the occurrence")

    row = aut.window_catch_up_row(read_task(aut, 99), now=_LOSS_NOW)
    assert row is not None, (
        "a windowed task with no `depends_on` got no catch-up from a row that "
        "authorises one: the grant has grown a dependency term")
    assert row["task_id"] == 99 and row["window_close"] == "2026-10-10T12:00:00+00:00", row
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == [99], (
        "the ledger row exists and the grant returned it, but the scan still refuses "
        "the task: the hours gate is not being bypassed at the dispatch")
    assert _chain_hold_reason(aut, 99) is None, (
        "`get_due_tasks` dispatched #99 while the board still said it was held")


def test_no_pause_held_across_the_occurrence_leaves_the_window_in_force(
        aut, monkeypatch, tmp_path):
    """Clause 2. Same board, same clock, no operator pause: the window still holds.

    This is the assertion that keeps the fix from becoming a widened window. Nothing
    here depends on how long the window is or where it sits — remove the block from
    the story and #42 is held exactly as it was before #2552, with the board naming
    the window that holds it.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path, held=False)
    assert fw._window_losses(q) == [], (
        "a loss was recorded with no block on the queue to have caused it: the "
        "grant's only authorisation is a witnessed block")
    assert q.wm_keys(aut.WINDOW_LOSS_WM_SOURCE) == []
    assert _chain_hold_reason(aut) == "outside hours 00-04,22-23"
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == []


def test_a_loss_record_naming_no_block_authorises_nothing(aut, monkeypatch, tmp_path):
    """The defensive branch of the grant, pinned at the grant.

    Every writer sets `pause_since`, and the claim of the whole mechanism is that a
    KNOWN block covered the occurrence — so a row that names none (a hand-written
    one, or a future writer that forgets) is not evidence. Kept out of the fleet by
    the same test, since a stray row would otherwise be a standing bypass.
    """
    q = _held_window_chain(aut, monkeypatch, tmp_path)
    row = {"task_id": 42, "window_hours": "00-04,22-23",
           "window_open": "2026-10-10T05:00:00+00:00",
           "window_close": "2026-10-10T12:00:00+00:00",
           "recorded_at": _LOSS_NOW.isoformat()}
    q.wm_set(aut.WINDOW_LOSS_WM_SOURCE, "window_lost:42:2026-10-09T22:00",
             json.dumps(row))

    assert aut.window_catch_up_row(_chain_task(aut, 42),
                                   now=_LOSS_NOW) is None
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == []
    assert _chain_hold_reason(aut) == "outside hours 00-04,22-23"


def test_a_loss_older_than_the_tasks_own_period_authorises_nothing(
        aut, monkeypatch, tmp_path):
    """The grant's expiry: the loss must belong to a cycle that is still owed.

    Two weeks on, #42 is due inside its next window and the elapsed gate alone
    decides whether it runs; a record of a long-settled night left authorising an
    out-of-window dispatch would be a bypass with a stale reason attached.

    Isolated so the age bound is the only thing refusing. The task's completion stamp
    is set BEFORE the stale occurrence closed — the shape of a task that has run no
    day since — because a stamp after the close would let the spend refuse here and
    leave this test green with the bound deleted; the two measurement lines say so.
    The second half is the discriminator: the same task, the same pinned instant, one
    row whose close is inside the period, authorising.
    """
    q = _held_window_chain(aut, monkeypatch, tmp_path)
    stale_close = "2026-09-26T12:00:00+00:00"
    write_task(aut, 42, depends_on=38, preferred_hours=_WINDOW,
               last_run="2026-09-20T09:18:03+00:00",
               next_run="2026-09-21T09:18:03+00:00")
    q.wm_set(aut.WINDOW_LOSS_WM_SOURCE, "window_lost:42:2026-09-25T22:00",
             json.dumps({"task_id": 42, "window_hours": "00-04,22-23",
                         "window_open": "2026-09-26T05:00:00+00:00",
                         "window_close": stale_close,
                         "pause_since": "2026-09-25T17:57:57+00:00",
                         "recorded_at": "2026-09-26T12:00:30+00:00"}))
    t42 = _chain_task(aut, 42)
    stale = _LOSS_NOW - dt.datetime.fromisoformat(stale_close)
    assert stale > dt.timedelta(seconds=aut._frequency_interval_seconds(t42)), (
        "the row is not older than the task's own period, so the refusal below would "
        "not be the age bound's doing")
    assert (aut._parse_iso(t42["last_run"])
            < dt.datetime.fromisoformat(stale_close)), (
        "`last_run` post-dates the stale occurrence's close, so the spend could be "
        "what refuses here rather than the age bound")

    assert aut.window_catch_up_row(t42, now=_LOSS_NOW) is None
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == []
    assert _chain_hold_reason(aut) == "outside hours 00-04,22-23"

    # The discriminator. Same task, same stamps, same instant: only the recorded
    # occurrence's age moved, and now the grant answers.
    q.wm_set(aut.WINDOW_LOSS_WM_SOURCE, "window_lost:42:2026-10-09T22:00",
             json.dumps({"task_id": 42, "window_hours": "00-04,22-23",
                         "window_open": "2026-10-10T05:00:00+00:00",
                         "window_close": "2026-10-10T12:00:00+00:00",
                         "pause_since": _HOLD_SINCE,
                         "recorded_at": _LOSS_NOW.isoformat()}))
    assert aut.window_catch_up_row(_chain_task(aut, 42), now=_LOSS_NOW), (
        "a row inside the period authorises no more than a stale one: the age bound "
        "is not the difference between the two refusals above")
    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == [42]


def test_a_windowless_task_is_not_what_this_grant_is_for(aut, monkeypatch,
           tmp_path):
    """The positive control from the item, kept as a test.

    #30 declares `preferred_hours: []` and needed nothing on 2026-10-10: it ran
    11.5 min after the release on the row it already had. `_window_hours` returns
    None for it, so `window_catch_up_row` must refuse BEFORE it opens the store.

    The probe RECORDS what it is asked rather than only raising, and that is the
    whole point: `window_loss_rows` swallows any exception from the store into an
    empty ledger (`app/autonomy.py:2416-2423`), so a raise is absorbed and the call
    still answers None — the review ran exactly that and watched it stay green. What
    makes this falsifiable is `reached`: consulting the ledger for a windowless task
    is recorded even though the return value cannot show it. The block after proves
    the probe is wired at all, because a probe nothing ever calls records nothing
    whatever the code does.
    """
    _held_window_chain(aut, monkeypatch, tmp_path)      # the store, held and recorded
    write_task(aut, 30, preferred_hours=[], last_run="2026-10-09T07:14:44+00:00",
               next_run="2026-10-10T07:14:44+00:00")
    t30 = _chain_task(aut, 30)
    assert aut._is_preferred_hour(t30) is True

    reached: list[str] = []

    class _StoreMustNotBeOpened:
        """Every ledger read is logged; nothing about the store is hidden."""

        def wm_keys(self, *a, **k):
            reached.append("wm_keys")
            return ["window_lost:42:2026-10-09T22:00"]

        def wm_get(self, *a, **k):
            reached.append("wm_get")
            return json.dumps({
                "task_id": 42, "window_hours": "00-04,22-23",
                "window_open": "2026-10-10T05:00:00+00:00",
                "window_close": "2026-10-10T12:00:00+00:00",
                "pause_since": _HOLD_SINCE,
                "recorded_at": _LOSS_NOW.isoformat()})

    monkeypatch.setattr("workers.queue.WorkQueue",
                        lambda *a, **k: _StoreMustNotBeOpened())
    assert aut.window_catch_up_row(t30, now=_LOSS_NOW) is None
    assert reached == [], (
        f"the ledger was opened for a task with no window: {reached}. The store\"s "
        "own failures are swallowed into an empty ledger, so the None above cannot "
        "show this — the reads it made are the evidence")

    # That the probe is wired: the same patched store, asked about the WINDOWED task,
    # IS read — and the grant still answers, which is what the empty `reached` above
    # would otherwise be indistinguishable from.
    assert aut.window_catch_up_row(_chain_task(aut, 42), now=_LOSS_NOW) is not None
    assert reached, (
        "no ledger read was ever attempted, so the assertion above is vacuous")


# ── #4304: the catch-up is explained once per starved occurrence, not per tick ──
#
# The datum, from `~/lloyd-data/logs/server.err{,.1,.2,.3,.4}`: the operator pool was
# held from 2026-11-18T02:30:06.418642+00:00 to 2026-11-19T00:19Z, and ONE sentence
# fired 48,404 times across those four rotations (1,256 + 21,947 + 18,127 + 7,074), all
# of them naming the same `pause_since`. Task #56's single 2026-11-18T09:00Z→11:00Z
# occurrence appeared 3,077 times inside one rotation, in groups of six stamps spaced
# ~65 s. The multiplier is structural, not incidental: the line sits inside the
# per-tick due-ness predicate, and `_upstream_starting_now` re-enters that predicate for
# the upstream with the caller's loss row still threaded through — so one starved
# occurrence is six lines a tick, ~8,600 a day, and three 10 MB rotations of it.
#
# What is missing is a marker, not a mechanism: the occurrence is ALREADY durably
# identified, by the `window_lost:<task_id>:<local HH:MM>` row the log site is holding
# (`row["_key"]`). What the marker must not be is process memory — `_no_frequency_warned`
# (`app/autonomy.py:1392`) is the in-file precedent, and a restart inside a 47 h hold
# reloads that set empty and resumes the flood exactly where it left off.
#
# The five acceptance clauses and the node that pins each, in clause order:
#   1  test_the_catch_up_line_fires_once_per_occurrence_not_per_due_check
#   2  test_a_standing_marker_silences_the_line_and_still_dispatches
#   3  test_the_catch_up_marker_is_a_watermark_row_not_process_memory
#   4  test_three_scans_over_two_starved_occurrences_emit_two_lines
#   5  test_the_catch_up_line_still_names_the_task_the_window_and_the_hold
# One node per clause; every one of them also asserts the predicate or the due list
# still says True/dispatched, so none can go green by quieting the log through a
# refused run.

#: The phrase that identifies the line. Matched as a substring, so that rewording the
#: sentence (a separate ruling, deliberately not this item's) cannot silently turn the
#: five nodes below into a count of zero lines that reads as deduplication.
_CATCH_UP_PHRASE = "catch-up for it has not run yet"

#: One SELECT, run by a CHILD INTERPRETER against the fixture's `workers.db`, counting
#: the once-per-occurrence marker by (source, key). stdlib only on purpose: the witness
#: must not import `workers.queue`, or it would be re-testing the same reader that
#: wrote the row and would prove nothing about a process that never wrote it.
_READ_WATERMARK_SQL = (
    "import sqlite3, sys\n"
    "c = sqlite3.connect(sys.argv[1])\n"
    "print(c.execute('SELECT COUNT(*) FROM watermarks WHERE source=? AND key=?', "
    "(sys.argv[2], sys.argv[3])).fetchone()[0])\n")


def _catch_up_lines(caplog) -> list[str]:
    """Every catch-up sentence captured so far, in the order they fired."""
    return [r.getMessage() for r in caplog.records
            if _CATCH_UP_PHRASE in r.getMessage()]


def _due_check_42(aut, *, now=_LOSS_NOW) -> bool:
    """One due-check of #42 under the 2026-10-10 hold, asked exactly the way
    `get_due_tasks` asks it: the ledger resolved for that task and injected into the
    hours gate. Injected rather than left to the bare call because that injection is
    what production does (one scan-level ledger read, #2552) and because the injected
    row is the object carrying `_key`, which is what the marker is keyed on.
    """
    res = aut.dependency_resolution_set()
    t42 = [t for t in res if t.get("id") == 42][0]
    return aut._is_task_due(t42, res, now=now,
                            window_catch_up=aut.window_catch_up_row(t42, now=now))


def test_the_catch_up_line_fires_once_per_occurrence_not_per_due_check(
        aut, monkeypatch, tmp_path, caplog):
    """Clause 1: two due-checks at one frozen `now`, one sentence.

    Twice-at-one-instant is the smallest real shape of "the same tick asked again", and
    it is not hypothetical: the dependent recursion re-enters the predicate for the
    upstream at the caller's own instant, which is four of the six stamps per tick. A
    marker written on the first emission is what the second call has to find.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    assert [row["task_id"] for row in fw._window_losses(q)] == [42]
    caplog.set_level(logging.INFO, logger="lloyd-autonomy")

    assert _due_check_42(aut) is True, (
        "the fixture lost an occurrence under the hold, so the catch-up has to answer "
        "due or there is nothing here to deduplicate")
    assert _due_check_42(aut) is True, (
        "the dedup changed the dispatch decision: a guard that stops the line by "
        "refusing the run keeps the 2026-10-10 loss and a quieter log")

    lines = _catch_up_lines(caplog)
    assert len(lines) == 1, (
        f"one starved occurrence explained {len(lines)} times at one instant, where "
        f"the 2026-11-18 hold measured 6 per tick: {lines}")


def test_a_standing_marker_silences_the_line_and_still_dispatches(
        aut, monkeypatch, tmp_path, caplog):
    """Clause 2: marker already present → no sentence, and the task is still due.

    The marker is planted through the queue's own watermark API before the first
    due-check, which is precisely the state a process finds when it starts inside a
    hold that has been running for hours: the loss row standing, its occurrence already
    explained, the next tick due to speak again. The key is derived from the ledger's
    own `_key` rather than re-formatted, because the KEY truncates local time
    (`window_lost:42:2026-10-09T22:00`) while the PAYLOAD's `window_open` is
    ISO-with-offset (`2026-10-10T05:00:00+00:00`) — a marker built from the payload
    would never line up with the row it is supposed to speak for.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    fw._window_losses(q)
    loss_key = aut.window_loss_rows(queue=q)[42]["_key"]
    q.wm_set(aut.WINDOW_LOSS_WM_SOURCE,
             aut.window_catch_up_log_key(loss_key), _LOSS_NOW.isoformat())
    caplog.set_level(logging.INFO, logger="lloyd-autonomy")

    assert _due_check_42(aut) is True, (
        "with the occurrence already explained the authorisation is untouched: the "
        "loss is still unrun, and the marker speaks only for the sentence")
    assert _catch_up_lines(caplog) == [], (
        f"the standing marker did not silence the line: {_catch_up_lines(caplog)}")


def test_the_catch_up_marker_is_a_watermark_row_not_process_memory(
        aut, monkeypatch, tmp_path, caplog):
    """Clause 3: the "already explained" fact lives in the store and is re-read.

    Four readings make this falsifiable rather than merely green:

    * a FRESH `WorkQueue` handle on the same file — what a process restarted mid-hold
      opens — finds the marker under the loss rows' own source, so the silence does not
      depend on anything the emitting process remembers;
    * a SEPARATE INTERPRETER, given nothing but the file path and the SQL that counts
      the row, finds exactly one — a fresh handle is still this process, so this is the
      arm that crosses the process boundary a restart actually happens across;
    * the ledger reader still IGNORES the marker: `window_loss_from_key` answers None
      for it and `window_loss_rows` still lists exactly one task. The marker is a second
      row shape under `scheduled-task`, and one the loss ledger mistook for a loss would
      authorise a catch-up no block ever starved;
    * deleting the row makes the line fire again. A set in process memory would keep it
      suppressed after the store was emptied — which is the `_no_frequency_warned`
      shape this item rules out, and the only arm that tells the two apart from inside
      one process.
    """
    import subprocess

    import workers.fleet_watchdog as fw
    from workers.queue import WorkQueue

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    fw._window_losses(q)
    caplog.set_level(logging.INFO, logger="lloyd-autonomy")

    assert _due_check_42(aut) is True
    assert len(_catch_up_lines(caplog)) == 1, "the first emission is the fixture, not the claim"

    loss_key = aut.window_loss_rows(queue=q)[42]["_key"]
    assert loss_key == "window_lost:42:2026-10-09T22:00", (
        f"the marker is keyed on this string; it is no longer the loss row's key: {loss_key}")
    marker_key = aut.window_catch_up_log_key(loss_key)
    fresh = WorkQueue(str(tmp_path / "workers.db"))
    assert fresh.wm_get(aut.WINDOW_LOSS_WM_SOURCE, marker_key) is not None, (
        "a fresh handle on the same store does not see the marker, so a restarted "
        "process re-logs the occurrence it was built to stay quiet about")
    assert aut.WINDOW_LOSS_WM_SOURCE == "scheduled-task", (
        "the marker was written under a different source than the loss rows")

    # The restart, witnessed by a process that has never imported this module: the
    # child gets the file path and the key, opens it with the stdlib driver, and counts
    # the row by the (source, key) the guard reads. A `WorkQueue` handle re-opens the
    # file but is still this interpreter, with this module's caches in hand; a row a
    # foreign process can find by SQL is the durable fact clause 3 asks for.
    child = subprocess.run(
        [sys.executable, "-c", _READ_WATERMARK_SQL, str(tmp_path / "workers.db"),
         aut.WINDOW_LOSS_WM_SOURCE, marker_key],
        capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, f"the witness process died: {child.stderr}"
    assert child.stdout.strip() == "1", (
        f"a separate process reading the file by SQL finds "
        f"{child.stdout.strip()!r} marker rows, not one, so a scheduler restarted into "
        "this hold does not find the occurrence already explained and the flood "
        "resumes")

    assert aut.window_loss_from_key(marker_key) is None, (
        "the marker reads as a lost occurrence, which is a grant nothing starved")
    assert list(aut.window_loss_rows(queue=fresh)) == [42], (
        "the ledger gained a phantom loss: the marker row is being read as one")

    assert _due_check_42(aut) is True
    assert len(_catch_up_lines(caplog)) == 1, (
        "the marker is on the board and the predicate spoke again, so the guard is "
        f"not reading the store: {_catch_up_lines(caplog)}")

    fresh.wm_delete(aut.WINDOW_LOSS_WM_SOURCE, marker_key)
    assert _due_check_42(aut) is True
    assert len(_catch_up_lines(caplog)) == 2, (
        "emptying the marker did not resume the line, so the decision was being made "
        "somewhere other than the store")


def test_three_scans_over_two_starved_occurrences_emit_two_lines(
        aut, monkeypatch, tmp_path, caplog):
    """Clause 4: N scans over M occurrences are M lines, not N×M.

    Two windowed tasks, two distinct loss rows, three successive scans — the 60 s
    enqueue loop at `workers/sources/scheduled_task.py` replayed three times. #99
    declares the same window and the same stale stamp as #42 and NO `depends_on`, so one
    of the two reaches the line through the hours gate alone and the other through the
    gate plus the upstream recursion, which is where the ×6 came from. The due list is
    asserted on every scan: a count of two lines is worthless if the scans stopped
    dispatching.
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    write_task(aut, 99, preferred_hours=_WINDOW,
               last_run="2026-10-08T09:18:03+00:00",
               next_run="2026-10-09T09:18:03+00:00")
    losses = fw._window_losses(q)
    assert sorted(r["task_id"] for r in losses) == [42, 99], (
        f"the fixture holds {sorted(r['task_id'] for r in losses)}, and two distinct "
        "starved occurrences is the whole measurement")
    caplog.set_level(logging.INFO, logger="lloyd-autonomy")

    for scan in range(3):
        assert sorted(t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)) == [42, 99], (
            f"scan {scan + 1} stopped dispatching one of the two catch-ups")

    lines = _catch_up_lines(caplog)
    assert len(lines) == 2, (
        f"three scans over two starved occurrences emitted {len(lines)} lines; the "
        f"per-tick repeat is the 47,148-line flood: {lines}")
    assert sorted(l.split("occurrence ")[1] for l in lines) == sorted(
        f"{r['window_open']} -> {r['window_close']} closed unrun with the operator "
        f"pool held since {r['pause_since']}, and the catch-up for it has not run yet"
        for r in (aut.window_loss_rows(queue=q)[42],
                  aut.window_loss_rows(queue=q)[99])), (
        "the two lines are not one per distinct occurrence: " + repr(lines))


def test_the_catch_up_line_still_names_the_task_the_window_and_the_hold(
        aut, monkeypatch, tmp_path, caplog):
    """Clause 5: the sentence is unchanged, and the grant is still spent by one run.

    The whole point of deduplicating is that the surviving line stays informative, so
    the assertion is against the exact text a reader has been parsing since #2552 — the
    task id and name, then `window_open -> window_close`, then `pause_since`, every one
    of those values read out of the loss row rather than restated here. And the marker
    must not become a second spend: the authorisation is still `last_run`, so the run
    the catch-up causes is the last one it authorises, which is what the last three
    lines re-measure on the same row (`test_the_catch_up_is_spent_by_the_run_it_caught_up`
    pins the same rule at the grant).
    """
    import workers.fleet_watchdog as fw

    q = _held_window_chain(aut, monkeypatch, tmp_path)
    fw._window_losses(q)
    caplog.set_level(logging.INFO, logger="lloyd-autonomy")

    assert [t["id"] for t in aut.get_due_tasks(now=_LOSS_NOW)] == [42]
    lines = _catch_up_lines(caplog)
    assert len(lines) == 1, f"expected the one sentence: {lines}"
    loss = aut.window_loss_rows(queue=q)[42]
    assert lines[0] == (
        f"Task #42 (task42): dispatching outside its window — occurrence "
        f"{loss['window_open']} -> {loss['window_close']} closed unrun with the "
        f"operator pool held since {loss['pause_since']}, and the catch-up for it has "
        "not run yet"), f"the surviving line changed: {lines[0]!r}"
    assert loss["window_open"] == "2026-10-10T05:00:00+00:00" and loss["name"] == "task42"

    # The marker dedups the SENTENCE, never the authorisation: a run stamp newer than
    # the lost occurrence is still the only thing that spends it.
    write_task(aut, 42, depends_on=38, preferred_hours=_WINDOW,
               last_run="2026-10-10T12:05:00+00:00",
               next_run="2026-10-11T05:00:00+00:00")
    monkeypatch.setattr(aut, "_local_hour", lambda: 21)   # 04:30Z at UTC-7
    assert aut.window_catch_up_row(_chain_task(aut, 42), now=_SPEND_NOW) is None, (
        "the marker was read as a spent grant: the catch-up outlived the run it "
        "authorises, which is the second dispatch this row was built to refuse")
    assert [t["id"] for t in aut.get_due_tasks(now=_SPEND_NOW)] == []
    assert len(_catch_up_lines(caplog)) == 1, (
        "the spent grant still talks: the scan above should have emitted nothing at all")


# ── #3596: reaching the turn cap without the declared deliverable is not a success ──

_MAX_TURNS_RESULT = {"type": "result", "stop_reason": "max_turns",
                     "usage": {"input_tokens": 10, "output_tokens": 5},
                     "num_turns": 91}


def _cap_query(tmp_path, artifact, size: int = 0):
    """A turn that hits the cap, optionally writing its deliverable DURING the run.

    The write has to happen inside the stream: `_declared_artifact_evidence` only
    accepts a file whose mtime is at or after the run's start, so an artifact the test
    created beforehand would fail the mtime arm and the node would pass for the wrong
    reason — which is exactly the shape of #42's vacuous `>=` test. `timeout_seconds`
    is widened by the callers so a timeout can never be the thing that records the
    failure here: that branch also writes `failure_kind: task`, and a node that passed
    because of it would be measuring a different rule.
    """
    async def _rq(messages, options):
        if artifact is not None:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text("x" * size, encoding="utf-8")
        yield {"type": "text_delta", "text": "**Step 2e skipped**; sections not landed"}
        yield _MAX_TURNS_RESULT
    return _rq


async def test_max_turns_with_no_declared_artifact_on_disk_is_recorded_failed(
        aut, tmp_path, monkeypatch):
    """Clause 1, the 2026-10-30 shape at the engine.

    `run_39_20261030_080034` reached 91 turns against the task file's `max_turns: 90`,
    landed neither declared section, and was written as `status: success` with
    `failure_count: 0`, `last_run` stamped and the task back to `up_next` — the state in
    which nothing downstream alerts. `stop_reason` was already in the meta and only ever
    SUMMED at the health rollup, never read for the verdict.
    """
    write_task(aut, 1, timeout_seconds=60,
               output_artifact=str(tmp_path / "deliverable.md"))
    monkeypatch.setattr("app.harness.run_query", _cap_query(tmp_path, None))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "task"
    t = read_task(aut, 1)
    assert t["status"] == "up_next"
    assert int(t["failure_count"]) == 1
    assert t.get("last_attempt"), "the attempt has to be recorded or the cooldown is blind"
    assert not t.get("last_run"), (
        "a capped run cannot stamp a completion: `last_run` is what the fleet reads as "
        "\"the deliverable landed\", and #42's rule is that that claim needs evidence")
    runs = list((aut.AUTONOMY_RUNS_DIR / "1").glob("run_*.md"))
    assert len(runs) == 1 and "status: failed" in runs[0].read_text()
    assert "max_turns_without_declared_artifact" in runs[0].read_text()


async def test_max_turns_with_a_stub_declared_artifact_is_recorded_failed(
        aut, tmp_path, monkeypatch):
    """The same rule at the floor: a 68-byte note is not a deliverable.

    The artifact exists and is fresh, so the only thing between this run and a success
    record is `_ARTIFACT_MIN_BYTES` — the same floor the empty-terminal-text path
    applies, one ruler on both sides, so a run cannot earn a success by talking.
    """
    art = tmp_path / "reflection" / "knowledge-write.md"
    write_task(aut, 1, timeout_seconds=60, output_artifact=str(art))
    monkeypatch.setattr("app.harness.run_query", _cap_query(tmp_path, art, size=68))
    result = await aut.run_task(1)

    assert result["success"] is False and result["failure_kind"] == "task"
    assert art.exists(), "the run did write the file; only its size says otherwise"
    t = read_task(aut, 1)
    assert not t.get("last_run") and t.get("last_attempt")


async def test_max_turns_with_a_fresh_declared_artifact_still_succeeds(
        aut, tmp_path, monkeypatch):
    """The cap alone must not fail a run that produced its deliverable.

    A long night that finished the work is a success; only the missing evidence is. If
    this node ever goes red, the guard has become a turn budget and every long nightly
    is a false failure.
    """
    art = tmp_path / "reflection" / "knowledge-write.md"
    write_task(aut, 1, timeout_seconds=60, output_artifact=str(art))
    monkeypatch.setattr("app.harness.run_query",
                        _cap_query(tmp_path, art, size=aut._ARTIFACT_MIN_BYTES + 100))
    result = await aut.run_task(1)

    assert result["success"] is True, result
    t = read_task(aut, 1)
    assert t.get("last_run"), "a capped run that produced its deliverable completed"
    assert int(t["failure_count"] or 0) == 0


async def test_max_turns_on_a_task_declaring_no_artifact_still_succeeds(
        aut, tmp_path, monkeypatch):
    """Tasks with no declared deliverable are untouched — there is nothing to weigh.

    Roughly a quarter of the fleet declares no `output_artifact` at all; failing them on
    the cap alone would turn a `stop_reason` into a verdict with no evidence behind it,
    which is #623's rule about not resting a status on one signal.
    """
    write_task(aut, 1, timeout_seconds=60)
    monkeypatch.setattr("app.harness.run_query", _cap_query(tmp_path, None))
    result = await aut.run_task(1)

    assert result["success"] is True, result
    t = read_task(aut, 1)
    assert t.get("last_run"), "a task with nothing to weigh completed as before"
    assert int(t["failure_count"] or 0) == 0


# ── #3623: a cap-out verdict gets something to weigh besides file size ─────────
#
# `_declared_artifact_evidence` never opens the file: it touches disk through
# `path.stat()` and compares `st_size` and `st_mtime`, and the mtime arm is inert for
# this class by construction — `run_started` is the `now` bound at the top of `run_task`,
# so anything the run itself wrote clears it. #42's producer defeats both arms on
# purpose: its Step 3 writes the handoff skeleton BEFORE the first source read, 905 B
# verbatim at `skills/nightly-reflection-knowledge-analysis/SKILL.md:86-145`, front matter
# `status: in-progress`. So a run capped at turn ~5 arrives at the verdict holding a file
# that satisfies every claim a byte count can make. Measured at filing: in-progress notes
# of 3,515 B and 816 B recorded `status: success`, `failure_count` staying 0 so no
# cooldown and no auto-disable can ever arm, and #2614's consumer
# (`scripts/validate_handoff.py:448`, `if newest["status"] != "failed": return []`)
# short-circuiting before it could look.

MARKER = "status: complete"

# #42's Step-3 skeleton as its skill writes it, trimmed to what these nodes weigh: over
# `_ARTIFACT_MIN_BYTES` (512), placeholder bodies, front matter in-progress.
_INPROGRESS_SKELETON = """---
date: 2026-10-31
generated_at: '2026-10-31T05:07:55+00:00'
status: in-progress
---

# Knowledge Handoff — 2026-10-31

## Person: alan

### Mental model changes
(None yet — this section is a placeholder until a source read fills it.)

### Propagated knowledge
(None yet — no session log has been read by this run.)

### Tool & conversation patterns
(None yet — no session log has been read by this run.)

### Corrections & contradictions
(None yet — no session log has been read by this run.)

### New learnings
(None yet — no session log has been read by this run.)

## Corpus shape trend
(placeholder — the trend is written from the census, which this run has not run.)

## Provenance
Written by task 42 before its first source read, per Step 3 of
skills/nightly-reflection-knowledge-analysis/SKILL.md, so a capped run leaves a reader
with a dated file rather than nothing at all.
"""

# The same note with its sections filled and the flip applied — a finished deliverable.
_COMPLETE_NOTE = _INPROGRESS_SKELETON.replace(
    "status: in-progress", "status: complete").replace(
    "(None yet — no session log has been read by this run.)",
    "- Propagated: an intake-coverage claim is a grep, not a memory.")

# #39's honest partial note. Its skill REQUIRES this word when the budget runs out
# (`skills/nightly-reflection-knowledge-write/SKILL.md:29`), which is why clause 1 names
# it: honest, and still not the declared marker.
_INCOMPLETE_NOTE = _INPROGRESS_SKELETON.replace(
    "status: in-progress", "status: incomplete")


def _cap_stream(artifact, text: str, *, speak: bool = True):
    """A capped run that writes `text` to `artifact` DURING the run.

    The write stays inside the stream for the reason `_cap_query` gives: the mtime arm
    only accepts a file at or after the run's start, so a file the test made beforehand
    would fail that arm and the node would be measuring the clock, not the marker.
    `speak=False` leaves the terminal text empty, which is the other path's shape, and
    `artifact=None` is the "left nothing behind" arm (same shape `_cap_query` takes).
    """
    async def _rq(messages, options):
        if artifact is not None:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(text, encoding="utf-8")
        if speak:
            yield {"type": "text_delta",
                   "text": "**Step 2e skipped**; sections not landed"}
        yield _MAX_TURNS_RESULT
    return _rq


def _cap_task(aut, tmp_path, task_id, *, marker=MARKER):
    """Declare `task_id` with an artifact and (optionally) a marker; return the artifact.

    The note the run writes is NOT declared here: it is the text handed to
    `_cap_stream`, so one caller cannot declare a state and stream another.


    `max_turns: 90` matches the two nightly tasks. `timeout_seconds: 60` is roomy against
    streams that return instantly, so a wall clock can never be what records the failure —
    that branch also writes `failure_kind: task`, and a node passing because of it would
    be measuring a different rule.
    """
    artifact = tmp_path / "artifact" / f"knowledge-handoff-{task_id}.md"
    fm = {"frequency": "hourly", "max_turns": 90, "timeout_seconds": 60,
          "output_artifact": str(artifact)}
    if marker is not None:
        fm["artifact_complete_marker"] = marker
    write_task(aut, task_id, **fm)
    return artifact


def _cap_record(aut, task_id):
    """The one run record this capped run left, as written to disk."""
    runs = list((aut.AUTONOMY_RUNS_DIR / str(task_id)).glob("run_*.md"))
    assert len(runs) == 1, [str(p) for p in runs]
    return runs[0].read_text()


def _cap_fm(aut, task_id):
    """That record's front matter, as any reader parses it.

    Read rather than grepped: the verdict's own field is `status_basis`, and a substring
    test over the whole file is answered by any sibling key that happens to spell the
    same string — which is exactly what `artifact_complete_marker` does here.
    """
    return yaml.safe_load(_cap_record(aut, task_id).split("---\n")[1])


async def test_a_capped_run_whose_artifact_lacks_the_marker_is_a_task_failure(
        aut, tmp_path, monkeypatch):
    """Clause 1: a file of the right size is no longer the whole answer.

    The artifact exists, is over `_ARTIFACT_MIN_BYTES` (512) and was written by this run,
    so #3596's two arms pass and the verdict used to stop there. The task declares that
    completion in its own artifact reads `status: complete`; the note reads
    `status: in-progress`; so this is recorded a task failure — `last_attempt` stamped,
    `last_run` NOT (a failed cap-out must not arm the next run), and a `status_basis` that
    names the marker the verdict hinged on rather than a bare `failed`.
    """
    artifact = _cap_task(aut, tmp_path, 1)
    monkeypatch.setattr("app.harness.run_query", _cap_stream(artifact,
                                                             _INPROGRESS_SKELETON))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "task"
    rec = _cap_record(aut, 1)
    fm = _cap_fm(aut, 1)
    assert fm["status"] == "failed", fm
    assert fm["status_basis"].startswith(aut._MAX_TURNS_MARKER_ABSENT), fm["status_basis"]
    assert MARKER in fm["status_basis"], (
        "the BASIS itself must name the marker the verdict hinged on: the sibling "
        "`artifact_complete_marker:` key spells the same string, so a whole-file match "
        "cannot tell a marker refusal from #3596's byte refusal")
    assert fm["artifact_complete_marker"] == MARKER, fm
    assert fm["artifact_evidence"]["bytes"] == artifact.stat().st_size, fm
    t = read_task(aut, 1)
    assert t["status"] == "up_next"
    assert int(t["failure_count"]) == 1
    assert t.get("last_attempt"), "the cooldown reads last_attempt vs last_run"
    assert not t.get("last_run"), (
        "a capped run cannot stamp a completion: `last_run` is what the fleet reads as "
        "\"the deliverable landed\"")
    # And the body says plainly that the file WAS there — the repair is its contents, not
    # "write a file", which is what a reader of #3596's wording would otherwise go and do.
    assert f"{artifact.stat().st_size} bytes" in rec, rec[-1500:]


async def test_a_note_left_reading_status_incomplete_is_not_the_complete_marker(
        aut, tmp_path, monkeypatch):
    """Clause 1's second half, and the contract call #3623 made before this round.

    `status: incomplete` is #39's required word when the turn budget is running out
    (`skills/nightly-reflection-knowledge-write/SKILL.md:29`). It is still not
    `status: complete`, so the run records failed, `failure_count` increments and the
    cooldown arms on a run that honestly reported partial work — the intended reading of
    "not complete", and the reason the marker is a substring test with no fuzzy margin: a
    task whose partial note contained its own declared marker would have declared the
    wrong marker, and nothing in the code could catch that.
    """
    artifact = _cap_task(aut, tmp_path, 1)
    monkeypatch.setattr("app.harness.run_query", _cap_stream(artifact,
                                                             _INCOMPLETE_NOTE))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "task"
    fm = _cap_fm(aut, 1)
    assert fm["status"] == "failed", fm
    assert fm["status_basis"].startswith(aut._MAX_TURNS_MARKER_ABSENT), fm["status_basis"]
    assert not read_task(aut, 1).get("last_run")
    assert int(read_task(aut, 1)["failure_count"]) == 1, (
        "an honest partial note still arms the cooldown — that is the ruling, not an "
        "oversight")


async def test_a_capped_run_whose_artifact_carries_the_marker_succeeds(
        aut, tmp_path, monkeypatch):
    """Clause 2: the marker gates the cap-out verdict, so it cannot fail a run that
    finished its deliverable and merely ran out of turns.

    One substring separates this note from the one above, and it moves the verdict from
    `failed` to `success` with `last_run` stamped — which is also what keeps #2614's
    validator from being handed a `failed` record for a handoff that is complete.
    """
    artifact = _cap_task(aut, tmp_path, 1)
    monkeypatch.setattr("app.harness.run_query", _cap_stream(artifact,
                                                             _COMPLETE_NOTE))
    result = await aut.run_task(1)

    assert MARKER in artifact.read_text()
    assert result["success"] is not False, result
    rec = _cap_record(aut, 1)
    assert "status: success" in rec, rec
    t = read_task(aut, 1)
    assert t.get("last_run"), "a finished deliverable arms the next run"
    assert int(t["failure_count"]) == 0, t


async def test_a_task_declaring_no_marker_is_still_judged_on_bytes_and_clock(
        aut, tmp_path, monkeypatch):
    """Clause 3: for every task that declares nothing, behaviour is byte-for-byte today's.

    The discriminator is the DECLARATION and nothing else. The same in-progress skeleton
    the node above fails — same size, same stream, marker removed — earns #3596's success
    with `last_run` stamped. Then the two refusals that path already made, restated here
    so the "unchanged" claim is measured on all three of its arms rather than asserted: a
    68-byte stub is failed/task on `max_turns_without_declared_artifact`, and so is no
    file at all. The three pre-existing `test_max_turns_*` nodes above stay green
    untouched.
    """
    artifact = _cap_task(aut, tmp_path, 1, marker=None)
    monkeypatch.setattr("app.harness.run_query", _cap_stream(artifact,
                                                             _INPROGRESS_SKELETON))
    result = await aut.run_task(1)

    assert MARKER not in artifact.read_text(), (
        "positive control: the note does not carry the marker, so a failed verdict here "
        "would mean the marker was consulted without being declared")
    assert artifact.stat().st_size >= aut._ARTIFACT_MIN_BYTES
    assert result["success"] is not False, result
    assert read_task(aut, 1).get("last_run"), "unchanged behaviour includes the stamp"

    stub = _cap_task(aut, tmp_path, 2, marker=None)  # 68-byte note streamed below
    monkeypatch.setattr("app.harness.run_query", _cap_stream(stub, "x" * 68))
    stubbed = await aut.run_task(2)
    assert stubbed["success"] is False and stubbed["failure_kind"] == "task"
    rec2 = _cap_record(aut, 2)
    assert "max_turns_without_declared_artifact" in rec2, rec2
    assert "status: failed" in rec2

    absent = _cap_task(aut, tmp_path, 3, marker=None)
    monkeypatch.setattr("app.harness.run_query", _cap_stream(None, ""))
    nowhere = await aut.run_task(3)
    assert nowhere["success"] is False and nowhere["failure_kind"] == "task"
    assert "max_turns_without_declared_artifact" in _cap_record(aut, 3)
    assert not absent.exists()


def test_the_marker_is_consulted_in_the_cap_out_branch_and_nowhere_else(aut):
    """Clause 4: the scope IS the design, so it is pinned structurally as well as by
    behaviour.

    #3623 rules out a content check inside `_declared_artifact_evidence` explicitly: that
    ruler is shared with the empty-terminal-text path, whose "a qualifying artifact is
    enough" ruling the source records as deliberate (#309 / #277). So the marker must be
    read in exactly one place. Asserted here: the shared helper's signature and its four
    arms, and that it still never opens the file; one definition and one call site for the
    new helper, that site inside the cap-out branch; and the two paths the marker must NOT
    reach, each pinned by a behaviour node —
    `test_an_empty_text_capped_run_with_a_marker_but_no_content_is_still_success` below for
    the shared path, and the `stop`-not-`max_turns` case for the ordinary one.
    """
    src = Path(aut.__file__).read_text(encoding="utf-8")

    assert list(inspect.signature(aut._declared_artifact_evidence).parameters) == [
        "task", "run_started"], "the shared ruler's signature is part of its contract"
    helper = inspect.getsource(aut._declared_artifact_evidence)
    for arm in ('task.get("output_artifact")', "_artifact_candidates", "path.stat()",
                "_ARTIFACT_MIN_BYTES", "st_mtime", "modified < run_started"):
        assert arm in helper, arm
    assert "read_text" not in helper and "artifact_complete_marker" not in helper, (
        "the byte/clock ruler still never opens the file — a content check here is the "
        "change #3623 rules out, because this ruler is shared")

    # The marker is read in ONE function, and that function is reached from ONE place.
    gap_src = inspect.getsource(aut._cap_out_gap)
    assert "artifact_complete_marker" in gap_src, gap_src
    assert src.count("def _cap_out_gap") == 1
    calls = [ln for ln in src.splitlines()
             if "_cap_out_gap(task" in ln and not ln.lstrip().startswith("def ")]
    assert len(calls) == 1, (
        "the marker helper must be consulted from exactly one place: "
        + repr(calls))
    lines = src.splitlines()
    at = next(i for i, ln in enumerate(lines) if "_cap_out_gap(task" in ln
              and not ln.lstrip().startswith("def "))
    window = lines[max(0, at - 8):at + 3]
    assert any('stop_reason == "max_turns"' in ln for ln in window), "".join(window)
    # And the two paths it must NOT reach carry no marker read of their own.
    assert "artifact_complete_marker" not in inspect.getsource(
        aut._record_artifact_success), "the shared empty-text path stays marker-blind"


async def test_an_empty_text_capped_run_with_a_marker_but_no_content_is_still_success(
        aut, tmp_path, monkeypatch):
    """Clause 4's shared-path arm, run rather than read: the marker must not leak into
    the empty-terminal-text branch.

    Same capped stream with nothing said, so `_record_artifact_success` decides — the path
    whose ruling #3623 leaves alone. Its note is the in-progress skeleton and the task
    declares a marker, and the verdict is still today's: `status_basis: artifact`,
    success. The second half pins the other non-cap route: a run that stopped by choice
    (`stop_reason: stop`) with a marker-less note in place is not judged by a marker at
    all. This is the narrow gap the item says it is leaving open on purpose, and a later
    round that wants the marker there has to re-open #309 knowingly.
    """
    artifact = _cap_task(aut, tmp_path, 1)
    monkeypatch.setattr("app.harness.run_query",
                        _cap_stream(artifact, _INPROGRESS_SKELETON, speak=False))
    empty_text = await aut.run_task(1)

    assert empty_text["success"] is not False, empty_text
    assert MARKER not in artifact.read_text()
    fm = _cap_fm(aut, 1)
    assert fm["status"] == "success", fm
    assert fm["status_basis"] == "artifact", fm
    # And none of the keys the cap-out refusal writes appear on this record: if the marker
    # ever reached this path, its evidence keys would show up here, not only in prose.
    assert "artifact_complete_marker" not in fm, fm
    assert "artifact_evidence" not in fm, fm

    # The other non-cap route, on its own task so its record is the only one to read.
    stopped = _cap_task(aut, tmp_path, 2)

    async def _stopped_early(messages, options):
        stopped.parent.mkdir(parents=True, exist_ok=True)
        stopped.write_text(_INPROGRESS_SKELETON, encoding="utf-8")
        yield {"type": "text_delta", "text": "halfway — will continue tomorrow"}
        yield dict(RESULT)
    monkeypatch.setattr("app.harness.run_query", _stopped_early)
    again = await aut.run_task(2)
    assert again["success"] is not False, again
    fm2 = _cap_fm(aut, 2)
    assert fm2["status"] == "success", fm2
    assert not str(fm2.get("status_basis") or "").startswith(
        aut._MAX_TURNS_MARKER_ABSENT), (
        "a run that stopped by choice is not judged by a marker: " + str(fm2))
    assert not fm2.get("artifact_complete_marker"), fm2


def test_the_declared_marker_survives_the_task_reader_and_the_recovery_tuple(
        aut, tmp_path):
    """Clause 5's reader half: a new front-matter key is only worth declaring if the
    scheduler still sees it after the writes a verdict provokes.

    The healthy path returns the whole mapping and `_update_task_field` dumps the whole
    dict, so the round trip is where a key can vanish — `failure_count` is exactly the
    field this verdict moves. The tuple matters on the other path: `_parse_task_file`
    recovers a `_yaml_broken` file by regex over `AUTONOMY_TASK_FIELDS`, and every key
    outside that tuple is lost. Stated with the fix is its honesty: `output_artifact` is
    NOT in the tuple, so on a recovered file the branch still reads "nothing declared" —
    a gap that predates #3623, in this same branch, and not this item's to close.
    """
    from agent_mcp._shared import AUTONOMY_TASK_FIELDS

    assert "artifact_complete_marker" in AUTONOMY_TASK_FIELDS, (
        "a recovered task file must not silently lose what its cap-out verdict weighs")

    artifact = tmp_path / "knowledge-handoff-42.md"
    write_task(aut, 42, frequency="hourly", timeout_seconds=60,
               output_artifact=str(artifact), artifact_complete_marker=MARKER)
    parsed = read_task(aut, 42)
    assert parsed["artifact_complete_marker"] == MARKER, parsed
    assert parsed["output_artifact"] == str(artifact)

    aut._update_task_field(42, failure_count=1)
    aut._update_task_field(42, status="up_next")
    again = read_task(aut, 42)
    assert again["artifact_complete_marker"] == MARKER, (
        f"the key must round-trip the writes this verdict makes: {again}")
    assert int(again["failure_count"]) == 1, again

    # The gap above, pinned so the tuple entry is not read as a closed hole.
    assert "output_artifact" not in AUTONOMY_TASK_FIELDS


def test_the_two_nightly_tasks_declare_their_real_marker_to_the_shipped_verdict(
        tmp_path):
    """Clause 5's live half: what #42 and #39 really declare, read by the shipped reader,
    moved through the shipped verdict. The declarations are on the vault's `main` already
    (`git -C ~/obsidian log --oneline -2 -- autonomy/42-nightly-reflection-knowledge-analysis.md`),
    which is why this node is a code-side pin over the real files rather than a diff in
    this round.

    Both skills flip their note as the LAST action (`SKILL.md:305` for #42, `:29` for
    #39), so `status: complete` is what completion actually looks like in each artifact —
    not a string invented for the test. The nodes above run synthetic tasks against
    synthetic notes; this one takes the real front matter and points it at a note in each
    state. #38's `signals-latest.md` carries only `generated:` and #40's learnings note no
    `status:` at all, which is why neither declares a marker: there is no string there for
    it to name.
    """
    from app.autonomy import _ARTIFACT_MIN_BYTES

    vault = Path.home() / "obsidian" / "autonomy"
    started = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
    for tid, slug in ((42, "nightly-reflection-knowledge-analysis"),
                      (39, "nightly-reflection-knowledge-write")):
        path = vault / f"{tid}-{slug}.md"
        assert path.exists(), path
        parsed = autonomy._parse_task_file(path)
        assert parsed.get("artifact_complete_marker") == MARKER, parsed
        assert str(parsed.get("output_artifact") or ""), parsed

        for name, note, want_gap in (("in-progress", _INPROGRESS_SKELETON, True),
                                     ("incomplete", _INCOMPLETE_NOTE, True),
                                     ("complete", _COMPLETE_NOTE, False)):
            probe = tmp_path / f"{tid}-{name}.md"
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text(note, encoding="utf-8")
            assert probe.stat().st_size >= _ARTIFACT_MIN_BYTES, (
                "the note has to clear the byte arm, or the gap below is #3596's and "
                "this node proves nothing about the marker")
            basis, evidence = autonomy._cap_out_gap(
                {**parsed, "output_artifact": str(probe)}, started)
            if want_gap:
                assert basis and basis.startswith(
                    autonomy._MAX_TURNS_MARKER_ABSENT), (tid, name, basis)
                assert MARKER in basis, (tid, name, basis)
            else:
                assert basis is None, (tid, name, basis)
                assert evidence.get("path") == str(probe), evidence


# ── #4135: a stale bypass must not release a dependent inside its upstream's pass ──
#
# The dispatch pass is the one reader that can see an upstream it is about to start:
# `_dependency_bypassed` refuses to forward past an upstream whose file says
# `in_progress`, but `status: in_progress` is written by `run_task`, which the worker
# pool reaches only after the due list is already built. So within one pass the
# upstream still reads `up_next`, its age reads as dead, and the bound forwards. That
# is what the live store recorded twice: #38 at 2026-11-15T03:58:40.328609Z with #42
# at 03:58:40.510792Z (182 ms apart, #42's whole 683 s run inside #38's 852 s), and
# #38/#42 again on 2026-11-11 471 ms apart.
#
# #1538 ruled that the gate must not carry a PREDICTION about the next tick
# (`_dependency_refusal`'s docstring, pinned by
# `test_both_gate_branches_under_one_pinned_instant`). The nodes below pin the other
# half of that ruling: the pass rule is an OBSERVATION made outside the gate, so
# `_is_dependency_met`'s answers for a merely-stale upstream are byte-for-byte the
# matrix #870 pinned, and the hold is a fact the board and the watchdog can see.

def _same_pass_pair(aut):
    """#1 → #2 with #2's 36 h bound 25 h past and nothing else holding it: the
    upstream `up_next` and 61 h quiet with NO `output_artifact`, the dependent 5 days
    quiet. Five days is deliberate — it clears `_grossly_overdue`'s own bound
    (`_STALL_INTERVAL_MULT` 2.5 × the daily interval = 60 h) so the alarm would report
    #2 as a silent stall if the pass hold did not reach `_is_task_due`.
    """
    write_task(aut, 1, last_run=(PIN - dt.timedelta(hours=61)).isoformat())
    write_task(aut, 2, depends_on=1, stale_bypass_hours=36,
               last_run=(PIN - dt.timedelta(days=5)).isoformat())
    write_task(aut, 912, last_run=(PIN - dt.timedelta(days=5)).isoformat())  # control
    return [read_task(aut, 1), read_task(aut, 2), read_task(aut, 912)]


async def test_a_pass_held_dependent_is_a_hold_on_every_dispatch_surface(
        aut, monkeypatch, tmp_path):
    """Clause 2: the hold is one gate seen from three surfaces, and the watchdog's
    stall alarm is one of them.

    The dependent is 5 days quiet against a 60 h stall bound, so it is exactly the
    shape `_grossly_overdue` exists to shout about — "due, this stale, and NOT in the
    queue means the dispatch path itself is broken". It is not due, because this pass
    is starting its upstream, and the alarm says nothing about it while still shouting
    about #912, the dependency-free control at the same age. `hold_reason` is a
    sentence naming #1, not None: #1739's rule is that a hold with no cause is a hold
    nobody can act on, and `already ran this period` — what the run-record check
    below the pass rule would have said, since #2's own last run succeeded — describes
    the very completed cycle this dependent did not consume.
    """
    from workers.queue import WorkQueue

    _pin(aut, monkeypatch)
    board = _same_pass_pair(aut)
    due = [int(t["id"]) for t in aut.get_due_tasks(now=PIN)]
    held = {int(t["id"]): aut.hold_reason(t, board, now=PIN) for t in board}

    assert 1 in due and 2 not in due and 912 in due, (due, held)
    assert (2 in due) is not (held[2] is not None), (
        f"one gate, two answers: dispatch and the board disagree about #2 "
        f"(due={due}, hold={held[2]!r})")
    assert held[2] == ("waiting on #1 (this dispatch pass is starting #1, which will "
                       "write its output; this dependent dispatches next pass)"), held[2]
    assert held[1] is None and held[912] is None, held

    stalled = [int(i) for i in fw._grossly_overdue(WorkQueue(tmp_path / "stall.db"))]
    assert 2 not in stalled, (
        f"the stall alarm reported a cycle held one pass as a silently skipped one; "
        f"it reports {stalled}")
    assert 912 in stalled, (
        f"the control at the same age is not reported either, so the assertion above "
        f"is vacuous: {stalled}")


async def test_the_pass_rule_leaves_the_pinned_bypass_matrix_and_its_reach_alone(
        aut, monkeypatch, tmp_path):
    """Clause 3: the gate's answers are untouched, and a declared bound is still
    reachable end to end.

    The matrix is the one #870 pinned — never-ran-with-bypass `True` (#6),
    40 h against a 36 h bound `True` (#7), 30 h against the same bound `False` (#8),
    and both no-bypass dependents `False` (#2, #4) — asked of `_is_dependency_met`
    directly at one pinned instant, exactly as
    `test_both_gate_branches_under_one_pinned_instant` asks it. Then the same board
    with each upstream's `next_run` pushed past the instant, which is the state a
    board reaches once the upstream's run for the period is recorded: dispatch returns
    BOTH released dependents, so #4135 costs a pass and not the fail-forward.

    Two refusals are asserted empty beside them, because that is where a re-added
    prediction would show up. A `False` from `_dependency_refusal` for a pair the gate
    RELEASED is impossible by construction (`if _is_dependency_met(...): return ""` is
    its first line), so what is pinned is the string: `upstream owes a run` and
    `due at` must not come back for either the released pair (#7/#3) or the in-window
    pair (#8/#5). #1538 deleted those sentences for good reasons — #42 emitted the
    first and #39 the second, 48 and 54 times across one weekend, while the board
    printed one bare string for three different states.
    """
    _pin(aut, monkeypatch)
    stale = (PIN - dt.timedelta(days=3)).isoformat()
    write_task(aut, 1, last_run="")                                         # never ran
    write_task(aut, 3, last_run=(PIN - dt.timedelta(hours=40)).isoformat())  # stale
    write_task(aut, 5, last_run=(PIN - dt.timedelta(hours=30)).isoformat())  # stale
    write_task(aut, 2, depends_on=1, last_run=stale)                        # no bypass
    write_task(aut=aut, task_id=6, depends_on=1, last_run=stale, stale_bypass_hours=36)
    write_task(aut, 4, depends_on=3, last_run=stale)                        # no bypass
    write_task(aut=aut, task_id=7, depends_on=3, last_run=stale, stale_bypass_hours=36)
    write_task(aut=aut, task_id=8, depends_on=5, last_run=stale, stale_bypass_hours=36)
    board = list(aut.dependency_resolution_set())
    by = {int(t["id"]): t for t in board}
    met = {d: aut._is_dependency_met(by[d], board, now=PIN) for d in (2, 4, 6, 7, 8)}
    assert met == {2: False, 4: False, 6: True, 7: True, 8: False}, met
    # #7 is the pair the bound RELEASED, so the only thing holding it is the pass rule,
    # and `hold_reason` — the one production caller of `_dependency_refusal` with
    # `_explain=True` — must name the pass. #8 is inside its bound, where #1538's own
    # sentence must still win and must not grow a second half: `upstream owes a run`
    # and `due at` are what #42 and #39 emitted 48 and 54 times across one weekend, and
    # `git grep -c "owes a run" -- app/autonomy.py` answers rc=1 against this file at
    # this commit. Asserted on the strings the caller builds, not on
    # `_dependency_refusal`'s return value: a refusal for a pair the gate released is
    # unreachable (`if _is_dependency_met(...): return None` is two lines in), so a test
    # comparing that to `""` would be grading a name and passing on nothing.
    assert aut.hold_reason(by[7], board, now=PIN) == (
        "waiting on #3 (this dispatch pass is starting #3, which will write its "
        "output; this dependent dispatches next pass)"), aut.hold_reason(
        by[7], board, now=PIN)
    in_window = aut.hold_reason(by[8], board, now=PIN)
    assert in_window == ("waiting on #5 (inside its 36 h stale_bypass window: "
                         "#5 ran 30.0 h ago)"), f"#1538's in-window sentence moved: {in_window!r}"
    assert "owes a run" not in in_window and "due at" not in in_window, in_window

    for tid in (1, 3, 5):
        write_task(aut, tid, next_run=(PIN + dt.timedelta(hours=6)).isoformat())
    board = list(aut.dependency_resolution_set())
    due = sorted(int(t["id"]) for t in aut.get_due_tasks(now=PIN))
    assert {6, 7} <= set(due), (
        f"with nothing starting in this pass, a released dependent is still not "
        f"dispatched — #4135 cost the fail-forward, not a pass: {due}")


# ── #4299: the pass hold must also cover an upstream the chain is holding ──────
#
# The witness this section pins is in `~/lloyd-data/workers.db`: on 2026-11-19 #38
# ran 00:19:05.641Z→00:28:32.956Z, #39 ran 00:24:17.781Z→00:34:52.876Z, #42 ran
# 01:41:33.046Z→01:52:21.310Z and #40 ran 01:43:51.501Z→01:58:39.594Z. Declared
# order is 38 → 42 → 39 → 40; executed order was 38, 39, 42, 40. #42 waited for #38
# correctly, and #39 — released by its own 36 h bound past #42 — went anyway and
# wrote this cycle's knowledge 77 min before the handoff #42 produced it.

def _chain_trio(aut, *, status38="in_progress", **dep_fm):
    """38 → 42 → 39, both bounds 25 h past, in the 2026-11-19 state.

    #38 and #42 last ran 61 h ago (past #42's and #39's `stale_bypass_hours: 36`),
    #39 5 days ago — five days clears `_STALL_INTERVAL_MULT` (2.5 × the daily
    interval = 60 h) so a #39 the pass does NOT decline is one the stall alarm must
    report, which is what makes the omission assertion below worth anything. No
    `output_artifact` is declared anywhere, so each release here is the elapsed bound
    alone and the #4088 re-drive stays out of the shape. `status38` picks the arm:
    `in_progress` is the gate holding #42 (the 00:24Z instant), `up_next` is this pass
    starting #38 (the instant one tick before it). `dep_fm` overrides #39.
    """
    h61 = (PIN - dt.timedelta(hours=61)).isoformat()
    d5 = (PIN - dt.timedelta(days=5)).isoformat()
    write_task(aut, 38, status=status38, last_run=h61)
    write_task(aut, 42, depends_on=38, stale_bypass_hours=36, last_run=h61)
    write_task(aut, 39, depends_on=42, stale_bypass_hours=36, last_run=d5, **dep_fm)
    return [read_task(aut, 38), read_task(aut, 42), read_task(aut, 39)]


def test_a_chain_held_dependent_holds_on_the_board_and_quiets_the_stall_alarm(
        aut, monkeypatch, tmp_path):
    """Clause 3: the new hold is one gate seen from dispatch, the board and the alarm.

    `hold_reason` names #42 — the upstream it is actually waiting on — and names #38 as
    the run that is holding #42, because #1739's ruling is that a hold pointing at
    nothing is worth nothing and the actionable thing two hops up is the in-flight run.
    It does NOT reuse #4135's sentence: that claims "this dispatch pass is starting
    #42", and #42 was not starting on 2026-11-19, it was sitting on
    `waiting on #38 (stale_bypass 36 h passed; #38 is in_progress)`. #42's own string is
    asserted unchanged in the same instant, since this rule is the last answer
    `hold_reason` gives and must not overwrite a description the gate owns.

    `_grossly_overdue` then says nothing about #39 while still reporting #913, the
    dependency-free control at the same 5-day age: the arm lives inside `_is_task_due`,
    which the alarm consults first, so a pass-declined dependent cannot read as a
    silently skipped cycle — the same free property #4135's clause pinned one hop lower.
    """
    from workers.queue import WorkQueue

    _pin(aut, monkeypatch)
    board = _chain_trio(aut, status38="in_progress")
    write_task(aut, 913, last_run=(PIN - dt.timedelta(days=5)).isoformat())
    board.append(read_task(aut, 913))
    t38, t42, t39, t913 = board

    due = [int(t["id"]) for t in aut.get_due_tasks(now=PIN)]
    assert aut._is_task_due(t39, board, now=PIN) is False
    assert (39 in due) is (aut.hold_reason(t39, board, now=PIN) is None), (
        "one gate, two answers: dispatch and the board disagree about #39")
    assert aut.hold_reason(t39, board, now=PIN) == (
        "waiting on #42 (#42 is itself held this pass by its upstream #38; this "
        "dependent dispatches once the chain catches up)")
    assert aut.hold_reason(t42, board, now=PIN) == (
        "waiting on #38 (stale_bypass 36 h passed; #38 is in_progress)"), (
        "#42's gate-owned hold string moved")
    assert aut.hold_reason(t38, board, now=PIN) == "in_progress", (
        "the chain head's own description changed too, so the new sentence is being "
        f"printed for tasks the rule never considered: {aut.hold_reason(t38, board, now=PIN)!r}")
    assert aut.hold_reason(t913, board, now=PIN) is None

    stalled = [int(i) for i in fw._grossly_overdue(WorkQueue(tmp_path / "stall.db"))]
    assert 39 not in stalled, (
        f"the stall alarm reported a chain-held pass as a silently skipped cycle; it "
        f"reports {stalled}")
    assert 42 not in stalled, stalled
    assert 913 in stalled, (
        f"the control at the same age is not reported either, so the assertion above "
        f"is vacuous: {stalled}")


def test_the_chain_hold_never_fires_on_an_upstream_blocked_by_not_the_chain(
        aut, monkeypatch):
    """Clause 4: the arm keys to WHICH block the upstream is under, not to `not due`.

    The tempting one-liner at that position is `not _is_task_due(upstream)`, and it is
    #1551/#814's fail-forever wearing this item's clothes: it would also hold a
    dependent whose upstream is outside its `preferred_hours` window, serving a retry
    cooldown, sitting on a recorded success for this period, or `paused` — four states
    in which no run is coming and the chain's own declared bound is the whole point of
    dispatching. Each arm below therefore puts #38 `in_progress` (so a chain really is
    in flight) and blocks #42 by one of those four causes, then requires #39 to
    dispatch anyway. `42 not in due` in every arm is what keeps the assertion honest:
    the upstream genuinely is not due, so a widened rule would have held #39 here.
    """
    _pin(aut, monkeypatch)

    def held_or_not(label, **dep_fm):
        board = _chain_trio(aut, status38="in_progress")
        if "window" in label:
            monkeypatch.setattr(aut, "_local_hour", lambda: 13)
            write_task(aut, 42, depends_on=38, stale_bypass_hours=36,
                       preferred_hours=[4],
                       last_run=(PIN - dt.timedelta(hours=61)).isoformat())
        elif "cooldown" in label:
            write_task(aut, 42, depends_on=38, stale_bypass_hours=36,
                       failure_count=2,
                       last_attempt=(PIN - dt.timedelta(minutes=1)).isoformat(),
                       last_run=(PIN - dt.timedelta(hours=61)).isoformat())
        elif "record" in label:
            _record(aut, 42, "run_42_chainarm", status="success",
                    completed_at=(PIN - dt.timedelta(hours=1)).isoformat())
        elif "paused" in label:
            write_task(aut, 42, depends_on=38, stale_bypass_hours=36, status="paused",
                       last_run=(PIN - dt.timedelta(hours=61)).isoformat())
        board = [read_task(aut, i) for i in (38, 42, 39)]
        due = [int(t["id"]) for t in aut.get_due_tasks(now=PIN)]
        hold = aut.hold_reason(board[2], board, now=PIN)
        assert 39 in due, f"{label}: #39 was held although #42's block is not the chain"
        assert hold is None, f"{label}: {hold!r}"
        assert 42 not in due, (
            f"{label}: #42 is due too, so this arm proves nothing about the block's "
            f"cause: {due}")

    held_or_not("window")
    held_or_not("cooldown")
    held_or_not("record")
    held_or_not("paused")


def test_the_never_ran_and_freshness_releases_keep_their_own_two_shapes(
        aut, monkeypatch):
    """Clause 4's other half: the two exclusions #814 and the freshness rule already
    owned are untouched by the new arm, in the two shapes where they decide the pass.

    (a) #38 has NEVER run, so #42 forwards on the immediate branch and #39 is held —
    but by #4135's direct rule, because #42 is being started this pass, and the string
    says so. `upstream_starting_now`'s never-ran preamble answers False for the 38 → 42
    edge (#870's `assert met[6] is True` is the fail-forward this protects), and the new
    arm sits AFTER that answer rather than around it, so a renamed or brand-new chain
    still gets its first cycle.
    (b) #42 ran 2 h ago, so #39 is released on REAL input by the freshness rule, the
    bypass is never consulted, and nothing holds it: `get_due_tasks` returns #39 with
    `hold_reason` None. This is the healthy chain one cycle behind, and holding it is
    what #1538 was filed about.
    """
    _pin(aut, monkeypatch)
    _chain_trio(aut, status38="up_next")
    write_task(aut, 38, status="up_next", last_run="")
    board = [read_task(aut, i) for i in (38, 42, 39)]
    due = sorted(int(t["id"]) for t in aut.get_due_tasks(now=PIN))
    assert 42 in due, (
        "a never-run upstream now holds its bypassing dependent, which is the "
        f"fail-forward #870 pins by name: {due}")
    assert 39 not in due, due
    assert aut.hold_reason(board[2], board, now=PIN) == (
        "waiting on #42 (this dispatch pass is starting #42, which will write its "
        "output; this dependent dispatches next pass)"), (
        "the never-ran release grew #4299's sentence instead of keeping #4135's")

    _chain_trio(aut, status38="up_next")
    fresh = (PIN - dt.timedelta(hours=2)).isoformat()
    write_task(aut, 42, depends_on=38, stale_bypass_hours=36, last_run=fresh)
    board = [read_task(aut, i) for i in (38, 42, 39)]
    due = sorted(int(t["id"]) for t in aut.get_due_tasks(now=PIN))
    assert 39 in due, (
        f"the healthy chain one cycle behind was held: {due}")
    assert 42 not in due, due
    assert aut.hold_reason(board[2], board, now=PIN) is None


# ── #4078: a depends_on edge is a history predicate, stated in the gate's doc ──
#
# `architecture/autonomy.md` § "Dependencies, and failing forward" said what an
# edge refuses and how the bound releases it, and nowhere whether an edge is
# satisfied by history or by this cycle's claim order — so a pair of links claimed
# milliseconds apart read as a race to every owed-check that looked. The ruling is
# pinned by its markers; the extraction is shown to find none of them once the
# ruling paragraph is cut from a copy of the section.
_DEPS_HEADING = "### Dependencies, and failing forward"
_HISTORY_RULING_MARKERS = (
    # clause 1: what satisfies an edge, what never does, and the two deciders
    "last recorded success",
    "newer than the dependent's own `last_run`",
    "never by the order in which the queue's rows were claimed",
    "both deciders, `_dependency_refusal` and `_window_dependency_fresh`",
    # clause 2: the healthy chain, a re-checkable witness, enqueue-only gate
    "enqueued seconds apart in one sweep is the healthy chain",
    "2026-11-10T11:00:11",
    "`workers.db`",
    "consulted at enqueue only",
    "a row already claimed is not re-held",
    # clause 3: no dependency-aware claim order; the two blind orders by symbol
    "dependency-aware claim order is ruled out",
    "`_priority_key`",
    "`ORDER BY … priority ASC, enqueued_at ASC`",
    "only intra-cycle sequencing a chain gets is ordered `preferred_hours`",
)


def _deps_section(text: str) -> str:
    start = text.index(_DEPS_HEADING)
    nxt = re.search(r"^#{2,3} ", text[start + len(_DEPS_HEADING):], re.M)
    end = start + len(_DEPS_HEADING) + (nxt.start() if nxt else len(text))
    return text[start:end]


def _history_ruling_markers(section: str) -> list[str]:
    flat = " ".join(section.split())
    return [m for m in _HISTORY_RULING_MARKERS if m in flat]


def test_the_dependencies_section_states_an_edge_is_a_history_predicate():
    doc = (Path(__file__).resolve().parent.parent / "architecture" / "autonomy.md")
    section = _deps_section(doc.read_text(encoding="utf-8"))
    found = _history_ruling_markers(section)
    missing = [m for m in _HISTORY_RULING_MARKERS if m not in found]
    assert not missing, (
        f"§ Dependencies, and failing forward no longer states the #4078 ruling; "
        f"missing: {missing}")
    # The symbols the ruling cites must still be the code's.
    for name in ("_dependency_refusal", "_window_dependency_fresh", "_priority_key",
                 "_is_dependency_met", "get_due_tasks", "_is_task_due"):
        assert callable(getattr(autonomy, name, None)), f"autonomy.{name} is gone"
    import workers.queue as wq
    claim_src = inspect.getsource(wq.WorkQueue.claim_next)
    assert "priority ASC, " in claim_src and "enqueued_at ASC" in claim_src, (
        "claim_next's ORDER BY changed; re-read the ruling's claim-order sentence")
    # Negative control: the same extraction over the section with the ruling
    # paragraph cut finds none of the markers.
    cut = re.sub(r"\*\*An edge is a history predicate.*?(?:\n\n|\Z)", "", section,
                 flags=re.S)
    assert cut != section, "the ruling paragraph was not found to cut"
    assert _history_ruling_markers(cut) == [], _history_ruling_markers(cut)


# ── #5265: a vault land in flight holds the task file it owns ────────────────
#
# The scheduler parses task files off the vault WORKING TREE, so a `status:` edit
# dispatches on the next 60 s tick the instant it is written — before the
# `automod_vault_land` review has graded it, and even when that review lands
# `kind: unsound, blocking: true`. Measured on 2026-12-16: an autocode land wrote
# `status: draft` -> `up_next` into `autonomy/116-constraint-conflict-visibility-
# arms.md` at 02:20:47Z, the queue claimed row 34987 at 02:20:48.857582Z — 1.9 s
# later, 1.9 s into a land window that stayed open until the `vault_review` row at
# 02:30:23Z — and the 50-minute run took the shared engine for its whole length.
# Nothing undid it: the review refused the land 9 min 35 s AFTER the dispatch.
#
# The hold these tests pin is at the due-scan: a task file named by a LIVE vault
# land marker does not dispatch, and `hold_reason` says why. Two limits the pins
# keep honest, both stated on the item: the hold covers the measured case (a
# dispatch inside the land() window) and not the general one — a file armed by
# `vault_write` before `land()` opens its marker, or left dirty `up_next` after a
# refusal, has no marker and still dispatches (clause 4 pins exactly that
# dispatching, because holding a dirty field is NOT the ask); and liveness, not
# file existence, bounds the hold, because `clear_vault_land_marker` runs only in
# the land's own `finally` — 5 of 5 markers on disk when #5202 was triaged were
# dead, and an existence-keyed hold would park those tasks forever.


def _land_marker_dir(tmp_path, monkeypatch):
    """Isolate the vault-land marker dir, and return the module that reads it.

    The scheduler reaches liveness through `scripts.automod.state.
    live_vault_land_markers` and nothing else — the same rule the land's retry
    refusal (`vault_land_in_progress`) and `scripts/util/vault-commit.sh`'s sweep
    (#5202) apply, so one marker cannot read live to the dispatch hold and dead
    to the sweep. Isolating is one rebinding: `_vault_land_dir()` resolves
    `S.VAULT_LAND_DIR` at call time, which is how tests/test_automod_review.py
    isolates the same dir."""
    from scripts.automod import state as S
    monkeypatch.setattr(S, "VAULT_LAND_DIR", tmp_path / "vault_lands")
    return S


def _live_pid_gone():
    """A pid that was alive and is now definitively gone (reaped, not a zombie)."""
    import subprocess
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    return dead.pid


def test_a_live_vault_land_marker_holds_its_task_file_from_dispatch(aut, monkeypatch,
                                                                    tmp_path):
    """Clause 1 — the dispatch side of the 2026-12-16 incident.

    Task #1 is `up_next` on disk (the working tree, which is exactly what the
    due-scan parses); a live marker names `autonomy/1-task1.md`, the state
    `land()` is in while its review has not returned. `get_due_tasks` must not
    return it while that marker is live, and must return it once the marker is
    gone — the release is as immediate as the hold, or the fix is a new way to
    park a task."""
    S = _land_marker_dir(tmp_path, monkeypatch)
    write_task(aut, 1)
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [1], (
        "fixture bug: an unheld up_next task must be due, or the hold below "
        "asserts nothing about what it removed")

    S.write_vault_land_marker(item_id=5263, paths=["autonomy/1-task1.md"])
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [], (
        "a land in flight owns this file and its review has not run — the tick "
        "that raced it is the incident (queue row 34987, 1.9 s after the land)")

    (S._vault_land_dir() / "item-5263.json").unlink()
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [1], (
        "the land finished; the next tick must dispatch again")


def test_a_vault_land_marker_that_is_not_live_does_not_hold_the_task(aut, monkeypatch,
                                                                     tmp_path):
    """Clause 2 — liveness, not existence, bounds the hold (#1551's question).

    Two dead-marker shapes, both real on disk today: the pid is gone (a land
    whose process died leaves its marker — `clear_vault_land_marker` runs only
    in the land's own `finally`, and 5 of 5 markers at #5202's triage were dead,
    the oldest ~15 days), and the pid exists but STARTED AFTER the marker's
    stamp (pid reuse — the recycled number must not park a task forever).
    Neither may hold, so `get_due_tasks` returns the task in every arm."""
    import time
    S = _land_marker_dir(tmp_path, monkeypatch)
    write_task(aut, 1)

    S.write_vault_land_marker(item_id=47, paths=["autonomy/1-task1.md"],
                              pid=_live_pid_gone())
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [1], (
        "a dead land's leftover marker parked a task forever — the hold is "
        "keyed on liveness, not on the file existing")

    recycled = S.vault_land_marker_path(item_id=47)
    recycled.parent.mkdir(parents=True, exist_ok=True)
    # The reuse shape: the marker claims a land that started an hour ago, and
    # this pid — alive, but begun seconds ago when the test session booted —
    # "owns" it. Started-after-the-stamp, so not live, by exactly the slack the
    # shared rule allows (`MARKER_START_SLACK_S` = 5 s).
    recycled.write_text(json.dumps(
        {"pid": os.getpid(), "started_at": time.time() - 3600.0,
         "started_iso": "1970-01-01T00:00:00Z", "item_id": 47,
         "session_id": "", "paths": ["autonomy/1-task1.md"]}), encoding="utf-8")
    assert S.live_vault_land_markers() == [], (
        "fixture bug: this stamp must read not-live through the shared rule, or "
        "the assertion below proves nothing about the recycled-pid arm")
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [1], (
        "a recycled pid owns the file forever under an existence-or-alive rule; "
        "the start-time comparison is what bounds it")


def test_a_land_held_task_says_so_in_hold_reason(aut, monkeypatch, tmp_path):
    """Clause 3 — the board's `hold` field explains the skipped tick.

    The same string answers both surfaces (#870's one definition of due-ness);
    `app/routers/autonomy.py` feeds it to Mission Control's `blocked` field and
    `workers/fleet_watchdog.py` to its `hold` column. It has to NAME the land —
    item or session and pid — because a bare "held" over a file whose land
    finished an hour ago is the unattributed stall this file's alarms exist to
    kill (#1739)."""
    S = _land_marker_dir(tmp_path, monkeypatch)
    path = write_task(aut, 1)

    S.write_vault_land_marker(item_id=5263, paths=["autonomy/1-task1.md"])
    task = aut._parse_task_file(path)
    reason = aut.hold_reason(task, [task])
    assert reason, (
        "the dispatch was skipped but the board says nothing holds it — an "
        "unexplained skipped tick is the #1739 failure this string exists for")
    assert "vault land" in reason and "item 5263" in reason, (
        f"hold_reason must name the in-flight land, said {reason!r}")

    (S._vault_land_dir() / "item-5263.json").unlink()
    assert aut.hold_reason(aut._parse_task_file(path),
                           [aut._parse_task_file(path)]) is None, (
        "the land is gone and the field still claims one is in flight")


def test_the_marker_s_vault_relative_spelling_is_the_one_the_scheduler_matches(
        aut, monkeypatch, tmp_path):
    """The seam the two path spellings meet at, on the branch production takes.

    A land marker records vault-relative paths (`write_vault_land_marker` is handed
    `autonomy/116-...md`, not `/home/alansrobotlab/obsidian/autonomy/116-...md`),
    while the scheduler holds an absolute `_path` — the item names this as one of the
    two places the mechanism can silently no-op. The four tests above run under the
    `aut` fixture, whose `AUTONOMY_DIR` is a tmp dir OUTSIDE any vault, so they can
    only reach the fallback spelling; production takes the other branch, where
    `AUTONOMY_DIR = vault_root() / "autonomy"` resolves INSIDE the vault and the
    relative path comes from `relative_to`. A fallback that matched while the real
    branch did not would pass this whole group and hold nothing on the next real
    autonomy land — the only traffic the fix exists for (48 of the 171 ledger rows'
    path entries name an `autonomy/` file). So: a vault, a task file inside it, a
    marker in the land's own spelling, and no tmp path in the match."""
    S = _land_marker_dir(tmp_path, monkeypatch)
    vault = tmp_path / "vault"
    (vault / "autonomy").mkdir(parents=True)
    monkeypatch.setattr(aut, "vault_root", lambda: vault)
    monkeypatch.setattr(aut, "AUTONOMY_DIR", vault / "autonomy")
    path = write_task(aut, 116)

    # The land's spelling, the shape `land()` hands the marker.
    S.write_vault_land_marker(item_id=5263, paths=["autonomy/116-task116.md"])
    held = aut._parse_task_file(path)
    assert str(held["id"]) == "116", held
    assert aut._task_vault_relpath(held) == "autonomy/116-task116.md", (
        "the scheduler is not producing the marker's spelling from a real vault path, "
        "so the hold would match nothing in production")
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [], (
        "a land owning this file by its vault-relative path did not hold it")


def test_a_working_tree_status_edit_no_land_owns_still_dispatches(aut, monkeypatch,
                                                                  tmp_path):
    """Clause 4 — no committed-state read sneaks in with the hold.

    Humans and the board edit the working tree too, so the fix must not become
    "only dispatch what git has": the marker list is read but never consulted
    for a committedness verdict. This is also the residual the item states out
    loud — the refused round's `status: up_next` edit sat uncommitted on
    `autonomy/116-...md` with every marker gone, and a liveness-keyed hold
    cannot see it. That gap gets its own ruling, not a silent widening here."""
    _land_marker_dir(tmp_path, monkeypatch)
    path = write_task(aut, 1, status="draft")
    # A plain working-tree edit, the kind every human and board write makes:
    # bytes change, nothing is committed, and no land exists.
    path.write_text(path.read_text(encoding="utf-8").replace(
        "status: draft", "status: up_next"), encoding="utf-8")
    assert [int(t["id"]) for t in aut.get_due_tasks()] == [1], (
        "a dirty working-tree edit no land owns must dispatch — the hold is "
        "keyed on live land markers, and a committed-state read is the ask's "
        "explicit NOT")


async def test_block_signal_no_work_preserves_success_counters(aut, monkeypatch):
    """A no-work block run uses infra semantics, not the success reset (#5416)."""
    block = '{"status":"blocked","reason":"safety interrupt"}'
    previous_last_run = _iso(hours=2)
    write_task(aut, 1, failure_count=2, last_run=previous_last_run,
               last_attempt=_iso(hours=1), infra_failure_count=1)

    monkeypatch.setattr("app.harness.run_query", fake_run_query([
        {"type": "text_delta", "text": block},
        {"type": "assistant_message", "text": block, "tool_calls": [],
         "iteration": 1, "finish_reason": "stop"},
        dict(RESULT),
    ]))
    result = await aut.run_task(1)

    assert result["success"] is False
    assert result["failure_kind"] == "infra"
    task = read_task(aut, 1)
    assert int(task["failure_count"]) == 2
    assert task["last_run"] == previous_last_run
    assert int(task["infra_failure_count"]) == 2
