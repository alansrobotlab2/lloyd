"""#1682 — the fleet watchdog is driven by the scheduler loop, not by a source tick.

The three stall alarms and the unparseable-task-file scan used to sit on the body of
`workers/sources/scheduled_task.py:enqueue_if_due`, which the pool reaches only for a
source whose config says `enabled: true`. One dispatch-side switch therefore decided
whether the fleet was watched at all, and switching it off produced no alert about the
disarmament. These tests drive the two halves from the seats they now have: the alarms
from `WorkerPool._scheduler_loop` (or `fleet_watchdog.tick` directly), and dispatch
from `scheduled_task.enqueue_if_due` — and pin that each half keeps doing its own job
while the other is switched off, held, or down.

What this file does NOT touch is the outage alarm's own threshold: `_note_vllm_outage`
and `_VLLM_DOWN_ALERT_SECONDS` stayed in the source, and #1683 owns them.
"""
from __future__ import annotations

import ast
import asyncio
import datetime as dt
import inspect
import json
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import workers.fleet_watchdog as fw                     # noqa: E402
import workers.queue as queue_mod                       # noqa: E402
import workers.sources as sources                       # noqa: E402
import workers.sources.scheduled_task as st             # noqa: E402
from app import autonomy                                # noqa: E402
from workers.pool import WorkerPool                     # noqa: E402
from workers.queue import MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, WorkQueue  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_live_engine_build(monkeypatch):
    """Keep watchdog contract tests off the live engine-drift detector.

    A fresh queue has no recorded build, so `tick()` can run the real engine probe and
    post its current DRIFT into an assertion about a different alarm. This file tests
    the watchdog's queue, watermark and alarm behaviour; the engine arm is exercised
    directly in `tests/test_engine_build_drift.py`. Stand it down here, as
    `tests/test_workers_pool.py::_starving_alerts` already does for the same reason.
    """
    async def _no_live_engine_build(*_args, **_kwargs):
        return None

    monkeypatch.setattr(fw, "_check_engine_build", _no_live_engine_build)


@pytest.fixture(autouse=True)
def _both_states_restored():
    """Restore the CONTENTS of both module-global state dicts around every test.

    The surveillance streaks moved to `fleet_watchdog._state` and the outage
    accounting stayed in `scheduled_task._state`, so a test here mutates both and
    `monkeypatch` cannot undo a mutation inside a dict a pre-existing binding
    points at. Without this, a tick that seeds a stall streak leaves it set for
    whichever test runs next, and "did this alarm confirm across ticks?" becomes
    a function of test order rather than of the state the test asked for. Same
    contract `tests/test_autonomy_scheduler.py` holds for its file (#939, #1682).
    """
    saved = {"fw": {k: (set(v) if isinstance(v, set) else v)
                    for k, v in fw._state.items()},
             "st": {k: (set(v) if isinstance(v, set) else v)
                    for k, v in st._state.items()}}
    yield
    # Read back through the module attribute, as `tests/test_autonomy_scheduler.py`
    # does: a test that swapped a dict in with `monkeypatch` has the module's own
    # object back by the time this runs, and that object is the one whose contents
    # have to go back.
    fw._state.clear()
    fw._state.update(saved["fw"])
    st._state.clear()
    st._state.update(saved["st"])


@pytest.fixture
def board(tmp_path, monkeypatch):
    """An isolated autonomy task dir with a resolvable skill: a board to point at.

    Empty by default. `_starving_alerts` in `tests/test_workers_pool.py` established
    why that matters: with no task files, neither stall alarm has anything to name,
    so an alert observed here can only be the clause under test.
    """
    d = tmp_path / "autonomy"
    d.mkdir()
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", d)
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    skill = tmp_path / "SKILL.md"
    skill.write_text("# test skill\nDo the thing.\n")
    monkeypatch.setattr(autonomy, "_SKILL_FOR_TESTS", str(skill), raising=False)
    return d


def write_task(board, task_id, **fm):
    """One task file, shaped exactly as `app.autonomy` writes them."""
    base = {"id": task_id, "name": f"task{task_id}", "type": "autonomy",
            "status": "up_next", "frequency": "daily", "priority": "medium",
            "skill_name": str(board.parent / "SKILL.md"), "timeout_seconds": 2,
            "max_retries": 3, "failure_count": 0}
    base.update(fm)
    base = {k: v for k, v in base.items() if v is not None}
    (board / f"{task_id}-task{task_id}.md").write_text(
        f"---\n{yaml.dump(base)}---\n\nbody\n\n## Activity Log\n")


def write_task_at(board, filename, **fm):
    """One task file at an EXPLICIT filename, so its `id:` may disagree with it.

    `write_task` derives the filename from the id, which is the healthy board; the
    shape #3840 is about is the other one. On 2026-11-02 and 2026-11-03 the daily
    note's stall alarm printed `#104 (scheduled-ceiling flip-gate daily record …)`
    while `~/obsidian/autonomy/104-artcraft-repo-sync.md` was the file declaring
    `name: ArtCraft Repo Sync` — the flip-gate file, renamed to 107, had carried a
    hand-stamped `id: 104` (#3730). Naming the file and the id separately is the only
    way a fixture reproduces that pair.
    """
    base = {"type": "autonomy", "status": "up_next", "frequency": "daily",
            "priority": "medium", "skill_name": str(board.parent / "SKILL.md"),
            "timeout_seconds": 2, "max_retries": 3, "failure_count": 0}
    base.update(fm)
    base = {k: v for k, v in base.items() if v is not None}
    (board / filename).write_text(
        f"---\n{yaml.dump(base)}---\n\nbody\n\n## Activity Log\n")


def _ago(**delta) -> str:
    return (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(**delta)).isoformat()


def _aged_queued_row(db_path, *, minutes: int):
    """A `scheduled-task` queue row `minutes` old, with a payload that names no task.

    Raw SQL because the age IS the fixture: `WorkQueue.enqueue` stamps `enqueued_at`
    from the wall clock. `payload=None` on purpose — `_queue_starving` skips any row
    whose payload carries a `task_id`, so a row built like a real dispatch enqueue
    would be invisible to the detector this file's clause-5 test depends on.
    """
    q = WorkQueue(db_path)
    row_id = q.enqueue(source="scheduled-task", kind="heartbeat", payload=None)
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?",
                     (_ago(minutes=minutes), row_id))
        conn.commit()
    return q.db_path


def _pacing_constants_unchanged():
    """The five numbers that ARE the pacing, at their pre-move values.

    Every pacing loop in this file counts in units of these constants, which is right
    for "does the alarm pace itself this way" and useless for "did the move change the
    pace": a tick count read from the constant follows a constant that was edited. So
    each loop starts here, with the values `scheduled_task.py` carried into the split
    (#1682 changes no alarm's pacing): two 5-tick streaks, a 6 h and a 24 h cooldown,
    a 30 min scan. These are the numbers `architecture/workers-jobs.md` and the alert
    messages quote, not numbers this file invented.
    """
    assert (fw._STALL_ALARM_TICKS, fw._STALL_NEXTRUN_TICKS) == (5, 5)
    assert (fw._STALL_ALERT_INTERVAL_SECONDS,
            fw._STALL_NEXTRUN_ALERT_INTERVAL_SECONDS) == (6 * 3600, 24 * 3600)
    assert fw._UNPARSEABLE_SCAN_SECONDS == 30 * 60


def _watch_alerts(monkeypatch) -> list[str]:
    """Capture every alert the watchdog posts, replacing the Discord hop."""
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    monkeypatch.setattr(fw, "_alert", _capture)
    return alerts


def _watch_detectors(monkeypatch) -> dict:
    """Count the three detectors and the scan by WRAPPING the real ones.

    Wrapping rather than replacing is the point: the call count is the assertion
    and the returned verdict stays the real one, so a green here cannot come from
    a stub that reported a stall the fleet does not have.
    """
    calls = {"scan": 0, "grossly": 0, "nextrun": 0}
    real_scan, real_grossly, real_nextrun = (
        fw._unparseable_task_files, fw._grossly_overdue, fw._next_run_stalled)

    def _scan():
        calls["scan"] += 1
        return real_scan()

    def _grossly(queue):
        calls["grossly"] += 1
        return real_grossly(queue)

    def _nextrun(queue):
        calls["nextrun"] += 1
        return real_nextrun(queue)

    monkeypatch.setattr(fw, "_unparseable_task_files", _scan)
    monkeypatch.setattr(fw, "_grossly_overdue", _grossly)
    monkeypatch.setattr(fw, "_next_run_stalled", _nextrun)
    return calls


def _streak_at_alerting_threshold(monkeypatch, **over):
    """Seed both streaks and clear both cooldowns, without touching other keys.

    Seeded AT the threshold, not below it, so an `alerts == []` or a single-tick
    alert assertion has a firing condition inside one tick: at 0 the counter needs
    five ticks and the assertion could not fail at all.
    """
    fresh = {**fw._state,
             "unparseable_scan_at": None,
             "stall_streak": fw._STALL_ALARM_TICKS, "stall_alerted_at": None,
             "nextrun_streak": 0, "nextrun_alerted_at": None}
    fresh.update(over)
    monkeypatch.setattr(fw, "_state", fresh)


class _NoEnabledKeyConfig(dict):
    """A source config block that refuses to be asked whether it is enabled.

    The negative half of clause 5, made unfalsifiable-proof: `fleet_watchdog` may
    read `max_duration_seconds` out of the block it is handed, and if it asks the
    one question this extraction exists to stop asking, the read raises through
    `tick()` instead of being quietly tolerated.
    """

    def _refuse(self, key):
        if key == "enabled":
            raise AssertionError(
                "the fleet watchdog read the `scheduled-task` source's `enabled` "
                "flag, which is the disarmament path #1682 exists to remove")
        raise KeyError(key)

    def get(self, key, default=None):
        if key == "enabled":
            self._refuse(key)
        return super().get(key, default)

    def __getitem__(self, key):
        try:
            return super().__getitem__(key)
        except KeyError:
            self._refuse(key)


# ── clause 1: the alarms run from the loop, source enabled or not ────────────


async def test_the_scheduler_loop_watches_the_fleet_with_the_source_disabled(
        board, monkeypatch, tmp_path):
    """Clause 1, across the real seam: a started pool, `enabled: false`, one alert.

    `WorkerPool.start()` runs its own scheduler loop, and the pass under that loop
    skips a disabled source before it reads any stamp or calls any `enqueue_if_due`
    (`workers/pool.py`, `if not src_cfg.get("enabled", False): continue`). So the
    alert below can only have come from the seat #1682 gave the alarms: the loop's
    own `_watch_fleet`. Pre-fix this is silent forever — the disabled source never
    reached the tick that carried the alarms, and nothing reported the silence.

    The sibling seats (`_maybe_sweep_poisoned`, `_probe_services`,
    `_watch_dispatch`) are stubbed because each has its own tests and
    `_probe_services` would probe live service ports from a unit test;
    `_watch_fleet` — the seat under test — is left real, as is `tick`, the
    detectors and the queue.
    """
    write_task(board, 701, frequency="daily",
               last_run=_ago(days=5), next_run=_ago(days=5))
    q = WorkQueue(tmp_path / "loop.db")

    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {"scheduled-task": st},
                        raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {
        "scheduled-task": {"enabled": False, "interval_seconds": 0,
                           "max_duration_seconds": 1800}}, raising=False)
    calls = _watch_detectors(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    alerts = _watch_alerts(monkeypatch)

    async def _noop(*_a, **_k):
        return None

    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    monkeypatch.setattr(pool, "_maybe_sweep_poisoned", _noop)
    monkeypatch.setattr(pool, "_probe_services", _noop)
    monkeypatch.setattr(pool, "_watch_dispatch", _noop)
    await pool.start()
    try:
        for _ in range(300):
            if alerts:
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()

    assert calls["scan"] >= 1, "the task-file scan never ran on a scheduler tick"
    assert calls["grossly"] >= 1, "the due-ness stall detector never ran"
    assert calls["nextrun"] >= 1, "the next_run stall detector never ran"
    assert len(alerts) == 1, (
        f"expected the one stall alert, got {alerts}")
    assert "701" in alerts[0], (
        "the seeded overdue task was not the one alerted on: " + alerts[0])
    assert not q.list_items(source="scheduled-task", limit=50), (
        "a source disabled in config enqueued work, so the alert above could have "
        "come from dispatch rather than from the watchdog seat")


def test_the_watchdog_seat_is_outside_the_pass_it_watches():
    """Clause 1's other half: WHERE it is seated, and what that buys.

    The seat is the claim, so it is asserted structurally the way #1681 asserted
    `_watch_dispatch`: before the pass, outside the `try` whose `except` swallows a
    raising source, and beside the poison sweep and the service probe — the three
    readers the loop keeps because a source cannot be trusted to report on itself.
    """
    src = inspect.getsource(WorkerPool._scheduler_loop)
    fleet_at = src.index("await self._watch_fleet()")
    pass_at = src.index("await self._scheduler_pass()")
    sweep_at = src.index("await self._maybe_sweep_poisoned()")
    probe_at = src.index("await self._probe_services()")
    try_at = src.index("try:")
    assert fleet_at < pass_at, "the watchdog runs after the pass it watches"
    assert fleet_at < try_at, "the watchdog sits inside the try that can be skipped"
    assert sweep_at < fleet_at and probe_at < fleet_at, (
        "the watchdog is not beside the other two always-on readers")
    seat = inspect.getsource(WorkerPool._watch_fleet)
    assert "except Exception" in seat, "the seat's never-raises contract"


# ── clause 2: dispatch no longer runs the watchdog ──────────────────────────


async def test_the_dispatch_tick_runs_no_watchdog_and_still_enqueues(
        board, monkeypatch, tmp_path):
    """Clause 2: the source's tick dispatches and nothing else.

    The split has to be clean in both directions, or the alarms are simply called
    twice per minute and the 60 s dispatch tick is still what paces a 6 h alarm. So
    `tick` and every detector and the scan are counted while the REAL
    `enqueue_if_due` runs a due task into the queue: the enqueued row is the
    positive control that the tick was not merely emptied, and the zero counts are
    the relocation.
    """
    write_task(board, 702, frequency="hourly", last_run=_ago(minutes=90))
    q = WorkQueue(tmp_path / "dispatch.db")

    ticks: list[int] = []

    async def _counting_tick(queue):
        ticks.append(1)

    monkeypatch.setattr(fw, "tick", _counting_tick)
    calls = _watch_detectors(monkeypatch)
    fw_alerts = _watch_alerts(monkeypatch)
    st_alerts: list[str] = []

    async def _st_alert(msg):
        st_alerts.append(msg)

    monkeypatch.setattr(st, "_alert", _st_alert)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})

    enqueued = {str(i.payload.get("task_id")) for i in
                q.list_items(source="scheduled-task", limit=500)}
    assert enqueued == {"702"}, (
        f"the dispatch tick stopped enqueuing what the board calls due: {enqueued}")
    assert ticks == [], "the source's tick still drives the watchdog"
    assert calls == {"scan": 0, "grossly": 0, "nextrun": 0}, (
        f"the surveillance still runs from inside dispatch: {calls}")
    assert fw_alerts == [] and st_alerts == [], (
        f"a dispatch tick raised an alert: {fw_alerts} {st_alerts}")


# ── clause 3: #938 survives the split ──────────────────────────────────────


async def test_a_model_server_outage_stops_dispatch_and_not_the_watchdog(
        board, monkeypatch, tmp_path):
    """Clause 3: the engine is down, so the fleet is watched AND not fed.

    #938's invariant is that an outage pauses dispatch and not watching. With the
    detectors no longer on the dispatch path at all, the half that must survive is
    the gate's: `enqueue_if_due` still enqueues nothing while the probe fails. The
    watching half is asserted from the other module — the watchdog never asks the
    engine's health, so it cannot be silenced by it, and it still alerts on the
    task dispatch is skipping.
    """
    write_task(board, 703, frequency="daily",
               last_run=_ago(days=5), next_run=_ago(days=5))
    q = WorkQueue(tmp_path / "outage.db")

    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: False)
    calls = _watch_detectors(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    alerts = _watch_alerts(monkeypatch)

    await fw.tick(q)

    assert calls["scan"] >= 1, "the scan skipped a tick taken with the engine down"
    assert calls["grossly"] >= 1 and calls["nextrun"] >= 1, (
        f"the detectors skipped a tick taken with the engine down: {calls}")
    assert len(alerts) == 1 and "703" in alerts[0], (
        f"the stall alarm did not fire through the outage: {alerts}")

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    assert not q.list_items(source="scheduled-task", limit=50), (
        "the gate let work through with the model server down, so this test's "
        "empty queue would say nothing about clause 3")

    # Control on the next tick: only the probe flips, and the same task enqueues.
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    enqueued = {str(i.payload.get("task_id")) for i in
                q.list_items(source="scheduled-task", limit=500)}
    assert enqueued == {"703"}, (
        f"the healthy tick did not enqueue what the down tick held: {enqueued}")


# ── clause 4's pacing, measured in the module it now lives in ───────────────


async def test_the_moved_alarms_keep_their_streak_and_cooldown_pacing(
        board, monkeypatch, tmp_path):
    """Clause 4: 5 confirming ticks, then its own cooldown, unchanged by the move.

    Driven through `tick` because pacing is what the extraction could most quietly
    have lost: the streaks are module state, and a `tick` that rebuilt `_state` per
    call, or dropped the cooldown comparison, would alert on every 60 s scheduler
    pass — which is exactly how this alarm earned its 6 h cooldown (100 alerts in
    6 days). The count below is the whole assertion: four silent ticks, one alert,
    and silence again for the ticks after it.
    """
    _pacing_constants_unchanged()
    write_task(board, 704, frequency="daily",
               last_run=_ago(days=5), next_run=_ago(days=5))
    q = WorkQueue(tmp_path / "pacing.db")

    # The `next_run` alarm's cooldown seeded as just-fired — its real clock, not a
    # pinned one — which is the state production is in whenever it alerted in the
    # last day, and what makes the alert count below about the one alarm under test.
    _streak_at_alerting_threshold(
        monkeypatch, stall_streak=0,
        nextrun_alerted_at=dt.datetime.now(dt.timezone.utc))
    alerts = _watch_alerts(monkeypatch)

    for _ in range(fw._STALL_ALARM_TICKS - 1):
        await fw.tick(q)
    assert alerts == [], (
        f"alerted before {fw._STALL_ALARM_TICKS} confirming ticks: {alerts}")
    await fw.tick(q)
    assert len(alerts) == 1, (
        f"did not alert on tick {fw._STALL_ALARM_TICKS}: {alerts}")
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"re-alerted inside the {fw._STALL_ALERT_INTERVAL_SECONDS}s cooldown: "
        f"{len(alerts)} alerts — the noise the cooldown exists to stop")
    assert "704" in alerts[0], alerts[0]
    assert all("next_run" not in m for m in alerts), (
        "the count above is not about one alarm: " + repr(alerts))


# ── clause 5: one config field read, no key of its own ─────────────────────


async def test_the_watchdog_reads_max_duration_seconds_and_never_the_enabled_flag(
        board, monkeypatch, tmp_path):
    """Clause 5 across the config seam: one field read, and never the disarmament key.

    `max_duration_seconds` is still the single config field this watchdog reads, and it
    is checked the same three ways as before — the read, what the read decides, the
    alert that decision reaches — because the value appears in NO alert text: the alarm
    quotes the age of the oldest row and the bound it weighed it against, never the
    source's run cap.

    What #4506 changed is WHICH decision the field feeds. It used to set the starving
    threshold itself (3x it, so 15 min at 300 s and 90 min at 1800 s, which is what this
    node proved by moving it), and the node asserted opposite outcomes for the same row
    at the two values. It no longer does: the threshold is
    `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS`, the claim path's 6 h opinion, and so the two
    assertions below are that a 20 min row is quiet at BOTH config values and a 7 h row
    starves at BOTH. A watchdog that went back to weighing the wait against this field
    reddens one half or the other. Reading the field at all is still clause 5's point —
    the field is what the dispatch tick paces on, and the guard this node exists for is
    that the watchdog never reads `enabled`, which would let a dispatch-side switch
    disarm the fleet's own alarm.
    """
    def config_at(max_duration):
        block = _NoEnabledKeyConfig({"max_duration_seconds": max_duration})
        monkeypatch.setattr(sources, "get_sources_config",
                            lambda: {"scheduled-task": block}, raising=False)

    db = _aged_queued_row(tmp_path / "starve.db", minutes=20)
    q = WorkQueue(db)
    assert json.loads(q.list_items(source="scheduled-task", limit=1)[0]
                      .payload or "null") is None, (
        "the fixture row carries a task_id, so `_queue_starving` would skip it and both "
        "halves of this test would report zero alerts for the wrong reason")

    config_at(300)
    assert fw._max_duration_seconds() == 300, (
        "the watchdog is not reading the field out of the `scheduled-task` block "
        "through `get_sources_config`, which is the read the clause names")
    # The threshold the field used to set is the shared bound now, so it is the same at
    # both config values: 20 min is inside it, and a 7 h row is outside it.
    assert fw._queue_starving(q, 300) == 0.0, (
        "a 20 min row crossed the bound, which is what 3 x 300 s used to do — the "
        "threshold is no longer this field's to set")
    assert fw._queue_starving(q, 1800) == 0.0, "same row, same answer at the other value"

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert alerts == [], (
        "the alarm fired for a 20 min row well inside the 6 h bound, so the config "
        f"value is setting the threshold again: {alerts}")

    # The other side of the same wiring: a row past the bound pages at BOTH config
    # values, so the bound provably does not come from the field either.
    alerts.clear()
    aged = WorkQueue(_aged_queued_row(tmp_path / "past-bound.db",
                                      minutes=_STARVING_HEAD_MINUTES))
    assert fw._queue_starving(aged, 300) > MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, (
        "a 7 h row is not starvation at the 300 s config value")
    assert fw._queue_starving(aged, 1800) > MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, (
        "the same row is not starvation at the 1800 s value either, so the bound is not "
        "the config's after all")
    config_at(1800)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(aged)
    assert len(alerts) == 1, f"expected the one starving-queue alert: {alerts}"
    assert (f"oldest claimable queue item is {_STARVING_HEAD_MINUTES} min old"
            in alerts[0]), alerts[0]


def test_a_starved_backlog_of_another_source_is_detected(tmp_path):
    """Clause 5 (#2496): the age read is about the queue, not about this watchdog's
    own source.

    The read was `queue.list_items(source=NAME, limit=500)` with `NAME =
    "scheduled-task"`, so `_queue_starving` could only ever see rows the scheduler for
    this box enqueues. The backlog that actually starved on 2026-10-10 was 31 rows of
    `owed-check`, `session-distill`, `board-steward`, `bench-mine` and
    `frontend-probe-canary`: 31 claimable rows at attempts=0, `not_before` NULL on every
    one, oldest 2026-10-09T15:53:31Z — 23h37m — while the seven claims the pool made in
    the twenty minutes after 15:20Z all came from the priority-30 and priority-55 bands.
    The alarm returned 0.0 for every hour of that, and that is why a day of starvation
    passed with nobody told.

    A real `WorkQueue`, not a stand-in: a fake that answers a source-scoped read and a
    source-agnostic read the same way makes this node pass either way. The queue below
    holds ONE source and not one `scheduled-task` row — the exact shape that read as
    healthy for 23 hours — and the age is the measured 23h37m, so the node is the
    incident and not a round number.
    """
    q = WorkQueue(tmp_path / "starved.db")
    row_id = q.enqueue(source="owed-check", kind="owed-check:clause",
                       payload={"item_id": 2358, "apply": True})
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?",
                     (_ago(hours=23, minutes=37), row_id))
        conn.commit()

    age = fw._queue_starving(q, 3600)
    assert age > 3 * 3600, (
        "a 23h37m owed-check backlog is invisible to the starvation alarm, which is the "
        "blind spot that let #2496 run for a day unreported")
    assert pytest.approx(age, abs=120) == 23 * 3600 + 37 * 60, (
        "the figure reported is not the age of the oldest claimable row in the queue")


def test_the_age_read_is_not_a_window_of_the_newest_rows(tmp_path):
    """The second blind spot in the same line, pinned on its own so it cannot come back
    without spending a node.

    `list_items` ends `ORDER BY enqueued_at DESC LIMIT ?`, so the rows a 500-row window
    drops are the OLDEST ones: the alarm under-reported by exactly as much as the
    backlog had grown, which is the only direction the queue moves when it is failing.
    Source scoping is the node above; every row here is `scheduled-task`, the one source
    the old filter could see, so the window is the only thing standing between this
    fixture and an alarm. 501 rows, the oldest one a day behind the rest: one more than
    the limit that hid it, so the shape under test is the shape that failed.
    """
    q = WorkQueue(tmp_path / "window.db")
    recent, old = _ago(minutes=10), _ago(hours=23, minutes=37)
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.executemany(
            "INSERT INTO queue (source, kind, payload_json, priority, state, "
            "enqueued_at) VALUES (?,?,?,?,?,?)",
            [("scheduled-task", "heartbeat", "{}", 30, "queued", recent)] * 500
            + [("scheduled-task", "heartbeat", "{}", 30, "queued", old)])
        conn.commit()
    with sqlite3.connect(str(q.db_path)) as conn:
        held = conn.execute("SELECT count(*) FROM queue WHERE state='queued'").fetchone()[0]
    assert held == 501, f"the fixture is not the shape this node is about: {held} rows"

    age = fw._queue_starving(q, 3600)
    assert pytest.approx(age, abs=120) == 23 * 3600 + 37 * 60, (
        "the oldest queued row was dropped from the age figure by a newest-first window")


def test_the_watchdog_adds_no_config_key_of_its_own():
    """Clause 5's other half: it needs nothing that is not already in config.yaml.

    A new key would put this item outside what an automod round can land
    (`config.yaml` is denied to a round), so the watchdog reads the one field it needs
    out of the source block instead. The positive control on `max_duration_seconds` is
    what makes the absence assertions mean anything: a pattern empty against the corpus
    reads exactly like an absent key.
    """
    config_text = (Path(__file__).resolve().parent.parent
                   / "config.yaml").read_text()
    src = inspect.getsource(fw)
    # Keys are literals in the AST, so this counts config READS rather than mentions:
    # the module's own prose quotes pool.py's `src_cfg.get("enabled", False)` guard
    # while describing the disarmament, and a substring check on the text would read
    # that description as if it were the read.
    keys = {n.value for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert "max_duration_seconds" in keys, (
        "positive control broken: the watchdog no longer reads the field by that name, "
        "so the absence checks below measure nothing")
    assert "get_sources_config" in src, "it no longer reads the source config"
    assert "enabled" not in keys, (
        "the watchdog asks some config whether a source is enabled, which is the "
        "disarmament path #1682 exists to remove")
    assert "fleet_watchdog" not in config_text and "fleet-watchdog" not in config_text, (
        "config.yaml grew a key for the watchdog, which a round may not add")
    assert "from app.config import" not in src, (
        "the watchdog reads CONFIG directly instead of the source block")


async def test_the_nextrun_alarm_keeps_its_own_streak_and_24h_cooldown(
        board, monkeypatch, tmp_path):
    """Clause 4, second alarm: the `next_run` streak and cooldown are its own.

    The two stall alarms were separate assertions before the move and have to stay
    separate after it — separate streak, separate cooldown, separate message — so
    this task is built so ONLY the `next_run` detector can see it: `last_run` absent
    means the grossly-overdue detector has no interval to weigh it against, and an
    empty queue means nothing is starving. Four silent ticks, the alert on the fifth,
    then a window of further ticks with still one alert: the 24 h cooldown, which is a
    different constant from the stall alarm's 6 h and would silently become that one
    if the two ever shared a slot.
    """
    _pacing_constants_unchanged()
    write_task(board, 705, frequency="daily", last_run=None, next_run=_ago(days=2))
    q = WorkQueue(tmp_path / "nextrun.db")
    assert fw._next_run_stalled(q), (
        "the fixture is not visible to the `next_run` detector, so the counts below "
        "could not fail")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0,
                                  nextrun_streak=0, nextrun_alerted_at=None)
    alerts = _watch_alerts(monkeypatch)

    for _ in range(fw._STALL_NEXTRUN_TICKS - 1):
        await fw.tick(q)
    assert alerts == [], (
        f"the `next_run` alarm fired before its own {fw._STALL_NEXTRUN_TICKS} ticks: "
        f"{alerts}")
    await fw.tick(q)
    assert len(alerts) == 1 and "705" in alerts[0], alerts
    assert fw._state["nextrun_alerted_at"] is not None, alerts

    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"re-alerted inside the {fw._STALL_NEXTRUN_ALERT_INTERVAL_SECONDS}s "
        f"(24 h) cooldown: {alerts}")


async def test_a_row_the_grace_suppressed_is_logged_once_and_posts_nothing(
        board, monkeypatch, tmp_path, caplog):
    """#2695 clause 4: when the grace is what closed the door, the tick logs it and posts nothing.

    The nightly board at the tick's instant: #38 `daily`, its newest run record a
    `success` completed 23.9 h ago, its own `next_run` four minutes behind because a
    completion is what moves that stamp and it is mid-run; #42 `daily`, `up_next`,
    `depends_on: 38`, `stale_bypass_hours: 36`, six minutes behind its own stamp, so
    the one-period bound of #421 has it nowhere and #2417's door is the only way in.

    The alerting condition is seeded one tick away — streak at
    `_STALL_NEXTRUN_TICKS - 1` with both cooldown slots clear — so an empty `alerts`
    list below can only be the grace answering, not a watchdog that had not yet counted
    to five. And the cooldown is asserted unspent afterwards: the same shape #1661's
    declared-park suppression keeps, because a benign row must not spend the one alert
    a genuinely slipped night still needs.

    What the log record owes is the reader's half: the dependent, the upstream, and how
    far past the upstream's own `next_run` it sat. Without it a silent alert and a
    suppressed one are the same sentence, which is the failure mode this file's
    declared-park node exists to prevent.
    """
    import logging

    write_task(board, 38, frequency="daily",
               last_run=_ago(hours=23, minutes=54), next_run=_ago(minutes=4))
    _run_record(38, "run_38_20261013_050021",
                completed_at=_ago(hours=23, minutes=54))
    write_task(board, 42, frequency="daily", depends_on=38, stale_bypass_hours=36,
               last_run=_ago(hours=23, minutes=30), next_run=_ago(minutes=6))
    q = WorkQueue(tmp_path / "grace.db")
    # The board has to be live for the silence below to mean anything: the dependent IS
    # past its own `next_run`, its upstream's stamp IS behind, and it is the grace and
    # not an empty board that answers `late_or_dead: False`.
    dep = autonomy._parse_task_file(autonomy._find_task_file(42))
    blocked = fw._upstream_block(dep, autonomy.next_run_gap(dep),
                                 autonomy.dependency_resolution_set(),
                                 dt.datetime.now(dt.timezone.utc))
    assert (blocked["upstream_status"], blocked["late_or_dead"]) == ("success", False), (
        f"the door did not close on the grace for the reason this node is about: {blocked!r}")
    assert blocked["upstream_hours_past"] > 0, (
        "the upstream is not past its own next_run at all, so there was nothing for "
        f"the grace to suppress: {blocked!r}")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0,
                                  nextrun_streak=fw._STALL_NEXTRUN_TICKS - 1)
    alerts = _watch_alerts(monkeypatch)
    assert fw._last_alert_instant(q, fw._NEXTRUN_WM_KEY, "next_run") is None, (
        "the cooldown slot was already spent by another test's tick, so `no alert` "
        "below would not distinguish the grace from a cooldown")

    # `caplog.records` spans the whole test, and the door read above is a real call to
    # the function that logs — so the count below is measured from here, not from the
    # test's start.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fw.logger.name):
        await fw.tick(q)

    assert alerts == [], (
        "the nightly line is still posted: a dependent six minutes behind an "
        f"upstream that is mid-run behind a success record: {alerts}")
    assert fw._state["nextrun_streak"] == 0, (
        "the streak kept counting, so the scan still named the chain and the empty "
        f"alert list is the cooldown, not the grace: {fw._state['nextrun_streak']}")
    assert fw._last_alert_instant(q, fw._NEXTRUN_WM_KEY, "next_run") is None, (
        "the suppressed row spent the 24 h alert slot, which is the night a genuinely "
        "slipped chain goes unreported")

    suppressions = [r for r in caplog.records
                    if "did not name the chain" in r.getMessage()]
    assert len(suppressions) == 1, (
        "one suppressed chain must be exactly one log record — zero leaves a silent "
        f"alert indistinguishable from a healthy board: {[r.getMessage() for r in suppressions]}")
    said = suppressions[0].getMessage()
    assert "#42" in said and "#38" in said, (
        f"the record does not name both ends of the chain: {said!r}")
    assert "4 min past its own next_run" in said, (
        "the record does not say how far past the upstream's own next_run it sat, "
        f"which is the number a reader weighs the grace against: {said!r}")
    assert suppressions[0].levelno == logging.WARNING, (
        f"the suppression is not at the level the route precedent uses: {said!r}")


async def test_a_success_upstream_whose_stamp_is_still_ahead_logs_no_suppression(
        board, monkeypatch, tmp_path, caplog):
    """#2950 clause 1: an upstream ahead of its own `next_run` is not inside a grace.

    The record above says "the upstream IS past its own `next_run`, just not by enough
    to name the chain". A stamp still in the FUTURE is the opposite fact, and the gate
    on that record never tested it: `not late_or_dead` is true for every `up_hours <= 0`
    too, because the only bound on lateness in this function is the DEPENDENT's. So the
    live board of #98 -> #24 — #24 `daily`, its stamp ~2.5 h ahead once its own
    completion moved it forward — printed 3,556 records between 2026-10-14 and 2026-10-17
    reading `it sits -167 min past its own next_run, inside the 0.5 h grace`, each one
    attributing a healthy hold to a grace that had nothing to do with it.

    #38 here is that upstream: `daily`, `last_run` 21 h ago, so its `next_run` is 3 h in
    the future, newest run record a `success`. #42 is the shape that gets the door
    consulted at all — `daily`, `depends_on: 38`, `stale_bypass_hours: 36`, six minutes
    behind its own stamp, nowhere near the one-period bound. The verdict must stay
    `late_or_dead: False` (clause 1 moves the record, not the door), and
    `upstream_hours_past` must come back NEGATIVE, which is the datum the record
    misread. Then the tick, seeded one alert away, posts nothing and — the assertion the
    3,556 lines are the premise for — emits no `did not name the chain` record at all.
    """
    import logging

    write_task(board, 38, frequency="daily",
               last_run=_ago(hours=21), next_run=_ago(hours=-3))   # negative age: 3 h ahead
    _run_record(38, "run_38_20261017_050812", completed_at=_ago(hours=21))
    write_task(board, 42, frequency="daily", depends_on=38, stale_bypass_hours=36,
               last_run=_ago(hours=23, minutes=30), next_run=_ago(minutes=6))
    q = WorkQueue(tmp_path / "future-stamp.db")

    dep = autonomy._parse_task_file(autonomy._find_task_file(42))
    blocked = fw._upstream_block(dep, autonomy.next_run_gap(dep),
                                 autonomy.dependency_resolution_set(),
                                 dt.datetime.now(dt.timezone.utc))
    assert (blocked["upstream_status"], blocked["late_or_dead"]) == ("success", False), (
        "the door did not close on the future-stamped upstream, so the silence below is "
        f"not this clause answering: {blocked!r}")
    assert (blocked["upstream_hours_past"] is not None
            and blocked["upstream_hours_past"] < 0), (
        "the fixture's upstream is not ahead of the tick, so this board holds nothing for "
        f"the bound to reject: {blocked!r}")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0,
                                  nextrun_streak=fw._STALL_NEXTRUN_TICKS - 1)
    alerts = _watch_alerts(monkeypatch)
    assert fw._last_alert_instant(q, fw._NEXTRUN_WM_KEY, "next_run") is None, (
        "the cooldown slot was already spent by another test's tick, so `no alert` "
        "below would not distinguish the grace from a cooldown")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fw.logger.name):
        await fw.tick(q)

    said = [r.getMessage() for r in caplog.records
            if "did not name the chain" in r.getMessage()]
    assert said == [], (
        "a `success` upstream whose own `next_run` is still in the future was logged as "
        f"suppressed by the grace — the negative-minute record #2950 is about: {said}")
    assert alerts == [], (
        f"the tick posted an alert for a chain held by a healthy upstream: {alerts}")
    assert fw._last_alert_instant(q, fw._NEXTRUN_WM_KEY, "next_run") is None, (
        "the future-stamped row spent the 24 h alert slot, which is the night a genuinely "
        "slipped chain goes unreported")


async def test_the_parse_scan_keeps_its_30_minute_cadence(
        board, monkeypatch, tmp_path):
    """Clause 4, third reader: the scan still scans on its 30 min slot, not per tick.

    The cadence is the only thing keeping a 60 s scheduler loop from walking and
    parsing every task file on every pass, and it is measured against
    `autonomy._utcnow`, the instant the scan itself claims. A broken file is what
    makes the count observable: the scan reports it, so the count is the number of
    scans and the alert is the number of transitions. Two scans, one alert — a second
    alert would mean the transition rule, not the cadence, had broken.
    """
    from app import autonomy
    assert callable(getattr(autonomy, "_utcnow", None)), (
        "`autonomy._utcnow` is gone, so the scan's clock has no single indirection to "
        "pin and the cadence below could not fail")
    now = [dt.datetime(2026, 9, 27, 12, 0, tzinfo=dt.timezone.utc)]
    monkeypatch.setattr(autonomy, "_utcnow", lambda: now[0])

    # Truncated mid front matter: `_parse_task_file` splits on `---\n` and returns
    # None below three parts (app/autonomy.py:148-150), which is also the shape of the
    # 2026-05-28 stall. A YAML error alone would not do — the regex fallback in
    # `parse_frontmatter_text` recovers the fields and the file parses.
    _pacing_constants_unchanged()
    (board / "9999-broken.md").write_text("---\nid: 9999\nname: broken\nfrequency: daily\n")
    assert fw._unparseable_task_files() == ["9999-broken.md"], (
        "the fixture file is not one the scheduler fails to parse, so the scan could "
        "report nothing and the counts below would measure nothing")

    q = WorkQueue(tmp_path / "cadence.db")
    calls = _watch_detectors(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch, stall_streak=0)
    alerts = _watch_alerts(monkeypatch)

    await fw.tick(q)
    assert calls["scan"] == 1, "the first tick did not scan"
    assert len(alerts) == 1 and "unparseable" in alerts[0], alerts

    await fw.tick(q)
    assert calls["scan"] == 1, (
        "the scan ran twice in one cadence slot: at the pool's 60 s loop that is a "
        "full parse of the board every minute")

    now[0] = now[0] + dt.timedelta(seconds=fw._UNPARSEABLE_SCAN_SECONDS)
    await fw.tick(q)
    assert calls["scan"] == 2, "the scan never re-ran, so it is still a one-shot"
    assert len(alerts) == 1, (
        f"the same broken file alerted again on the second scan: {alerts}")


# ── #1735 — the next_run alert cooldown survives the process that set it ─────
#
# `_state["nextrun_alerted_at"]` is the instant the `next_run` alarm last reached a
# person, and it lived only in a module-global dict. A new process therefore starts
# having never alerted, reaches its own 5-tick streak on the same board, and posts
# the alert again: `~/lloyd-data/logs/server.err` shows pool starts at 21:10:13 and
# 22:16:18 on 2026-09-27 with next_run alerts posted at 21:14:20 and 22:20:28 —
# 4 min 07 s and 4 min 10 s after each boot, which is exactly
# `_STALL_NEXTRUN_TICKS` x the pool's 60 s scheduler interval. The 24 h cooldown was
# a property of one process's uptime. These tests drive two processes against ONE
# queue, because the reset is the defect and a test that reuses one process proves
# nothing.


def _fresh_process_state(monkeypatch) -> dict:
    """Replace `_state` with what a second watchdog process actually starts with.

    Every key of the module's own default literal, at its default value — not the
    state the first batch of ticks left behind, which is the thing under test. The
    key-set assertion is what keeps this honest: a `_state` that gained a key would
    silently stop being "a fresh process" and the no-re-alert assertion below would
    then be measuring a fixture rather than the durable read.
    """
    # `throughput_day` is #2890's failure-throughput census: the UTC day it last
    # reported, and the only key in here that is a day rather than an instant. It is
    # part of "what a second process starts with" like the rest, so it belongs in this
    # literal — dropping it here would be the guard quietly passing on a state that had
    # gained a key, which is exactly what the assertion below exists to refuse.
    fresh = {"unparseable_scan_at": None, "unparseable_alerted": set(),
             "stall_streak": 0, "stall_alerted_at": None,
             "nextrun_streak": 0, "nextrun_alerted_at": None,
             "nextrun_parked_logged_at": None,
             "throughput_day": None}
    assert set(fresh) == set(fw._state), (
        f"fleet_watchdog._state has keys {sorted(fw._state)}, so this is no longer a "
        f"fresh process's surveillance state")
    monkeypatch.setattr(fw, "_state", fresh)
    return fresh


def _durable_alert_instants(queue: WorkQueue) -> list[tuple[str, dt.datetime]]:
    """Every watermark row under the watchdog's own source whose value is an instant.

    Read through the queue's public API (`wm_keys`/`wm_get`) rather than a key name
    the module keeps private: the claim being tested is that the alert instant is
    DURABLE QUEUE STATE, and a test that hardcoded the row's key would still pass if
    the value moved somewhere unreadable. Rows that do not parse as an instant — any
    pacing cursor another part of the source keeps beside it — are not the alert
    instant and are skipped.
    """
    found = []
    for key in queue.wm_keys(fw.NAME):
        value = queue.wm_get(fw.NAME, key)
        try:
            found.append((key, dt.datetime.fromisoformat(value)))
        except (TypeError, ValueError):
            continue
    return found


async def test_a_restart_inside_the_cooldown_does_not_re_post_the_nextrun_alarm(
        board, monkeypatch, tmp_path):
    """Clauses 1 + 2: one alert per 24 h, measured across two processes.

    A late un-parked task, five ticks for the first process, and — the part clause 2
    exists for — the assertion that the first process posted exactly one alert
    NAMING THE TASK before any no-re-alert claim is made. Against that, a second
    process with the fresh module default in hand ticks five more times over the
    SAME queue: its streak reaches `_STALL_NEXTRUN_TICKS` again, so the only thing
    that can hold the alert back is the instant the first process recorded. One
    alert total.

    The queue is a `WorkQueue` on a real file, not a mock, because the thing being
    survived is a restart of the process that owns the in-memory dict.
    """
    _pacing_constants_unchanged()
    write_task(board, 706, frequency="daily", last_run=None, next_run=_ago(days=2))
    q = WorkQueue(tmp_path / "restart.db")
    assert fw._next_run_stalled(q) and fw._grossly_overdue(q) == [], (
        "the fixture is not a board only the `next_run` alarm sees, so the alert "
        "counts below would not be attributable to it")

    first = _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)

    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1 and "706" in alerts[0], (
        f"the first process did not post exactly one alert naming the late task: "
        f"{alerts}. Nothing below can be assessed until it does")
    assert first["nextrun_alerted_at"] is not None, alerts
    assert len(_durable_alert_instants(q)) == 1, (
        "the alert instant is not durable queue state, so the next process cannot "
        "read it and the 24 h cooldown still dies with this one")

    second = _fresh_process_state(monkeypatch)
    assert second["nextrun_alerted_at"] is None, (
        "the fixture did not hand the second process a fresh cooldown")
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"a process with a fresh `_state` re-posted the `next_run` alarm inside "
        f"{fw._STALL_NEXTRUN_ALERT_INTERVAL_SECONDS}s (24 h) of the first one: {alerts}")


async def test_an_expired_watermark_alerts_the_same_board_again(
        board, monkeypatch, tmp_path):
    """Clause 3: persistence is a cooldown, not a mute.

    The durable instant aged past `_STALL_NEXTRUN_ALERT_INTERVAL_SECONDS`, on the
    same still-late un-parked board and in a fresh process: the alarm fires again.
    The ageing goes through `wm_set` with an older instant as the value, which is the
    same write the alarm itself makes — nothing reaches for raw SQL, so what is aged
    is the row the alarm reads and not a copy of it. The second process is what a
    day-old row is actually met by, and it also keeps the in-process cache, which
    still holds the un-aged instant, out of the answer.
    """
    _pacing_constants_unchanged()
    write_task(board, 707, frequency="daily", last_run=None, next_run=_ago(days=2))
    q = WorkQueue(tmp_path / "expired.db")
    assert fw._next_run_stalled(q), "the board is not late, so no alert could fire"

    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, f"the first alert did not fire: {alerts}"

    rows = _durable_alert_instants(q)
    assert len(rows) == 1, rows
    key, posted = rows[0]
    aged = posted - dt.timedelta(seconds=fw._STALL_NEXTRUN_ALERT_INTERVAL_SECONDS + 60)
    q.wm_set(fw.NAME, key, aged.isoformat())

    _fresh_process_state(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 2, (
        f"a persisted alert instant older than "
        f"{fw._STALL_NEXTRUN_ALERT_INTERVAL_SECONDS}s did not alert again, so the "
        f"watermark is a permanent mute: {alerts}")


async def test_a_parked_only_board_never_spends_the_durable_alert_instant(
        board, monkeypatch, tmp_path):
    """Clause 4: #1661's invariant, moved into the durable row.

    A board whose only late task declares its own park posts nothing, and must also
    leave the durable alert instant unwritten — a suppression that wrote it would
    spend a day of cooldown on a park and mute the first genuinely late task for 24 h
    in a state the whole fleet sits in. The watermark is asserted empty, not assumed
    so, and the phase below shows the cooldown is genuinely unspent rather than
    merely unreadable: an un-parked late task added to the same queue in a fresh
    process alerts on its own streak, having never met a watermark.
    """
    _pacing_constants_unchanged()
    write_task(board, 708, frequency="daily", status="draft", last_run=None,
               next_run=_ago(days=3), parked="parked by Alan's 2026-09-17 ruling")
    q = WorkQueue(tmp_path / "parked.db")

    flagged = fw._next_run_stalled(q)
    assert [(e["id"], bool(fw._parked_note(e))) for e in flagged] == [(708, True)], (
        "the board is not parked-only, so the silence asserted below could be the "
        f"silence of no late task at all: {[(e['id'], e['parked']) for e in flagged]}")
    assert fw._grossly_overdue(q) == [], (
        "the due-ness alarm also sees this board, so an empty alert list here would "
        "say nothing about the nextrun alarm")

    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert alerts == [], (
        f"a board whose every late task declares its own park reached the alert "
        f"route: {alerts}")
    assert fw._state["nextrun_alerted_at"] is None, alerts
    assert _durable_alert_instants(q) == [], (
        "the parked-only scan wrote the durable alert instant, so a park has spent "
        "the day's cooldown and the first genuinely late task is muted for 24 h")

    write_task(board, 709, frequency="daily", last_run=None, next_run=_ago(days=2))
    _fresh_process_state(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1 and "709" in alerts[0], (
        f"the un-parked late task did not alert after the parked-only scan, so the "
        f"park did spend the cooldown: {alerts}")
    # The helper can see a row on THIS queue, so the empty assertion above was a
    # finding and not an unreadable store.
    assert len(_durable_alert_instants(q)) == 1, (
        "the alert route wrote no durable instant on this queue either, so "
        "`_durable_alert_instants` returning [] above proved nothing")


async def test_an_absent_or_unreadable_watermark_alerts_as_it_does_today(
        board, monkeypatch, tmp_path):
    """Clause 5: the durable read may be missing or broken, the alarm may not be.

    Both shapes in one node, parametrised by monkeypatching the read itself. With no
    row at all the alarm behaves exactly as it did before persistence — five ticks,
    one alert. With `wm_get` raising, the tick must not raise either: this runs
    inside the scheduler loop, and a `next_run` watermark that cannot be read is a
    reason to say so and alert, not a reason to stop watching the fleet.
    """
    _pacing_constants_unchanged()
    write_task(board, 710, frequency="daily", last_run=None, next_run=_ago(days=2))
    q = WorkQueue(tmp_path / "unreadable.db")
    assert fw._next_run_stalled(q), "the board is not late, so no alert could fire"

    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    assert _durable_alert_instants(q) == [], "the fixture started with a watermark"

    def _boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(WorkQueue, "wm_get", _boom)
    await fw.tick(q)          # the read is on the alert path; must not raise here
    for _ in range(fw._STALL_NEXTRUN_TICKS - 1):
        await fw.tick(q)
    assert len(alerts) == 1 and "710" in alerts[0], (
        f"an unreadable watermark stopped the alarm rather than being read as "
        f"'never alerted': {alerts}")


# ── #2662 — the due-ness alarm's 6 h cooldown died with the process that set it ──
#
# `_state["stall_alerted_at"]` was in-process only, so a restart answered "never
# alerted", the streak recount from `_STALL_ALARM_TICKS` started at zero, and the same
# continuing stall posted again. Re-counted on 2026-10-13 against the anchor #1797's
# tripwire names — `grep -h '^\S* \S* \[ERROR\] lloyd-workers.fleet_watchdog: autonomy
# scheduler may be stalled' ~/lloyd-data/logs/server.err*` — the corpus holds 20 posts
# over 41.9 h (2026-10-11 16:17:42 → 2026-10-13 10:14:02) and ALL 19 consecutive gaps
# land inside `_STALL_ALERT_INTERVAL_SECONDS`: the largest is 4.52 h, so the interval
# held zero times out of nineteen. The smallest, 0.80 h, is one stall posting twice —
# 16:17:42 and 17:05:56 both read `oldest claimable queue item is 185 min old` — and 31
# `Worker pool started` lines sit in the same window. #1797 gated sibling persistence on
# "one real stall posts twice inside its 6 h cooldown"; it posted twice inside it
# nineteen times over, so these nodes are the pre-committed action, not a proposal.
#
# What is deliberately NOT persisted is `nextrun_parked_logged_at`: `:1125` is a
# `logger.warning` that reaches no person, and #1735's rationale is the route to a
# person. One node below pins that the parked-only scan cannot spend the DUE-NESS
# instant either (#1661), which is the half that has to survive persistence.


#: The age of the starving head in this section: 7 h, one hour clear of the bound on
#: either side. Since #4506 the threshold is `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` = 360
#: min, so the age this fixture used to carry — 360 min, chosen as "over 3x the widest
#: `max_duration_seconds`" — would have sat exactly on the strict `>` and made every
#: alert counted below a coin toss against clock jitter. 420 starves under the bound and
#: under every multiple of a run cap this source has ever carried (the 1800 s fallback
#: made the old threshold 90 min, the live 3600 s made it 180) — and `_starving_queue`
#: still asserts the figure it measured instead of assuming one.
_STARVING_HEAD_MINUTES = 420


def _starving_queue(tmp_path, name: str) -> WorkQueue:
    """A real queue the due-ness alarm is entitled to alarm on, and nothing else.

    On a real file for the same reason the two-process nodes above are: what has to be
    survived is the death of the process holding `_state`, so the queue has to outlive
    it. Both attribution asserts are the fixture's promise — with no task file to see,
    `_grossly_overdue` and `_next_run_stalled` answer nothing, so every alert counted
    in a node below can only be the due-ness starve clause. Call this BEFORE writing
    any task to the board, or the second assert sees that task.
    """
    db = _aged_queued_row(tmp_path / name, minutes=_STARVING_HEAD_MINUTES)
    q = WorkQueue(db)
    assert fw._queue_starving(q, fw._max_duration_seconds()) > 0, (
        f"a {_STARVING_HEAD_MINUTES} min old claimable row is not starvation at "
        f"max_duration_seconds={fw._max_duration_seconds()}, so no alert below fires "
        "and every silence asserted here would be vacuous")
    assert fw._grossly_overdue(q) == [] and fw._next_run_stalled(q) == [], (
        "the board is not empty of task-side findings, so an alert counted below "
        "would not be attributable to the due-ness starve clause")
    return q


def _names_the_starving_head(msg: str) -> bool:
    """Does this alert read as the due-ness starve clause, naming the head's age?

    Matched on the sentence rather than on the substring "stalled" so a `next_run`
    alert — which begins "N task(s) more than one period past their own next_run" —
    could never satisfy it, and on the printed minutes so an alert that named a
    different cause could not either.
    """
    import re
    m = re.search(r"autonomy scheduler may be stalled: .*oldest claimable queue item "
                  r"is (\d+) min old", msg)
    return bool(m) and int(m.group(1)) >= _STARVING_HEAD_MINUTES - 1


async def test_a_restart_inside_the_cooldown_does_not_re_post_the_due_ness_alarm(
        board, monkeypatch, tmp_path):
    """Clause 1: one alert per 6 h, measured across two processes on one queue.

    The first process carries the assertion the class rule demands before any silence
    is claimed — exactly one `autonomy scheduler may be stalled`, naming the starving
    head by its age. Against that, a second process holding the module's DEFAULT
    surveillance state ticks `_STALL_ALARM_TICKS` again over the SAME starving queue:
    its streak reaches the threshold on its own, so the only thing that can hold the
    message back is the instant the first process recorded.

    At base this node was the 20-post corpus in miniature: the second process re-posted,
    which is exactly the 0.80 h between two posts naming the same 185 min head.
    """
    _pacing_constants_unchanged()
    q = _starving_queue(tmp_path, "due-ness-restart.db")

    first = _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1 and _names_the_starving_head(alerts[0]), (
        f"the first process did not post exactly one due-ness alert naming the "
        f"starving head, so the silence below would be measuring nothing: {alerts}")
    assert first["stall_alerted_at"] is not None, alerts

    second = _fresh_process_state(monkeypatch)
    assert second["stall_alerted_at"] is None, (
        "the fixture did not hand the second process a fresh cooldown")
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"a process with a fresh `_state` re-posted the due-ness alert inside "
        f"{fw._STALL_ALERT_INTERVAL_SECONDS}s (6 h) of the first one — the defect that "
        f"posted 20 times in 41.9 h with all 19 gaps inside the cap: {alerts}")


async def test_the_due_ness_alert_instant_is_durable_queue_state_under_its_own_key(
        board, monkeypatch, tmp_path):
    """Clause 2: the hold above is a row on the queue, not a memory in the process.

    Read back through the queue's public API (`wm_keys`/`wm_get`) on a SECOND
    `WorkQueue` object over the same file — a new connection over the same database is
    as close as a test comes to the new process the corpus actually had, and it is the
    boundary the value has to cross. Two things are pinned, because "a row exists" is
    not the claim: the instant is the one it posted, so the durable row is correct and
    not merely present; and it is under a key that is NOT `_NEXTRUN_WM_KEY`, because
    two alarms sharing one row would let a 24 h alert mute a 6 h one and back, and one
    global instant PER ALARM is the policy this file has always held.
    """
    _pacing_constants_unchanged()
    q = _starving_queue(tmp_path, "due-ness-durable.db")

    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1 and _names_the_starving_head(alerts[0]), alerts
    posted = fw._state["stall_alerted_at"]
    assert posted is not None, alerts

    rows = _durable_alert_instants(WorkQueue(q.db_path))
    assert len(rows) == 1, (
        f"the due-ness instant is not one readable instant under source {fw.NAME!r}: "
        f"{rows} — a restart cannot read what the public API does not show")
    key, durable = rows[0]
    assert key != fw._NEXTRUN_WM_KEY, (
        f"the due-ness alarm wrote the `next_run` alarm's row ({key}), so the two "
        "cooldowns are one row and either alarm can spend the other's silence")
    assert durable == posted, (
        f"the row holds {durable} but the alert posted {posted} — the durable instant "
        "is not the instant a person was told about")


async def test_the_persisted_due_ness_instant_is_a_cooldown_not_a_mute(
        board, monkeypatch, tmp_path):
    """Clause 3: an aged row alerts again, and so does no row at all.

    Both shapes fail the same way if persistence is written as a mute, so both are
    here. Aged: the row is pushed past `_STALL_ALERT_INTERVAL_SECONDS` through `wm_set`
    with an older instant as its value, which is the same write the alarm itself makes
    — no raw SQL against `workers.db`, so what is aged is the row the alarm reads and
    not a copy of it. Absent: a queue that never wrote a row, the shape every one of
    the 20 corpus posts met, and the behaviour the alarm has to keep byte-identical. A
    fresh process before each, because the in-process cache would otherwise answer
    without the row being consulted at all.
    """
    _pacing_constants_unchanged()

    q = _starving_queue(tmp_path, "due-ness-aged.db")
    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, f"the first alert did not fire: {alerts}"
    rows = _durable_alert_instants(q)
    assert len(rows) == 1, rows
    key, posted = rows[0]
    aged = posted - dt.timedelta(seconds=fw._STALL_ALERT_INTERVAL_SECONDS + 60)
    q.wm_set(fw.NAME, key, aged.isoformat())

    _fresh_process_state(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 2, (
        f"a persisted due-ness instant older than "
        f"{fw._STALL_ALERT_INTERVAL_SECONDS}s (6 h) did not alert again, so the "
        f"watermark is a permanent mute: {alerts}")

    absent = _starving_queue(tmp_path, "due-ness-absent.db")
    assert _durable_alert_instants(absent) == [], "the fixture started with a row"
    _fresh_process_state(monkeypatch)
    never_alerted = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(absent)
    assert len(never_alerted) == 1 and _names_the_starving_head(never_alerted[0]), (
        f"with no durable row the alarm stopped firing, which is a mute wearing a "
        f"cooldown's clothes: {never_alerted}")


async def test_an_unreadable_due_ness_watermark_still_alerts_the_starving_queue(
        board, monkeypatch, tmp_path):
    """Clause 4: a watermark that cannot be read reads as "never alerted".

    `wm_get` raises on every call. The tick has to complete anyway: this runs inside
    the loop that enqueues the whole fleet, so an alarm's own read failure taking that
    loop down would be the larger incident, and muting the alarm because the cooldown
    row is unreadable would hide the stall the row exists to pace. Same shape as the
    `next_run` node above, which is the point — the two alarms now share one read
    function and have to share its failure behaviour too.
    """
    _pacing_constants_unchanged()
    q = _starving_queue(tmp_path, "due-ness-unreadable.db")

    def _boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(WorkQueue, "wm_get", _boom)
    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)          # the read is on the alert path; must not raise here
    for _ in range(fw._STALL_ALARM_TICKS - 1):
        await fw.tick(q)
    assert len(alerts) == 1 and _names_the_starving_head(alerts[0]), (
        f"an unreadable watermark stopped the due-ness alarm rather than being read as "
        f"'never alerted': {alerts}")


async def test_a_parked_only_scan_leaves_the_due_ness_cooldown_untouched(
        board, monkeypatch, tmp_path):
    """Clause 5: #1661 holds through persistence — a park cannot buy 6 h of silence.

    Phase one is a real starvation, and it is there to give phase two something to
    preserve: without a due-ness instant on the queue, "unchanged" would be comparing
    an absent row with itself. Phase two retires the starved row — raw SQL on a fixture
    row the fixture itself aged — and leaves one late task that declares its own park,
    which is the steady state of this fleet (#68 is parked by a standing ruling). It
    then ticks `_STALL_NEXTRUN_TICKS`, enough for the scan to CONFIRM the lateness and
    reach the parked branch, so the silence asserted below is a suppression and not an
    alarm with nothing to see.

    Three things then hold together: the parked-only scan posts nothing; the due-ness
    instant is identical to the one phase one wrote, key included; and the count of
    durable instants under this source stays at one — which is also the assertion that
    the parked branch did not take up persisting its own log slot here, the scope call
    #1735's docstring already made and this item leaves to a human ruling.
    """
    _pacing_constants_unchanged()
    q = _starving_queue(tmp_path, "due-ness-parked.db")

    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1 and _names_the_starving_head(alerts[0]), (
        f"phase one spent no due-ness alert, so phase two has no cooldown instant to "
        f"leave alone: {alerts}")
    before = _durable_alert_instants(q)
    assert len(before) == 1, before

    write_task(board, 711, frequency="daily", status="draft", last_run=None,
               next_run=_ago(days=3), parked="parked by Alan's 2026-09-17 ruling")
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET state='done' WHERE state='queued'")
        conn.commit()
    flagged = fw._next_run_stalled(q)
    assert [(e["id"], bool(fw._parked_note(e))) for e in flagged] == [(711, True)], (
        "phase two is not a parked-only board, so an empty alert list would say "
        f"nothing about the suppression: {flagged}")
    assert fw._queue_starving(q, fw._max_duration_seconds()) == 0.0, (
        "the queue is still starving, so phase two's silence is the starvation alarm "
        "declining to fire rather than a park declining to spend anything")

    _fresh_process_state(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"a board whose every late task declares its own park reached the alert "
        f"route: {alerts}")
    assert _durable_alert_instants(q) == before, (
        "the parked-only scan advanced or replaced the due-ness cooldown instant, so a "
        "park has bought the 6 h of silence the next genuinely overdue task needs")
    assert fw._state["nextrun_parked_logged_at"] is not None, (
        "the parked branch never took its log slot, so the phase above may have ticked "
        "past the branch it is supposed to be suppressing")


# ── #2342 — the stall line may not blame dispatch for a run the records already name ──
#
# The scan that raises the `next_run` alarm reasoned from row and queue state only:
# `hours` from `autonomy.next_run_gap`, `hold` from `autonomy.hold_reason`, `queued`
# from live queue rows. `git grep -n 'autonomy-runs|workers.db|list_runs' --
# workers/fleet_watchdog.py` returned exactly one hit before this section existed, at
# the docstring of `_last_alert_instant` (then `_last_nextrun_alert`) warning against
# raw SQL — so the file read no
# run record. That is how a task that HAD run got the sentence "nothing holds it;
# dispatch did not enqueue it": `~/lloyd-data/autonomy-runs/79/run_79_20261006_051105.md`
# carries `status: success` / `completed_at: 2026-10-06T05:17:08+00:00` while
# `autonomy/79-retention-sweep.md` did not advance to it (vault commit `ba3ab3fc` moved
# `last_run` from `2026-10-05T05:05:18` straight to `2026-10-07T05:02:42`), and the
# alert at `2026-10-06 22:00:28` in `logs/server.err.1` blamed dispatch for it.
#
# Four nodes, four shapes. Each is a row on disk plus a run record on disk, and the
# string a person reads: the seam is file-to-alert, because the thing that was wrong
# was a sentence, and a stub that returned a verdict would have let the sentence stay.


def _stamp(**delta) -> dt.datetime:
    """An instant measured off the same wall clock the scan reads, as a datetime."""
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(**delta)


def _run_record(task_id, run_id, *, status="success", completed_at):
    """One run record on disk, in the shape `app.autonomy._write_run_record` writes.

    Written by hand, not by the writer: `_write_run_record` is reached from inside
    `run_task`, and the fact under test is the instant the watchdog has to read back
    out of the front matter — `completed_at`, or `started_at` when it is absent.
    """
    d = autonomy.AUTONOMY_RUNS_DIR / str(task_id)
    d.mkdir(parents=True, exist_ok=True)
    fm = {"run_id": run_id, "task_id": task_id, "status": status,
          "started_at": completed_at, "completed_at": completed_at,
          "duration_seconds": 363.0, "summary": "ok", "trigger": "scheduler"}
    (d / f"{run_id}.md").write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# Run\n",
        encoding="utf-8")


def test_a_newer_success_record_makes_the_stall_line_name_a_lost_completion(
        board, tmp_path):
    """Clause 1: #79's own shape, read the way the alert says it.

    The row is a day and an hour behind (`next_run` 25 h old against a `daily`
    frequency, so the strict one-period bound of #421 is crossed by an hour) and its
    `last_run` is 26 h old, while a success record completed 20 h ago — between the
    two row stamps, exactly as `run_79_20261006_051105.md` sits between
    `last_run: 2026-10-05T05:05:18` and the `next_run: 2026-10-06T05:00:00` that was
    24 h stale when the false alert fired.

    The claim is about the sentence, not about a flag: the line has to name a lost
    row completion and quote the record's own instant, and must not contain the
    dispatch accusation. The assertion is on `_nextrun_alert_message`'s output —
    the text `discord_alert` is handed — because a green on an internal boolean
    would still leave the wrong sentence shipping.
    """
    rec_at = _stamp(hours=20).isoformat()
    write_task(board, 79, name="Retention Sweep", frequency="daily",
               last_run=_stamp(hours=26).isoformat(),
               next_run=_stamp(hours=25).isoformat())
    _run_record(79, "run_79_20261006_051105", completed_at=rec_at)

    flagged = {e["id"]: e for e in fw._next_run_stalled(WorkQueue(tmp_path / "lost.db"))}
    assert 79 in flagged, "the row is 25 h past a daily next_run, so it must be flagged"
    msg = fw._nextrun_alert_message(list(flagged.values()))

    assert "row bookkeeping lost a completion" in msg, (
        "the alert still tells the reader the row's story as though it were the "
        f"fleet's: {msg!r}")
    assert rec_at.split("+")[0] in msg, (
        f"the disagreement is not quotable without the record's instant: {msg!r}")
    assert "run_79_20261006_051105" in msg, (
        f"a reader cannot go and look at the record the alert cites: {msg!r}")
    assert "dispatch did not enqueue it" not in msg, (
        f"the cause claim a run record on disk already contradicts: {msg!r}")


def test_a_stall_with_no_newer_record_still_blames_dispatch(board, tmp_path):
    """Clause 2: the alarm keeps catching the failure it was built for.

    The negative half, and the half that keeps clause 1 honest: an older success
    record is not a lost completion. `last_run` tracks the last SUCCESS (#86), so a
    record completed 50 h ago beside a `last_run` 26 h old is the row agreeing with
    its own records, and the row being 25 h past `next_run` with nothing holding it
    IS a dispatch non-enqueue. With the run record absent altogether the sentence is
    the same one for the same reason — so a node that only seeded "no records at all"
    would be satisfied by a fix that simply never read them.
    """
    write_task(board, 711, frequency="daily",
               last_run=_stamp(hours=26).isoformat(),
               next_run=_stamp(hours=25).isoformat())
    _run_record(711, "run_711_20260920_050000", completed_at=_stamp(hours=50).isoformat())

    q = WorkQueue(tmp_path / "real.db")
    flagged = {e["id"]: e for e in fw._next_run_stalled(q)}
    entry = flagged[711]
    assert not entry["hold"], (
        f"a hold reason would make the dispatch sentence unreachable for the wrong "
        f"reason: {entry['hold']!r}")
    assert entry["queued"] is False, (
        "a live queue row belongs to the other branch of `_hold_note`")

    msg = fw._nextrun_alert_message([entry])
    assert "nothing holds it; dispatch did not enqueue it" in msg, (
        f"the real dispatch failure lost the sentence that exists to catch it: "
        f"{msg!r}")
    assert "lost a completion" not in msg, (
        f"a record older than the row's own stamp is agreement, not a disagreement: "
        f"{msg!r}")


def test_a_row_with_no_next_run_is_named_instead_of_skipped(board, tmp_path):
    """Clause 3: the #96 shape, which is invisible to both stall alarms today.

    `autonomy/96-djev-name-prior-probe.md` carries no `last_run`, `last_attempt` or
    `next_run` key at all while `autonomy-runs/96/run_96_20261005_062825.md` carries
    `status: success` / `completed_at: 2026-10-05T06:29:35.824210+00:00`. Because
    `app/autonomy.py` computes `past_next_run` as `bool(interval and hours_past_next
    is not None and ...)`, a row with no `next_run` can never satisfy the predicate,
    and `next_run_gap` answers `None` in its elapsed fields — "no verdict, not a
    healthy verdict". A row that cannot be measured is not a row that is fine, so the
    scan has to say so rather than walk past it.

    Task 97 is the discrimination: an unstamped row with NO run record is a task that
    has simply never run, and flagging that would make this branch the new #421 noise.
    """
    write_task(board, 96, name="djev name prior probe", frequency="weekly",
               last_run=None, next_run=None)
    rec_at = _stamp(days=2).isoformat()
    _run_record(96, "run_96_20261005_062825", completed_at=rec_at)
    write_task(board, 97, frequency="weekly", last_run=None, next_run=None)

    flagged = {e["id"]: e for e in fw._next_run_stalled(WorkQueue(tmp_path / "stampless.db"))}
    assert 96 in flagged, (
        "#96 has a success record and no row stamp, and the gap predicate cannot see "
        f"either fact: {sorted(flagged)}")
    assert 97 not in flagged, (
        "an unstamped row with no run record has never run: naming it is the noise "
        "#421 was filed about")

    entry = flagged[96]
    assert entry["hours"] is None, (
        "an unstamped row has no elapsed figure to report, and inventing one is the "
        f"defect: {entry['hours']!r}")
    msg = fw._nextrun_alert_message([entry])
    assert "#96 (djev name prior probe)" in msg, (
        f"the task is still missing from the alert: {msg!r}")
    assert "no next_run" in msg, (
        f"the reason must be that the row has no stamps, not a guessed cause: {msg!r}")
    assert rec_at.split("+")[0] in msg, (
        f"the records are the only account this row has, so quote them: {msg!r}")
    assert "dispatch did not enqueue it" not in msg, (
        f"a row with no stamps cannot support a claim about its dispatch: {msg!r}")


async def test_unreadable_run_records_fall_back_and_the_alarm_still_fires(
        board, monkeypatch, tmp_path):
    """Clause 4: a record store that cannot be read must not silence the alarm.

    Two shapes of "cannot be read", one outcome. With `AUTONOMY_RUNS_DIR` pointing at
    a plain file there is no directory to walk, and with a run file whose front
    matter is not YAML there is no instant to trust; both answer "nothing", which is
    also the answer of a task that has no records, so the line falls back to the
    wording it has always used and the tick still reaches a person.

    The fallback is the same STRING by design and that is a deliberate reading of the
    clause: "falls back to the current wording and the alarm still fires" — an alarm
    that invented a fresh sentence for an unreadable store would be making a claim
    about records it did not read, which is the defect this section is about, pointed
    the other way. What is asserted here instead is that the reader's silence is not
    a verdict: the alert still arrives, with the task named.
    """
    _pacing_constants_unchanged()
    write_task(board, 712, frequency="daily",
               last_run=_stamp(hours=26).isoformat(),
               next_run=_stamp(hours=25).isoformat())

    # Shape one: no record directory at all.
    q = WorkQueue(tmp_path / "norecords.db")
    assert not (autonomy.AUTONOMY_RUNS_DIR / "712").is_dir(), (
        "task #712 already has a record directory, so 'no records to read' is not "
        "the shape this fixture set up")
    _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    for _ in range(fw._STALL_NEXTRUN_TICKS - 1):
        await fw.tick(q)
    assert len(alerts) == 1 and "712" in alerts[0], (
        f"a missing record directory silenced the alarm: {alerts}")
    assert "nothing holds it; dispatch did not enqueue it" in alerts[0], (
        f"the fallback wording is not the wording the alarm had before: {alerts[0]!r}")

    # Shape two: a record file that is there and cannot be parsed.
    d = autonomy.AUTONOMY_RUNS_DIR / "712"
    d.mkdir(parents=True, exist_ok=True)
    (d / "run_712_20261006_050000.md").write_text(
        "---\nrun_id: [unclosed\n", encoding="utf-8")
    flagged = {e["id"]: e for e in fw._next_run_stalled(q)}
    msg = fw._nextrun_alert_message([flagged[712]])
    assert "dispatch did not enqueue it" in msg, (
        f"an unparsable record was read as a disagreement it cannot support: {msg!r}")
    assert "lost a completion" not in msg, (
        f"a front matter that does not parse cannot quote an instant: {msg!r}")


def test_a_stalled_id_that_disagrees_with_its_file_prefix_prints_bare(board, tmp_path):
    """Clause 1 (#3840): the unstamped shape may not print a name its id does not own.

    The incident is the daily note of 2026-11-02 and 2026-11-03, which both rendered
    `#104 (scheduled-ceiling flip-gate daily record (flip-gate-readings.jsonl))` while
    id 104 was ArtCraft Repo Sync (`104-artcraft-repo-sync.md`, `name: ArtCraft Repo
    Sync`, zero `flip-gate` matches) and the flip-gate subject belonged to
    `107-scheduled-ceiling-flip-gate-daily-record.md`. Two files declared `id: 104` at
    once (#3730), so id and name came out of ONE front matter and were self-consistent
    with the wrong file — which is why the assertion is on the pair, not on either
    half: the entry still carries the file's own `name:`, and only the printed line
    changes. A reader of the destination-of-record page has nothing but the id and the
    name, so a name this scan cannot vouch for is worse than no name at all.
    """
    write_task_at(board, "107-scheduled-ceiling-flip-gate-daily-record.md",
                  id=104, name="scheduled-ceiling flip-gate daily record",
                  frequency="daily", last_run=None, next_run=None)
    rec_at = _stamp(days=2).isoformat()
    _run_record(104, "run_104_20261101_162737", completed_at=rec_at)

    flagged = {e["id"]: e
               for e in fw._next_run_stalled(WorkQueue(tmp_path / "mismatch.db"))}
    assert 104 in flagged, (
        "a row with no next_run and a success record is exactly the shape #2342 "
        f"admitted, mismatched prefix or not: {sorted(flagged)}")
    entry = flagged[104]
    assert entry["name"] == "scheduled-ceiling flip-gate daily record", (
        "the scan is not being asked to correct the entry, only the alarm line: "
        f"{entry['name']!r}")

    msg = fw._nextrun_alert_message([entry])
    assert re.search(r"#104 \(", msg) is None, (
        f"the alarm still pairs the id with a name its own file does not carry: "
        f"{msg!r}")
    assert "#104 has no next_run" in msg, (
        f"the degrade has to keep saying what is wrong with the row, not just be "
        f"shorter: {msg!r}")
    assert rec_at.split("+")[0] in msg, (
        f"a bare id must not cost the reader the record the row is judged against: "
        f"{msg!r}")


def test_the_same_id_file_disagreement_degrades_the_other_two_stall_shapes(
        board, tmp_path):
    """Clause 2 (#3840): no shape may print a name the flagged id does not own.

    `_stall_line` interpolates `#{entry['id']} ({entry['name']})` three times — the
    unstamped line, the lost-completion line, and the plain-late line — so a check on
    one of them is a check on a sentence the fleet happens to be printing today. This
    node puts one mismatched file through each of the remaining two: #105's row lost a
    completion (a success record between `last_run` and `next_run`, #79's shape), and
    #106 is simply 25 h past a daily `next_run` with nothing holding it, which is the
    dispatch sentence #421 was built for. Both rows are on one board and one message,
    so a fix that only reached the first of the two shapes fails here.
    """
    write_task_at(board, "109-lost-completion.md", id=105, name="Retention Sweep",
                  frequency="daily",
                  last_run=_stamp(hours=26).isoformat(),
                  next_run=_stamp(hours=25).isoformat())
    _run_record(105, "run_105_20261006_051105",
                completed_at=_stamp(hours=20).isoformat())
    write_task_at(board, "110-plain-late.md", id=106, name="ArtCraft Repo Sync",
                  frequency="daily",
                  last_run=_stamp(hours=26).isoformat(),
                  next_run=_stamp(hours=25).isoformat())

    flagged = {e["id"]: e for e in fw._next_run_stalled(WorkQueue(tmp_path / "shapes.db"))}
    assert {105, 106} <= set(flagged), (
        f"both rows are past a daily next_run by more than the period: "
        f"{sorted(flagged)}")
    msg = fw._nextrun_alert_message([flagged[105], flagged[106]])

    for tid, name in ((105, "Retention Sweep"), (106, "ArtCraft Repo Sync")):
        assert re.search(rf"#{tid} \(", msg) is None, (
            f"#{tid} still prints `{name}`, which its own file "
            f"(109-/110-) does not declare: {msg!r}")
    # And the degrade did not come from the shapes never being reached: each line has
    # to still say the thing it exists to say, bare id and all.
    assert "row bookkeeping lost a completion" in msg, (
        f"the lost-completion shape is not reachable, so this node proves nothing "
        f"about it: {msg!r}")
    assert re.search(r"#106 is \d+\.\dh past its next_run", msg) is not None, (
        f"the plain-late shape is not reachable either: {msg!r}")


def test_an_id_that_matches_its_file_keeps_its_name_and_a_nameless_row_goes_bare(
        board, tmp_path):
    """Clause 3 (#3840): the healthy pair renders exactly as it does today.

    The half that keeps clauses 1 and 2 honest — a degrade that also fired on an
    id/name-agreeing entry would silence the one thing the alarm exists to say, and
    the #96/#79 tests above already assert the parenthesised form for a real board.
    #111 is the agreement: `111-task111.md` declares `id: 111, name: task111`, so the
    line is asserted as a WHOLE string, byte for byte as the pre-#3840 code printed
    it. #112 and #113 are the other half of the same rule: a row whose file declares
    no `name:` key at all, and one whose `name:` is empty, print bare `#112`/`#113` —
    today they print `#112 (None)`, which is a name the file does not declare in the
    one shape no hand-stamped id is needed to reach.
    """
    stamps = {"last_run": _stamp(hours=26).isoformat(),
              "next_run": _stamp(hours=25).isoformat()}
    write_task(board, 111, frequency="daily", **stamps)
    write_task(board, 112, frequency="daily", name=None, **stamps)
    write_task(board, 113, frequency="daily", name="", **stamps)

    flagged = {e["id"]: e for e in fw._next_run_stalled(WorkQueue(tmp_path / "agree.db"))}
    assert {111, 112, 113} <= set(flagged), (
        f"three rows are 25 h past a daily next_run: {sorted(flagged)}")

    agree = flagged[111]
    assert fw._stall_line(agree) == (
        f"#111 (task111) is {agree['hours']:.1f}h past its next_run "
        f"— nothing holds it; dispatch did not enqueue it"
    ), f"the line an id/name-agreeing entry prints moved: {fw._stall_line(agree)!r}"

    for tid in (112, 113):
        entry = flagged[tid]
        assert fw._stall_line(entry) == (
            f"#{tid} is {entry['hours']:.1f}h past its next_run "
            f"— nothing holds it; dispatch did not enqueue it"
        ), (f"a row whose file declares no name must print the bare id and nothing "
            f"else where the subject was: {fw._stall_line(entry)!r}")


# ── The lost-occurrence ledger (#2552) ───────────────────────────────────────
#
# `watermarks` is `PRIMARY KEY (source, key)`: one row per key, updated in place.
# That is why the pause itself is unanswerable after the fact — #2498 owns that
# half — and why the ledger below is keyed per OCCURRENCE rather than per task:
# "how many cycles did that hold cost" is only computable if each one is a row.
#
# The clock AND the zone are pinned, and both pins are load-bearing. The window is
# `preferred_hours`, machine-local hours (#1437 Defect B), and `autonomy
# ._local_tz()` answers with the zone of whatever box runs the suite — so WHICH
# occurrence `_window_losses` selects is a function of that zone and of the minute
# the suite runs. An earlier version of this section left both unpinned and read the
# recorded instants back through `_to_local`, which made the recorded HOURS true
# anywhere while leaving every row-count assertion below a matter of the machine.
# Pinned, the fixture is the 2026-10-10 incident carrying its own numbers, and the
# assertions name them exactly: at UTC-7 the window [22,23,0,1,2,3,4] is
# 2026-10-10T05:00Z -> 2026-10-10T12:00Z, the occurrence the hold really covered.

#: The box's own offset that week. The pause row's persisted `updated_at` is
#: 17:57:57Z, and the window it starved opened at 22:00 local the next morning —
#: which is 05:00Z only at UTC-7.
_INCIDENT_TZ = dt.timezone(dt.timedelta(hours=-7), "UTC-7")
#: The instant the release still had not come: 3 h 10 min after the window closed,
#: local hour 8 — the shape `_is_task_due` refused in.
_INCIDENT_NOW = dt.datetime(2026, 10, 10, 15, 10, tzinfo=dt.timezone.utc)
#: The persisted `(_pool, operator_paused).updated_at` of that hold, verbatim.
_INCIDENT_SINCE = "2026-10-09T17:57:57.490185+00:00"
#: Task #42's own window, read verbatim from ~/obsidian/autonomy/42-*.md.
_LOSS_WINDOW = [22, 23, 0, 1, 2, 3, 4]
#: The occurrence that hold starved, in both clocks it is written in.
_OCC_OPEN = "2026-10-10T05:00:00+00:00"      # 22:00 local on 2026-10-09
_OCC_CLOSE = "2026-10-10T12:00:00+00:00"     # 05:00 local on 2026-10-10
_OCC_KEY = "window_lost:42:2026-10-09T22:00"


def _ledger_keys(q) -> list[str]:
    """Every loss row in the store, and nothing else.

    `WINDOW_LOSS_WM_SOURCE` is the source the scheduled-task source already uses for
    its other watermarks — `nextrun_alerted_at` lives under it — so the ledger's own
    namespace is the key's prefix, and a whole-source listing would count the alarm's
    stamps beside the losses."""
    return sorted(k for k in q.wm_keys(autonomy.WINDOW_LOSS_WM_SOURCE)
                  if k.startswith(autonomy.WINDOW_LOSS_WM_PREFIX))


def _held_over_a_closed_window(tmp_path, board, monkeypatch, *, held=True):
    """The 2026-10-10 board: task 42, its window closed, the pool held across it.

    Clock, zone and local hour are pinned to the incident's (`_utcnow`,
    `_local_tz`, `_local_hour`), so the occurrence `_window_losses` selects is the
    one named in `_OCC_*` on any box at any minute. `held=False` is the same board
    with no operator pause row at all.

    The hold is seeded the way the release leaves it: the queue's
    `(_pool, operator_paused)` row, whose `updated_at` IS the since-instant
    (`workers/pool.py:550-580`), aged with raw SQL because `wm_set` cannot age a
    row through the public API — the very workaround `wm_updated_at`'s own
    docstring names. So the assertion beside it measures the incident's shape, not
    a fixture invented for the test. And because that `since` is the incident's
    real one, it lands AFTER the two earlier occurrences inside the recorder's
    lookback had opened: a block that began inside an occurrence left that
    occurrence unblocked minutes, and the recorder must not claim it as their
    cause — which is what `keys == [_OCC_KEY]` then measures.
    """
    import workers.pool as pool_mod

    monkeypatch.setattr(autonomy, "_utcnow", lambda: _INCIDENT_NOW)
    monkeypatch.setattr(autonomy, "_local_tz", lambda: _INCIDENT_TZ)
    # 15:10Z read at UTC-7. `_is_preferred_hour` evaluates the window against
    # `_local_hour()` rather than the instant it is given (#2552's own finding), so
    # the hour is pinned apart from the clock; 8 is the hour the 10-10 refusal
    # actually evaluated, and it is outside the window.
    monkeypatch.setattr(autonomy, "_local_hour", lambda: 8)
    # `last_run` is the nightly reflection's last completion before the loss (two
    # days, so the elapsed gate is satisfied) and `next_run` the retry stamp its
    # file carried when the window closed.
    write_task(board, 42, preferred_hours=_LOSS_WINDOW,
               last_run="2026-10-08T09:18:03+00:00",
               next_run="2026-10-09T09:18:03+00:00")
    q = WorkQueue(tmp_path / "loss.db")
    if held:
        q.wm_set(pool_mod.PAUSE_WM_SOURCE, pool_mod.PAUSE_WM_KEY, "1")
        conn = sqlite3.connect(str(tmp_path / "loss.db"))
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (_INCIDENT_SINCE,
                      pool_mod.PAUSE_WM_SOURCE, pool_mod.PAUSE_WM_KEY))
        conn.commit()
        conn.close()
    return q


def test_a_window_closed_under_a_hold_is_recorded_with_every_name_it_owes(
        tmp_path, board, monkeypatch):
    """Clause 4. The record names the task, the occurrence and the block, durably.

    Durable means the same table the pause lives in — `watermarks` — so a reader
    holding `workers.db` and no log can answer which cycles a hold cost. On 2026-10-10
    the loss existed only as prose in `memory/2026-10-10.md:22`, 17 hours after the
    window closed, from an alarm structurally one period late; this row is the
    machine-readable half that was missing.
    """
    q = _held_over_a_closed_window(tmp_path, board, monkeypatch)
    rows = fw._window_losses(q)

    assert [r["task_id"] for r in rows] == [42], rows
    row = rows[0]
    assert row["name"] == "task42"
    assert row["window_hours"] == "00-04,22-23", row

    # The occurrence, named exactly: the UTC instants the row carries, and the
    # local hours the window was declared in. The length is the window's own.
    assert row["window_open"] == _OCC_OPEN, row
    assert row["window_close"] == _OCC_CLOSE, row
    o = dt.datetime.fromisoformat(row["window_open"])
    c = dt.datetime.fromisoformat(row["window_close"])
    assert autonomy._to_local(o).hour == 22, row
    assert autonomy._to_local(c).hour == 5, row
    assert c - o == dt.timedelta(hours=len(_LOSS_WINDOW)), row
    assert row["recorded_at"] == _INCIDENT_NOW.isoformat(), row

    keys = _ledger_keys(q)
    # One row, for the one occurrence the hold covered. The two earlier
    # occurrences inside the lookback opened before the hold began, and the
    # key's own local opening hour is what tells them apart.
    assert keys == [_OCC_KEY], keys
    persisted = json.loads(q.wm_get(autonomy.WINDOW_LOSS_WM_SOURCE, keys[0]))
    assert persisted == row, "what the tick returned is not what is on disk"


def test_the_record_names_the_block_and_outlives_the_catch_up_it_granted(
        tmp_path, board, monkeypatch):
    """Clause 4's other half: the pause's own `since`, and a row the run does not eat.

    `pause_since` is the `(_pool, operator_paused)` row's `updated_at` read back — the
    block's identity, not a description of it. And the row survives the completion it
    authorised: what expires is the authorisation, which rides on the task's own
    `last_run`, never the record of the loss.
    """
    import workers.pool as pool_mod

    q = _held_over_a_closed_window(tmp_path, board, monkeypatch)
    rows = fw._window_losses(q)
    assert len(rows) == 1
    assert rows[0]["pause_since"] == _INCIDENT_SINCE, rows[0]
    assert rows[0]["pause_since"] == pool_mod.operator_pause_state(q)["since"], (
        "the record must name the block's own since-instant, not a restatement")

    before = q.wm_get(autonomy.WINDOW_LOSS_WM_SOURCE, _OCC_KEY)

    # The catch-up runs: 3 h 09 min after the occurrence closed, so the completion
    # stamp post-dates it. Nothing else about the task moved.
    write_task(board, 42, preferred_hours=_LOSS_WINDOW,
               last_run="2026-10-10T15:09:00+00:00",
               next_run="2026-10-10T22:00:00-07:00")
    assert fw._window_losses(q) == [], (
        "a task that has run since the window closed was recorded as a fresh loss")
    assert q.wm_get(autonomy.WINDOW_LOSS_WM_SOURCE, _OCC_KEY) == before, (
        "the ledger row was rewritten or removed by the very run it authorised; it "
        "is the record of what was lost, not a token the fix consumes")

    # Same store redirect the scheduler tests use, so the row is read by
    # `window_catch_up_row` the way the engine reads it.
    monkeypatch.setattr("workers.queue.configured_db_path",
                        lambda: tmp_path / "loss.db")
    task = [t for t in autonomy._all_runnable_tasks() if t.get("id") == 42][0]
    assert autonomy.window_catch_up_row(task, now=_INCIDENT_NOW) is None, (
        "the grant survived the run it granted: a standing out-of-window bypass")


def test_no_loss_is_recorded_without_a_block_covering_the_occurrence(
        tmp_path, board, monkeypatch):
    """No witnessed block, no row, nothing to authorise.

    Every row in this ledger is a licence to dispatch outside a window, so writing
    one where the queue names no hold would widen that window by the back door — the
    move the item forbids in its own constraints. A task unrun because it failed, or
    because it simply ran inside the window, must produce nothing here.
    """
    q = _held_over_a_closed_window(tmp_path, board, monkeypatch, held=False)
    assert fw._window_losses(q) == []
    assert _ledger_keys(q) == [], (
        "a loss row appeared with no block on the queue to cover the occurrence")


class _LedgerUnreadable:
    """A queue that answers every watermark read but the loss ledger's.

    Delegation is the point. `operator_pause_state` swallows its own failures and
    reports "not held" (`workers/pool.py:571-575`), so a queue that raised on EVERY
    read would be turned away at `_window_losses`' own early exit and the test
    below would be grading pool's guard instead of the recorder's. Only the loss
    ledger's source refuses, and `refused` records the keys it refused, so the test
    can also see that the recorder reached the ledger at all.
    """

    def __init__(self, real):
        self._real = real
        self.db_path = real.db_path
        self.refused: list[str] = []

    def wm_get(self, source, key):
        if source == autonomy.WINDOW_LOSS_WM_SOURCE:
            self.refused.append(key)
            raise sqlite3.OperationalError("database is locked")
        return self._real.wm_get(source, key)

    def wm_updated_at(self, source, key):
        return self._real.wm_updated_at(source, key)

    def wm_keys(self, source):
        return self._real.wm_keys(source)

    def wm_set(self, source, key, value, **kw):
        if source == autonomy.WINDOW_LOSS_WM_SOURCE:
            self.refused.append(key)
            raise sqlite3.OperationalError("database is locked")
        return self._real.wm_set(source, key, value, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


async def test_the_recorder_runs_from_the_tick_and_never_silences_the_alarms(
        tmp_path, board, monkeypatch):
    """The wiring: a recorder nothing calls is a file format, not a feature.

    `_window_losses` runs from `tick`, ahead of the stall alarms. Two things about
    that call are observable and both are asserted: the row it owes lands in the
    store, and the alarm sharing the tick still reaches a person — the new call sits
    between `tick` and the `next_run` detector, so a ledger write that cost the
    alarm its alert would show up here as an empty list. The incident board puts
    task 42 a period past its own `next_run`, so the alarm has something to say, and
    the streak starts below the threshold, so it says it on exactly the fifth tick.

    The second half is the failure mode: the same board with a ledger whose reads and
    writes both explode. `refused` proves the recorder reached that ledger — the
    refusal is on the loss path inside `_window_losses`, not on the pause read that
    precedes it — and the swallow is what the empty return and the tick that does not
    raise measure. #1682 is an alarm that could not report its own silencing; a loss
    ledger that skipped both stall alarms would repeat it.
    """
    _pacing_constants_unchanged()
    q = _held_over_a_closed_window(tmp_path, board, monkeypatch)
    assert [e["id"] for e in fw._next_run_stalled(q)] == [42], (
        "the incident board is invisible to the `next_run` detector, so the alert "
        "count below would measure a fixture rather than the alarm")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0, nextrun_streak=0,
                                  nextrun_alerted_at=None)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS - 1):
        await fw.tick(q)
    assert alerts == [], (
        f"the alarm fired before its own {fw._STALL_NEXTRUN_TICKS} ticks, or the "
        f"ledger write changed its pacing: {alerts}")
    await fw.tick(q)
    assert len(alerts) == 1 and "42" in alerts[0], (
        f"the tick that records a lost occurrence silenced the stall alarm: {alerts}")
    assert _ledger_keys(q) == [_OCC_KEY], (
        "the recorder never ran from the tick")

    broken = _LedgerUnreadable(q)
    assert fw._window_losses(broken) == [], (
        "the recorder let a locked ledger escape: the tick that cannot write a loss "
        "row would also skip both stall alarms, which is #1682's silence")
    assert broken.refused == [_OCC_KEY], (
        "the recorder never reached the loss ledger — the exception was raised on a "
        "path some other guard already covers, so the line above graded that guard "
        "instead of `_window_losses`' own")
    await fw.tick(broken)
    assert len(alerts) == 1, (
        f"a second alert arrived once the ledger began refusing: {alerts}")


# ---------------------------------------------------------------------------
# #2615 clause 4 — the stall alarm names the holder kind the journal records.
# ---------------------------------------------------------------------------


def _held_watchdog_queue(tmp_path, *, kind: str):
    """A real workers.db whose pool is held by `kind`, as the alarm will find it."""
    from workers.pool import WorkerPool as _WP
    from workers.queue import WorkQueue as _WQ

    q = _WQ(tmp_path / "workers.db")
    _WP(q, slots=1).pause(True, holder_kind=kind)
    return q


def test_the_stall_alarm_names_the_kind_of_hold_and_keeps_its_hours(tmp_path):
    """Clause 4: a person's hold and a machine's hold must not read as one sentence.

    The sentence used to be `the worker pool is PAUSED by operator` with the hours
    and the since-instant — and `operator_pause_state` already returned the kind,
    unread. That is the gap #2498's findings named as still owed: a reader could not
    tell "someone halted this on purpose" from "a process died holding the fleet",
    which is the one distinction that decides whether to resume it. The hours and the
    instant stay, because they are why the alarm fires at all; the kind is added,
    read from the same row the hold journal takes its `holder_kind` from.
    """
    import re

    person = fw._operator_pause_clause(_held_watchdog_queue(tmp_path / "p", kind="person"))
    machine = fw._operator_pause_clause(_held_watchdog_queue(tmp_path / "m", kind="machine"))

    assert "PAUSED by operator" in person and "PAUSED by operator" in machine, (
        f"{person}\n{machine}")
    assert "(person hold)" in person, person
    assert "(machine hold)" in machine, machine
    assert person != machine, "the two kinds read identically; the clause says nothing"
    for clause in (person, machine):
        assert re.search(r"held \d+\.\d h since ", clause), (
            f"the duration and the since-instant must survive: {clause}")


def test_the_stall_alarm_reads_the_kind_from_the_row_not_from_a_second_counter(tmp_path):
    """No new alarm, no second stall counter: the clause is one read of one row.

    The hold is aged with raw SQL because `wm_set` cannot age a row through the
    public API — the same workaround `wm_updated_at`'s docstring names — so the
    hours the alarm prints are derived from the row's `updated_at`, exactly as before
    this change. A pre-#2498 database with no holder row at all still alarms, and
    alarms as a person's hold, because that is `HOLDER_DEFAULT` and the safe reading.
    """
    import sqlite3

    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE, WorkerPool as _WP
    from workers.queue import WorkQueue as _WQ

    q = _WQ(tmp_path / "workers.db")
    _WP(q, slots=1).pause(True, holder_kind="machine")
    since = "2026-10-10T06:24:42+00:00"
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (since, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
        conn.commit()

    clause = fw._operator_pause_clause(q)
    assert "(machine hold)" in clause, clause
    assert since in clause, f"the since-instant must be quoted verbatim: {clause}"

    legacy = _WQ(tmp_path / "legacy.db")
    legacy.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_KEY, "1")
    assert "(person hold)" in fw._operator_pause_clause(legacy), (
        "a database with no holder row alarms as the kind that is never auto-released")


# ── #2692 — the queue-age clause names its source, and an outranked wait says so ──
#
# The command this section's premise rests on, run again on 2026-10-14 against the live
# logs (`~/lloyd-data/logs/server.err*`, eleven rotated files). The second grep is the
# load-bearing part: every post is written TWICE, once as this module's ERROR line and
# once as a `lloyd-server: discord_alert` echo of the same text, so the bare first grep
# counts 44 LINES for 22 POSTS and any figure read off it is double the truth.
#
#   grep -hF 'autonomy scheduler may be stalled' server.err* | grep -F 'fleet_watchdog:'
#
# It answers 22 posts of the due-ness alarm, and 18 of those 22 are the age-only sentence
# — no source named — running from 2026-10-11 16:17:42 (185 min) through
# 2026-10-12 23:58:32 (915 min) to 2026-10-14 02:05:42 (196 min), which is to say it was
# still firing six hours before this line was written. The four files the item grepped
# (`server.err{,.1,.2,.3}`) hold 5 of the 18; the 915 min one is in `server.err.4`.
#
# Two independent signals say those 18 were not stalls. First, the ages FALL across
# consecutive posts on 2026-10-13 — 892, 570, 456, then 185 min — and a head age can only
# fall if the head row is being claimed and replaced by a younger one; a stalled pool's
# head age rises monotonically. Second, the shape on the queue itself: an `owed-check` row
# at priority 72 waiting while the pool drains work from the eleven sources whose rows ALL
# sit numerically above it (max(priority) below 72 for every one; no source spans 72, and
# no row in the store is at priority 1 or 2 — the `priority=1`/`priority=2` arguments at
# workers/sources/autotriage.py:1240 and owed_check.py:358 belong to
# `run_prompt_in_session`, which is the model-request priority of the session, not the
# priority of a queue row, so they are not in this ranking at all). The
# alarm held the source name in hand — `pending_wait_by_source()`
# is keyed by source, and the max that produces the number is taken over its VALUES — and
# threw the key away one line before printing it.


#: The config number pinned here rather than inherited, unchanged from the live value
#: read through the loader on 2026-10-14:
#: `workers.sources.get_sources_config()["scheduled-task"]["max_duration_seconds"]` is
#: 3600, and `fw._max_duration_seconds()` still returns 3600. It is no longer what the
#: starving clause weighs: since #4506 the threshold AND the claim window below are
#: `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` — 21 600 s = 360 min, the same 6 h the claim
#: path's aging dead band is defined from — so the value stays pinned here only to keep
#: the config read itself deterministic, and every age in this section clears the bound.
_STARVE_MAX_DURATION_S = 3600
_STARVE_WINDOW_MIN = MAX_LEGITIMATE_QUEUE_WAIT_SECONDS // 60

#: Both ages below are real posts, not round numbers: 915 min is the 2026-10-12 23:58:32
#: line (`server.err.4`), 456 min the 2026-10-13 10:14:02 one. The older is the head the
#: clause has to name, the younger a `scheduled-task` row, so the alarm's own source is
#: waiting too and naming the familiar one instead of the oldest is a visible failure.
_STARVE_HEAD_MIN = 915
_STARVE_YOUNGER_MIN = 456


def _starve_config(monkeypatch):
    """Pin `max_duration_seconds` to the live 3600 s, whatever the box's
    `sources.yaml` says on the day the test runs.

    Since #4506 this no longer sets the starvation window — that is
    `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS`, 360 min — but the field is still read, still by
    name, and a node that let it drift would be grading some other box's config."""
    monkeypatch.setattr(
        sources, "get_sources_config",
        lambda: {"scheduled-task":
                 _NoEnabledKeyConfig({"max_duration_seconds": _STARVE_MAX_DURATION_S})},
        raising=False)


def _age_queued_row(q, *, row_id: int, minutes: int) -> None:
    """Wind a queued row's `enqueued_at` back, because the age IS the fixture and
    `WorkQueue.enqueue` stamps it from the wall clock on every public write."""
    aged = (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(minutes=minutes)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (aged, row_id))
        conn.commit()


def _claim_rows(q, *, source: str, n: int, age_min: int = 0,
                hold: tuple[str, ...] = ("owed-check", "scheduled-task")) -> None:
    """Have the pool claim `n` rows of one source, `age_min` minutes in the past.

    Through `claim_next`, not raw SQL: `claimed_at` is that method's column to write in
    `workers/queue.py`, so the fixture leaves the same trace a real worker does —
    state `claimed`, `claimed_at` stamped, `attempts` bumped. `hold` are the sources
    whose rows must stay queued: it keeps the starving heads unclaimed, which is the
    whole state under test — work going out of the queue past a row that stays. The
    rows this claims are at priority 55 and the held head at 72, so the head is never
    the one handed out even when its own source is the one being drained. Only
    `claimed_at` is wound back, and only when `age_min` says so, because the age of
    that column is the second half of the fixture.
    """
    for i in range(n):
        assert q.enqueue(source=source, kind=f"{source}:row",
                         payload={"i": i}, priority=55) is not None
    for _ in range(n):
        item = q.claim_next("w-2692", exclude_sources=list(hold))
        assert item is not None and item.source == source, (
            f"the pool did not hand out a {source} row, so the claim evidence this "
            f"section turns on was never written: {item}")
    if age_min:
        aged = (dt.datetime.now(dt.timezone.utc)
                - dt.timedelta(minutes=age_min)).isoformat()
        with sqlite3.connect(str(q.db_path)) as conn:
            conn.execute("UPDATE queue SET claimed_at=? WHERE source=?",
                         (aged, source))
            conn.commit()


def _starve_head(q: WorkQueue) -> int:
    """Put the waiting row on the board and wind its age to the one that posted.

    Separate from `_starved_board_queue` because one fixture has to build the claims
    BEFORE this row exists: `claim_next` ranks on the EFFECTIVE priority, and the
    aging credit (#2496, 15 points per 6 h) pulls a 915 min row from 72 down to ~34,
    above everything fresh — so an aged head cannot be walked past from the same
    source, and the state where a source claims rows while its own head waits is only
    reachable by ageing the head after those claims are made.
    """
    head = q.enqueue(source="owed-check", kind="owed-check:clause",
                     payload={"item_id": 2690, "apply": True}, priority=72)
    _age_queued_row(q, row_id=head, minutes=_STARVE_HEAD_MIN)
    return head


def _starved_board_queue(tmp_path, name: str, *, head: bool = True) -> WorkQueue:
    """A queue in the state that produced the five false posts, and nothing else.

    An `owed-check` head at priority 72 (the live figure on 2026-10-14: five
    `owed-check` rows queued at 72, oldest 171 min) aged 915 min, and a younger aged
    `scheduled-task` row, so the alarm's own source is waiting too and the clause has
    to pick the OLDER one rather than the familiar one. No claims here — each node
    adds its own — and no task file, so `_grossly_overdue` and `_next_run_stalled`
    answer nothing and every alert counted below is the due-ness starve clause.
    `head=False` builds the same board one step earlier, for a fixture that has to
    claim rows before the head is old enough to win them.
    """
    q = WorkQueue(tmp_path / name)
    if head:
        _starve_head(q)
    younger = q.enqueue(source="scheduled-task", kind="heartbeat", payload=None)
    _age_queued_row(q, row_id=younger, minutes=_STARVE_YOUNGER_MIN)
    if head:
        _assert_starving(q)
    return q


def _assert_starving(q: WorkQueue) -> None:
    """The fixture's two standing premises, checked wherever the board is finished."""
    assert (fw._queue_starving(q, _STARVE_MAX_DURATION_S)
            > MAX_LEGITIMATE_QUEUE_WAIT_SECONDS), (
        f"a {_STARVE_HEAD_MIN} min head is not starvation at the "
        f"{MAX_LEGITIMATE_QUEUE_WAIT_SECONDS // 3600} h bound, so no alert below could "
        "fire — the bound is no longer 3 x `max_duration_seconds` (#4506)")
    assert fw._grossly_overdue(q) == [] and fw._next_run_stalled(q) == [], (
        "the board is not empty of task-side findings, so an alert counted below "
        "would not be attributable to the due-ness starve clause")


async def test_an_outranked_wait_names_its_source_and_says_priority_starvation(
        board, monkeypatch, tmp_path):
    """Clauses 1 + 2: the line names the waiting source, and blames the priority order.

    The state is the live one: an `owed-check` head 915 min old, three `autotriage`
    rows claimed inside the window the clause weighs with (360 min since #4506, 180 min
    before it), and nothing else wrong with the fleet. At
    base this posts `autonomy scheduler may be stalled: oldest claimable queue item is
    915 min old` — which names no source and accuses the one process the evidence
    clears, because three rows went out of that queue inside the window.
    """
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "outranked.db")
    _claim_rows(q, source="autotriage", n=3)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected exactly the one due-ness alert: {alerts}"
    msg = alerts[0]
    assert "owed-check" in msg, (
        f"the clause still does not say which source is waiting: {msg}")
    assert f"{_STARVE_HEAD_MIN} min old" in msg, (
        f"the age of the waiting row left the clause, and it is the symptom a reader "
        f"acts on: {msg}")
    assert "outranked" in msg and "priority" in msg, (
        f"the clause does not attribute the wait to the priority order: {msg}")
    assert "stalled" not in msg.lower(), (
        f"the word that accuses the scheduler survived on a board where the pool "
        f"claimed three rows inside the window: {msg}")
    assert "autotriage" in msg, (
        f"the clause does not name the work being claimed ahead of the wait: {msg}")
    assert f"inside {_STARVE_WINDOW_MIN} min" in msg, (
        f"the clause does not bound the claim it counts with the window it weighed them "
        f"in, and without the {_STARVE_WINDOW_MIN} min a reader cannot "
        f"tell an outranked queue from a stalled one: {msg}")


async def test_a_wait_with_nothing_claimed_in_the_window_keeps_today_s_sentence(
        board, monkeypatch, tmp_path):
    """Clause 3's half that lives here: no claims in the window, today's bytes.

    Same board, same ages, the only difference being that the three `autotriage`
    claims sit at 400 min — 40 min outside the 360 min window the clause has weighed
    with since #4506, so nothing proves the pool is
    taking work, and the alarm has to keep the sentence
    `agent-services/guardian/detect.py:336` watches. Character for character,
    including the absence of the source name: an attribution this file cannot
    establish must not leak into the genuine-stall case.
    """
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "unclaimed.db")
    _claim_rows(q, source="autotriage", n=3, age_min=400)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert alerts == ["autonomy scheduler may be stalled: "
                      f"oldest claimable queue item is {_STARVE_HEAD_MIN} min old"], (
        f"a genuine stall — nothing claimed inside the window — stopped printing the "
        f"sentence the guardian watch keys on: {alerts}")


#: How long the hold in the #4530 nodes below has been open, and where its board's
#: claims sit relative to it. 56 min is not a round number: the post at
#: `~/obsidian/memory/2026-11-22.md:18` printed `held 0.9 h`, and of the 64 claims in
#: that alert's own window the newest was stamped 21:07:07.829403+00:00, ten minutes
#: BEFORE the hold opened at 21:17:25.838782+00:00 — so 120 min is a claim the 360-min
#: window counts and the hold excludes, and 20 min is one a held pool should never have
#: made and must still be accused of.
_HOLD_OPENED_MIN = 56
_CLAIM_BEFORE_HOLD_MIN = 120
_CLAIM_AFTER_HOLD_MIN = 20


def _hold_opened_minutes_ago(q: WorkQueue, *, minutes: int) -> str:
    """Engage a real person hold and wind its opening instant back `minutes`.

    `WorkerPool.pause` stamps the watermark from the wall clock, so the age is raw SQL
    on the row `operator_pause_state` reads `since` from — the same workaround
    `wm_updated_at`'s docstring names and the hold-clause nodes above use. The value is
    read back through `operator_pause_state` and asserted, because the alternative is a
    fixture whose aging silently failed: with a hold opened a second ago the claims
    below would fall outside it for the wrong reason, and clause 1 would pass proving
    nothing about a 56-minute window.
    """
    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE, WorkerPool
    from workers.pool import operator_pause_state

    WorkerPool(q, slots=1).pause(True, holder_kind="person")
    opened = (dt.datetime.now(dt.timezone.utc)
              - dt.timedelta(minutes=minutes)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (opened, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
        conn.commit()
    state = operator_pause_state(q)
    assert state["paused"] and state["since"] == opened, (
        f"the hold is not 56 min old, it is {state['since']!r} vs {opened!r}, so the "
        f"window this board is supposed to straddle is not the one being weighed")
    return opened


def _board_held_since_with_claims(tmp_path, name: str, *, claim_age_min: int):
    """The 2026-11-22 22:13Z state as one `workers.db`: starving head, person hold,
    and claims that exist only on one side of the hold's opening instant.

    Order is the fixture. The claims are made first because `claim_next` is not
    pause-aware (`workers/queue.py` never reads the watermark), which is what lets a
    node place a claim relative to a hold the pool itself would never have made; the
    head is aged last for the reason `_starve_head` gives. `claim_age_min` is the only
    lever: above `_HOLD_OPENED_MIN` every claim predates the hold, below it the pool
    really did claim while held.
    """
    q = _starved_board_queue(tmp_path, name, head=False)
    _claim_rows(q, source="autotriage", n=3, age_min=claim_age_min)
    opened = _hold_opened_minutes_ago(q, minutes=_HOLD_OPENED_MIN)
    _starve_head(q)
    _assert_starving(q)
    return q, opened


async def test_a_hold_whose_claims_all_predate_it_is_not_called_priority_starvation(
        board, monkeypatch, tmp_path):
    """Clause 1: a person hold wins the sentence over a claim count made of history.

    At base this posts `queue behind higher-priority work: the owed-check stream has a
    claimable row 915 min old — priority starvation: ... 3 autotriage rows claimed
    inside 360 min`, and the same line then carries "claims are held by that pause, not
    by this scheduler" — one sentence accusing priority and then naming the pause. The
    6 h look-back is the only reason that lie has an end: it dies when the window slides
    past the hold, which is why the 8.0 h and 12.9 h lines of the same hold (`memory/
    2026-11-22.md:20`, `memory/2026-11-23.md:12`) carry the hold clause alone.
    """
    _starve_config(monkeypatch)
    q, opened = _board_held_since_with_claims(
        tmp_path, "held-history.db", claim_age_min=_CLAIM_BEFORE_HOLD_MIN)
    # The premise that makes this a regression and not an empty board: the claims ARE
    # inside the window the clause used to weigh, so only the hold bound removes them.
    inside_old_window = q.claims_by_source(
        (dt.datetime.now(dt.timezone.utc)
         - dt.timedelta(seconds=MAX_LEGITIMATE_QUEUE_WAIT_SECONDS)).isoformat(),
        exclude_source="owed-check")
    assert inside_old_window, (
        "no source claimed inside the 360 min window, so this board proves nothing "
        "about a claim the hold's opening instant is supposed to exclude")

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected exactly the one due-ness alert: {alerts}"
    msg = alerts[0]
    assert "priority starvation" not in msg and "outranked" not in msg, (
        f"the accusation survived on a board whose only claims predate the hold that "
        f"stopped them: {msg}")
    assert msg.startswith("autonomy scheduler may be stalled: "), (
        f"this is the prefix `agent-services/guardian/detect.py:336` watches and the "
        f"daily-note family matches; a hold's own silence must not cost the alarm its "
        f"chronic signature: {msg}")
    assert f"{_STARVE_HEAD_MIN} min old" in msg, (
        f"the wait is a true reading of a real row and stays quoted whatever the cause "
        f"clause says: {msg}")
    assert "PAUSED by operator (person hold)" in msg and opened in msg, (
        f"the hold clause with its opening instant is the sentence a reader can act "
        f"on: {msg}")


async def test_no_hold_engaged_leaves_the_accusation_and_its_window_byte_for_byte(
        board, monkeypatch, tmp_path):
    """Clause 2 (first half): with nothing held, the bound is inert to the byte.

    Pinned as a whole-message equality rather than substring checks, because the risk
    of this change is a word moving in the sentence the guardian cites. The second half
    of the clause — a board with NOTHING claimed in the window still posting
    `autonomy scheduler may be stalled: oldest claimable queue item is … min old` — is
    pinned by `test_a_wait_with_nothing_claimed_in_the_window_keeps_today_s_sentence`
    in this file, and by
    `tests/test_autonomy_scheduler.py::test_a_starving_queue_with_no_pause_alerts_byte_identically`
    across the process seam to `tick`.
    """
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "unheld.db")
    _claim_rows(q, source="autotriage", n=3)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected exactly the one due-ness alert: {alerts}"
    assert alerts[0] == (
        f"queue behind higher-priority work: the owed-check stream has a claimable "
        f"row {_STARVE_HEAD_MIN} min old — priority starvation: it is outranked by "
        f"higher-priority work, 3 autotriage rows claimed inside "
        f"{_STARVE_WINDOW_MIN} min"), (
        f"an unheld board's bytes moved: {alerts[0]}")


async def test_a_hold_the_pool_claimed_under_is_still_accused_with_its_own_window(
        board, monkeypatch, tmp_path):
    """Clause 3: the bound excludes history, never a live count — and the printed
    minutes move with the window that was weighed.

    Same builder, claims at 20 min, hold opened 56 min ago: the pool is holding the
    fleet and claiming anyway, which is the anomaly worth a page. `#4506`'s rule is what
    makes the printed figure part of this clause — a 56-minute window must not be
    accused of 360 minutes, because that is the count and the sentence being about two
    intervals again.
    """
    _starve_config(monkeypatch)
    q, opened = _board_held_since_with_claims(
        tmp_path, "held-claiming.db", claim_age_min=_CLAIM_AFTER_HOLD_MIN)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected exactly the one due-ness alert: {alerts}"
    msg = alerts[0]
    assert "priority starvation" in msg and "outranked" in msg, (
        f"a hold under which rows really were claimed lost its accusation: {msg}")
    assert msg.startswith("queue behind higher-priority work: "), msg
    assert f"claimed inside {_HOLD_OPENED_MIN} min" in msg, (
        f"the sentence is not quoting the window it weighed, which since the hold bound "
        f"is `{_HOLD_OPENED_MIN}` min and not `{_STARVE_WINDOW_MIN}`: {msg}")
    assert f"inside {_STARVE_WINDOW_MIN} min" not in msg, (
        f"the constant `{_STARVE_WINDOW_MIN}` outlived the shorter window it no longer "
        f"describes: {msg}")
    assert "PAUSED by operator (person hold)" in msg and opened in msg, (
        f"the accusation and the hold have to be readable in one line: {msg}")


async def test_a_hold_read_that_raises_falls_back_to_the_accusation_never_to_silence(
        board, monkeypatch, tmp_path):
    """Clause 4: a database hiccup cannot turn an outranked wait into a held pool.

    The direction of the fallback is the whole clause. Returning "" on a failed hold
    read would print `autonomy scheduler may be stalled: ` plus nothing, sending someone
    to Mission Control to release a hold that is not engaged; the bound is therefore
    computed BEFORE the claims read and dropped, not applied, when the read fails, so
    the board falls back to the accusation it proved for itself — and the alert is still
    posted, because an alarm that cannot report its own silencing is not an alarm.
    """
    from workers import pool as pool_mod

    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "hold-read-raises.db")
    _claim_rows(q, source="autotriage", n=3)

    def _raising(_q):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pool_mod, "operator_pause_state", _raising)
    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, (
        f"a failed hold read silenced the due-ness alert: {alerts}")
    msg = alerts[0]
    assert msg.startswith("queue behind higher-priority work: "), (
        f"a failed hold read changed an outranked wait into a stall sentence: {msg}")
    assert ("priority starvation" in msg
            and f"inside {_STARVE_WINDOW_MIN} min" in msg), (
        f"the fallback did not restore today's accusation with today's window: {msg}")


async def test_claims_by_the_waiting_source_itself_do_not_explain_the_wait(
        board, monkeypatch, tmp_path):
    """The exclusion that keeps this an attribution and not an excuse.

    If the head's OWN source were claiming rows while the head sat unclaimed, that is
    not priority starvation — `claim_next` takes the best-ranked claimable row, so a
    same-source claim past an older sibling is the anomaly, not the alibi. The claims
    read therefore excludes the waiting source, and the alarm stays the honest
    accusation it is today.
    """
    _starve_config(monkeypatch)
    # The claims are `owed-check`'s own, which is the case that must NOT be read as
    # someone else being ahead of it, so they are made first and the head is aged in
    # afterwards — see `_starve_head` for why the order is forced.
    q = _starved_board_queue(tmp_path, "self-claimed.db", head=False)
    _claim_rows(q, source="owed-check", n=2, hold=("scheduled-task",))
    _starve_head(q)
    _assert_starving(q)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, alerts
    msg = alerts[0]
    assert "priority starvation" not in msg, (
        f"the waiting source's own claims were read as proof that someone else is "
        f"ahead of it: {msg}")
    assert msg == ("autonomy scheduler may be stalled: "
                   f"oldest claimable queue item is {_STARVE_HEAD_MIN} min old"), msg


async def test_the_starvation_wording_still_posts_once_and_spends_the_instant(
        board, monkeypatch, tmp_path):
    """Clause 4: attribution, never suppression — one alert, cooldown spent, restart quiet.

    Everything clause 2 changes is the WORDS. The alert still goes exactly once, the
    instant still lands on the queue under the due-ness key BEFORE the send (the
    #1704 ordering), and a second process with a fresh `_state` over the same starving
    queue still has nothing to say — the persistence #2662 added, re-pinned on the new
    wording rather than inherited from the old one.
    """
    _pacing_constants_unchanged()
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "starved-cooldown.db")
    _claim_rows(q, source="autotriage", n=3)

    first = _fresh_process_state(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"the starvation wording did not post exactly one alert: {alerts}")
    assert "owed-check" in alerts[0] and "stalled" not in alerts[0].lower(), alerts[0]
    posted = first["stall_alerted_at"]
    assert posted is not None, (
        "the starvation wording posted without recording the instant, so the next "
        "process is handed a fresh 6 h — the exact defect #2662 closed")

    rows = _durable_alert_instants(WorkQueue(q.db_path))
    assert [(k, v) for k, v in rows if k == fw._STALL_WM_KEY] == [(fw._STALL_WM_KEY,
                                                                  posted)], (
        f"the due-ness instant is not the one a person was told about: {rows}")

    second = _fresh_process_state(monkeypatch)
    assert second["stall_alerted_at"] is None, (
        "the fixture did not hand the second process a fresh cooldown")
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(q)
    assert len(alerts) == 1, (
        f"a process with a fresh `_state` re-posted the starvation alert inside "
        f"{fw._STALL_ALERT_INTERVAL_SECONDS}s of the first: {alerts}")


async def test_the_source_attribution_is_read_on_the_alert_path_and_never_per_tick(
        board, monkeypatch, tmp_path):
    """A call-count rail: the claim read belongs to the alert, not to the tick.

    `_operator_pause_clause` earned its "computed on the alert path only" line because
    the watchdog ticks every minute and an alarm that costs a database read per tick is
    an alarm that quietly becomes the tick's dominant cost. The starvation clause reads
    `queue.claimed_at`, and `claimed_at` has no index of its own, so that read is a scan
    of the `queue` table — 9,520 rows on this box 2026-10-14. A healthy tick must not
    pay it, and a cooled-down tick must not either: the cooldown zeroes `starving` before
    the message is built, and a finding nobody is being told about has no source to look
    up.
    """
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "alert-path.db")
    _claim_rows(q, source="autotriage", n=3)

    reads: list[str] = []
    real = WorkQueue.claims_by_source

    def _counted(self, since_iso, exclude_source=None):
        reads.append(self and "claims_by_source")
        return real(self, since_iso, exclude_source=exclude_source)

    monkeypatch.setattr(WorkQueue, "claims_by_source", _counted)
    alerts = _watch_alerts(monkeypatch)

    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)
    assert len(reads) == 1, (
        f"an alerting tick read the claim counts {len(reads)} times; the clause names "
        f"one source from one aggregate, so one read is the whole cost: {alerts}")

    reads.clear()
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)                       # cooldown engaged — nothing is posted
    assert reads == [], (
        f"the cooldown swallowed the finding and the read came anyway: {len(reads)}. "
        f"A finding nobody is being told about has no source to look up, and this is "
        f"the tick that runs every minute")

    reads.clear()
    alerts.clear()
    empty = WorkQueue(tmp_path / "healthy.db")
    for _ in range(fw._STALL_ALARM_TICKS):
        await fw.tick(empty)
    assert reads == [], (
        f"a healthy tick — nothing overdue, nothing waiting — paid {len(reads)} claim "
        f"reads, so the scan is on the per-tick path: {alerts}")
    assert alerts == [], f"a healthy board must post nothing: {alerts}"


async def test_an_overdue_only_alert_names_no_source_and_binds_no_starvation_clause(
        board, monkeypatch, tmp_path):
    """The overdue-only arm: a task-side finding alone must still build a message.

    Every other node in this section reaches the alert with BOTH findings present, and
    an alert block that binds its starvation wording only inside the waiting-row branch
    breaks HERE instead — an overdue task with a quiet queue is the common case, and it
    is the shape that takes the `head` line without ever running the branch that defines
    the clause it interpolates. The alarm must come out as today's task-side sentence,
    with no source named and no claim read paid.
    """
    # The overdue arm weighs `last_run` against the frequency interval, not `next_run`
    # (`_grossly_overdue`: a task with no `last_run` is skipped outright), so both are
    # set 30 days back — past 10x a daily interval, which is the threshold.
    write_task(board, 971, status="up_next", frequency="daily",
               next_run=_ago(days=30), last_run=_ago(days=30))
    q = WorkQueue(tmp_path / "quiet-queue.db")
    assert fw._queue_starving(q, _STARVE_MAX_DURATION_S) == 0.0, (
        "the queue is not quiet, so this node would not be testing the overdue-only arm")

    reads: list[str] = []
    real = WorkQueue.claims_by_source

    def _counted(self, since_iso, exclude_source=None):
        reads.append("claims_by_source")
        return real(self, since_iso, exclude_source=exclude_source)

    monkeypatch.setattr(WorkQueue, "claims_by_source", _counted)
    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected the one overdue alert: {alerts}"
    msg = alerts[0]
    assert msg.startswith("autonomy scheduler may be stalled: "), msg
    assert "task(s) due and overdue" in msg, msg
    assert "priority starvation" not in msg and "owed-check" not in msg, msg
    assert "claimable queue item" not in msg, (
        f"a quiet queue must not contribute a waiting-row clause: {msg}")
    assert reads == [], (
        f"an alert with no waiting row still paid a claim read: {reads}")

# ── #2890: the worker pool's failure-throughput census ───────────────────────
# The population these nodes seed is `workers.db`'s `runs` table, which no other
# node in this file writes: the two stall alarms read task files and the QUEUE,
# and that is exactly the seam #2890 is about — 137 `failed` runs on 2026-10-16
# against 7 on 2026-10-15 reached no reader, because the fleet's only alarm seat
# had never looked at the run history it was sitting next to.

_THROUGHPUT_DAY = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
_THROUGHPUT_PREV = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=2)).isoformat()
_THROUGHPUT_MINUS3 = (dt.datetime.now(dt.timezone.utc).date()
                                 - dt.timedelta(days=3)).isoformat()


def _unsuppressed_census(monkeypatch) -> None:
    """Pin THIS alarm's in-process day to "never posted", for this node only.

    `_throughput_reported_day` takes the LATER of `fw._state` and the watermark row, so a
    day left in the module-global by any node suppresses the census for every node
    collected after it — including against a store that never heard of that day, which is
    how one of these nodes came to fail for a reason its own assertion does not describe.
    `_state` is shared with `scheduled_task` and only `_both_states_restored` guards it, in
    this file; the throughput nodes pin the ONE key they own through monkeypatch, which
    restores that key to its prior state (absence included) at teardown instead of
    rebinding the shared dict underneath another fixture.
    """
    monkeypatch.setitem(fw._state, fw._THROUGHPUT_WM_KEY, None)


def _forget_census_day(monkeypatch) -> None:
    """Drop the in-process day while leaving the STORE's row alone.

    This is the durable-watermark question — does the suppression survive a process that
    forgot it — asked without `_fresh_process_state`, which rebinds the dict
    `scheduled_task` shares and is a far wider intervention than forgetting one key.
    """
    monkeypatch.setitem(fw._state, fw._THROUGHPUT_WM_KEY, None)


#: The `runs.source` the seeder writes when a row does not name one. It is the value
#: every node written before #3494 seeded (the seeder used to hardcode it), so those
#: nodes' readings are unchanged by the widening.
_THROUGHPUT_SOURCE = "owed-check"


def _throughput_queue(path, pairs) -> WorkQueue:
    """Seed a `runs` table. `pairs` is `[(utc_day, summary, when, source?), …]`, one per row.

    The day is written into `started_at` exactly as this store writes it — ISO with a
    `+00:00` offset — because the census groups on the leading 10 characters of that
    column, and a fixture stamped some other way would test a reader the pool does not
    have. Every row is `status='failed'`: the census counts failures, and seeding a
    success row to pad a count would let a green pass hide a `WHERE` clause that
    dropped the status filter.

    `when` is `'HH:MM'` (the minute shape every pre-#3494 node passes, expanded to
    `{day}T{HH:MM}:00+00:00`) or a FULL ISO instant, inserted verbatim. The full form
    exists because #3494's window is measured on parsed instants and the burst it is
    argued from contains a pair 46.6 MILLISECONDS apart — `14:24:28.112615` and
    `14:24:28.159224` — which a minute-granular seeder cannot put on a board at all.
    Detection is by the `T`, which this store's own format always carries.

    The optional 4th element is `source`, defaulting to `_THROUGHPUT_SOURCE`. It exists
    because the cluster field counts DISTINCT sources: with one hardcoded value, 15 rows
    across 4 sources and 15 rows across 1 are the same fixture, and the number that says
    "one shared dependency failed" could not be pinned by any node.
    """
    q = WorkQueue(path)
    conn = sqlite3.connect(str(path))
    for n, row in enumerate(pairs):
        day, summary, when = row[0], row[1], row[2]
        source = row[3] if len(row) > 3 else _THROUGHPUT_SOURCE
        stamp = when if "T" in when else f"{day}T{when}:00+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, queue_id, source, task_id, status,"
            " started_at, completed_at, summary) VALUES (?,?,?,?,?,?,?,?)",
            (f"run-{n}", None, source, None, "failed", stamp, stamp, summary))
    conn.commit()
    conn.close()
    return q


def _throughput_rows(day, failed, first_minute=0):
    """`failed` rows on `day`, spread one minute apart from `first_minute`."""
    return [(day, f"run {n} failed: no structured answer",
             f"{first_minute + n // 60:02d}:{first_minute + n % 60:02d}")
            for n in range(failed)]


async def test_the_census_posts_on_a_137_versus_7_day_and_stays_silent_at_8_versus_7(
        board, monkeypatch, tmp_path):
    """Clause 1: the ratio decides, on the two counts the incident actually had.

    137 against 7 is 2026-10-16 over 2026-10-15 as `workers.db` reported them at
    filing — the day the engine refused connections for three windows and the note
    said nothing. 8 against 7 is the ordinary neighbour: 1.14x, nowhere near the 10x
    rule, and the pair that keeps this a census of an event rather than a daily
    report. Both days are seeded as COMPLETE (`_THROUGHPUT_DAY` is yesterday UTC), so
    neither half is passing or failing because of which calendar day it is today.

    The board is empty and the queue is empty, so the two stall alarms have nothing to
    say and every alert captured here came from the census.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "spike.db",
                          _throughput_rows(_THROUGHPUT_DAY, 137)
                          + _throughput_rows(_THROUGHPUT_PREV, 7))
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    assert len(alerts) == 1, f"expected the one throughput alert: {alerts}"
    assert "137 failed runs on UTC" in alerts[0], alerts[0]
    assert f"against 7 on UTC {_THROUGHPUT_PREV}" in alerts[0], alerts[0]
    assert _THROUGHPUT_DAY in alerts[0], alerts[0]

    # The same seat, the same shape of store, one failure fewer on the newer day:
    # silence, and silence for the right reason — the detector says None, so there is
    # no message to suppress downstream.
    quiet = _throughput_queue(tmp_path / "ordinary.db",
                              _throughput_rows(_THROUGHPUT_DAY, 8)
                              + _throughput_rows(_THROUGHPUT_PREV, 7))
    alerts.clear()
    await fw.tick(quiet)
    assert alerts == [], (
        f"an 8-vs-7 day is 1.14x, inside the {fw._THROUGHPUT_RATIO}x rule, yet the "
        f"census posted: {alerts}")
    assert fw._throughput_census(quiet) is None, (
        "the detector returned a verdict for a sub-ratio pair, so the silence above "
        "came from the watermark and not from the rule")


async def test_the_throughput_line_is_repeated_only_once_per_day_by_its_own_watermark(
        board, monkeypatch, tmp_path):
    """Clause 3: two ticks over one pair, one line, and the other alarms' instants intact.

    The dedupe is the alarm's OWN watermark row rather than a cadence, which is what
    makes it observable at all: two consecutive `tick`s in one test are the same pair
    of days read twice, so a second line can only mean the dedupe is broken. The other
    two alarms' rows are SEEDED first, because a watermark that was never written has
    no persisted instant to preserve — writing them here is the only way the second
    half of this clause has anything to compare.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "dupe.db",
                          _throughput_rows(_THROUGHPUT_DAY, 137)
                          + _throughput_rows(_THROUGHPUT_PREV, 7))
    q.wm_set(fw.NAME, fw._STALL_WM_KEY, "2026-10-16T00:00:00+00:00")
    q.wm_set(fw.NAME, fw._NEXTRUN_WM_KEY, "2026-10-16T00:00:01+00:00")
    before = _watermarks(q)

    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    await fw.tick(q)
    assert len(alerts) == 1, (
        f"two ticks over the same triggering pair posted {len(alerts)} lines; the "
        f"day watermark is what makes the second one silence: {alerts}")

    after = _watermarks(q)
    assert after.get(fw._THROUGHPUT_WM_KEY, (None, None))[0] == _THROUGHPUT_DAY, (
        "the census posted a day it did not record, so the next process would post "
        f"the same day again: {after}")
    for key in (fw._STALL_WM_KEY, fw._NEXTRUN_WM_KEY):
        assert after[key] == before[key], (
            f"the throughput census moved the persisted instant of `{key}` — "
            f"{before[key]} became {after[key]} — which is one alarm spending another's "
            "silence, the failure #1704/#1735 removed")

    # The durable half of the same watermark. `fw._state` is a process memory, and the
    # row is what survives a restart, so the suppression has to be readable WITHOUT the
    # memory: empty it and the census must still stay silent on the day it already
    # posted. Reusing `_fresh_process_state` rather than hand-writing a literal is the
    # point — that helper asserts its own key set against the module's, so a `_state`
    # that grew a key cannot pass as "a fresh process" here either.
    _forget_census_day(monkeypatch)
    assert fw._state.get(fw._THROUGHPUT_WM_KEY) is None, (
        "the in-process day was not forgotten, so the read-back below is still "
        "reading the cache it was supposed to lose")
    assert fw._throughput_reported_day(q) == _THROUGHPUT_DAY, (
        "a second process could not read the day back from the store, so a restart "
        "would post the same census again")
    before_restart = len(alerts)
    await fw.tick(q)
    assert len(alerts) == before_restart, (
        "with the in-process memory emptied, the census re-posted a day the store "
        "already records")
    # And the other two alarms' instants survived the restart read-back too, since
    # `tick` above ran them against the seeded rows.
    after_restart = _watermarks(q)
    for key in (fw._STALL_WM_KEY, fw._NEXTRUN_WM_KEY):
        assert after_restart[key] == before[key], (
            f"`{key}` moved on the tick that only read the throughput watermark back: "
            f"{before[key]} became {after_restart[key]}")


def _watermarks(q: WorkQueue) -> dict:
    """Every watermark row this watchdog owns, as {key: (value, updated_at)}."""
    conn = sqlite3.connect(str(q.db_path))
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT key, value, updated_at FROM watermarks WHERE source = ?",
            (fw.NAME,))}
    finally:
        conn.close()


async def test_the_census_is_read_from_the_watch_seat_with_the_source_disabled(
        board, tmp_path, monkeypatch):
    """Clause 4, across the real seam: a STARTED pool, `enabled: false`, one census line.

    The same construction as `test_the_scheduler_loop_watches_the_fleet_with_the_source_disabled`:
    a real `WorkerPool.start()`, the source block saying `enabled: False`, and the
    dispatch half stubbed out — so the only thing on this pool that could have produced
    an alert is `_watch_fleet`. A census that consulted the source's `enabled` key would
    post nothing here and still look healthy to every other node in this file, which is
    the disarmament #1682 exists to remove.

    The board is left EMPTY, so the two stall alarms have nothing to report and the one
    line captured is the census's own.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "disabled.db",
                          _throughput_rows(_THROUGHPUT_DAY, 137)
                          + _throughput_rows(_THROUGHPUT_PREV, 7))
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {"scheduled-task": st},
                        raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {
        "scheduled-task": {"enabled": False, "interval_seconds": 0,
                           "max_duration_seconds": 1800}}, raising=False)
    alerts = _watch_alerts(monkeypatch)

    async def _noop(*_a, **_k):
        return None

    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    monkeypatch.setattr(pool, "_maybe_sweep_poisoned", _noop)
    monkeypatch.setattr(pool, "_probe_services", _noop)
    monkeypatch.setattr(pool, "_watch_dispatch", _noop)
    # Count the seat's completed passes rather than polling wall clock for a message:
    # the counter is incremented AFTER `tick` returns, so a non-zero count is proof the
    # census was reached in that pass — a wait on `alerts` alone could time out for a
    # reason that has nothing to do with the census, and then the assertion below would
    # be a timing story instead of a verdict about the switch.
    seen = {"watch": 0}
    real_watch = pool._watch_fleet

    async def _watch_spy():
        await real_watch()
        seen["watch"] += 1

    monkeypatch.setattr(pool, "_watch_fleet", _watch_spy)
    await pool.start()
    try:
        for _ in range(300):
            if alerts or seen["watch"] >= 3:
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()

    assert seen["watch"] >= 1, (
        "a started pool ran `_watch_fleet` zero times, so nothing on this seat had a "
        "chance to report anything")
    assert any("worker pool failure throughput" in a for a in alerts), (
        f"the watch seat ran {seen['watch']} pass(es) and did not report the throughput "
        f"census while the `scheduled-task` source block said `enabled: false`; the "
        f"day it would have to suppress is "
        f"{fw._throughput_reported_day(q)!r} of " + repr(alerts))
    assert not q.list_items(source="scheduled-task", limit=50), (
        "a source disabled in config enqueued work, so the line above could have come "
        "from dispatch rather than from the watchdog seat")


async def test_the_census_is_silent_and_raises_nothing_on_a_store_it_cannot_compare(
        board, monkeypatch, tmp_path):
    """Clause 5: the three shapes that are not a comparison, plus an unreadable store.

    An EMPTY `runs` table; a store holding rows for ONE UTC day, which has no
    predecessor to weigh; and a newest complete day whose predecessor is ABSENT (rows
    two days back and one day back with the middle day missing). The last shape is the
    one worth stating: a day the pool did not run is not a day the pool survived, so a
    missing predecessor is read as no comparison, not as a zero that makes any count
    infinite. And a store that cannot be opened at all must cost one log line, because
    this runs on the scheduler's own tick beside two stall alarms.
    """
    _unsuppressed_census(monkeypatch)
    alerts = _watch_alerts(monkeypatch)
    # In `predecessor-absent` the rows two days back are real and the day BETWEEN them
    # and yesterday has no row at all, so a reader that treated an absent day as a zero
    # would report 137 against 0 and post.
    shapes = {
        "empty": [],
        "one-day": _throughput_rows(_THROUGHPUT_DAY, 137),
        "predecessor-absent": (_throughput_rows(_THROUGHPUT_DAY, 137)
                               + _throughput_rows(_THROUGHPUT_MINUS3, 1)),
    }

    for name, pairs in shapes.items():
        q = _throughput_queue(tmp_path / f"{name}.db", pairs)
        alerts.clear()
        await fw.tick(q)                       # must not raise into the caller
        assert alerts == [], f"{name}: posted a line with nothing to compare: {alerts}"
        assert fw._throughput_census(q) is None, (
            f"{name}: the detector invented a comparison for a store that has none")

    # Built as a real queue and then corrupted, because `WorkQueue.__init__` itself
    # opens the file and would raise here rather than at the census: the shape under
    # test is a store that opened once and cannot be read NOW.
    broken = _throughput_queue(tmp_path / "broken.db", [])
    with open(broken.db_path, "r+b") as fh:
        fh.seek(0)
        fh.write(b"not a sqlite database" * 40)
    alerts.clear()
    await fw.tick(broken)                      # a store that refuses to open
    assert alerts == [], f"an unreadable store produced an alert: {alerts}"
    assert fw._throughput_census(broken) is None, (
        "an unreadable store raised or guessed instead of reporting nothing")


# ── #2899: an absolute-floor leg on the SAME census ──────────────────────────
# The ratio leg compares a day with its neighbour, and a comparison is blind on
# exactly the days #2890's owed entry named: `2026-09-29` (187 failed against 27,
# 6.93x) and `2026-10-07` (75 against 12, 6.25x) are the two worst days in the
# live `workers.db` and neither reached a note, because the day before each was
# already bad. The floor leg asks the other question of the SAME reading — is this
# day itself bad, whatever its predecessor looked like — so it inherits the
# newest-complete-UTC-day-with-adjacent-predecessor shape, including the rule that
# an absent predecessor is not a zero (the node above stays green at any count).
# 40 is pinned, not derived: over the 25 complete UTC days that store held on
# 2026-10-17 the sorted per-day `failed` counts are
# [1,5,6,6,7,7,8,8,9,9,10,10,10,12,13,14,15,20,27,27,32,57,75,137,187], and the
# only gap wide enough to sit between an ordinary bad day and the four days worth
# a line is 32→57, so ANY floor inside it fires on exactly {09-24:57, 09-29:187,
# 10-07:75, 10-16:137}. Whether 40 is the right number inside that gap is #2899's
# owed measurement after a week of real traffic, not something this fixture can
# decide.

async def test_the_floor_leg_posts_on_a_40_versus_20_day_the_ratio_leg_is_blind_to(
        board, monkeypatch, tmp_path):
    """Clause 1: the absolute leg fires on a 2x day, and the constant fires it.

    40 failed against 20 is 2.0x — one fifth of `_THROUGHPUT_RATIO` — so nothing
    about this pair can satisfy the ratio rule; it is 2026-10-07's shape (75 v 12,
    6.25x, silent) shrunk to fixture size. The line names both counts and both days
    because a floor reading that said only "40 failed" could not be checked against
    the store it came from. The board and the queue are empty, so the only alert
    this tick can produce is the census's.
    """
    _unsuppressed_census(monkeypatch)
    assert fw._THROUGHPUT_FLOOR == 40, (
        "the floor is a constant pinned on the live distribution, not a baseline — "
        "the 40 and 20 seeded below are that number and its half")
    q = _throughput_queue(tmp_path / "floor.db",
                          _throughput_rows(_THROUGHPUT_DAY, 40)
                          + _throughput_rows(_THROUGHPUT_PREV, 20))
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    assert len(alerts) == 1, f"expected the one floor-leg alert: {alerts}"
    msg = alerts[0]
    assert "40 failed runs on UTC" in msg, msg
    assert f"against 20 on UTC {_THROUGHPUT_PREV}" in msg, msg
    assert _THROUGHPUT_DAY in msg, msg


async def test_the_floor_is_a_constant_so_39_failed_against_20_posts_nothing(
        board, monkeypatch, tmp_path):
    """Clause 2: one failure under the floor is silence, and the SILENCE IS THE RULE'S.

    39 against 20 is 1.95x and one short of `_THROUGHPUT_FLOOR`. The detector-level
    assertion is the point of this node rather than decoration: a sliding baseline —
    a mean of recent days, which would land near 20 here — posts this line, and that
    is the failure the clause exists to keep out. Returning None says the number
    never reached `_alert` at all, so the emptiness above cannot be a watermark's
    doing.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "just-under.db",
                          _throughput_rows(_THROUGHPUT_DAY, 39)
                          + _throughput_rows(_THROUGHPUT_PREV, 20))
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    assert alerts == [], (
        f"39 failed is one below the pinned floor of {fw._THROUGHPUT_FLOOR}, so this "
        f"is a normal day and the census posted it: {alerts}")
    assert fw._throughput_census(q) is None, (
        "the detector returned a verdict for a day under the floor and under the "
        "ratio, so the silence above belongs to the watermark and not to the rule")


async def test_a_day_tripping_both_legs_posts_one_line_on_the_one_day_watermark(
        board, monkeypatch, tmp_path):
    """Clause 3: two legs fire, one line goes out, one row is written.

    137 against 7 is the pair that shipped the ratio leg — 19.6x AND over the floor,
    so both rules trigger on the same reading. The second tick is the dedupe's test:
    the day must be recorded exactly once, under the ONE key `throughput_day`, and a
    second key for the second leg would be two alarms spending one another's
    silence, which is precisely what #1704/#1735 removed for the stall alarms'
    persisted instants. The stall row is seeded first so "no new key" has a baseline
    to be compared against.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "both-legs.db",
                          _throughput_rows(_THROUGHPUT_DAY, 137)
                          + _throughput_rows(_THROUGHPUT_PREV, 7))
    # Both neighbours' rows are SEEDED so the "no new key" comparison below has a
    # baseline of the rows a live store actually holds: with only one of them
    # present, a row some other alarm legitimately writes during the two ticks would
    # read as the floor leg bringing its own key.
    q.wm_set(fw.NAME, fw._STALL_WM_KEY, "2026-10-16T00:00:00+00:00")
    q.wm_set(fw.NAME, fw._NEXTRUN_WM_KEY, "2026-10-16T00:00:01+00:00")
    before = _watermarks(q)
    assert fw._NEXTRUN_WM_KEY in before and fw._STALL_WM_KEY in before, (
        f"the baseline rows were not written, so the key-set comparison below would "
        f"be comparing against an empty store: {sorted(before)}")

    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    await fw.tick(q)
    assert len(alerts) == 1, (
        f"two ticks over a pair that trips both legs posted {len(alerts)} lines; the "
        f"legs share the one day watermark, so both together still write one line "
        f"per counted day: {alerts}")
    assert "10x rule" in alerts[0] and "floor rule" in alerts[0], (
        f"a day that trips both rules names only the one that was here first: "
        f"{alerts[0]}")

    after = _watermarks(q)
    assert after.get(fw._THROUGHPUT_WM_KEY, (None, None))[0] == _THROUGHPUT_DAY, (
        "the census posted a day it did not record, so the next process would post "
        f"the same day again: {after}")
    extra = sorted(set(after) - set(before) - {fw._THROUGHPUT_WM_KEY})
    assert extra == [], (
        f"the floor leg brought its own watermark key {extra} into the store; both "
        f"legs dedupe on `{fw._THROUGHPUT_WM_KEY}` alone")
    for key in (fw._STALL_WM_KEY, fw._NEXTRUN_WM_KEY):
        assert after[key] == before[key], (
            f"the floor leg moved the persisted instant of `{key}` — "
            f"{before[key]} became {after[key]} — which is one alarm spending another's "
            "silence, the failure #1704/#1735 removed")


async def test_the_floor_leg_line_names_its_own_rule_and_keeps_the_tallies_and_window(
        board, monkeypatch, tmp_path):
    """Clause 4: the line says WHICH rule fired, and loses nothing the ratio line had.

    `_throughput_alert_message` hardcoded the `(10x rule: N.Nx)` parenthetical, so a
    floor-triggered 40-vs-20 day would have printed "10x rule: 2.0x" — a line that
    misstates its own trigger and sends a reader to audit a ratio that was never the
    reason for it. The class tallies and the dated `failures span …Z to …Z` bounds
    are what made the ratio line triageable (#2890's incident was one availability
    event across three windows), so this node pins them on the floor line too, plus
    the clock sentence, because the census counts UTC days while the note is keyed
    to America/Los_Angeles.
    """
    _unsuppressed_census(monkeypatch)
    pairs = ([(_THROUGHPUT_DAY, "run failed: no structured answer", "03:07")] * 26
             + [(_THROUGHPUT_DAY, "ConnectError: all connection attempts failed",
                 "19:41")] * 10
             + [(_THROUGHPUT_DAY, "unclassified thing happened", "21:02")] * 4
             + [(_THROUGHPUT_PREV, "one-off failure", "06:00")] * 20)
    q = _throughput_queue(tmp_path / "naming.db", pairs)
    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    assert len(alerts) == 1, f"expected the one floor-leg alert: {alerts}"
    line = alerts[0]

    assert "floor rule" in line, (
        f"a day that fired only the absolute leg names no rule, or names the wrong "
        f"one: {line}")
    assert "floor rule: >= 40" in line, (
        f"the line names the floor rule but not the value it was pinned at — the "
        f"literal here is deliberate, since the 40 rows seeded above are a literal "
        f"too: {line}")
    assert "10x rule" not in line, (
        f"a 40-vs-20 day is 2.0x, so the ratio rule did not fire and must not be "
        f"printed as the trigger: {line}")
    assert "classes:" in line, f"the floor line carries no class tally: {line}"
    assert "no structured answer 26" in line, line
    assert "connect error 10" in line, line
    assert "other 4" in line, (
        f"the 4 seeded rows that match no needle must show up as `other`, not vanish: "
        f"{line}")
    assert f"failures span {_THROUGHPUT_DAY}T" in line and "Z to " in line, (
        f"the floor line names no window bounds for the failures it counts: {line}")
    assert "UTC" in line and "America/Los_Angeles" in line, (
        f"the floor line names a UTC day on a note keyed to another zone without "
        f"saying so: {line}")


async def test_the_floor_leg_reaches_a_person_from_the_watch_seat_on_a_ratio_blind_day(
        board, tmp_path, monkeypatch):
    """The new leg across the seat's own seam: a STARTED pool, 40 v 20, one line.

    The pool-seat node above seeds a 137-vs-7 pair, which now trips BOTH legs, so
    before this node no floor-only day had ever been read by the caller that actually
    reads the store in production — `WorkerPool._watch_fleet` → `fw.tick` →
    `_census_failure_throughput`'s `run_in_executor` thread opening `workers.db`. The
    other floor nodes call `fw.tick` directly: same function, different caller, and
    the executor hand-off is where a leg that only exists on one call path would show
    up. The source block says `enabled: False` and dispatch is stubbed, so the one
    line this pool can produce is the census's (#1682's disarmament, re-asked of the
    leg that ships in this diff), and the pair is 2.0x — a day the ratio leg, left
    alone, would have passed over in silence exactly as it passed over 2026-10-07.
    """
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "floor-seat.db",
                          _throughput_rows(_THROUGHPUT_DAY, 40)
                          + _throughput_rows(_THROUGHPUT_PREV, 20))
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {"scheduled-task": st},
                        raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {
        "scheduled-task": {"enabled": False, "interval_seconds": 0,
                           "max_duration_seconds": 1800}}, raising=False)
    alerts = _watch_alerts(monkeypatch)

    async def _noop(*_a, **_k):
        return None

    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    monkeypatch.setattr(pool, "_maybe_sweep_poisoned", _noop)
    monkeypatch.setattr(pool, "_probe_services", _noop)
    monkeypatch.setattr(pool, "_watch_dispatch", _noop)
    seen = {"watch": 0}
    real_watch = pool._watch_fleet

    async def _watch_spy():
        await real_watch()
        seen["watch"] += 1

    monkeypatch.setattr(pool, "_watch_fleet", _watch_spy)
    await pool.start()
    try:
        for _ in range(300):
            if alerts or seen["watch"] >= 3:
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()

    assert seen["watch"] >= 1, (
        "a started pool ran `_watch_fleet` zero times, so the seat never had a chance "
        "to read the runs store")
    assert any("40 failed runs on UTC" in a for a in alerts), (
        f"the watch seat ran {seen['watch']} pass(es) over a 40-vs-20 day and said "
        f"nothing — the day-shape the ratio leg cannot see; the day it would have to "
        f"suppress is {fw._throughput_reported_day(q)!r} of " + repr(alerts))
    assert any("floor rule" in a and "10x rule" not in a for a in alerts), (
        f"the line the seat posted does not name the floor rule as its trigger: "
        f"{alerts}")
    assert not q.list_items(source="scheduled-task", limit=50), (
        "a source disabled in config enqueued work, so the line above could have come "
        "from dispatch rather than from the watchdog seat")


# ── #2956: the same line, readable against the host's own clock ──────────────
# The defect here is in a READING, not in a rule. The 2026-10-17 census fired the
# FLOOR leg on 45 failed runs: 43 of them sat inside one ~29-minute window that
# straddled both the UTC midnight boundary and the instant the host came up
# (`uptime -s` = 2026-10-16 17:26 PDT = 2026-10-17T00:26Z), and the other 2 fell in
# the ~23 hours left over. "45 failed runs on UTC 2026-10-17" is a true sentence
# about that day and an incident-shaped one, and nothing on the line said the pool
# had been quiet since the machine came up — a recovery day read as a fresh event.
# What these nodes pin is the number that fixes it: the same day's failures counted
# again from the host boot instant, with the instant and a per-15-minute rate beside
# the day count. Nothing here moves a threshold or adds a leg: the floor stays at 40
# (`test_the_floor_leg_posts_on_a_40_versus_20_day_the_ratio_leg_is_blind_to` pins
# the constant), the ratio stays at 10, and no rule reads the new figure.
#
# Every node holds the clock still TWICE over, because two clocks are in the reading:
# `_host_boot_instant` is monkeypatched to a fixed instant (it is the census's only
# route to the host clock, and `/proc/uptime` moves every tick by construction), and
# `_throughput_census` is handed `now`, so `minutes_since_boot` is arithmetic the node
# writes as a literal rather than a figure that drifts with the wall clock — and the
# day gate cannot roll over under it at midnight.

#: Five minutes into TODAY UTC — the clock these nodes read instead of the real one.
#: `_THROUGHPUT_DAY` is then the newest COMPLETE day and `_THROUGHPUT_PREV` its
#: adjacent predecessor, which is exactly the pair the seeding below writes.
_THROUGHPUT_NOW = dt.datetime.combine(
    dt.datetime.now(dt.timezone.utc).date(), dt.time(0, 5), tzinfo=dt.timezone.utc)
#: The boot instant they pin: 06:00Z on the counted day, so that day's rows split 33
#: before it and 12 at-or-after it, the shape the live day had on its own boot.
_THROUGHPUT_BOOT = dt.datetime.fromisoformat(f"{_THROUGHPUT_DAY}T06:00:00+00:00")


def _boot_pinned(monkeypatch, boot=_THROUGHPUT_BOOT) -> None:
    """Hold the ONE boot route the census has, still, at `boot`.

    The instant moves every tick by construction, so a node that asserted a count
    over the real one could not write its own expected value down. Overriding this
    function is the whole of the fixture because the census reaches the host clock
    through it and through nothing else.
    """
    monkeypatch.setattr(fw, "_host_boot_instant", lambda: boot)


def _boot_split_rows(day=_THROUGHPUT_DAY):
    """45 failures on `day`: 33 before 06:00Z, 10 in 06:00–06:10Z, 2 at 20:00Z.

    2026-10-17's shape at fixture size — a pre-boot cluster, a burst beside the boot
    instant, two ordinary failures hours later — with the first burst row stamped
    EXACTLY at the boot instant so the "at or after" edge is exercised and not
    assumed. Two real classes plus an unclassified remainder, because the tallies the
    line already carries have to survive the new clause.
    """
    return ([(day, "run failed: no structured answer", f"00:{n:02d}")
             for n in range(33)]
            + [(day, "ConnectError: all connection attempts failed", f"06:{n:02d}")
               for n in range(10)]
            + [(day, "unclassified thing happened", "20:00")] * 2)


def test_the_boot_helper_reads_the_uptime_file_and_says_nothing_when_it_is_absent(
        monkeypatch, tmp_path):
    """The helper every node below overrides, tested at the helper itself.

    A node that only ever patches this function would leave the real read unpinned,
    and the real read is the mechanism: `/proc/uptime`'s first field is seconds since
    boot, so boot is `now - uptime`. The 45-minute-old-host case is the one that
    matters for the rate, so the returned instant is checked against the seeded 3600 s
    rather than against a second reading of the same file. Two failure shapes return
    None rather than raising, because the census that calls this runs on the pool's
    scheduler tick beside two stall alarms: garbage in the file, and no file at all
    (which is every non-Linux box this could run on).
    """
    fake = tmp_path / "uptime"
    fake.write_text("3600.5 7200.0\n", encoding="utf-8")
    monkeypatch.setattr(fw, "_PROC_UPTIME_PATH", str(fake))
    boot = fw._host_boot_instant()
    assert boot is not None, "a readable /proc/uptime yielded no instant"
    elapsed = (dt.datetime.now(dt.timezone.utc) - boot).total_seconds()
    assert 3599.0 <= elapsed <= 3602.0, (
        f"{fake} said the host has been up 3600.5 s and the helper returned {boot}, "
        f"{elapsed} s ago; boot is `now - uptime`, not any other reading")
    assert boot.utcoffset() == dt.timedelta(0), (
        f"the boot instant has to be UTC to sit beside `runs.started_at`, and "
        f"{boot} is not")

    fake.write_text("not a number\n", encoding="utf-8")
    assert fw._host_boot_instant() is None, (
        "an unparseable uptime file raised or guessed instead of yielding no instant")
    monkeypatch.setattr(fw, "_PROC_UPTIME_PATH", str(tmp_path / "absent"))
    assert fw._host_boot_instant() is None, (
        "an absent uptime file (a non-Linux box) raised instead of yielding no "
        "instant, which would take the throughput census down with it")

    # No fork per minute: the census is on a 60 s tick, and `uptime -s` is a subprocess
    # per call. Pinned structurally because a slow line is invisible to every other
    # assertion in this file.
    boot_names = set(fw._host_boot_instant.__code__.co_names)
    assert not (boot_names & {"Popen", "popen", "check_output", "subprocess", "system"}), (
        f"_host_boot_instant reaches the host clock through a subprocess "
        f"({sorted(boot_names & {'Popen', 'popen', 'check_output', 'subprocess', 'system'})}), "
        "which forks on every surveillance tick; the item's finding is to read the file")


def test_the_census_counts_the_day_and_the_failures_since_the_host_booted(
        monkeypatch, tmp_path):
    """Clause 1: one reading, four numbers — 45 on the day, 12 of them since boot.

    The seeded day is `_boot_split_rows()`: 33 failures before the pinned 06:00Z boot,
    10 inside 06:00–06:10Z, 2 at 20:00Z, so the since-boot count is 12 and the day
    count stays 45. 20 on the predecessor keeps the pair at 2.25x, so the ONLY thing
    that can produce a verdict is the floor leg, exactly as on the day this came from.
    `minutes_since_boot` is 1085 because the pinned clock is 00:05Z today and the
    pinned boot is 06:00Z yesterday: 18 h 5 min.
    """
    _boot_pinned(monkeypatch)
    q = _throughput_queue(tmp_path / "since-boot.db",
                          _boot_split_rows() + _throughput_rows(_THROUGHPUT_PREV, 20))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, (
        "45 failed against 20 trips the pinned floor of 40, so the census said "
        "nothing and there would be no reading to report")
    assert census["day"] == _THROUGHPUT_DAY and census["newer"] == 45, (
        f"the day count the line already prints changed: {census['day']} / "
        f"{census['newer']} — #2956 adds a number, it does not move this one")
    assert census["boot"] == _THROUGHPUT_BOOT, (
        f"the census did not report the host boot instant the helper returned: "
        f"{census['boot']!r} against {_THROUGHPUT_BOOT!r}")
    assert census["since_boot"] == 12, (
        "33 of the seeded 45 failures start before the pinned boot instant, so the "
        f"count at-or-after it must be 12 (the 10:00-window burst plus the two at "
        f"20:00Z), not {census['since_boot']} — the burst row stamped exactly at "
        "06:00:00 has to count, that is the boot ramp")
    assert census["minutes_since_boot"] == 1085, (
        f"06:00Z yesterday to 00:05Z today is 18 h 5 min = 1085 whole minutes, and "
        f"the census reported {census['minutes_since_boot']}; the rate's denominator "
        "is this number floored at 15")


def test_the_throughput_line_prints_the_day_count_and_the_since_boot_reading(
        monkeypatch, tmp_path):
    """Clause 2: the line carries the new numbers and loses nothing it printed before.

    Same census as clause 1, rendered. The since-boot figure is `12 of them`, not a
    replacement count: the day count is what both rules weighed and what the owed
    re-pricing of the floor counts (#2899 owed 1), so a line that swapped one number
    for the other would close the very measurement the floor is waiting on. The rate
    is 12 x 15 / 1085 = 0.1659 -> `0.17 / 15 min`, printed beside the 1085 minutes it
    was divided by and the boot instant in ISO UTC, so a reader can see how long a
    window the rate describes. The fired-rule parenthetical, the class tallies and the
    `failures span …Z to …Z` bounds are what made the 2026-10-16 line triageable
    (#2890, #2899), so they are asserted here rather than assumed to survive.
    """
    _boot_pinned(monkeypatch)
    q = _throughput_queue(tmp_path / "line.db",
                          _boot_split_rows() + _throughput_rows(_THROUGHPUT_PREV, 20))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["since_boot"] == 12, (
        "this node asserts against a literal rendered from the census clause 1 "
        f"describes, and got a different reading: {census}")
    line = fw._throughput_alert_message(census)

    assert "45 failed runs on UTC" in line, line
    assert f"against 20 on UTC {_THROUGHPUT_PREV}" in line, line
    assert "12 of them since host boot" in line, (
        f"the line carries no since-boot count beside the day count: {line}")
    assert f"since host boot {_THROUGHPUT_BOOT.isoformat()} " in line, (
        f"the since-boot count names no boot instant, or not in ISO UTC — a reader "
        f"cannot tell a 10-minute-old window from a day-old one without it: {line}")
    assert "= 0.17 / 15 min" in line, (
        f"12 failures over 1085 min since boot is 12*15/1085 = 0.1659 per 15 min, so "
        f"the line prints a different rate or none: {line}")
    assert "(1085 min since boot)" in line, (
        f"the rate does not say how wide its own window was: {line}")

    assert "floor rule: >= 40" in line, (
        f"the fired-rule parenthetical is gone or wrong: {line}")
    assert "10x rule" not in line, (
        f"45 against 20 is 2.25x, so the ratio leg did not fire and must not be "
        f"printed as the trigger: {line}")
    assert "classes:" in line and "no structured answer 33" in line, line
    assert "connect error 10" in line and "other 2" in line, line
    assert f"failures span {_THROUGHPUT_DAY}T" in line and "Z to " in line, (
        f"the day's own failure bounds were dropped to make room for the new "
        f"clause: {line}")
    assert "America/Los_Angeles" in line, (
        f"the clock sentence went missing: {line}")


def test_the_since_boot_rate_window_is_floored_at_fifteen_minutes(monkeypatch, tmp_path):
    """Clause 3: 3 failures in the 5 minutes since boot print 3 / 15 min, never 9.

    The window here is genuinely five minutes: boot is pinned to 23:57Z on the counted
    day and the clock to 00:02Z the next, so the census is reading a machine that came
    up five minutes ago — the first minutes after a reboot, when the pool's backlog
    and its connection errors all land at once. Dividing by the elapsed minutes would
    print 3 x 15 / 5 = `9.00 / 15 min`, a figure that describes how recently the
    machine was switched on and reads louder than the incident the alarm exists to
    catch. The denominator is `max(minutes_since_boot, 15)`, so the rate is 3 x 15 / 15
    = `3.00`, and the parenthetical still says `(5 min since boot)` because the
    narrowness of the window is the reader's business too.
    """
    boot = dt.datetime.fromisoformat(f"{_THROUGHPUT_DAY}T23:57:00+00:00")
    now = dt.datetime.combine(dt.datetime.now(dt.timezone.utc).date(),
                              dt.time(0, 2), tzinfo=dt.timezone.utc)
    _boot_pinned(monkeypatch, boot)
    pairs = (_throughput_rows(_THROUGHPUT_DAY, 40)
             + [(_THROUGHPUT_DAY, "run failed: no structured answer", "23:58")] * 2
             + [(_THROUGHPUT_DAY, "ConnectError: all connection attempts failed",
                 "23:59")]
             + _throughput_rows(_THROUGHPUT_PREV, 20))
    q = _throughput_queue(tmp_path / "ramp.db", pairs)
    census = fw._throughput_census(q, now=now)
    assert census is not None, (
        "40 pre-boot failures plus 3 in the boot ramp is 43, over the pinned floor of "
        "40, so this day has to reach a line")
    assert census["since_boot"] == 3 and census["minutes_since_boot"] == 5, (
        f"the window under test is 3 failures in 5 minutes; the census read "
        f"{census['since_boot']} in {census['minutes_since_boot']}")
    line = fw._throughput_alert_message(census)
    assert "= 3.00 / 15 min" in line, (
        f"3 failures with a 5-minute window must be divided by the 15-minute floor: "
        f"{line}")
    assert "9.00" not in line, (
        f"the rate divided by the raw 5-minute window, which is the artefact the "
        f"floor exists to stop: {line}")
    assert "(5 min since boot)" in line, (
        f"the line hid how narrow its window was: {line}")


async def test_the_line_keeps_its_old_shape_when_the_host_will_not_give_a_boot_instant(
        board, monkeypatch, tmp_path):
    """Clause 4: no instant, no rate — and the alarm still posts what it always posted.

    `None` is the helper's real answer wherever `/proc/uptime` is unreadable, so this
    is not a hypothetical branch: the census has to be as informative as it was before
    #2956 and not one bit more inventive. The census is called directly first, because
    "nothing raises past `_throughput_census`" is only witnessed at the census; then
    through `tick`, because the same shape has to still REACH a person — a census that
    returned None on a missing boot anchor would silence the alarm entirely, which is a
    worse failure than the unreadable line it was meant to improve. The printed line is
    then checked for the absence of the new clause and the presence of everything the
    old line had: a rate measured from no anchor is the invention this defect was.
    """
    _unsuppressed_census(monkeypatch)
    monkeypatch.setattr(fw, "_host_boot_instant", lambda: None)
    q = _throughput_queue(tmp_path / "no-boot.db",
                          _boot_split_rows() + _throughput_rows(_THROUGHPUT_PREV, 20))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, (
        "a day over the floor stopped triggering just because the host would not say "
        "when it booted")
    assert census["boot"] is None and census["since_boot"] is None \
        and census["minutes_since_boot"] is None, (
        f"the census invented a boot figure out of a missing anchor: {census}")

    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)                        # nothing raises past the census
    assert len(alerts) == 1, (
        f"the census posts on a triggered day only when it knows the boot instant: "
        f"{alerts}")
    line = alerts[0]
    assert "since host boot" not in line, (
        f"the line names a boot instant the census does not have: {line}")
    assert "/ 15 min" not in line, (
        f"the line printed a rate with no window to compute it from: {line}")
    assert "45 failed runs on UTC" in line, line
    assert f"against 20 on UTC {_THROUGHPUT_PREV}" in line, line
    assert "floor rule: >= 40" in line, line
    assert "classes:" in line and "no structured answer 33" in line, line
    assert "other 2" in line, line
    assert f"failures span {_THROUGHPUT_DAY}T" in line and "Z to " in line, line
    assert "America/Los_Angeles" in line, line


# ── #3063: the window the label prints is the window that did the dividing ────
# `_THROUGHPUT_RATE_WINDOW_MINUTES` (= 15) is the denominator every since-boot rate
# above is normalised to. The line computed WITH it (`git grep -n
# '_THROUGHPUT_RATE_WINDOW_MINUTES' workers/fleet_watchdog.py`) and then printed the
# unit as a literal `15`. Today the two agree, which is why nothing was red; the day
# the constant moves, the one artifact a person triages an incident from divides by
# one window and calls it another. These nodes move the constant and read what comes
# out — first the rendered label, then the sentence beside it in the docstring.

async def test_the_since_boot_rate_label_names_the_window_constant_not_a_literal(
        board, monkeypatch, tmp_path):
    """#3063 clause 1: move `_THROUGHPUT_RATE_WINDOW_MINUTES` and the label moves.

    The census under test is the one #2956 clause 1 describes — 12 of the day's 45
    failures at or after the pinned boot, 1085 minutes before the pinned clock —
    because the census never reads the constant (the formatter is its only reader),
    so patching it changes only what the LINE says. At window 30 the rate is
    12 * 30 / max(1085, 30) = 0.3318, so the honest line is `= 0.33 / 30 min`; the
    code before this change printed `= 0.33 / 15 min`, a unit that had already
    drifted from the arithmetic beside it. The absence of `/ 15 min` is most of the
    clause: a line carrying the new number AND the old one is still two windows.

    The line is then driven a second time through `tick`, the seat that actually
    posts it, because the render a person reads is produced there against the REAL
    clock, not at the formatter — so that pass asserts the unit and not the rate, and
    a formatter-only test could not tell a posted line from an unposted one.
    """
    _boot_pinned(monkeypatch)
    _unsuppressed_census(monkeypatch)
    q = _throughput_queue(tmp_path / "window-30.db",
                          _boot_split_rows() + _throughput_rows(_THROUGHPUT_PREV, 20))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["since_boot"] == 12 \
        and census["minutes_since_boot"] == 1085, (
        "this node renders the #2956 fixture (12 of the day's 45 failures at or after "
        f"the pinned 06:00Z boot, 1085 min before the pinned clock), got {census}")
    monkeypatch.setattr(fw, "_THROUGHPUT_RATE_WINDOW_MINUTES", 30)
    line = fw._throughput_alert_message(census)
    assert "= 0.33 / 30 min" in line, (
        "with the window at 30 the rate is 12 * 30 / 1085 = 0.3318 per 30 min, so the "
        f"line neither divided by 30 nor labelled its own window 30 min: {line}")
    assert "/ 15 min" not in line, (
        f"the window in the label is a literal that survived moving the constant: "
        f"{line}")
    assert "(1085 min since boot)" in line, (
        f"the elapsed window the label belongs to is no longer on the line: {line}")

    alerts = _watch_alerts(monkeypatch)
    await fw.tick(q)
    assert len(alerts) == 1, (
        f"a 45-vs-20 day over the pinned floor posted {len(alerts)} lines, so the "
        f"posted text is not the text under test: {alerts}")
    assert "/ 30 min" in alerts[0], (
        f"the line that reaches a person labels its rate with something other than "
        f"the constant: {alerts[0]}")
    assert "/ 15 min" not in alerts[0], (
        f"the posted line still carries the literal window: {alerts[0]}")


def test_the_docstring_that_states_the_rate_denominator_names_the_constant():
    """#3063 clause 3: the denominator sentence names the constant, not a number.

    `_throughput_alert_message`'s docstring stated the denominator as
    `max(minutes_since_boot, 15)`. The rendered label now interpolates, and a prose
    number beside it drifts the same silent way: whoever moves the constant to 30
    reads a sentence still saying 15 and re-prices the floor against a window nobody
    set. The node takes the function's own source through `inspect`, cuts the ONE
    sentence that states the denominator at its NEXT SENTENCE BOUNDARY (a period, so
    rewording the sentence narrows what is checked instead of raising here), and asks
    of that sentence that the denominator expression name
    `_THROUGHPUT_RATE_WINDOW_MINUTES`. The expression is pinned rather than the digit
    `15` banned, because the same sentence carries the worked `22.5 / 15 min` example
    of an UNFLOORED denominator — arithmetic at the shipped value, not a claim about
    the window, and left alone by the item's own finding.
    """
    src = inspect.getsource(fw._throughput_alert_message)
    start = src.find("The rate's denominator is")
    assert start != -1, (
        "the sentence stating what the since-boot rate divides by is gone, so nothing "
        "here can say whether it names the constant or a number")
    tail = src[start:]
    ends = [i for i in (tail.find(". "), tail.find(".\n")) if i > 0]
    assert ends, (
        f"the denominator sentence never ends, so this node could not bound the text "
        f"it is grading: {tail[:120]!r}")
    sentence = tail[:min(ends) + 1]
    assert ("max(minutes_since_boot, _THROUGHPUT_RATE_WINDOW_MINUTES)"
            in sentence), (
        f"the denominator sentence does not name the constant the divisor reads: "
        f"{sentence!r}")
    assert "max(minutes_since_boot, 15)" not in sentence, (
        f"the denominator sentence still states the window as a bare 15, so it drifts "
        f"the day the constant moves: {sentence!r}")


# ── #3097: the async route forwards the census clock it was handed ────────────
# Every node above pins the clock by calling `_throughput_census` DIRECTLY, because
# that function takes `now` and documents it as the one clock both the day gate and
# `minutes_since_boot` are read from. The route the watchdog's tick actually takes is
# `_census_failure_throughput`, and it did not accept or forward `now` — so the single
# node that walks the census all the way to a human's note had to measure its elapsed
# window against the real hour, and its floor for that window was wrong: red for every
# run in the hour 00:00–00:59Z at base 7fab8fb4 (#3097). This node is the seam itself,
# not the arithmetic downstream of it — the arithmetic is the witness node's job, in
# tests/test_daily_note_append_witness.py.

def _census_clock_recorder(monkeypatch):
    """Replace the census with a spy that names the clock and thread it got, and posts nothing.

    Patching the census is the only way to see the ARGUMENT rather than a number it
    produced: every downstream reading is identical whether `now` arrived or not, since
    `now=None` is exactly the wall-clock default. Returning None is what keeps the spy
    from walking into the watermark and the alert path, which are pinned elsewhere.
    Each entry is the `(now, thread)` pair the census actually received, the second
    half being what makes the executor hop observable from inside the spy.
    """
    seen = []

    def _spy(queue, now=None):
        seen.append((now, threading.current_thread()))
        return None

    monkeypatch.setattr(fw, "_throughput_census", _spy)
    return seen


async def test_the_async_census_route_forwards_its_pinned_clock_across_the_hop(
        monkeypatch, tmp_path):
    """#3097: `now` survives the executor hand-off; the tick's own call stays None.

    `_throughput_census` runs on a worker thread taken from `run_in_executor`, so the
    forwarding is a thread-boundary claim and is checked as one. The spy records the
    `(now, thread)` pair it was handed, and this node asserts three things: the pinned
    instant is what the census received, the census ran on a thread OTHER than the one
    awaiting the wrapper (so the node is pinning the clock the shipped route actually
    uses and not one it bypasses), and the two-argument call `tick` makes — line 1868
    of this module's own file — still hands over None. That last one is not
    decoration: defaulting `now` to the pinned value would freeze the window the
    shipped alarm reports, and the first two assertions would still pass.
    """
    seen = _census_clock_recorder(monkeypatch)
    q = _throughput_queue(tmp_path / "forward.db", [])
    awaiting = threading.current_thread()

    await fw._census_failure_throughput(asyncio.get_running_loop(), q,
                                        now=_THROUGHPUT_NOW)
    await fw._census_failure_throughput(asyncio.get_running_loop(), q)

    assert len(seen) == 2, (
        f"the census should be reached once per call, got {len(seen)}")
    assert seen[0][0] == _THROUGHPUT_NOW, (
        "the pinned census clock did not reach the census across the executor "
        f"hand-off — the async route measures `minutes_since_boot` against the wall "
        f"clock, which is #3097: {seen[0][0]!r}")
    assert seen[0][1] is not awaiting, (
        "the census ran on the thread that awaited the wrapper instead of on the "
        f"executor thread, so this node would be pinning a clock the shipped route "
        f"never reaches: {seen[0][1].name!r}")
    assert seen[1][0] is None, (
        "the two-argument route the tick takes must leave the census on the wall "
        f"clock, so a shipped alarm cannot report a frozen window: {seen[1][0]!r}")


# ── #3494: a cluster field, so a multi-episode day cannot read as one bad day ──
# Two day totals, a rule list and a min/max span are arithmetically incapable of
# telling ONE bad day from TWO unrelated episodes inside a day, and the one temporal
# clause #2956 added — `; 15 of them since host boot <iso>` — was being read as an
# ONSET on the day it shipped, when the boot was the outage's TERMINUS: 26 of that
# day's 41 failures precede 2026-10-26T21:53:25+00:00, and the day's real event
# (15 failures in 207 s across 4 sources) is over an hour BEFORE it. These nodes pin
# the reading that fixes it: the densest five-minute stretch of the counted day, its
# two instants, how many distinct sources sat inside it, and the boot's position
# against it in three words. Nothing here moves a threshold — the fixtures trip the
# floor leg exactly as the day did, and `test_the_census_posts_on_a_137_versus_7_day_
# and_stays_silent_at_8_versus_7` still answers None for the 8-versus-7 neighbour.
#
# The fixtures are SYNTHETIC rows on `_THROUGHPUT_DAY`, never a read of
# `~/lloyd-data/workers.db`: the store is above the witness byte ceiling, it moves
# under every run, and the shape is what is being pinned, not the day.

#: The boot the 2026-10-26 alarm named, and which `uptime -s` confirmed as the live
#: one (14:53:25 PDT). Chosen because of where it falls: AFTER the day's largest
#: cluster, which is the reading the line got backwards.
_THROUGHPUT_CLUSTER_BOOT = dt.datetime.fromisoformat(
    f"{_THROUGHPUT_DAY}T21:53:25+00:00")

#: 9 failures in 220 s across 3 sources, `14:23:00.381464Z` to `14:26:40.350172Z` —
#: the store's own 9 rows of that episode, read back 2026-10-29, stamps and sources.
#: `14:24:28.112615` and `14:24:28.159224` are 46.6 MILLISECONDS apart and are the pair
#: clause 2 is about: any reading that truncates the stamp to a second, a minute, or a
#: lexical slice loses one of them and reports 8.
_EPISODE_A = (
    ("14:23:00.381464", "autocode"),
    ("14:24:28.112615", "board-steward"),
    ("14:24:28.159224", "owed-check"),
    ("14:24:38.449895", "owed-check"),
    ("14:25:00.325311", "owed-check"),
    ("14:25:30.262251", "board-steward"),
    ("14:26:32.699756", "owed-check"),
    ("14:26:36.462642", "owed-check"),
    ("14:26:40.350172", "owed-check"),
)

#: 15 failures in 207 s across 4 sources, `20:36:20.730021Z` to `20:39:47.501810Z`,
#: opening with 4 rows inside ONE SECOND (0.074 s apart) — again the store's own rows. Four sources failing in the same second is one
#: shared dependency, which is the whole reason the field exists — and it is invisible
#: to every number the line carried before this item.
_EPISODE_B = (
    ("20:36:20.730021", "youtube-digest"),
    ("20:36:20.731048", "arch-review"),
    ("20:36:20.799738", "owed-check"),
    ("20:36:20.804447", "bench-mine"),
    ("20:36:41.939759", "bench-mine"),
    ("20:37:09.193391", "owed-check"),
    ("20:37:09.250245", "bench-mine"),
    ("20:37:18.865458", "owed-check"),
    ("20:37:24.461853", "owed-check"),
    ("20:37:40.579869", "bench-mine"),
    ("20:37:42.821587", "bench-mine"),
    ("20:37:45.039304", "bench-mine"),
    ("20:38:43.594820", "bench-mine"),
    ("20:38:47.601149", "bench-mine"),
    ("20:39:47.501810", "owed-check"),
)

#: The 17 rows that are NOT an episode, and the only synthetic stamps here: 2 isolated
#: failures hours before the boot (`unclassified`, so `other` stays non-zero and
#: visible) and 15 spread 5 minutes apart after it, chosen to reproduce the day's
#: 26 pre-boot against 15 since-boot — the arithmetic the shipped line inverted. The
#: day's real first and last failures are 05:25:38.217235Z and 22:23:47.078957Z, so the
#: `failures span …` literals below are this fixture's own shape, not the day's. The spread is deliberate: no window of it reaches 3 rows, so
#: it can never be mistaken for the day's largest cluster.
_CLUSTER_AFTER_BOOT = ("21:58", "22:03", "22:08", "22:13", "22:18", "22:23", "22:28",
                       "22:33", "22:38", "22:43", "22:48", "22:53", "22:58", "23:03",
                       "23:08")
_CLUSTER_STRAGGLERS = (("07:12:05.118244", "board-steward"),
                       ("12:40:31.902776", "autocode"))


def _episode_rows(day, episode, summary):
    """Seeding rows for an episode tuple, stamped in this store's own ISO format."""
    return [(day, summary, f"{day}T{when}+00:00", source)
            for when, source in episode]


def _two_episode_day(day=_THROUGHPUT_DAY):
    """41 failures shaped like UTC 2026-10-26: two episodes, 26 of them pre-boot.

    Against 9 on the predecessor, so the FLOOR leg fires and the ratio leg does not —
    the same pair of verdicts the real day reached (41 is 4.6x nine, nowhere near 10x),
    which is what lets these nodes assert the printed rule list as a literal.
    """
    return (_episode_rows(day, _CLUSTER_STRAGGLERS, "unclassified thing happened")
            + _episode_rows(day, _EPISODE_A, "run failed: no structured answer")
            + _episode_rows(day, _EPISODE_B,
                            "ConnectError: all connection attempts failed")
            + [(day, "run failed: no structured answer", when,
                ("owed-check", "autocode", "board-steward")[n % 3])
               for n, when in enumerate(_CLUSTER_AFTER_BOOT)])


def _spread_rows(day, count, every_minutes=6, first_minute=0):
    """`count` rows `every_minutes` apart — a spread too thin to cluster at width 5."""
    return [(day, f"run {n} failed: no structured answer",
             f"{first_minute + n * every_minutes // 60:02d}:"
             f"{first_minute + n * every_minutes % 60:02d}")
            for n in range(count)]


def _instants(pairs):
    """`[(HH:MM:SS.ffffff, source), …]` → the `[(aware_instant, source), …]` the helper reads."""
    return [(dt.datetime.fromisoformat(f"{_THROUGHPUT_DAY}T{when}+00:00"), source)
            for when, source in pairs]


def test_the_census_reports_the_largest_cluster_of_the_counted_day(monkeypatch, tmp_path):
    """Clauses 1, 3 and 5: 15 rows, 207 s, 4 sources — and the boot AFTER it.

    The fixture is `_two_episode_day()`: 41 failures against 9, episode A 9 in 220 s
    across 3 sources at 14:23Z and episode B 15 in 207 s across 4 at 20:36Z. The field
    has to name B, not A — which is precisely the half the filing pass got wrong, since
    it compared A's tight 220 s against B's FULL 79-minute extent and called A the
    day's largest. Over a five-minute window B wins on count (15 > 9), and that is the
    whole point: the window is what makes the shared-dependency signature visible.

    `sources` is 4 because four jobs died inside the same second, and 220/207 are the
    rounded whole seconds a reader gets by subtracting the two printed bounds.
    """
    _boot_pinned(monkeypatch, _THROUGHPUT_CLUSTER_BOOT)
    q = _throughput_queue(tmp_path / "cluster.db",
                          _two_episode_day() + _throughput_rows(_THROUGHPUT_PREV, 9))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, (
        "41 failed against 9 trips the pinned floor of 40, so there is a census to "
        "report a cluster on and there was not one")
    assert census["newer"] == 41 and census["older"] == 9, (
        f"the day counts the alarm already printed changed: {census['newer']} against "
        f"{census['older']} — #3494 adds a clause, it does not move these")

    cluster = census["cluster"]
    assert cluster is not None, (
        f"the census carried no cluster at all: {census}")
    assert cluster["count"] == 15, (
        f"episode B's 15 rows inside 20:36:20Z–20:39:47Z is the day's densest "
        f"five-minute stretch; the field reported {cluster['count']}, which means the "
        f"window is not five minutes wide or episode A won on the wrong arithmetic")
    assert cluster["sources"] == 4, (
        f"the winning window spans bench-mine, owed-check, arch-review and "
        f"youtube-digest — 4 distinct sources is the reading that says ONE shared "
        f"dependency failed, and the field said {cluster['sources']}")
    assert cluster["start"] == dt.datetime.fromisoformat(
        f"{_THROUGHPUT_DAY}T20:36:20.730021+00:00"), (
        f"the cluster starts at the first row's parsed instant, microseconds and all, "
        f"got {cluster['start']!r}")
    assert cluster["end"] == dt.datetime.fromisoformat(
        f"{_THROUGHPUT_DAY}T20:39:47.501810+00:00"), (
        f"got {cluster['end']!r}")
    seconds = round((cluster["end"] - cluster["start"]).total_seconds())
    assert seconds == 207, (
        f"20:36:20.730021Z to 20:39:47.501810Z is 206.77 s, which reads as the 207 s "
        f"the item quotes and not as 206: got {seconds}")
    assert cluster["start"] > _THROUGHPUT_CLUSTER_BOOT or \
        cluster["end"] < _THROUGHPUT_CLUSTER_BOOT, (
        "these nodes render the boot RELATION, and it only means anything if the "
        "cluster and the boot are the two separated things the day had")


def test_the_cluster_window_slides_on_parsed_instants_not_on_the_stamp_strings(
        monkeypatch, tmp_path):
    """Clause 2: the 46.6-millisecond pair is TWO rows, so episode A is 9 and not 8.

    Episode A alone is made the day's densest stretch here — 9 rows over 220 s against
    32 spread 6 minutes apart, 41 in all — so the census has to walk that pair to
    report its count. The bounds are asserted as the exact parsed instants, down to
    `microsecond == 381464`: a cluster computed by slicing `started_at`, or by
    truncating it to a second or a minute, cannot produce a number with those digits in
    it however it counts. The three nodes of arithmetic after the census are the same
    claim aimed at the window's EDGE, which is where a unit error lives: a pair exactly
    five minutes apart is inside a CLOSED five-minute window, and one five minutes and
    one microsecond apart is not.
    """
    _boot_pinned(monkeypatch, _THROUGHPUT_CLUSTER_BOOT)
    q = _throughput_queue(
        tmp_path / "microseconds.db",
        _episode_rows(_THROUGHPUT_DAY, _EPISODE_A, "run failed: no structured answer")
        + _spread_rows(_THROUGHPUT_DAY, 32)
        + _throughput_rows(_THROUGHPUT_PREV, 9))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["newer"] == 41, (
        "9 clustered rows plus 32 spread ones is 41, over the pinned floor, and this "
        f"node asserts episode A's numbers: {census and census['newer']}")
    cluster = census["cluster"]
    assert cluster["count"] == 9, (
        "episode A is 9 rows and two of them are 46.6 ms apart, so a cluster reporting "
        f"{cluster['count']} has read the stamp as a string, a second, or a minute and "
        "lost one of the pair")
    assert cluster["sources"] == 3, (
        f"autocode, board-steward and owed-check are the 3 sources of that episode, "
        f"got {cluster['sources']}")
    assert cluster["start"].microsecond == 381464 and \
        cluster["end"].microsecond == 350172, (
        f"{cluster['start']!r} to {cluster['end']!r} are not the two instants the "
        f"episode is stamped at: the bounds are printed from the parsed instants the "
        "window slid on, and a lexical reading has no microseconds to report")

    width = fw._THROUGHPUT_CLUSTER_WINDOW_MINUTES
    exact = fw._largest_failure_cluster(
        _instants((("14:00:00.000000", "owed-check"),
                   ("14:05:00.000000", "arch-review"))), width)
    assert exact["count"] == 2, (
        "a pair exactly five minutes apart is inside a closed five-minute window, so "
        f"the window is open at the far end: {exact}")
    over = fw._largest_failure_cluster(
        _instants((("14:00:00.000000", "owed-check"),
                   ("14:05:00.000001", "arch-review"))), width)
    assert over["count"] == 1, (
        "five minutes plus one MICROSECOND is outside the window, and a reading that "
        f"rounds the stamp to a second cannot tell the two apart: {over}")
    assert fw._largest_failure_cluster([], width) is None, (
        "an empty day yielded a cluster instead of nothing to report")


class _RecordingConnection:
    """The census's own connection, with every SQL it issues kept for the record.

    Wrapping rather than re-implementing: the census only ever `execute`s and `close`s,
    and the point of the shim is that the census cannot know it is being watched — a
    `SELECT` added to the census shows up here whether its author meant to be seen or
    not, which is the only way to pin "one reading of the store" from outside it.
    """

    def __init__(self, conn, seen):
        self._conn = conn
        self._seen = seen

    def execute(self, sql, params=()):
        self._seen.append(sql)
        return self._conn.execute(sql, params)

    def executescript(self, sql):
        self._seen.append(sql)
        return self._conn.executescript(sql)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._conn.close()
        return False

    def close(self):
        self._conn.close()


def _query_recorder(monkeypatch) -> list[str]:
    """Record the SQL the CENSUS issues. Install it AFTER the queue is seeded."""
    seen: list[str] = []
    real = WorkQueue._connect

    def spy(self):
        return _RecordingConnection(real(self), seen)

    monkeypatch.setattr(WorkQueue, "_connect", spy)
    return seen


def test_the_cluster_reads_source_from_the_query_the_census_already_makes(
        monkeypatch, tmp_path):
    """Clause 3: `source` rides along on the day's own SELECT — no second read of `runs`.

    The distinct-source count is a column the census did not fetch before this item, and
    the cheap way to get it is a second `SELECT` over the same store on the same tick.
    That is the thing this node refuses: exactly four statements touch `runs` per census,
    and the one that fetches the day's rows is the one that names `source`. The 4 in
    `sources` is then asserted against the same fixture, so a query that selected a literal
    or a join that collapsed the sources cannot pass it either.

    Four, not the three this node was written against: #5181 added the store's own age
    (`SELECT MIN(completed_at) FROM runs`, issued by `WorkQueue.oldest_run_completed_at()` in
    `workers/queue.py`) so the alarm can publish
    the hours it really covers instead of the hours it asked for. That one is named below and
    excluded from the count this clause is about, because the claim is that the *source*
    count costs no extra read — and a claim quietly relaxed from three to four would grade
    nothing.
    """
    _boot_pinned(monkeypatch, _THROUGHPUT_CLUSTER_BOOT)
    q = _throughput_queue(tmp_path / "one-reading.db",
                          _two_episode_day() + _throughput_rows(_THROUGHPUT_PREV, 9))
    seen = _query_recorder(monkeypatch)
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, (
        "41 against 9 has to reach a census before its SQL can be graded")

    over_runs = [s for s in seen if "FROM runs" in s]
    age_reads = [s for s in over_runs if "MIN(completed_at)" in s]
    assert len(age_reads) == 1, (
        f"exactly one statement dates the store for the window marker, and there were "
        f"{len(age_reads)}: {age_reads}")
    counted = [s for s in over_runs if s not in age_reads]
    assert len(counted) == 3, (
        f"the census is supposed to read `runs` three times per verdict for its own counts "
        f"(complete-day probe, day counts, the day's rows) and issued {len(counted)}: "
        f"{counted}")
    assert census["observation_kind"]["kind"] == "window", (
        "the age read exists to date the window, so it cannot be there without a marker")
    day_query = [s for s in over_runs if "substr(started_at, 1, 10) = ?" in s]
    assert len(day_query) == 1, (
        f"exactly one statement fetches the counted day's rows, so the cluster's "
        f"sources have to come from it; there were {len(day_query)}: {day_query}")
    assert "source" in day_query[0].lower(), (
        f"the day's own query does not select `source`, so a distinct-source count is "
        f"a second read of the store: {day_query[0]}")
    assert census["cluster"]["sources"] == 4, (
        f"the same query has to yield the 4 sources of episode B, and the census "
        f"reported {census['cluster']['sources']}")


def test_the_line_prints_the_cluster_and_the_boot_s_position_against_it(
        monkeypatch, tmp_path):
    """Clause 4: the new clause is on the line and the old text is byte-for-byte intact.

    The four substrings asserted as literals are the ones #2890 and #2899 pinned and the
    ones #3494's clause 4 says are untouched — the two day counts, the fired-rule
    parenthetical, the class tally and the `failures span …` bounds — so they are written
    out in full rather than re-derived, and a reflowed line that "keeps the same
    information" fails here instead of shipping. Then the two new readings: 15 failures
    over 207 s inside a 5 min window across 4 sources, and `boot follows the largest
    cluster`, which is the sentence that replaces the false onset the since-boot count
    used to imply while leaving that count exactly where #2956 put it.
    """
    _boot_pinned(monkeypatch, _THROUGHPUT_CLUSTER_BOOT)
    q = _throughput_queue(tmp_path / "cluster-line.db",
                          _two_episode_day() + _throughput_rows(_THROUGHPUT_PREV, 9))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["cluster"]["count"] == 15, (
        f"this node renders the fixture clause 5 describes, got {census and census['cluster']}")
    line = fw._throughput_alert_message(census)

    assert (f"worker pool failure throughput: 41 failed runs on UTC {_THROUGHPUT_DAY} "
            f"against 9 on UTC {_THROUGHPUT_PREV} (floor rule: >= 40)") in line, line
    assert ("; classes: no structured answer 24, connect error 15, other 2"
            f"; failures span {_THROUGHPUT_DAY}T07:12Z to "
            f"{_THROUGHPUT_DAY}T23:08Z.") in line, line
    assert (f"largest cluster 15 failures over 207 s inside a "
            f"{fw._THROUGHPUT_CLUSTER_WINDOW_MINUTES} min window "
            f"({_THROUGHPUT_DAY}T20:36:20Z to {_THROUGHPUT_DAY}T20:39:47Z) "
            f"across 4 sources") in line, line
    assert "15 of them since host boot " \
        f"{_THROUGHPUT_CLUSTER_BOOT.isoformat()} = 1.72 / 15 min " in line, line
    assert "(131 min since boot); boot follows the largest cluster" in line, (
        f"the since-boot count is on the line with no statement of where the boot sits "
        f"against the cluster — the bare count is the defect: {line}")
    assert "boot precedes the largest cluster" not in line, line
    assert "boot falls inside the largest cluster" not in line, line


def test_the_cluster_prints_and_the_boot_clause_stays_absent_without_a_boot_instant(
        monkeypatch, tmp_path):
    """Clause 4's other half: no anchor means no boot clause, and the cluster still prints.

    The two things are independent by construction — the cluster is computed from the
    day's rows, and only the RELATION needs the host clock — so a machine that will not
    say when it came up loses the relation and keeps the burst. The absence assertions are
    #2956's, kept verbatim in force: a rate measured from a boot the census does not know
    is the invention that defect was about.
    """
    monkeypatch.setattr(fw, "_host_boot_instant", lambda: None)
    q = _throughput_queue(tmp_path / "cluster-no-boot.db",
                          _two_episode_day() + _throughput_rows(_THROUGHPUT_PREV, 9))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["boot"] is None \
        and census["since_boot"] is None, (
        f"the census invented a boot out of a missing anchor: {census}")
    assert census["cluster"] is not None and census["cluster"]["count"] == 15, (
        f"the cluster comes from the day's own rows, so a missing boot cannot take it "
        f"away: {census['cluster']}")

    line = fw._throughput_alert_message(census)
    assert f"largest cluster 15 failures over 207 s inside a " \
        f"{fw._THROUGHPUT_CLUSTER_WINDOW_MINUTES} min window" in line, line
    assert "across 4 sources" in line, line
    assert "since host boot" not in line, (
        f"the line names a boot instant the census does not have: {line}")
    assert "/ 15 min" not in line, (
        f"the line printed a rate with no window to compute it from: {line}")
    assert "largest cluster" in line and "boot follows" not in line, (
        f"the relation was printed without one of its two sides: {line}")


def test_the_cluster_width_is_read_from_the_constant_and_not_from_the_rate_window(
        monkeypatch, tmp_path):
    """Clause 1: move `_THROUGHPUT_CLUSTER_WINDOW_MINUTES` and the window moves with it.

    #3063's method, applied to the new constant. Three rows 3 minutes apart at width 5
    make a cluster of 2; at width 6 the far row joins and it is 3 — and the printed unit
    says 6, because the label interpolates too. Then the mirror of the same claim: the
    since-boot RATE window is patched to the cluster width's value, which must change
    the rate and leave the cluster alone. The two constants measure different things (a
    denominator in one case, a burst width in the other) and a diff that unified them
    would move one figure and silently move the other; this is the node that notices.
    """
    assert fw._THROUGHPUT_CLUSTER_WINDOW_MINUTES == 5, (
        "five minutes is the item's stated width and its triage adopted it as the "
        "contract's call; the nodes below assert 9-and-15-row clusters over it")
    pairs = (_spread_rows(_THROUGHPUT_DAY, 41, every_minutes=3)
             + _throughput_rows(_THROUGHPUT_PREV, 9))
    q = _throughput_queue(tmp_path / "width.db", pairs)
    _boot_pinned(monkeypatch, _THROUGHPUT_CLUSTER_BOOT)

    at_five = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert at_five is not None and at_five["cluster"]["count"] == 2, (
        f"rows 3 minutes apart put 2 of them in a closed 5-minute window, got "
        f"{at_five and at_five['cluster']}")
    monkeypatch.setattr(fw, "_THROUGHPUT_CLUSTER_WINDOW_MINUTES", 6)
    at_six = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert at_six["cluster"]["count"] == 3, (
        "at width 6 the third row is inside the window (0, 3, 6 min spans exactly 360 "
        f"s), so a count still 2 means the width is a literal somewhere: "
        f"{at_six['cluster']}")
    line = fw._throughput_alert_message(at_six)
    assert "inside a 6 min window" in line, (
        f"the census widened to 6 and the line still prints a literal width: {line}")
    assert "inside a 5 min window" not in line, line

    # …and the mirror image. The rate window is moved to a value the cluster width does
    # NOT share: if the two constants had been unified, the cluster would widen to 11
    # rows (a 3-minute spread inside half an hour) and the label would follow.
    monkeypatch.setattr(fw, "_THROUGHPUT_CLUSTER_WINDOW_MINUTES", 5)
    monkeypatch.setattr(fw, "_THROUGHPUT_RATE_WINDOW_MINUTES", 30)
    rate_only = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    rate_line = fw._throughput_alert_message(rate_only)
    assert rate_only["cluster"]["count"] == 2, (
        "the since-boot RATE window is the denominator of a different figure: widening "
        f"it to 30 minutes moved the cluster to {rate_only['cluster']['count']}, which "
        "is the two constants having been unified")
    assert "inside a 5 min window" in rate_line, (
        f"the cluster's printed width followed the rate constant: {rate_line}")
    assert "/ 30 min" in rate_line, (
        "the rate patch did not take effect at all, which would let the assertion above "
        f"pass by moving nothing: {rate_line}")


def test_the_cluster_width_appears_only_as_the_constant():
    """Clause 1's other half: no literal 5 in the census, and no reuse of the rate one.

    Behaviour above proves the numbers follow the constant; this pins the shape that
    keeps them doing so. `_throughput_census` must name
    `_THROUGHPUT_CLUSTER_WINDOW_MINUTES` and must not name
    `_THROUGHPUT_RATE_WINDOW_MINUTES` at all — the census reads neither today except for
    the cluster width, and the day it someone reaches for the 15 to widen a burst, the
    rate silently changes too. The formatter is checked with its DOCSTRING cut off,
    because that prose quotes an example line containing `5 min window` and the thing
    under judgement here is the f-string.
    """
    census_src = inspect.getsource(fw._throughput_census)
    assert "_THROUGHPUT_CLUSTER_WINDOW_MINUTES" in census_src, (
        "the census no longer reads the width from the module constant")
    assert "_THROUGHPUT_RATE_WINDOW_MINUTES" not in census_src, (
        "the census is reading the rate window, which is the denominator of a "
        "different figure")

    src = inspect.getsource(fw._throughput_alert_message)
    doc_end = src.index('"""', src.index('"""') + 3)
    body = src[doc_end + 3:]
    assert "{_THROUGHPUT_CLUSTER_WINDOW_MINUTES} min window" in body, (
        "the printed width is no longer interpolated from the constant, so it is a "
        "literal in the f-string: #3063 is exactly this defect one clause away")


def test_the_relation_helper_states_all_three_positions_and_needs_both_sides():
    """Clauses 3 and 4: precedes / falls inside / follows, and nothing when either side is absent.

    Three words are the entire correction, so all three are asserted by their printed
    spelling rather than by an enum a reader has to chase. The endpoints belong to the
    cluster — the window is closed — so a boot exactly at a bound `falls inside`: a boot
    ramp that begins at a burst's first failure IS that burst, which is 2026-10-17's
    shape (#2956), and reading it as "follows" would put the reboot before the damage.
    """
    start = dt.datetime.fromisoformat(f"{_THROUGHPUT_DAY}T20:36:20.730021+00:00")
    end = dt.datetime.fromisoformat(f"{_THROUGHPUT_DAY}T20:39:47.501810+00:00")
    cluster = {"count": 15, "start": start, "end": end, "sources": 4}

    assert fw._boot_cluster_relation(start - dt.timedelta(seconds=1),
                                     cluster) == "boot precedes the largest cluster"
    assert fw._boot_cluster_relation(end + dt.timedelta(seconds=1),
                                     cluster) == "boot follows the largest cluster"
    assert fw._boot_cluster_relation(start + dt.timedelta(seconds=30),
                                     cluster) == "boot falls inside the largest cluster"
    assert fw._boot_cluster_relation(start, cluster) == "boot falls inside the largest cluster", (
        "the window is closed, so a boot at the cluster's first instant is inside it")
    assert fw._boot_cluster_relation(end, cluster) == "boot falls inside the largest cluster"

    assert fw._boot_cluster_relation(None, cluster) is None, (
        "a boot the machine would not name produced a relation anyway")
    assert fw._boot_cluster_relation(start, None) is None, (
        "a relation to a cluster that does not exist produced text")


# ── #3516: the seat's roster is derived from `tick()`, never copied by hand ───
#
# Three places say what `fleet_watchdog.tick()` runs and exactly one of them
# implements it: this module's own header is the roster of record;
# `WorkerPool._watch_fleet`'s docstring and §Dispatch of
# `architecture/workers-jobs.md` are copies. The copies rot every time a step
# arrives, which has now happened twice. #1682 moved the alarms onto this seat
# with the list living in `scheduled_task.enqueue_if_due`; #2552 then added the
# lost-cycle ledger (2026-10-11) and #2890 the failure-throughput census
# (2026-10-17), and no copy said so — on 2026-10-27 the seat's own docstring
# still named three steps, and the module header a reader could have pointed at
# named the same three under a headline counting four. A hand-maintained list of
# "what this seat runs", kept in a file that does not run it, is not a thing
# review can hold, so the steps are DERIVED below from `tick()`'s own source and
# every copy is held to that derivation. The reverse direction — a roster that
# keeps a step `tick()` no longer calls — is out of scope: derivation runs one
# way, and `test_workers_doc_claims.py`'s retired-sentence controls cover the
# other half of the same class.

#: The roster this module shipped from #1682 until #3516 — its headline and the list
#: beneath it, verbatim, as `git show HEAD:workers/fleet_watchdog.py` had them. It is
#: carried so the checks below can be shown to bite: a derivation no shorter list
#: ever failed is a description of today, not a guard (#1689's `RETIRED_SENTENCE`,
#: same reason).
RETIRED_ROSTER = """Three alarms and one scan live here, and none of them is about enqueuing:

- the grossly-overdue / starving-queue stall alarm (#24/#48/#75, #1550);
- the second stall assertion (#421);
- the unparseable-task-file scan (#939).
"""

#: The two steps that roster left out even in prose, each with the phrase a later
#: roster has to use for it. Both keys are steps `tick()` awaits unconditionally, so
#: a walker that stopped seeing them fails this constant's own check below rather
#: than letting the omission read as healed prose.
RETIRED_ROSTER_OMITS = {"_window_losses": "lost-cycle",
                        "_census_failure_throughput": "census"}

#: Both closed enumerations `WorkerPool._watch_fleet`'s docstring carried until
#: #3516 — the summary line and the body sentence, verbatim, whitespace as it stood.
#: Carried for the same reason as `RETIRED_ROSTER`: a ban on a phrase the banned text
#: does not contain is a ban on nothing (#1689's `RETIRED_SENTENCE`).
RETIRED_WATCH_FLEET_ROSTERS = (
    "Run the fleet's stall alarms and the task-file scan (#1682).",
    "the two stall alarms, the starving clause and the unparseable-task-file scan")

#: A step with no name yet, for the mutation in the control below. `tick()` gaining
#: a call is the event this section exists to catch, and waiting for one to happen
#: is not a test of the catch.
SYNTHETIC_STEP = "_a_step_added_to_the_tick"

#: Branch kinds, whose guard decides whether the body runs at all. Whether that
#: guard is worth descending through is the whole judgement below, so it is made
#: per statement rather than by a blanket skip. Matched by class name to stay
#: version-proof (`TryStar` on 3.11+, `Match` on 3.10+).
_BRANCH_STMT = {"If", "For", "AsyncFor", "While", "Match"}

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
                 "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
                 "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
                 "twenty": 20}

#: The headline count, spelled as a word or a digit and anchored on the noun it
#: counts. Anchored on purpose: "Three alarms and one scan" is a count sentence too,
#: and the one a check cannot read is the one that stops agreeing with its list.
_ROSTER_COUNT_RE = re.compile(
    r"\b(\d{1,2}|One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|Eleven|Twelve"
    r"|Thirteen|Fourteen|Fifteen|Sixteen|Seventeen|Eighteen|Nineteen|Twenty)"
    r"\s+steps?\b")


def _module_functions() -> set[str]:
    """Every function `workers/fleet_watchdog.py` defines at its top level.

    The filter that keeps the derivation to THIS module's steps: `tick()` also
    awaits `loop.run_in_executor` and calls `autonomy._utcnow()`, and neither is
    a step of the seat.
    """
    return {n.name for n in ast.parse(inspect.getsource(fw)).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _awaited_name(call: ast.Call) -> str:
    """The function an awaited call runs: its own callable, or the one handed to
    `run_in_executor`, which is how this seat runs its sync detectors."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if (isinstance(call.func, ast.Attribute) and call.func.attr == "run_in_executor"
            and len(call.args) >= 2 and isinstance(call.args[1], ast.Name)):
        return call.args[1].id
    return ""


def _decision_names(body: list[ast.stmt]) -> set[str]:
    """Names `tick()` binds FROM a step's own answer — `overdue`, `starving`,
    `stalled`, `dropped`.

    They are what separates the seat's steps from a step's consequences. A branch
    tested on one of them is what the seat does WITH a finding — the alert, its
    streak, the source it names — and is not a step of its own; a branch tested on
    nothing but `_state` and the clock (`if scan_at is None or ...`) is a cadence
    guard the seat holds before it has learned anything, so what it admits is a
    step. Derived from the bindings rather than from a list of branch variables, so
    the next cadence guard is descended without anyone editing this.
    """
    bound: list[tuple[list[ast.expr], ast.expr]] = []
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Assign):
            bound.append((node.targets, node.value))
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            bound.append(([node.target], node.value))
    out: set[str] = set()
    for targets, value in bound:
        if not any(isinstance(s, ast.Await) for s in ast.walk(value)):
            continue
        for tgt in targets:
            if isinstance(tgt, ast.Name):
                out.add(tgt.id)
            elif isinstance(tgt, (ast.Tuple, ast.List)):
                out.update(e.id for e in tgt.elts if isinstance(e, ast.Name))
    return out


def _tick_steps() -> list[str]:
    """The steps `tick()` runs, discovered from `tick()`'s own source.

    The rule is stated at length because the clauses this serves are only as good
    as it. A STEP is a function this module defines that `tick()` awaits — either
    directly (`await _census_failure_throughput(loop, queue)`) or as the callable
    handed to `run_in_executor` (`await loop.run_in_executor(None, _grossly_overdue,
    queue)`) — reached without crossing a branch whose guard depends on a step's
    answer. That is the one judgement the derivation makes, it is made by
    `_decision_names` from the bindings rather than by naming variables here, and it
    is what keeps `_alert` and `_oldest_wait` out of the roster: both sit under
    `if overdue or starving:` / `if stalled and ...`, so they are how an alarm reports
    and not what the seat runs. No name is excluded by hand, which is the habit
    #3516 is filed against. Two omissions come with the rule and are accepted with
    it: a step whose only call site sits under a step's own finding would be missed,
    and a step whose work lives entirely inside a helper `tick()` never names is
    invisible to any derivation of call sites. Both are louder in review than a
    hardcoded list ever was.
    """
    body = ast.parse(inspect.getsource(fw.tick)).body[0].body
    defined = _module_functions()
    decisions = _decision_names(body)
    steps: list[str] = []

    def guarded_by_a_finding(node: ast.expr) -> bool:
        return any(n.id in decisions for n in ast.walk(node) if isinstance(n, ast.Name))

    def note(expr: object) -> None:
        for node in ast.walk(expr):
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
                name = _awaited_name(node.value)
                if name in defined and name not in steps:
                    steps.append(name)

    def visit(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If):
                if guarded_by_a_finding(stmt.test):
                    continue
                note(stmt.test)
                visit(stmt.body)
                visit(stmt.orelse)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                if guarded_by_a_finding(stmt.iter):
                    continue
                note(stmt.iter)
                visit(stmt.body)
            elif isinstance(stmt, ast.While):
                if guarded_by_a_finding(stmt.test):
                    continue
                visit(stmt.body)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                # An `except` body is a fault route, not a pass of the seat.
                visit(stmt.body)
                visit(stmt.orelse)
                visit(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                visit(stmt.body)
            elif isinstance(stmt, (ast.Match,)):
                continue
            else:
                note(stmt)

    visit(body)
    return steps


def _roster(doc: str) -> tuple[str, int]:
    """`doc`'s first bullet list with the count line above it, and how many items.

    Scoped to the FIRST list because `fleet_watchdog`'s header has a second one —
    "What stayed on the dispatch side, and why" — and a check that read the whole
    header could be satisfied by a bullet about what does NOT run here.
    """
    lines = doc.splitlines()
    if not any(ln.startswith("- ") for ln in lines):
        raise AssertionError("no bullet list in this docstring, so there is no "
                             "roster here to hold to the code")
    first = next(i for i, ln in enumerate(lines) if ln.startswith("- "))
    head = first - 1
    while head > 0 and not lines[head].strip():
        head -= 1
    end = first
    while end < len(lines) and lines[end].strip():
        end += 1
    items = sum(1 for ln in lines[first:end] if ln.startswith("- "))
    return "\n".join(lines[head:end]), items


def _roster_count(roster: str) -> int | None:
    """The count a roster's headline states, or None where it states none."""
    m = _ROSTER_COUNT_RE.search(roster.splitlines()[0])
    if not m:
        return None
    token = m.group(1)
    return int(token) if token.isdigit() else _NUMBER_WORDS[token.lower()]


def _steps_missing_from(steps: list[str], roster: str) -> list[str]:
    """The derived steps whose name is absent from `roster`, in tick order."""
    return [name for name in steps if name not in roster]


def test_the_roster_derivation_bites_on_the_text_it_was_written_for():
    """Control before any claim about today: the derivation and the roster check
    both have to FAIL on the roster this module shipped until #3516.

    Two things are proven here, and the rest of the section assumes both. First,
    the walker genuinely reads the code: the two steps the old prose omitted are
    exactly the two it finds and the old text lacks, so an omission is evidence
    about the prose and not a symptom of a broken parse. Second, the count check
    can fail: the retired headline counted four steps over a list naming three,
    and states its number in a form the check refuses to read — which is the
    disagreement clause 1 exists to end. Third, the mutation: `tick()` gaining a
    step it does not name is conjured, since the alternative is to wait for the
    rot to happen again and call the passing test a guard.
    """
    steps = _tick_steps()
    assert steps, "the walker found no step in `tick()`; every node below is blind"
    assert steps == list(dict.fromkeys(steps)), (
        f"the derivation returned duplicates: {steps}")
    assert set(steps) <= _module_functions(), steps

    retired, retired_items = _roster(RETIRED_ROSTER)
    assert retired_items == 3, (
        f"the retired roster no longer names three steps, so the disagreement this "
        f"node is built on is not the one being controlled for: {retired!r}")
    assert "Three alarms and one scan" in retired, (
        "the retired headline no longer counts four steps over a list of three, so "
        "clause 1's defect has moved and this control is stale")
    assert _roster_count(retired) is None, (
        "the retired headline states its count in the form the check reads, so the "
        "count requirement below would pass on the text it was written to reject")

    # The two steps the roster lost, checked twice over: the walker still has to see
    # them in `tick()`, and the prose still has to lack the words for them. One
    # assertion without the other would pass on a broken parse.
    for name, phrase in RETIRED_ROSTER_OMITS.items():
        assert name in steps, (
            f"`tick()` no longer runs {name} unconditionally, so this control proves "
            "nothing about the roster that omitted it")
        assert phrase not in retired.lower(), (
            f"the retired roster turns out to mention the {phrase} after all, so it is "
            "not the omission this section is built on")
    assert _steps_missing_from(steps, retired) == steps, (
        "the retired roster turns out to name a step by function name, which the "
        "derivation would then have accepted — the rot it stands for was naming its "
        f"steps only in prose: {_steps_missing_from(steps, retired)}")

    assert _steps_missing_from(steps + [SYNTHETIC_STEP],
                               _roster(fw.__doc__ or "")[0]) == [SYNTHETIC_STEP], (
        "a step added to `tick()` without joining the roster is not being caught — "
        "either the roster is no longer the first bullet list, or the node below it "
        "is checking something other than the derivation")


def test_the_module_roster_names_every_step_the_tick_runs():
    """Clause 2: this module's header is the roster of record, so every step
    `tick()` runs has to be named in it — by the derivation above, not by a list
    of names repeated here.

    That is what makes the roster of record earn the name: `tick()` is the only
    place the steps are decided, a step added there has to arrive here in the same
    change, and the failure names the step that did not.
    """
    steps = _tick_steps()
    roster, _items = _roster(fw.__doc__ or "")
    assert _steps_missing_from(steps, roster) == [], (
        f"`tick()` runs {steps} but the roster in "
        "`workers/fleet_watchdog.py`'s module header does not name all of them; the "
        "seat's own file is the roster of record, so the step joins it here and in "
        "`WorkerPool._watch_fleet`'s docstring, not anywhere else")


def test_the_module_roster_headline_counts_the_steps_it_lists():
    """Clause 1: the headline count agrees with the list beneath it.

    "#2890 and #2552 both arrived under a headline that still said `Three alarms
    and one scan`" is the sentence a reader trusts and a maintainer never
    re-counts, which is why the number is compared with the list rather than
    admired. The count is read from the headline's own words; the list is counted
    from its own bullets; only their agreement is the claim.
    """
    roster, items = _roster(fw.__doc__ or "")
    assert items >= 2, (
        f"the roster lists {items} step(s), so a headline cannot disagree with it and "
        "this node has nothing to compare")
    stated = _roster_count(roster)
    assert stated is not None, (
        "the roster's headline no longer states its count as `N steps`, so nothing "
        f"here can notice it drifting from the list beneath it: {roster!r}")
    assert stated == items, (
        f"the roster's headline counts {stated} step(s) and the list beneath it names "
        f"{items} — #1682's `Three alarms and one scan` stood over a list of three for "
        "two steps' worth of arrivals (#2552, #2890), and a reader has no way to tell "
        "which of the two is the stale one")

    # ...and the census, the step whose arrival nobody counted, is named WITH its
    # issue and its own name in that list, not merely alluded to.
    assert "_census_failure_throughput" in roster, (
        "the failure-throughput census is not in the roster list itself")
    assert "#2890" in roster, (
        "the census is named in the roster without the issue that added it")


def test_watch_fleet_names_every_step_and_no_longer_closes_the_roster():
    """Clause 3: the caller's docstring keeps its convenience enumeration, and that
    enumeration is now held to the same derivation — with the closed list it used to
    be banned from the file.

    `workers/pool.py` is not where the steps are implemented, so its list can
    never be authoritative; it survives only as a pointer a reader lands on from
    the call site, which is exactly why the sentence below was true for two weeks
    and read as complete. The ban is on the CLOSED form, phrased as the whole
    roster: an enumeration that names every step cannot be closed, and this node
    is what keeps it that way.
    """
    steps = _tick_steps()
    doc = " ".join((WorkerPool._watch_fleet.__doc__ or "").split())
    assert doc, "`WorkerPool._watch_fleet` has no docstring to check"
    pool_src = " ".join((Path(__file__).resolve().parent.parent / "workers" /
                         "pool.py").read_text(encoding="utf-8").split())

    for retired in RETIRED_WATCH_FLEET_ROSTERS:
        # Control before each ban: the constant has to be a closed enumeration of
        # THIS seat, or the `not in` below is a ban on a phrase the scan could
        # never have matched (#1689's vacuity control, applied per form).
        assert ("stall alarm" in retired and "scan" in retired), (
            f"{retired!r} is no longer a closed enumeration of the fleet's seat, so "
            "banning it proves nothing about the one this node retires")
        assert not any(name in retired for name in steps), (
            f"the retired form {retired!r} turns out to name a step by function name, "
            "so it was not the prose the derivation was missing after all")
        assert retired not in doc, (
            "the seat's docstring is back to presenting the stall alarms, the starving "
            "clause and the scan as its whole roster — the state that stood for two "
            "weeks while #2552's ledger and #2890's census ran unnamed (#3516)")
        assert retired not in pool_src, (
            f"{retired!r} moved elsewhere in `workers/pool.py` rather than leaving it")

    missing = _steps_missing_from(steps, doc)
    assert missing == [], (
        f"`_watch_fleet`'s docstring does not name {missing}, which `tick()` runs; "
        "the pointer here has to be beside the steps, because a reader who comes "
        "from the call site reads THIS file and stops")
    assert "fleet_watchdog" in doc, (
        "the seat's docstring no longer says whose roster it is calling, which is the "
        "half that tells a reader where the authoritative list is")


# ── #3713: a held lane is not a stalled pool ─────────────────────────────────

def _seed_lane(q, source, *, count, **age):
    """Enqueue `count` rows of `source` and age them all to the same instant."""
    stamp = _ago(**age)
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.executemany(
            "INSERT INTO queue (source, kind, payload_json, priority, state, "
            "enqueued_at) VALUES (?,?,?,?,?,?)",
            [(source, f"{source}:clause", '{"item_id": 3713}', 72, "queued", stamp)]
            * count)
        conn.commit()


def test_rows_behind_an_engaged_gate_do_not_fire_the_starving_clause(tmp_path, monkeypatch):
    """The same six rows, only the gate named: the alarm goes quiet, and comes back.

    Measured 2026-11-02: `pool.round_hold.engaged` true from 12:40:24Z holding 11
    lanes, `pool.paused` false, 2 of 6 slots in flight, and `owed-check` publishing
    33,428 s of wait. `_queue_starving` took `max()` over every source's wait, so those
    six rows — which the pool had deliberately excluded from the claim query in SQL —
    were 3x-`max_duration` evidence that the pool was failing to claim work. It was not:
    it was holding that work on purpose.

    One store, read twice, is the whole node, because the alarm and the panel must
    move together: with `held_sources` naming the lane the figure is 0.0, and with no
    gate named the same rows are a stall again. A change that suppressed the figure
    everywhere would pass the first assertion and fail the second, and that second
    half is #1526's four-day outage — rows past every bound with nothing holding them.
    """
    q = WorkQueue(tmp_path / "held-starve.db")
    _seed_lane(q, "owed-check", count=6, hours=9)

    assert fw._queue_starving(q, 3600, ["owed-check"]) == 0.0, (
        "a round hold that took owed-check out of the claim query was reported as a "
        "starving pool; a lane a gate is holding cannot be a pool failing to claim")
    age = fw._queue_starving(q, 3600, [])
    assert age > 3 * 3600 and pytest.approx(age, abs=120) == 9 * 3600, (
        "with no gate engaged the same six rows are starvation again, which is the "
        "shape #1526's four days had and the split must not silence")

    # The default asks the running pool, which is the same function the health route
    # calls — so the alert and the Mission Control figure are one read, not two that
    # happen to agree. Asserted on the call's own kwargs, not on the returned number,
    # because two call sites can return the same figure from different inputs.
    seen = []
    real_read = q.pending_wait_by_source

    def spy(**kwargs):
        seen.append(kwargs)
        return real_read(**kwargs)

    monkeypatch.setattr(q, "pending_wait_by_source", spy)
    monkeypatch.setattr(fw, "current_held_source_names", lambda: ["owed-check"])
    assert fw._queue_starving(q, 3600) == 0.0
    assert fw._oldest_wait(q) == (0.0, None)
    assert [s["held_sources"] for s in seen] == [["owed-check"], ["owed-check"]], (
        "the two detectors did not pass the same set of held names to the same read, "
        "so the alert's figure and the payload's can still disagree")


async def test_an_unheld_lane_still_alerts_and_the_alert_names_no_held_source(
        tmp_path, monkeypatch):
    """Held rows out of the figure, unheld rows still in the alert, one source named.

    The clause's other half measured on the same payload: `youtube-digest` waited
    12,188 s and `board-steward` 6,259 s with NOTHING holding either, and a fix that
    silenced those too would be a way to stop the alarm rather than a way to read the
    queue. The seed below therefore holds `owed-check` (6 rows, 9 h) and leaves
    `scheduled-task` alone at 20 h, then runs a full tick — the detector and the alert
    that prints its figure in the same sentence (`#2692`'s `oldest claimable queue item
    is …`), which is the line the item says cannot be allowed to disagree.

    Expected: one stall alert, its figure the 20 h of the UNHELD lane (1200 min), and
    no held age in it at all.
    """
    q = WorkQueue(tmp_path / "mixed-starve.db")
    _seed_lane(q, "owed-check", count=6, hours=9)
    _seed_lane(q, "scheduled-task", count=1, hours=20)
    monkeypatch.setattr(fw, "current_held_source_names", lambda: ["owed-check"])

    assert fw._queue_starving(q, 3600) > 3 * 3600, (
        "a 20 h row of a source no gate is holding must cross the threshold with a "
        "held 9 h lane in the same queue")
    age, source = fw._oldest_wait(q)
    assert pytest.approx(age, abs=120) == 20 * 3600, (
        "the age the alert prints is not the age of the oldest CLAIMABLE row")
    assert source == "scheduled-task", (
        f"the alert blamed a lane that was not starving: {source}")

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)
    stall = [a for a in alerts if "claimable" in a]
    assert len(stall) == 1, f"expected the one starving-queue alert: {alerts}"
    assert "oldest claimable queue item is 1200 min old" in stall[0], stall[0]


# ── #4089: the throughput line carries the pause shape its own window holds ───
#
# The window these nodes measure is `[boot, now]` = 1,085 min: `_THROUGHPUT_BOOT` is
# 06:00:00Z on the counted day, `_THROUGHPUT_NOW` is 00:05:00Z the next morning, and
# `minutes_since_boot` already prints 1085 on the shipped line. A pause span is seeded by
# its offset in MINUTES from the boot instant, so every expected figure below is one the
# node itself can write down.
#
# The real shape they are scaled from, measured read-only against
# `/home/alansrobotlab/lloyd-data/workers.db` at triage on 2026-11-12 and re-measured on
# 2026-11-16: eleven spans inside the 5,636 min window the 2026-11-12T00:01Z line printed,
# 1,583.7 min taken by a person (take row 59, opened 2026-11-10T03:59:26.118737+00:00,
# lifted 2026-11-11T06:23:09.671403+00:00) and 252.6 by a machine.


def _pause_instant(minutes_from_boot) -> str:
    """A `pause_journal` stamp `minutes_from_boot` after the pinned boot instant."""
    return (_THROUGHPUT_BOOT + dt.timedelta(minutes=minutes_from_boot)).isoformat()


def _throughput_paused(q, spans):
    """Journal `spans` = `(taken_min, released_min_or_None, kind, actor)` into `q`'s store.

    Written through `WorkQueue.pause_journal_append`, the only writer the pool has, rather
    than by hand-plugging rows: that is what pairs a lift to its take via `hold_id`, and a
    seeder that paired them itself would leave the real pairing logic unpinned. A release
    carries the kind that WAS holding, as the schema demands, and `None` leaves the hold
    open — the shape of a fleet nobody resumed.
    """
    for taken, released, kind, actor in spans:
        q.pause_journal_append(value="1", holder_kind=kind, actor=actor,
                               at=_pause_instant(taken))
        if released is not None:
            q.pause_journal_append(value="0", holder_kind=kind,
                                   actor=f"{actor} (release)",
                                   at=_pause_instant(released))
    return q


def _throughput_pressure_rows():
    """45 failures on the counted day against 20 on its predecessor: the floor fires.

    `_boot_split_rows()` also puts 33 of them a minute apart, so a 5-minute cluster
    exists on the line and the degradation node below can assert the cluster field
    SURVIVES a journal it cannot read, rather than asserting around its absence.
    """
    return _boot_split_rows() + _throughput_rows(_THROUGHPUT_PREV, 20)


def test_the_throughput_line_names_person_and_machine_held_minutes_inside_the_window(
        monkeypatch, tmp_path):
    """Clause 1: two figures, one clause, both clipped to the window the alarm counts.

    Four spans are seeded and only two may be reported: a person hold that OPENS 30 min
    before the boot instant and releases at +120 (clipped, so 120.0 min, not 150.0), a
    machine hold wholly inside at +300..+420 (120.0), a machine hold that ended 540..600
    min BEFORE the window opened, and a person hold taken 60 min AFTER the alarm instant.
    The first is the case the item's own hold is: `skills-review: hold for Alan …` opened
    2026-11-10T03:59:26 and is 1,200.6 min of the base day, so a reader needs the part
    inside the window, not the whole hold. Both excluded spans have to stay out, or the
    clause over-reports a window the responder cannot check.
    """
    _boot_pinned(monkeypatch)
    q = _throughput_queue(tmp_path / "pause-shape.db", _throughput_pressure_rows())
    _throughput_paused(q, [
        (-30, 120, "person", "skills-review: hold for Alan until lloyd-f1 all-clear"),
        (300, 420, "machine", "eval-window:context-rot"),
        (-600, -540, "machine", "before-the-window"),
        (1145, 1205, "person", "after-the-alarm"),
    ])
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None and census["pause"] is not None, (
        "the census reported no pause shape at all for a store with two spans inside "
        f"its window: {census and census.get('pause')}")
    shape = census["pause"]
    assert shape["window_min"] == 1085, (
        f"the window this clause names must be the one the boot clause already prints "
        f"(06:00Z yesterday to 00:05Z today = 1085 min), got {shape['window_min']}")
    assert shape["person_min"] == 120.0 and shape["machine_min"] == 120.0, (
        f"a hold opened before the window must be clipped to its start, and a span "
        f"outside the window must not count at all: {shape}")
    assert shape["spans"] == 2, f"only two seeded spans overlap the window: {shape}"

    line = fw._throughput_alert_message(census)
    assert ("Pool held 120.0 min by a person and 120.0 min by a machine across 2 pause "
            "spans inside the 1085 min window since host boot." in line), line


def test_the_throughput_pause_clause_counts_spans_and_never_merges_the_two_kinds(
        monkeypatch, tmp_path):
    """Clause 2: the span count is on the line, and no summed held figure is.

    Three spans, two kinds: 90.5 person min plus 7.5 and 10.0 machine min. The sum, 108.0,
    is asserted ABSENT — `108.0 min held` is one number where the responder needs two,
    because a person's halt and a process that died holding the fleet have opposite
    remedies (resume it / go find what died), which is the #2498 distinction the stall
    alarm's `(person hold)` already carries and this line did not.
    """
    _boot_pinned(monkeypatch)
    q = _throughput_queue(tmp_path / "pause-spans.db", _throughput_pressure_rows())
    _throughput_paused(q, [
        (0, 90.5, "person", "alan"),
        (200, 207.5, "machine", "eval-window"),
        (400, 410, "machine", "voice-review engine A/B (claude)"),
    ])
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    shape = census["pause"]
    assert (shape["person_min"], shape["machine_min"], shape["spans"]) == (
        90.5, 17.5, 3), f"{shape}"

    line = fw._throughput_alert_message(census)
    assert "across 3 pause spans" in line, line
    assert "90.5 min by a person" in line, line
    assert "17.5 min by a machine" in line, line
    assert "108.0 min" not in line, (
        f"the two kinds were summed into one held figure, which is the reading the "
        f"item refuses: {line}")
    assert "More than half that window" not in line, (
        f"90.5 of 1085 min is 8.3 % person-held, so the majority sentence has no "
        f"business appearing: {line}")


def test_the_throughput_line_says_so_only_when_more_than_half_the_window_is_person_held(
        monkeypatch, tmp_path):
    """Clause 3: the majority sentence is strictly-over-half, in both directions.

    542.5 min is exactly half of 1085, so it must NOT carry the sentence; 542.6 must. A
    threshold asserted on one side only is a threshold nobody can tell from `always` or
    `never`, and 50 % is the boundary the item states as the boundary.
    """
    _boot_pinned(monkeypatch)
    rows = _throughput_pressure_rows()

    q_half = _throughput_queue(tmp_path / "half.db", rows)
    _throughput_paused(q_half, [(0, 542.5, "person", "alan")])
    at_half = fw._throughput_census(q_half, now=_THROUGHPUT_NOW)["pause"]
    assert (at_half["person_min"], at_half["window_min"]) == (542.5, 1085), at_half
    half_line = fw._throughput_alert_message(
        fw._throughput_census(q_half, now=_THROUGHPUT_NOW))
    assert "Pool held 542.5 min by a person" in half_line, half_line
    assert "More than half that window was held by a person" not in half_line, (
        f"a window that is exactly half person-held was reported as a majority: "
        f"{half_line}")

    q_over = _throughput_queue(tmp_path / "over.db", rows)
    _throughput_paused(q_over, [(0, 600, "person", "alan")])
    over_census = fw._throughput_census(q_over, now=_THROUGHPUT_NOW)
    assert over_census["pause"]["person_min"] == 600.0, over_census["pause"]
    over_line = fw._throughput_alert_message(over_census)
    assert "More than half that window was held by a person" in over_line, (
        f"600 of 1085 min (55.3 %) is a majority held by a person and the line is "
        f"silent about it: {over_line}")


def test_the_throughput_pause_shape_comes_from_journal_history_not_live_pause_state(
        monkeypatch, tmp_path):
    """Clause 4: the hold that explains the numbers has usually already been released.

    This is the 2026-11-11 case at fixture scale. The person hold releases at +440 min —
    645 min, 10.75 h, before the alarm instant — and the real one had been released 17.6 h
    before the line posted. Two things are pinned together: the same store yields an EMPTY
    live-pause clause (so `_operator_pause_clause`, wired to the stall alarm, could never
    have carried this), and a hold that was never lifted at all still counts, clipped to
    the alarm instant (the +1025 machine take, unclosed, is 60.0 min). Then the live-state
    route is made to raise, and the reading does not change — proof the census never
    consults it.
    """
    _boot_pinned(monkeypatch)
    q = _throughput_queue(tmp_path / "released.db", _throughput_pressure_rows())
    _throughput_paused(q, [
        (240, 440, "person", "skills-review: hold for Alan until lloyd-f1 all-clear"),
        (1025, None, "machine", "kv_gate never resumed"),
    ])
    assert fw._operator_pause_clause(q) == "", (
        "this store's live pause state is holding, so the empty live clause below would "
        "prove nothing about where the alarm's numbers came from")

    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    shape = census["pause"]
    assert (shape["person_min"], shape["machine_min"], shape["spans"]) == (
        200.0, 60.0, 2), (
        f"a hold released 10.75 h before the alarm still belongs to the window, and an "
        f"unclosed hold runs to the alarm instant: {shape}")

    line = fw._throughput_alert_message(census)
    assert ("Pool held 200.0 min by a person and 60.0 min by a machine across 2 pause "
            "spans inside the 1085 min window since host boot." in line), line

    from workers import pool as pool_module
    def _refusing(queue):
        raise AssertionError("the throughput census read LIVE pause state")
    monkeypatch.setattr(pool_module, "operator_pause_state", _refusing)
    again = fw._throughput_alert_message(
        fw._throughput_census(q, now=_THROUGHPUT_NOW))
    assert again == line, (
        "the pause shape moved when the live-state route was taken away, so it is not "
        f"pure journal history: {again}")


def test_an_unreadable_journal_or_an_unheld_window_costs_only_the_pause_clause(
        monkeypatch, tmp_path):
    """Clause 5: three stores render ONE line, and the stall alarm's clause is untouched.

    Same 45-vs-20 day on three stores: an empty journal, a journal whose only spans lie
    outside the window, and a store whose `pause_journal` table has been dropped from
    under the census (the read failure). All three lines are asserted BYTE-IDENTICAL,
    because the day counts, the fired-rule parenthetical, the cluster field, the
    since-boot rate, the class tally and the `failures span` bounds are what every other
    node and the owed re-pricing of the floor read (#2890, #2899, #2956, #3494), and a
    missing pause clause may not disturb one of them. The empty and out-of-window stores
    differ only in `spans: 0` against a `None` shape, which is the difference between
    "nothing held it" and "I could not look" — kept in the census, kept off the line.
    """
    _boot_pinned(monkeypatch)
    rows = _throughput_pressure_rows()

    q_empty = _throughput_paused(
        _throughput_queue(tmp_path / "empty.db", rows), [])
    q_outside = _throughput_queue(tmp_path / "outside.db", rows)
    _throughput_paused(q_outside, [(-600, -540, "person", "before the window"),
                                   (1145, 1205, "machine", "after the alarm")])
    q_broken = _throughput_queue(tmp_path / "broken.db", rows)
    broken_conn = sqlite3.connect(str(tmp_path / "broken.db"))
    broken_conn.execute("DROP TABLE pause_journal")
    broken_conn.commit()
    broken_conn.close()

    empty_census = fw._throughput_census(q_empty, now=_THROUGHPUT_NOW)
    outside_census = fw._throughput_census(q_outside, now=_THROUGHPUT_NOW)
    broken_census = fw._throughput_census(q_broken, now=_THROUGHPUT_NOW)

    assert broken_census is not None, (
        "a journal that would not answer silenced the whole alarm: #1682's rule is that "
        "one reader's fault may not stop the throughput line")
    assert broken_census["pause"] is None, broken_census
    assert empty_census["pause"] == {"window_min": 1085, "person_min": 0.0,
                                     "machine_min": 0.0, "spans": 0}, empty_census
    assert outside_census["pause"] == empty_census["pause"], (
        f"spans outside the window were counted into it: {outside_census['pause']}")

    empty_line = fw._throughput_alert_message(empty_census)
    assert empty_line == fw._throughput_alert_message(outside_census)
    broken_line = fw._throughput_alert_message(broken_census)
    assert broken_line == empty_line, (
        f"a failed journal read moved the line: {broken_line}")
    assert "Pool held" not in empty_line and "pause span" not in empty_line, empty_line

    # …and every figure that was on the line before this clause exists is still on it.
    assert "45 failed runs on UTC" in empty_line, empty_line
    assert f"against 20 on UTC {_THROUGHPUT_PREV}" in empty_line, empty_line
    assert "floor rule: >= 40" in empty_line, empty_line
    assert "largest cluster" in empty_line, empty_line
    assert "= 0.17 / 15 min" in empty_line and "(1085 min since boot)" in empty_line, (
        empty_line)
    # The pinned boot is 06:00Z and this fixture's densest stretch is 00:00–00:05Z, so
    # the relation the shipped line prints here is `follows`, not `precedes`.
    assert "boot follows the largest cluster" in empty_line, empty_line
    assert "classes:" in empty_line and "no structured answer 33" in empty_line, empty_line
    assert "connect error 10" in empty_line and "other 2" in empty_line, empty_line
    assert f"failures span {_THROUGHPUT_DAY}T" in empty_line, empty_line

    # The stall alarm's own hold clause, on the same diff: byte-unchanged, because this
    # item touches the throughput line's shape and not the live-hold path.
    person_stall = fw._operator_pause_clause(
        _held_watchdog_queue(tmp_path / "stall", kind="person"))
    assert "the worker pool is PAUSED by operator (person hold)" in person_stall, (
        person_stall)
    assert "claims are held by that pause, not by this scheduler" in person_stall, (
        person_stall)


# ── #4210 — the nextrun alert can now see a fleet-level operator pause ───────
#
# The published pair this removes, one page and two lines apart:
# `memory/2026-11-14.md:12` (00:33 PST) reads `the worker pool is PAUSED by operator
# (person hold), held 27.3 h since 2026-11-13T05:14:28.410328+00:00`, while `:14`
# (02:02 PST, the same page) posts a 16-task nextrun alert whose cause clause is
# `nothing holds it; dispatch did not enqueue it`. One fleet, and the same hold ~28.8 h
# old when the second line was written; the wrong sentence is the one that never read
# the pause. The reason it never read it is a signature —
# `_nextrun_alert_message(stalled: list[dict])` is handed the flagged rows and nothing
# else, so `_operator_pause_clause(queue)` is unreachable from it by construction even
# though both of its call sites sit inside `tick(queue)`, where the due-ness alarm a
# few lines above already calls that clause with the same object.


def test_a_held_fleet_makes_the_nextrun_alert_name_the_pause(
        board, monkeypatch, tmp_path):
    """Clause 1 + 5: a live pause reaches the nextrun message, through the ONE clause.

    Two claims, deliberately separated. The first is observable: on a board whose pool
    is held, the alert text names the hold — its kind, its hours, and the since-instant
    the watermark row carries. The hold is `_held_watchdog_queue`'s persisted watermark
    row, the same fixture #2615's holder-kind node uses, so this is the read the
    scheduler will actually make and not a flag on an in-memory object.

    The second claim is the one a green string cannot give you: the wording came from
    `_operator_pause_clause` reading the queue the builder was handed, not from a second
    pause reader bolted onto this emitter. The spy delegates to the real function and
    records what it was handed, so a private reimplementation of the read — the shape
    `_throughput_pause_shape` needed for a DIFFERENT reason, because that alarm counts a
    day that is already over and needs journal history — would leave `seen` empty and
    turn this node red while printing identical words. And because the recorded string
    is what lands in the message, clause 5's "the same figure on both lines" holds by
    construction: `test_the_stall_alarm_names_the_kind_of_hold_and_keeps_its_hours`
    pins that same function's output as the due-ness line's clause.

    The per-row `nothing holds it; dispatch did not enqueue it` sentence is asserted to
    SURVIVE beside the pause clause. That is the item's own bound, not an oversight: its
    triage records a separate open ruling on whether a live fleet pause should suppress
    that per-row sentence, and this round keeps it — so the fix adds the fleet's cause
    and deletes none of dispatch's.
    """
    from workers.pool import operator_pause_state

    q_held = _held_watchdog_queue(tmp_path / "held", kind="person")
    write_task(board, 720, frequency="daily", last_run=None, next_run=_ago(days=2))
    flagged = {e["id"]: e for e in fw._next_run_stalled(q_held)}
    assert 720 in flagged, (
        f"a daily row two days past its next_run is not visible to the scan, so "
        f"nothing below could fail: {sorted(flagged)}")
    assert not flagged[720]["hold"], (
        f"a per-task hold would replace the per-row dispatch sentence for the wrong "
        f"reason: {flagged[720]['hold']!r}")

    seen: list = []
    returned: list = []
    real = fw._operator_pause_clause

    def spy(queue):
        seen.append(queue)
        out = real(queue)
        returned.append(out)
        return out

    monkeypatch.setattr(fw, "_operator_pause_clause", spy)
    msg = fw._nextrun_alert_message([flagged[720]], queue=q_held)

    assert seen == [q_held], (
        "the pause wording did not come from `_operator_pause_clause` being handed the "
        f"queue, so a second reader is in play: {seen}")
    assert returned[0] and returned[0] in msg, (
        f"the clause `_operator_pause_clause` returned is not in the message it "
        f"returned it to: {msg!r}")
    assert "the worker pool is PAUSED by operator (person hold)" in msg, msg
    assert re.search(r"held \d+\.\d h since ", msg), (
        f"the hours-held figure is not on the line, so a reader cannot weigh the hold: "
        f"{msg!r}")
    since = operator_pause_state(q_held)["since"]
    assert since and f"since {since}" in msg, (
        f"the line must quote the row's own since-instant, not a restatement: "
        f"want {since!r} in {msg!r}")
    assert "nothing holds it; dispatch did not enqueue it" in msg, (
        f"the pause clause arrived by deleting the per-row sentence: {msg!r}")


def test_the_nextrun_alert_is_byte_identical_when_no_pause_is_held(
        board, monkeypatch, tmp_path):
    """Clause 2: handing the builder a queue must cost an unheld board nothing.

    Three call shapes are compared against today's one-positional call, which is the
    shape sixteen existing external callers use: `queue=None`, a queue that was never
    paused, and a queue whose hold was taken and then RESUMED. The third is the one that
    matters — `operator_pause_state` answers from the persisted row, a released hold is
    the overwhelmingly common case on this box, and a clause that leaked into it would
    both break the guard that greps this file's sentences and blame a person who touched
    nothing (the reason `_operator_pause_clause` gives for returning ""). A fourth
    assertion keeps this from passing by not reading: the spy still records exactly one
    call, so equality below is an empty clause and not a skipped read.
    """
    q_free = WorkQueue(tmp_path / "free" / "workers.db")
    write_task(board, 721, frequency="daily", last_run=None, next_run=_ago(days=2))
    flagged = {e["id"]: e for e in fw._next_run_stalled(q_free)}
    entries = [flagged[721]]

    q_resumed = _held_watchdog_queue(tmp_path / "resumed", kind="person")
    WorkerPool(q_resumed, slots=1).pause(False)

    seen: list = []
    real = fw._operator_pause_clause

    def spy(queue):
        seen.append(queue)
        return real(queue)

    monkeypatch.setattr(fw, "_operator_pause_clause", spy)
    today = fw._nextrun_alert_message(entries)
    assert seen == [], (
        "the one-positional call is no longer the unheld path: the builder reached for "
        f"a queue it was never handed: {seen}")

    assert fw._nextrun_alert_message(entries, queue=None) == today
    assert fw._nextrun_alert_message(entries, queue=q_free) == today, (
        "a queue with no pause appended something to the line")
    assert fw._nextrun_alert_message(entries, queue=q_resumed) == today, (
        "a released hold still reads as a live one on the nextrun line")
    # Two reads, not three: `queue=None` has no object to read and must not reach for
    # one, so the only calls are the two real queues. The count is what proves the two
    # equalities above came from an EMPTY clause rather than from the read being skipped.
    assert len(seen) == 2, (
        f"the two queue-taking calls did not each read the pause: {seen}")
    assert fw._operator_pause_clause(q_resumed) == "", (
        "the resumed fixture is not unheld, which is the case the comparison above "
        "exists to cover")


async def test_a_tick_on_a_held_board_posts_a_nextrun_alert_naming_the_pause(
        board, monkeypatch, tmp_path):
    """Clause 3: the alert that actually reaches a person names the pause.

    The seam, not the function. `tick(queue)` already holds the queue object — the
    due-ness alarm a few lines above the nextrun one calls `_operator_pause_clause(queue)`
    with it — so the defect is a parameter that was never handed over, and only driving
    the tick proves the handover at the posted-alert call site. Task 720 is built the
    way #1682's own pacing node builds its fixture (`last_run` absent, empty queue) so
    ONLY the `next_run` detector can see it: one posted alert, and the pause wording in
    that alert cannot have arrived from the other alarm.

    The since-instant is asserted rather than the hours figure, because the row's stamp
    is fixed and the elapsed figure is a clock reading: `held \\d+\\.\\d h` is pinned for
    presence by the node above without a test that can lose a rounding boundary.
    """
    from workers.pool import operator_pause_state

    _pacing_constants_unchanged()
    q_held = _held_watchdog_queue(tmp_path / "tick", kind="person")
    write_task(board, 720, frequency="daily", last_run=None, next_run=_ago(days=2))
    assert fw._next_run_stalled(q_held), (
        "the fixture is invisible to the `next_run` detector, so an alert naming the "
        "pause could only have come from somewhere else")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0,
                                  nextrun_streak=0, nextrun_alerted_at=None)
    alerts = _watch_alerts(monkeypatch)
    for _ in range(fw._STALL_NEXTRUN_TICKS):
        await fw.tick(q_held)

    assert len(alerts) == 1, (
        f"one late task on an idle queue is one alert, and the node below cannot say "
        f"which line a pause came from if there are two: {alerts}")
    assert "720" in alerts[0], alerts[0]
    assert "the worker pool is PAUSED by operator (person hold)" in alerts[0], alerts[0]
    since = operator_pause_state(q_held)["since"]
    assert f"since {since}" in alerts[0], (
        f"the posted line does not quote the hold's own since-instant: want {since!r} "
        f"in {alerts[0]!r}")


async def test_a_held_parked_board_logs_the_nextrun_scan_with_the_pause_too(
        board, monkeypatch, tmp_path, caplog):
    """The second call site: the parked-only log line gets the pause as well.

    #1661's grace route posts nothing and logs the same message at WARNING, and that
    record carries the same cause clause — so if only the posted alert were fixed, the
    log would go on telling a reader that dispatch failed to enqueue tasks the operator
    is holding. One late task, declaring its own park, so the branch is reached: no
    alert, one record, and the record names the hold.
    """
    import logging

    _pacing_constants_unchanged()
    q_held = _held_watchdog_queue(tmp_path / "parked", kind="machine")
    write_task(board, 722, frequency="daily", status="draft", last_run=None,
               next_run=_ago(days=3), parked="parked by Alan's standing ruling")
    flagged = fw._next_run_stalled(q_held)
    assert [(e["id"], bool(fw._parked_note(e))) for e in flagged] == [(722, True)], (
        f"the branch below needs a parked-only scan, not an empty one: {flagged}")

    _streak_at_alerting_threshold(monkeypatch, stall_streak=0,
                                  nextrun_streak=fw._STALL_NEXTRUN_TICKS - 1)
    alerts = _watch_alerts(monkeypatch)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fw.logger.name):
        await fw.tick(q_held)

    assert alerts == [], (
        f"a board whose only late task declares its park must post nothing, or this "
        f"node is grading the wrong branch: {alerts}")
    logged = [r.getMessage() for r in caplog.records
              if "declared parks only" in r.getMessage()]
    assert len(logged) == 1, (
        f"one parked-only scan must be exactly one log record: {logged}")
    assert "the worker pool is PAUSED by operator (machine hold)" in logged[0], logged[0]


# ── #4506 — one bound: the page threshold IS the first aging credit ─────────
#
# Three instruments answered "how long may a queued row wait before this is news" and
# none read what the others read: this file's starving clause paged at 3x the
# `scheduled-task` block's `max_duration_seconds` (3 x 3600 = 180 min on the live
# config), `workers/queue.py` started compensating a wait at 6 h, and a pre-registered
# reflection criterion invented 240 min mid-week. Every pass read one of them and
# reported as though it held the system's opinion — an 11 h 10 min wait called
# starvation from the page side, a 4 h wait called a defect from the invented one, both
# arithmetically correct against the number in hand. #4506 rules the wiring, not the
# value: `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS` (6 h = 21 600 s) is the opinion, the aging
# dead band IS its definition, and the alarm that pages a human reads it.
#
# The measurement that decided which of the two moved, read off `~/lloyd-data/workers.db`
# on 2026-11-22 with `select substr(claimed_at,1,10) d, count(*), round(avg(...),1),
# round(max(...),1) from queue where source='owed-check' and claimed_at is not null
# group by d`: 2026-11-20 = 68 rows, 64.7 avg, 290.1 max min; 2026-11-21 = 60 rows,
# 89.4 avg, 327.7 max min. Two consecutive days, no `pause_journal` span over either
# (the journal's newest row is id 74 at 2026-11-19T15:44:12Z, `value` 0), both over the
# 180-min page bound and both under the 6 h first credit — the bound crossed by design
# while the fleet was healthy, which is #2692's standing ruling re-measured. Nothing was
# measured against 6 h, so the page bound moved and the dead band did not.


def test_the_page_bound_is_the_first_aging_credit_not_a_config_multiple():
    """#4506 clause 1: one number, and the alarm reads it, not a multiple of a run cap.

    The arithmetic half is the relationship itself, stated once: the aging dead band and
    the page bound are the same 21 600 s, and `AGING_PERIOD_HOURS` still evaluates to 6 —
    #4506 moved which name holds the value, not the value, and
    `tests/test_workers_queue.py::test_the_aging_rule_is_three_named_numbers` is the node
    that pins the shipped triple (6, 15, 10) independently.

    This lives in this file rather than beside the aging constants on purpose:
    `tests/test_workers_queue.py`'s `q` fixture monkeypatches `AGING_PERIOD_HOURS` to
    100_000 on the module singleton in
    `test_the_aging_rule_is_three_named_numbers`, and reading the constant from a file
    that never installs that fixture is what keeps this node measuring 6 hours.
    """
    assert MAX_LEGITIMATE_QUEUE_WAIT_SECONDS == 21_600, (
        "the one number stopped being 6 h; the alarm text, the aging doc-comment and the "
        "measurement quoted at the head of this section all quote it in words")
    assert queue_mod.AGING_PERIOD_HOURS == 6, (
        "the dead band's value moved, which #4506 explicitly forbids — this round wires "
        "the two surfaces, it does not re-rule the 6 h")
    assert queue_mod.AGING_PERIOD_HOURS * 3600 == MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, (
        "the aging dead band and the page bound are two magnitudes again, which is the "
        "divergence #4506 was filed for: a 4 h wait was an alarm here and normal there")
    assert fw.MAX_LEGITIMATE_QUEUE_WAIT_SECONDS == MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, (
        "the watchdog no longer weighs the wait against the shared bound")


def test_the_page_bound_and_the_first_credit_fall_on_the_same_row(tmp_path):
    """#4506 clause 4, measured by both mechanisms on rows one minute apart.

    A relationship read off two constants can be satisfied by two constants that no
    behaviour uses, so the boundary is measured twice instead: once by the alarm that
    pages a person, once by the claim path that credits the age. Two rows one minute
    each side of 6 h are the whole fixture, and the config value handed to the detector
    is 300 s — under the shipped pre-#4506 code that made the bound 3 x 300 = 15 min, so
    BOTH rows would have paged and the quiet half of this node would be red. That is the
    divergence, pinned: the alarm now says the same thing about a wait that the credit
    says, at the same minute.

    The claim side is measured the way a worker measures an effective priority — by who
    gets the row, never by reading the formula. An `owed-check` row at 72 earns one
    credit of 15 points at 6 h (72 - 15 = 57), which beats a fresh `board-steward` row
    at 65 and loses to it untouched; one credit is the FIRST credit, so the crossover
    this node lands on is the same instant the alarm above crosses.
    """
    bound_minutes = MAX_LEGITIMATE_QUEUE_WAIT_SECONDS // 60

    quiet = WorkQueue(_aged_queued_row(
        tmp_path / "one-minute-inside.db", minutes=bound_minutes - 1))
    pages = WorkQueue(_aged_queued_row(
        tmp_path / "one-minute-past.db", minutes=bound_minutes + 1))
    assert fw._queue_starving(quiet, 300) == 0.0, (
        f"a {bound_minutes - 1} min wait paged the human, which is the shape two "
        "hold-free healthy days (290.1 and 327.7 min) had and #4506 ruled legitimate")
    assert fw._queue_starving(pages, 300) > MAX_LEGITIMATE_QUEUE_WAIT_SECONDS, (
        f"a {bound_minutes + 1} min wait did not page, so the bound is above the aging "
        "dead band and a starving row is now quieter than it was, not louder")

    def first_claimed_source(*, aged_minutes: int) -> str:
        probe = WorkQueue(tmp_path / f"credit-{aged_minutes}.db")
        aged = probe.enqueue(source="owed-check", kind="owed-check:clause",
                             payload={"item_id": 4506}, priority=72)
        probe.enqueue(source="board-steward", kind="board-steward:clause",
                      payload={"item_id": 4506}, priority=65)
        _age_queued_row(probe, row_id=aged, minutes=aged_minutes)
        claimed = probe.claim_next("w-4506")
        assert claimed is not None, "the queue claimed nothing, so nothing is pinned"
        return claimed.source

    assert first_claimed_source(aged_minutes=bound_minutes + 1) == "owed-check", (
        "the row the alarm pages for is still not credited by the claim path: the alarm "
        "and the rescue are about different waits again")
    assert first_claimed_source(aged_minutes=bound_minutes - 1) == "board-steward", (
        "the credit landed before the page bound, so a wait the system calls legitimate "
        "is already being compensated and the two numbers are not one number")


async def test_the_starvation_alert_names_the_shared_bound_in_its_own_words(
        board, monkeypatch, tmp_path):
    """#4506 clause 3: the alert still states the bound it weighed, in its own sentence.

    #2692 shipped this alarm quoting its own window (`claimed inside 180 min`) instead of
    leaving a reader to multiply a config field, and the item says keep that. Keeping it
    means keeping it TRUE: the minutes printed now come from
    `MAX_LEGITIMATE_QUEUE_WAIT_SECONDS`, so the sentence and the threshold cannot be
    about different intervals — the three other sites that carried a raw `3 *
    max_duration` were the attribution branch, its lookback and this text.

    The positive control that gives the absence check its teeth is `_STARVE_MAX_DURATION_S`
    = 3600: 3 x it is 180, the figure this alarm used to print. A clause that drifted back
    to the config multiple prints 180 and reddens both asserts below; a clause that printed
    no bound at all reddens the first.
    """
    _starve_config(monkeypatch)
    q = _starved_board_queue(tmp_path, "bound-in-words.db")
    _claim_rows(q, source="autotriage", n=3)

    alerts = _watch_alerts(monkeypatch)
    _streak_at_alerting_threshold(monkeypatch)
    await fw.tick(q)

    assert len(alerts) == 1, f"expected the one due-ness alert: {alerts}"
    msg = alerts[0]
    assert f"claimed inside {_STARVE_WINDOW_MIN} min" in msg, (
        f"the clause stopped naming the window it weighed "
        f"({_STARVE_WINDOW_MIN} min): {msg}")
    assert _STARVE_WINDOW_MIN == MAX_LEGITIMATE_QUEUE_WAIT_SECONDS // 60 == 360, (
        "the window named in the alert is not the shared bound")
    assert "claimed inside 180 min" not in msg, (
        "the sentence is quoting 3 x `max_duration_seconds` again — the magnitude a "
        f"reader used to have to derive from config: {msg}")


# ── #4273: the research-artifact watch is a step of this seat ─────────────────

def test_the_research_artifact_watch_is_a_named_step_of_the_seat_on_a_daily_bound():
    """#4273 clause 5: `_check_research_artifacts` runs from `tick()` — the fleet-watch
    seat `WorkerPool._watch_fleet` drives on the scheduler loop, which needs no free
    worker slot and makes no model call — on a cadence inside 24 h, and both rosters
    name it. The derivation is the one `test_the_module_roster_names_every_step_the_tick_runs`
    uses, so a step that left the tick would fail here rather than read as named."""
    assert "_check_research_artifacts" in _tick_steps()
    roster, _items = _roster(fw.__doc__ or "")
    assert "_check_research_artifacts" in roster and "#4273" in roster
    assert "_check_research_artifacts" in (WorkerPool._watch_fleet.__doc__ or "")
    assert 0 < fw._RESEARCH_ARTIFACT_SCAN_SECONDS <= 24 * 3600
    # The registry is read through its own module, never a model or the engine.
    src = inspect.getsource(fw._research_missing_artifacts)
    assert "research_store.store().stats()" in src
    for banned in ("httpx", "discord_alert", "run_prompt", "_engine"):
        assert banned not in inspect.getsource(fw._check_research_artifacts), banned


# ── #4865: the untracked-research-note probe is this seat's step, on its own beat ─────

def test_the_untracked_probe_is_a_named_step_of_the_seat_on_a_minutes_cadence():
    """#4865 clause 3, first half: `_check_research_untracked` is called by `tick`, is
    named by both rosters that enumerate this seat's steps, and its sampling constant is
    at most 300 s.

    The bound is the measurement, not a taste: the shortest exposure of a
    never-committed research note — last write to the sweep commit that first tracked it,
    over the twelve newest notes in `knowledge/research/` — was 2 min 50 s. A cadence
    over 300 s can report such a loss and still not bracket the short end of that range,
    which is the failure the 6 h registry arm has been giving for two lost cohorts. The
    two roster assertions are #3516's rule applied to a new step: a step that arrives
    while both enumerations stay complete is a step whose arrival nobody's list calls
    wrong, and the seat's own docstring has been the list that silently aged.
    """
    assert "_check_research_untracked" in _tick_steps()
    roster, items = _roster(fw.__doc__ or "")
    assert "_check_research_untracked" in roster, "the module's own roster is stale"
    assert "#4865" in roster, "the roster does not say which item added the step"
    assert "_check_research_untracked" in (WorkerPool._watch_fleet.__doc__ or ""), \
        "the enumeration at the seat's own call site is stale"
    assert 0 < fw._RESEARCH_UNTRACKED_SAMPLE_SECONDS <= 300, \
        fw._RESEARCH_UNTRACKED_SAMPLE_SECONDS


def test_the_untracked_probe_sampling_is_not_gated_by_the_research_artifact_scan():
    """#4865 clause 3, second half, in the form that cannot be faked by a comment: the
    EXECUTED body of `_check_research_untracked` names its own sampling constant and
    never `_RESEARCH_ARTIFACT_SCAN_SECONDS`.

    `ast.get_docstring` is dropped before the assertion because the docstring is the one
    place allowed to write the 6 h constant's name — to explain that the gate is not the
    other arm's — and a substring over raw source would grade that explanation as the
    gate itself. `test_research_artifact_watch.py` used to pass while its arm's docstring
    named the very cadence its body did not implement, and this node's shape is that
    lesson. The constant is read from the gate's own comparison rather than as a module
    attribute so a rename that leaves the comparison intact is still graded.
    """
    tree = ast.parse(inspect.getsource(fw._check_research_untracked))
    assert ast.get_docstring(tree.body[0]), "the arm must say why its gate is its own"
    tree.body[0].body = [s for s in tree.body[0].body
                         if not (isinstance(s, ast.Expr)
                                 and isinstance(s.value, ast.Constant))]
    code = ast.unparse(tree)
    assert "_RESEARCH_ARTIFACT_SCAN_SECONDS" not in code, (
        "the sampling gate now reads the 6 h arm's cadence, so a watchdog beat arriving "
        "inside that arm's skip window takes no sample and the bracket this item exists "
        "to produce goes unwritten")
    assert "_RESEARCH_UNTRACKED_SAMPLE_SECONDS" in code, (
        f"the gate does not read its own constant: {code}")


async def test_a_beat_inside_the_six_hour_skip_window_still_samples(tmp_path):
    """#4865 clause 3, EXECUTED at the instants that matter.

    Both arms are handed the same two timestamps four minutes apart — the exposure's own
    scale — and the registry arm declines the second because it is mid-6 h skip while the
    probe takes its second sample because its beat is its own. This is the executed half
    the sibling arm wanted and could not have: re-nesting this call under the 6 h gate is
    the change that leaves the probe silent while looking healthy, and every node that
    calls the arm exactly once passes through it.
    """
    q = WorkQueue(tmp_path / "untracked-beat.db")
    now = autonomy._utcnow()
    later = now + dt.timedelta(seconds=fw._RESEARCH_UNTRACKED_SAMPLE_SECONDS)
    assert fw._RESEARCH_UNTRACKED_SAMPLE_SECONDS < fw._RESEARCH_ARTIFACT_SCAN_SECONDS

    samples: list[int] = []

    def probe_runner():
        samples.append(1)
        return {"at": now.isoformat(), "losses": [], "settled": [], "dropped": []}

    first = await fw._check_research_untracked(q, now=now, probe_runner=probe_runner)
    assert first is not None and len(samples) == 1, first
    assert await fw._check_research_untracked(
        q, now=now + dt.timedelta(seconds=60), probe_runner=probe_runner) is None
    assert len(samples) == 1, "its own beat is still a beat, not a call every 30 s tick"
    assert await fw._check_research_untracked(
        q, now=later, probe_runner=probe_runner) is not None
    assert len(samples) == 2, "the second sample did not happen inside the 6 h skip"

    def reader():
        return {"count": 0, "paths": []}

    assert await fw._check_research_artifacts(q, now=now, reader=reader) is not None
    assert await fw._check_research_artifacts(q, now=later, reader=reader) is None, (
        "the registry arm answers at +4 min, so the two arms have been collapsed onto one "
        "cadence and the independence asserted above no longer means anything")


# ── #5181: the census clause carries the window it actually counted, in hours ──


def test_the_throughput_clause_is_window_backed_though_no_lower_bound_grep_shows_it(
        tmp_path):
    """Clause 4 of #5181: a durable read behind an accessor is `window`, not `instant`.

    This is the alarm that has always been window-backed — `_throughput_census` counts
    `runs` for the last two complete UTC days — and the reason the kind cannot be
    detected by reading the emitter's text is right here in the file: the census opens
    the store at `queue._connect()` and its SQL says `FROM runs` in capitals, so the
    lowercase `grep "from runs"` the fleet census was built on finds no code line at all
    in this module. Classifying a clause by that pattern would have re-rated the one
    genuinely window-backed alarm as blind — the failure direction that turns an honest
    alarm into a suspected gap. So the kind is declared by the code that read the store,
    and its hours come from the store's own accessor.
    """
    from app.alarms import kind_of, marker
    from app.autonomy import _health_window_fields

    # The lower-bound premise, re-checked rather than asserted from the item's prose:
    # no line of this module's code spells the token the census-classifier would match.
    code_lines = [ln for ln in (Path(__file__).resolve().parents[1] / "workers" /
                                "fleet_watchdog.py").read_text(encoding="utf-8").splitlines()
                  if "from runs" in ln and not ln.lstrip().startswith("#")]
    assert not code_lines, (
        f"the module now contains {len(code_lines)} code line(s) spelling `from runs`, so "
        "the lower-bound premise of this node has to be re-read before it can keep "
        "arguing that the pattern-match would have missed this clause")

    q = _throughput_queue(tmp_path / "kind.db",
                          _throughput_rows(_THROUGHPUT_PREV, 7)
                          + _throughput_rows(_THROUGHPUT_DAY, 41))
    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, "the census declined to count a store with two complete days"

    want = _health_window_fields(_THROUGHPUT_NOW, fw._THROUGHPUT_WINDOW_DAYS,
                                 q.oldest_run_completed_at(), True)
    got = census["observation_kind"]
    assert got["kind"] == "window", (
        f"a clause that counted `runs` for two complete UTC days left as {got!r}: a "
        "store-backed alarm re-rated as instantaneous is exactly the mislabel this "
        "clause exists to prevent")
    assert got["hours"] == (want["window_clamped_to_hours"] or
                            fw._THROUGHPUT_WINDOW_DAYS * 24.0), (
        f"the marker claims {got['hours']} h while the one window definition says "
        f"{want['window_clamped_to_hours']!r} for the same store, clock and request")
    assert marker(got) == f"window:{got['hours']:g}", marker(got)

    line = fw._throughput_alert_message(census)
    assert kind_of(line) == got, (
        f"the printed line's kind ({kind_of(line)}) is not the kind the census resolved "
        f"({got}): a consumer that re-reads the marker has to read the same verdict the "
        "read produced")
    assert line.startswith(f"[{marker(got)}] worker pool failure throughput:"), line[:90]
    assert "instant" not in line.split("]")[0], line[:90]


def test_a_thin_store_narrows_the_printed_window_instead_of_claiming_two_days(tmp_path):
    """The hours are the store's span, not the two days the rule asks for.

    The store has two complete UTC days, so the census runs, but its oldest completed
    row is 25 h 5 min back — the prior day's rows are seeded at 23:00Z with FULL ISO
    instants, because `_throughput_rows` builds `'HH:MM'` stamps by arithmetic on
    `first_minute` and 23*60 would come out as `1380:1380`, a string no parser accepts
    and the accessor would hand on unparsed. The line must say `window:25.08` and must
    not let `_THROUGHPUT_WINDOW_DAYS` be read as coverage: this is #5180's clamp
    arriving in an alarm a person acts on, where over-claiming coverage is what lets a
    thin store's line be mistaken for a two-day history.
    """
    from app.alarms import kind_of, marker

    rows = ([(_THROUGHPUT_PREV, "run held: no structured answer",
              f"{_THROUGHPUT_PREV}T23:00:0{n}+00:00") for n in range(7)]
            + _throughput_rows(_THROUGHPUT_DAY, 41, first_minute=360))
    q = _throughput_queue(tmp_path / "thin-kind.db", rows)
    oldest = q.oldest_run_completed_at()
    assert oldest == f"{_THROUGHPUT_PREV}T23:00:00+00:00", (
        f"the thin store's own accessor reports its age as {oldest!r}, which is not a "
        "parseable instant — then the clamp cannot be measured and the hours below prove "
        "nothing about coverage")

    census = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert census is not None, (
        "the census declined a store that has two complete UTC days, so it has no "
        "verdict here for the hours to describe")
    want_hours = (25 * 3600 + 5 * 60) / 3600.0     # 23:00Z day-2 -> 00:05Z today
    got = census["observation_kind"]
    assert got["kind"] == "window" and abs(got["hours"] - want_hours) < 0.02, (
        f"a store whose oldest completed row is 25 h 5 min back published {got!r}, so the "
        "hours on the line are the requested span rather than the covered one")
    assert marker(got) == "window:25.08", marker(got)
    assert kind_of(fw._throughput_alert_message(census))["hours"] == got["hours"]


def test_a_store_that_cannot_date_itself_is_refused_not_defaulted_to_instant(tmp_path):
    """Clause 4 of #5181, at the seat: a store that cannot answer
    `oldest_run_completed_at` raises in `app.alarms`, and the census turns that raise into
    the silence it already keeps for an unreadable store — never into an `instant` line.

    Two shapes, both required. The shared definition has to refuse rather than default,
    because the error it is guarding is directional: guessing `instant` for a clause that
    counted `runs` downgrades the one genuinely window-backed alarm on this box to a blind
    probe, and a downgraded alarm reads as a gap in coverage rather than as a bug. At the
    seat the contract is older and opposite — `_throughput_census` "never raises", because
    it runs on the pool's 60 s tick beside two stall alarms (#1682) — so the kind is
    resolved inside the same `try` as the counts and the raise lands on the path that
    already says nothing. The live control at the end is what makes the `None` mean the
    missing accessor and not some other reason the census declines.
    """
    from app.alarms import AlarmKindError, kind_of, window_kind_from_store

    class _UndatableStore:
        """Opens the runs table and knows nothing about its own age.

        Not a `WorkQueue` with the method deleted: the claim is about the seam, so the
        fixture has to be an object that can open the store but cannot date it, which is
        precisely what a future caller with a thinner wrapper will hand over.
        """

        def __init__(self, inner):
            self._inner = inner

        def _connect(self):
            return self._inner._connect()

    rows = _throughput_rows(_THROUGHPUT_PREV, 7) + _throughput_rows(_THROUGHPUT_DAY, 41)
    q = _throughput_queue(tmp_path / "undatable.db", rows)
    blind = _UndatableStore(q)

    with pytest.raises(AlarmKindError) as refused:
        window_kind_from_store(blind, requested_days=fw._THROUGHPUT_WINDOW_DAYS,
                               now=_THROUGHPUT_NOW)
    assert "oldest_run_completed_at" in str(refused.value), refused.value

    assert fw._throughput_census(blind, now=_THROUGHPUT_NOW) is None, (
        "the census published a verdict whose window it could not date; the only honest "
        "answers for a store that cannot answer its own age are a raised kind or silence")

    live = fw._throughput_census(q, now=_THROUGHPUT_NOW)
    assert live is not None, (
        "the control store was declined too, so the None above proves nothing about the "
        "accessor")
    assert live["observation_kind"]["kind"] == "window", live["observation_kind"]
    assert kind_of(fw._throughput_alert_message(live)) == live["observation_kind"]
