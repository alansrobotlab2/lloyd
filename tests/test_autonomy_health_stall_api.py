"""`GET /api/autonomy/health` carries the stall verdict: backlog #1121.

The scheduler-side half of #1121 is pinned in `tests/test_autonomy_scheduler.py`,
where `compute_health` is called as a Python function. That is not the seam
production crosses: `autonomy_health` is an MCP tool whose docstring promises a
caller "Fleet health over the last N days", and the tool does not compute
anything — `agent_mcp/autonomy.py:324` proxies to the backend route
(`app/routers/autonomy.py:322`), which builds its `tasks` list with
`autonomy._iter_task_files()` and its rows with `queue.list_runs_joined`. A
per-task field can exist in the pure function and still never reach the agent
that asks the question, and the 2026-09-17 call that scored the stalled #68
`fail_rate: 0.0` was made through this route, not through the function.

So this file drives the route over a real temp autonomy dir and a real
`WorkQueue` sqlite file. The only seam crossed is the one that leaves the
process: the MCP proxy's HTTP hop, which cannot be exercised here because
`agent_mcp` runs as a separate server process (`agent_mcp/autonomy.py:327-329`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import autonomy as A
from app.routers import autonomy as ROUTER

# A settled instant, so the elapsed arithmetic in the assertions below is a
# number rather than "whenever pytest happened to run". The route reads the real
# wall clock (`compute_health`'s `now` defaults to `_utcnow`), and pinning that
# one call is the difference between asserting gap_ratio >= 40 and asserting it
# is within a few percent of 50.
PIN = dt.datetime(2026, 9, 18, 12, 0, 0, tzinfo=dt.timezone.utc)
TASK_BODY = "\n## Activity Log\n\n- 2026-09-16T14:14:05Z: run completed\n"


def _task_file(dirn: Path, task_id: int, name: str, status: str, **extra) -> Path:
    fm = {"type": "autonomy", "segment": "autonomy", "id": task_id, "name": name,
          "status": status, "frequency": "every-15min"}
    fm.update(extra)
    path = dirn / f"{task_id}-{name.lower().replace(' ', '-')}.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n{TASK_BODY}",
                    encoding="utf-8")
    return path


@pytest.fixture
def autonomy_dir(tmp_path, monkeypatch):
    dirn = tmp_path / "autonomy"
    dirn.mkdir()
    monkeypatch.setattr(A, "AUTONOMY_DIR", dirn)
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", dirn)
    return dirn


@pytest.fixture
def queue(tmp_path):
    """A real `WorkQueue` over a real sqlite file, shared by route and test.

    The window-clamp tests (#1401) have to put a run row at a chosen instant,
    so the queue is a fixture in its own right rather than something built
    inside the client fixture — and it stays a real queue rather than a stub
    because the clamp is derived from `SELECT MIN(completed_at)`, which only
    the real schema answers.
    """
    from workers.queue import WorkQueue

    return WorkQueue(tmp_path / "health-seam.db")


@pytest.fixture
def client(autonomy_dir, queue, monkeypatch):
    """The real route, over a real queue file, with the clock pinned once."""
    monkeypatch.setattr("workers.queue.get_queue", lambda: queue)
    monkeypatch.setattr(A, "_utcnow", lambda: PIN)
    app = FastAPI()
    app.include_router(ROUTER.router)
    with TestClient(app) as c:
        yield c


def _seed_run(queue, when: dt.datetime, task_id: str,
              status: str = "success", duration: float = 60.0) -> str:
    """Write one `scheduled-task` run row stamped `when`, returning its stamp.

    `WorkQueue.record_run` takes an explicit `completed_at`, which is the whole
    reason a 20-hour-old store is testable here instead of a fixture that has
    to wait 20 hours for one.
    """
    stamp = when.isoformat()
    queue.record_run(run_id=f"run-{task_id}-{stamp}", queue_id=None,
                     source="scheduled-task", status=status,
                     started_at=stamp, completed_at=stamp,
                     duration_seconds=duration, summary="ok",
                     task_id=task_id)
    return stamp


def test_the_health_endpoint_reports_a_draft_task_as_stalled(client, autonomy_dir):
    """#68's own row shape, read the way an agent reads it.

    `every-15min`, `draft`, last run 12.5 h before the pinned instant and
    `next_run` 12.25 h before it — the state the fleet's highest-volume task was
    in when the shipped surfaces called it the healthiest job on the board."""
    _task_file(autonomy_dir, 68, "Morning Brief Triage", "draft",
               last_run=(PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
               next_run=(PIN - dt.timedelta(hours=12, minutes=15)).isoformat())

    body = client.get("/api/autonomy/health", params={"days": 1}).json()
    assert "error" not in body, body

    stalled = {s["task_id"]: s for s in body["stalled"]}
    assert "68" in stalled, (
        f"the endpoint still cannot say it: stalled={sorted(stalled)}")
    assert stalled["68"]["status"] == "draft"
    assert stalled["68"]["gap_ratio"] >= 40, (
        f"gap_ratio {stalled['68']['gap_ratio']} for a 12.5 h gap at "
        "every-15min — the field is not measuring elapsed time over the "
        "declared frequency")
    assert stalled["68"]["fail_rate"] is None, (
        "a task with no in-window run was given a 0.0 rate it cannot support")

    row = next(t for t in body["idle_tasks"] if t["task_id"] == "68")
    assert row["hours_since_last_run"] == pytest.approx(12.5, abs=0.02), (
        f"hours_since_last_run {row['hours_since_last_run']} — the route is not "
        "reading the pinned clock, or the field is not stamp-derived")
    assert row["gap_ratio"] == pytest.approx(stalled["68"]["gap_ratio"], abs=0.01), (
        "the per-task row and the stalled list disagree about the same task")


def test_the_autonomy_health_tool_describes_fields_the_payload_actually_has():
    """The MCP tool description is the only thing telling an agent this answer
    exists, and the MCP process cannot be driven from here — so the description
    is checked against the keys the payload really carries rather than against a
    restatement. A field renamed on one side fails here naming both sides."""
    import json

    from agent_mcp.autonomy import list_tools

    desc = {t.name: t for t in asyncio.run(list_tools())}["autonomy_health"].description
    task = {"id": 68, "name": "Email & Calendar Triage", "status": "draft",
            "frequency": "every-15min",
            "last_run": (PIN - dt.timedelta(hours=12, minutes=30)).isoformat(),
            "next_run": (PIN - dt.timedelta(hours=12, minutes=15)).isoformat()}
    report = A.compute_health([], [task], 1, now=PIN)

    for field in ("hours_since_last_run", "gap_ratio"):
        assert f"`{field}`" in desc, f"the tool advertises no {field}"
        assert field in report["idle_tasks"][0], (
            f"{field} is advertised but absent from the row the tool returns")
    assert "`stalled`" in desc and "stalled" in report, (
        "the tool advertises a top-level `stalled` list the payload lacks")
    assert "`window_clamped_to_hours`" in desc, (
        "the tool still promises 'Fleet health over the last N days' without "
        "telling the agent the payload can say the window was shorter than that")
    assert "window_clamped_to_hours" in report["fleet"], (
        "window_clamped_to_hours is advertised but absent from the fleet block")
    assert json.dumps(report), "the payload must stay JSON-serialisable"


# ── #1401: the payload names the window its verdict actually rests on ─────────
#
# `days` was decoration: `?days=7`, `?days=30` and `?days=90` returned bodies
# identical once `days` and `generated_at` were stripped (measured on live state
# 2026-09-23T16:45Z), because every row in `workers.db` was written after the
# 2026-09-22T20:02Z rebuild — a ~21 h store delivered as a 168 h verdict, with
# no field anywhere naming the age of the oldest input it read.


def test_a_window_wider_than_the_store_reports_the_clamp(client, autonomy_dir, queue):
    """Clause 1: 20 hours of state under a 7-day request reads as a clamp.

    `app/routers/dashboard.py:521-525` already answers this way for the worker
    rollup — `window_hours` beside `window_start`, with the comment that a
    reader must be able to reproduce the number instead of guessing at
    "roughly two days". This endpoint had no equivalent, so the fleet's own
    watchdog could only report a verdict whose denominator it could not name.
    """
    _task_file(autonomy_dir, 30, "Nightly Knowledge Write", "up_next")
    _seed_run(queue, PIN - dt.timedelta(hours=20), "30")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    fleet = body["fleet"]
    assert fleet["runs"] == 1, (
        "the seeded row fell outside the window; the fixture is not the "
        "20-hours-of-state-under-a-7-day-request case")
    assert A._parse_iso(fleet["oldest_input"]) == PIN - dt.timedelta(hours=20), (
        f"oldest_input {fleet['oldest_input']!r} is not the oldest run row the "
        "store holds")
    assert fleet["window_clamped_to_hours"] == pytest.approx(20.0, abs=0.02), (
        f"window_clamped_to_hours {fleet['window_clamped_to_hours']} — the "
        "verdict rests on 20 h and the payload does not say so")


def test_the_clamp_follows_the_store_not_the_request(client, autonomy_dir, queue):
    """One store, three requests: `days` alone describes only the covered ones.

    The filed symptom was that days=7/30/90 were indistinguishable with no
    field to tell them apart. This store reaches back 10 days, so a 1-day and a
    7-day request are genuinely covered and say nothing, while days=90 asks for
    nine times what exists — the shape the live box is in right now, where the
    item's own post-landing check is that days=90 names ~21 h.
    """
    _task_file(autonomy_dir, 30, "Nightly Knowledge Write", "up_next")
    _seed_run(queue, PIN - dt.timedelta(days=10), "30")
    _seed_run(queue, PIN - dt.timedelta(hours=2), "30")

    seen = {d: client.get("/api/autonomy/health", params={"days": d}).json()["fleet"]
            for d in (1, 7, 90)}
    for d in (1, 7):
        assert seen[d]["oldest_input"] is None and seen[d]["window_clamped_to_hours"] is None, (
            f"days={d} was reported clamped over a store that reaches back 10 "
            "days — the clamp is the shortfall, not the store's existence")
    assert seen[90]["window_clamped_to_hours"] == pytest.approx(240.0, abs=0.02), (
        f"days=90 reported {seen[90]['window_clamped_to_hours']}: the store is "
        "10 days deep and the payload still calls it a 90-day verdict")
    assert A._parse_iso(seen[90]["oldest_input"]) == PIN - dt.timedelta(days=10)


def test_a_full_window_report_carries_no_clamp(client, autonomy_dir, queue):
    """Clause 2: with a run row older than `now - days`, `days` is the whole story."""
    _task_file(autonomy_dir, 30, "Nightly Knowledge Write", "up_next")
    _seed_run(queue, PIN - dt.timedelta(days=10), "30")
    _seed_run(queue, PIN - dt.timedelta(hours=2), "30")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    fleet = body["fleet"]
    assert fleet["runs"] == 1, (
        "the 10-day-old row leaked into a 7-day window; the fixture is not the "
        "covered-window case")
    assert fleet["oldest_input"] is None, (
        f"oldest_input {fleet['oldest_input']!r} on a window the store covers")
    assert fleet["window_clamped_to_hours"] is None, (
        f"window_clamped_to_hours {fleet['window_clamped_to_hours']} on a "
        "window the store covers — a reader cannot tell a full window from a "
        "short one if both carry a number")


def test_a_window_holding_no_rows_still_names_the_store(client, autonomy_dir, queue):
    """Clause 3: the clamp reads the store, so zero in-window rows is not "no data".

    A clamp computed from the window-filtered rows would report nothing here —
    the same empty shape as the clean bill of health this exists to expose. The
    store's own oldest row is the reference, so the response says what it holds.
    """
    old = PIN - dt.timedelta(days=20)
    _task_file(autonomy_dir, 44, "Weekly Hygiene", "up_next",
               last_run=old.isoformat(), next_run=old.isoformat())
    _seed_run(queue, old, "44")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    fleet = body["fleet"]
    assert fleet["runs"] == 0, "the fixture's row fell inside the window"
    assert A._parse_iso(fleet["oldest_input"]) == old, (
        f"oldest_input {fleet['oldest_input']!r} — derived from the window's "
        "rows (empty) instead of the store's")
    assert fleet["window_clamped_to_hours"] == 0.0, (
        f"window_clamped_to_hours {fleet['window_clamped_to_hours']}: the "
        "requested window holds no run state at all, which is a clamp of zero "
        "hours, not a full window")


def test_an_idle_task_is_marked_unobserved_rather_than_clean(client, autonomy_dir, queue):
    """Clause 4: a task file whose `last_run` is in-window but has no run row.

    Both rows used to carry the hard-coded `"fail_rate": 0.0, "silent_rate":
    0.0` literal, byte-identical in shape to a task that ran and passed. The
    payload already uses `null` for the unobserved case elsewhere —
    `refuted_or_insufficient_rate` at `app/autonomy.py:3012`, and `stalled[].fail_rate`
    for a task with no in-window row — which is the precedent this follows. A
    row WITH runs keeps its numeric rates: the change marks no observation, it
    does not soften a measurement.
    """
    _task_file(autonomy_dir, 30, "Ran In Window", "up_next")
    _task_file(autonomy_dir, 68, "Last Run In Window No Rows", "up_next",
               last_run=(PIN - dt.timedelta(hours=6)).isoformat(),
               next_run=(PIN + dt.timedelta(hours=6)).isoformat())
    _seed_run(queue, PIN - dt.timedelta(hours=2), "30")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body

    ran = next(t for t in body["tasks"] if t["task_id"] == "30")
    assert ran["runs"] == 1
    assert ran["fail_rate"] == 0.0 and ran["silent_rate"] == 0.0, (
        "a row with runs lost the numeric rates clause 4 says it keeps")
    assert "unobserved_in_window" not in ran, (
        "the marker belongs on the rows that were not observed")

    idle = next(t for t in body["idle_tasks"] if t["task_id"] == "68")
    assert idle["runs"] == 0
    assert idle["fail_rate"] is None, (
        "a zero-run task was still handed a 0.0 rate it cannot support")
    assert idle["silent_rate"] is None, (
        "a zero-run task was still handed a 0.0 silent rate")
    assert idle["unobserved_in_window"] is True, (
        "the row is null-rate but carries no marker a consumer flattening "
        "`tasks` and `idle_tasks` together can read")
    assert idle["never_run"] is False and idle["last_run"], (
        "the task's own stamps are the reason this row is interesting; they "
        "must survive the change")


def test_the_shared_gap_predicate_keeps_its_strict_bound_and_its_numbers():
    """#2342 clause 5: the fix belongs in the watchdog's reporting, not here.

    `next_run_gap` is the ONE predicate the `next_run` stall scan and
    `compute_health` have shared since #1121 — a board cannot be healthy in one
    surface and stalled in the other — and the strict `> one interval` bound is
    what keeps the #421 alarm quiet on an on-cadence nightly job (measured
    2026-09-18: healthy #51 reads 1.01 on the `last_run` reference, #68 reads
    169.4). #2342's disagreement is between a row and its run records, and the
    record cross-check therefore goes in `workers/fleet_watchdog.py`; widening
    this bound to catch an unstamped row would make the alarm the noisy one all
    over again and would move the numbers `compute_health` reports.

    So this node pins the whole returned dict at three shapes, which is the
    tightest available statement of "unchanged": exactly one period past is NOT a
    stall (strict), one second more IS, a measured row returns these six keys with
    these values, and a row with neither stamp returns no verdict. The key set is
    asserted because a field added here is a field `compute_health` and
    `/api/autonomy/health` start carrying.
    """
    keys = {"expected_interval_seconds", "hours_since_last_run",
            "hours_past_next_run", "gap_ratio", "never_run", "past_next_run"}

    day = dt.timedelta(days=1)
    measured = A.next_run_gap({"frequency": "daily",
                               "last_run": (PIN - day).isoformat(),
                               "next_run": (PIN - day).isoformat()}, now=PIN)
    assert set(measured) == keys, f"the shared predicate's shape moved: {sorted(measured)}"
    assert measured == {"expected_interval_seconds": 86400.0,
                        "hours_since_last_run": 24.0,
                        "hours_past_next_run": 24.0,
                        "gap_ratio": 1.0,
                        "never_run": False,
                        # Strict, as #421 shipped it: exactly one period is not
                        # MORE than one period.
                        "past_next_run": False}, (
        f"the bound or the numbers moved: {measured}")

    over = A.next_run_gap({"frequency": "daily",
                           "last_run": (PIN - day - dt.timedelta(seconds=1)).isoformat(),
                           "next_run": (PIN - day - dt.timedelta(seconds=1)).isoformat()},
                          now=PIN)
    assert over["past_next_run"] is True, (
        f"one second past one period must flag, or the bound became >=: {over}")
    assert over["gap_ratio"] == 1.0, (
        f"gap_ratio is elapsed over the declared period, not over the run: {over}")

    # The #96 shape, from this predicate's side: no stamps is no verdict, which is
    # exactly why the watchdog, not this function, has to notice it.
    unstamped = A.next_run_gap({"frequency": "weekly"}, now=PIN)
    assert unstamped == {"expected_interval_seconds": 604800.0,
                         "hours_since_last_run": None,
                         "hours_past_next_run": None,
                         "gap_ratio": None,
                         "never_run": True,
                         "past_next_run": False}, (
        f"a row with no stamps started answering like a healthy one: {unstamped}")


# ── #2619: an alarm NIGHT is a number the fleet can see ──────────────────────
#
# The knowledge-health report exits 2 when an alarm rail fires. From 2026-10-10
# to 2026-10-12 that happened three nights running, and every one of those runs
# is `status: success` in `workers.db` — the runner records the agent TURN, and
# the script's exit code dies inside a Bash call in it. This endpoint is what
# `queue-health-check` reads, so a monitor built to raise an alarm was raising
# nothing the fleet could see: `fail_rate`, `silent_rate`,
# `consecutive_failures` and `empty_runs` all stayed at their clean values.
#
# The marker the runner now writes into `runs.meta_json` (`script_alarm`,
# {"knowledge-health-report.py": 2}) is surfaced here as a per-task count plus a
# fleet total, so an alarm night is a NUMBER in the same table a human already
# reads. No reader of it opens the report file.

#: What a knowledge-health alarm night writes into the run row's `meta_json`.
ALARM_META = {"script_alarm": {"knowledge-health-report.py": 2}}


def _seed_script_run(queue, when: dt.datetime, task_id: str,
                     meta: dict | None = None) -> str:
    """One `scheduled-task` row for `task_id`, with `meta` in `meta_json`."""
    stamp = when.isoformat()
    queue.record_run(
        run_id=f"run-alarm-{task_id}-{stamp}", queue_id=None,
        source="scheduled-task", status="success",
        started_at=stamp, completed_at=stamp, duration_seconds=60.0,
        summary="Knowledge health report written", task_id=task_id,
        meta_json=json.dumps(meta) if meta is not None else "")
    return stamp


def test_the_endpoint_counts_alarm_runs_per_task_and_in_the_fleet(
        client, queue, autonomy_dir):
    """clause 3: an alarm night is visible on this endpoint, per task and fleet-wide.

    Three rows for task 60, all `status: success`, two carrying the marker —
    which is the real shape of 2026-10-10..12: three consecutive alarm nights,
    zero failures. The assertion that carries the weight is the one on
    `fail_rate`: if the alarm somehow also moved `fail_rate`, the count below
    would prove nothing about the gap this field exists to close.
    """
    _task_file(autonomy_dir, 60, "Knowledge health report", "up_next")
    for back in (1, 2, 3):
        _seed_script_run(queue, PIN - dt.timedelta(days=back),
                         "60", ALARM_META if back <= 2 else None)

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    row = next(t for t in body["tasks"] if t["task_id"] == "60")

    assert row["script_alarm_runs"] == 2, (
        f"two alarm nights in the window, endpoint said "
        f"{row.get('script_alarm_runs')!r}")
    assert row["fail_rate"] == 0.0 and row["consecutive_failures"] == 0, (
        "the control: this is supposed to be a run that looks healthy on every "
        "pre-existing number, and if it does not, the count above is not "
        "measuring what it claims")
    assert body["fleet"]["script_alarm_runs"] == 2, (
        f"fleet total {body['fleet'].get('script_alarm_runs')!r} does not "
        "match the per-task count")


def test_a_task_with_no_marker_reports_zero_not_missing(client, queue,
                                                        autonomy_dir):
    """The field is in the table's SHAPE, so the watchdog can print it unconditionally.

    Two negative cases in one node, because the failure mode is the same: a
    reader must be able to print `script_alarm_runs` for every row without
    first asking whether the row is old enough to predate the marker.
    (a) a run whose `meta_json` is empty — every row written before this change,
    which on 2026-10-12 is every one of the 663 `scheduled-task` rows in
    `~/lloyd-data/workers.db` (0 of them carry `script_alarm`), so this is the
    shape of every row the watchdog will read up to and including the last
    nightly before this lands;
    (b) a run whose `meta_json` will not parse, which must not raise and must
    not be counted;
    (c) an idle task, which has no run at all.
    """
    _task_file(autonomy_dir, 61, "Nightly tidy", "up_next")
    _seed_script_run(queue, PIN - dt.timedelta(hours=3), "61", None)
    stamp = (PIN - dt.timedelta(hours=4)).isoformat()
    queue.record_run(run_id="run-unparseable-61", queue_id=None,
                     source="scheduled-task", status="success",
                     started_at=stamp, completed_at=stamp,
                     duration_seconds=60.0, summary="x", task_id="61",
                     meta_json="{not json")
    _task_file(autonomy_dir, 62, "Never ran", "up_next")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    row = next(t for t in body["tasks"] if t["task_id"] == "61")
    assert row["script_alarm_runs"] == 0, (
        f"empty and unparseable meta_json produced "
        f"{row['script_alarm_runs']!r} — an absent marker read as an alarm")
    idle = next(t for t in body["idle_tasks"] if t["task_id"] == "62")
    assert idle["script_alarm_runs"] == 0, (
        "an idle task has no `script_alarm_runs` at all, so a watchdog that "
        "prints the field for every row dies on the idle rows")


# ── #2619: the watchdog's own report has to carry the number ─────────────────
#
# Surfacing a field on the endpoint is half of it. `queue-health-check` is the
# job that reads this endpoint every 15 minutes, and what it PRINTS is what a
# human ever sees: a field the skill's Step 1 does not print and Step 2 does not
# flag is a field that exists in JSON and in no report. Task 60's three alarm
# nights were exactly that — every number the skill prints was healthy.
#
# These nodes read the live skill file rather than a copy, because a claim about
# what a running job prints is only worth what it says about the file the job
# actually loads. Unmarked on purpose — the same trade
# `tests/test_autonomy_run_record.py` documents for this skill's Step 2: the gate
# runner hardcodes `-m "not live_vault"`, so a marked node pins nothing. A
# missing skill FAILS here rather than skipping: a skipped check is exactly how
# the false green below survived, because nothing was reading the line.
#
# The false green, stated plainly because it is the reason these nodes exist:
# vault commit 864733c8 put `script_alarm_runs` into this skill's Step 1 and
# Step 2 while the code half was still in review, so between that commit and
# this one the watchdog prints `script-alarm runs: 0 across 0 tasks` on a box
# with three alarm nights — a check that reads as performed. Landing the count is
# what makes the sentence true; the lines are not this diff's to change.

#: The watchdog skill, on the live board this box's jobs load from.
def _skill_path() -> Path:
    """Where the watchdog's skill is read from, resolved once for every node below.

    Named in the failure messages because these nodes read a tree no round controls: a
    report that says only "Step 3b has no fleet dater" cannot be told apart from a report
    produced against a stale copy of the skill, and the difference decides whether the
    finding is real.
    """
    import os
    root = os.environ.get("LLOYD_OBSIDIAN_VAULT") or (Path.home() / "obsidian")
    return Path(root) / "skills" / "queue-health-check" / "SKILL.md"


def _skill_text() -> str:
    path = _skill_path()
    if not path.is_file():
        pytest.fail(f"no queue-health-check skill on this box at {path} — the "
                    "job that reads this endpoint loads it from here")
    return path.read_text(encoding="utf-8")


def test_the_watchdog_skill_prints_the_alarm_field():
    """The acceptance check's watchdog half: an alarm night reaches the report.

    Both halves are pinned because they fail differently. Step 1 is the fleet
    table's code block — if it never prints the field, the number is invisible no
    matter what Step 2 says. Step 2 is the criteria list — a printed number
    nothing judges is printed decoration, and the whole reason task 60's alarm
    survived three nights is that no criterion could be met by it.
    """
    text = _skill_text()
    step1, _, rest = text.partition("## Step 2")
    assert step1.count("script_alarm_runs") >= 1, (
        "Step 1 does not print `script_alarm_runs`, so an alarm night never "
        "reaches the report a human reads")
    assert rest.split("## Step 3")[0].count("script_alarm_runs") >= 1, (
        "Step 2 does not judge `script_alarm_runs`, so the printed number "
        "decides nothing")


# ── #3640: Step 3b has to date a failure population, not just count one ───────
#
# `b22a1b3c` (#3527) put `last_failure` and `consecutive_failures` on this endpoint and
# the one job that reads it every 15 minutes never picked them up: Step 3b's jq filtered
# on the `pending_wait_*` trio and printed nothing else, and `last_failure` appeared
# nowhere in the skill library. So the pair that separates #3523 — filed at `high` off a
# `fail_rate` of 0.51 whose every failure predated a landed revert by five days — from a
# source failing NOW sat in JSON while the watchdog went on reading rates as properties
# of sources. Same gap #2185 closed for the wait fields two items earlier, one field
# later, closed the same way: the skill's own code block, executed.
#
# Executed rather than grepped because two of the three shapes this payload returns
# cannot be printed by a program that assumes a failure exists: `automod-regression` has
# `health: null` outright, and `autoresearch` and `backlog-cluster` send
# `last_failure: null`. A jq that errors on either means Step 3b dies on the idle rows —
# the failure mode the node above names for Step 1's table — and a grep for
# `.health.last_failure` cannot see that.
#
# Unmarked, and a missing skill or missing `jq` FAILS rather than skips, for the reason
# `_skill_text`'s comment gives plus the gate runner's hardcoded `-m "not live_vault"`:
# a marked or skipped node here pins nothing.

#: Four of the shapes this endpoint actually returns (measured 2026-11-02 at
#: `?days=7&runs=0`: 17 sources with a `health` block, one without). One closed burst,
#: one source that ran and never failed, one source with no run in the window, and one
#: burst still running.
_STEP3B_SEED = {
    "sources": [
        {"name": "youtube-digest", "pending_wait_max_seconds": 12.0,
         "pending_wait_over_bound_count": 3, "pending_wait_bound_seconds": 3600,
         "health": {"total": 100, "ok": 49, "failed": 51, "skipped": 0,
                    "fail_rate": 0.51, "gpu_hours": 5.96,
                    "last_completed": "2026-11-02T11:00:00+00:00",
                    "last_failure": "2026-10-30T17:09:58+00:00",
                    "consecutive_failures": 0}},
        {"name": "autoresearch", "pending_wait_max_seconds": 0.0,
         "pending_wait_over_bound_count": 0, "pending_wait_bound_seconds": 3600,
         "health": {"total": 5, "ok": 5, "failed": 0, "skipped": 0,
                    "fail_rate": 0.0, "gpu_hours": 0.1,
                    "last_completed": "2026-11-01T01:00:00+00:00",
                    "last_failure": None, "consecutive_failures": 0}},
        {"name": "automod-regression", "pending_wait_max_seconds": 0.0,
         "pending_wait_over_bound_count": 0, "pending_wait_bound_seconds": 3600,
         "health": None},
        # The same two fields read the OTHER way: a burst still running, so the tail
        # streak is 3 and `last_failure` is NEWER than `last_completed`. Every other
        # row here carries a streak of 0, which is what makes this one load-bearing —
        # a program that printed the literal `consecutive 0` for every source, or that
        # printed the streak only when it was zero, satisfies those rows and is caught
        # only by a row whose real value is not 0.
        {"name": "bench-mine", "pending_wait_max_seconds": 0.0,
         "pending_wait_over_bound_count": 0, "pending_wait_bound_seconds": 3600,
         "health": {"total": 21, "ok": 8, "failed": 13, "skipped": 0,
                    "fail_rate": 0.62, "gpu_hours": 3.1,
                    "last_completed": "2026-10-31T09:00:00+00:00",
                    "last_failure": "2026-11-02T10:00:00+00:00",
                    "consecutive_failures": 3}},
    ],
}


def _step3b_section() -> str:
    step = _skill_text().partition("## Step 3b")[2]
    section = step.split("## Step 3c")[0]
    assert section.strip(), "the skill has no `## Step 3b` section to read"
    return section


def _step3b_jq_programs() -> tuple[list[str], list[str]]:
    """The jq programs Step 3b documents, pulled out of its own code blocks.

    Returns (programs that print the failure age, programs that report a queue wait).
    """
    import re
    progs = re.findall(r"jq -r '([^']*)'", _step3b_section(), re.S)
    assert progs, "Step 3b documents no `jq -r '...'` program to run"
    # `select(` is the divider, not the field names: the queue-wait program below also
    # prints both fields since #3640, and it is FILTERED by design — one line per
    # over-bound source. The clause here is about the unfiltered one, the line the
    # watchdog prints for every source in the fleet.
    dating = [p for p in progs if ".health.last_failure" in p
              and ".health.consecutive_failures" in p and "select(" not in p]
    waiting = [p for p in progs if "pending_wait_over_bound_count > 0" in p]
    return dating, waiting


def _jq_run(prog: str, payload: str) -> tuple[int, str, str]:
    """Run one documented jq program over a payload and hand back rc/out/err.

    rc is RETURNED rather than asserted because the two callers need opposite
    readings: a null `health` row must not error the filter (rc 0, one line per
    source), while an erroring filter is itself the finding. `jq` missing is a FAIL,
    not a skip — a skipped node here pins nothing.
    """
    import shutil
    import subprocess
    if shutil.which("jq") is None:
        pytest.fail("no jq on this box, so Step 3b's documented command cannot be "
                    "executed — and a skipped node here pins nothing")
    proc = subprocess.run(["jq", "-r", prog], input=payload,
                          capture_output=True, text=True, timeout=30)
    return proc.returncode, proc.stdout, proc.stderr


def _live_workers_health() -> str:
    """The live payload, fetched once per node that asks for it."""
    import subprocess
    live = subprocess.run(
        ["curl", "-s", "localhost:8080/api/workers/health?days=7&runs=0"],
        capture_output=True, text=True, timeout=30)
    assert live.returncode == 0 and live.stdout.strip(), (
        "the backend did not answer, so the live half of this check did not run")
    return live.stdout


def test_step3b_dates_every_source_off_the_payload():
    """Clause 1, executed: every source in Step 3b's output carries its own date.

    Not a grep for `.health.last_failure` in the file. The published filter is
    EXTRACTED and run over a payload with the four shapes the endpoint returns — a
    closed burst, a burst still running, a source that never failed, a source whose
    `health` is null — and then over the LIVE payload with the clause's own reading on
    top: the newest `last_failure` in that payload has to appear in the program's own
    output. A filter that printed the words `last failure` beside a hardcoded nothing
    would satisfy a grep and an rc, and would still leave the operator reaching for
    `workers.db`, which is the thing clause 1 says is no longer required.

    Fails the ways named here were run, not predicted. Against a vault staged at the
    landed bytes of `905b97aff` (the skill as #3640's first round left it) the head
    command is the FILTERED one, so the first assert below fires naming the operator's own
    line. Against a copy of the new dater with `newest success` deleted, the
    `last_completed` assert fires — the closed-burst rule at the foot of this Step needs
    both stamps on the line it is read off. And a filter that ignores a null `health`, the
    failure mode the Step 1 node above names, comes back rc non-zero on the seeded payload.

    One trap worth naming because it nearly shipped: a retyped copy of a filter is not the
    filter. A copy that selected on `(.health | .last_failure) != null` exits 0 and prints
    only the sources that have a failure — 9 of the live fleet's 17 as measured here — which
    reads as a working command while dropping every source clause 1 says must be dated.
    That is why everything below runs `progs` out of the page.
    """
    import re
    dating, waiting = _step3b_jq_programs()
    assert dating, ("Step 3b documents no unfiltered jq program printing "
                    "`.health.last_failure` and `.health.consecutive_failures` — so "
                    "dating a source's failure population still needs `workers.db`")
    assert waiting, "the pre-existing queue-wait filter vanished from Step 3b"

    # WHERE the fleet-wide dater lives is the finding, not whether it exists. #3640's
    # first round pinned the reading and put the fleet-wide filter in the `### Dating`
    # subsection BELOW Step 3b's command block, whose filter selects on
    # `pending_wait_over_bound_count`. The same reading was therefore published twice on one
    # page — once where the reader is, once where it is not — recorded on this item's
    # Findings. A watchdog that runs the command the Step hands it gets an
    # empty answer on a source failing its way to 0.5 with an empty queue, and the age it
    # then needs is in a block further down the page it was not told to run. So: the FIRST
    # documented program is the unfiltered dater, and the subsection documents no second
    # one — one reading, published once, where the Step tells you to run it.
    every = re.findall(r"jq -r '([^']*)'", _step3b_section(), re.S)
    assert every, "Step 3b documents no jq program at all"
    first = every[0]
    assert ".health.last_failure" in first and ".health.consecutive_failures" in first \
        and "select(" not in first, (
        "the command Step 3b actually hands the reader is filtered, so a source that is "
        "failing its way to 0.51 with an empty queue prints nothing and its failure "
        f"population still has to be dated by hand:\n{first[:200]}")
    # The reading rule at the foot of this Step compares `last_failure` against
    # `last_completed`. A line that prints only the failure age makes the reader go back
    # to the raw payload to apply it, which is the hand-work the Step exists to remove, so
    # the dater carries both stamps beside the streak.
    assert ".health.last_completed" in first, (
        "Step 3b's fleet dater prints the failure age but not the newest-success stamp, so "
        "the closed-burst rule (`last_failure` older than `last_completed`) cannot be "
        "applied to the line it is read off")
    below = _step3b_section().partition("### Dating")[2]
    assert not re.findall(r"jq -r '([^']*)'", below, re.S), (
        "the `### Dating` subsection carries a second jq program printing the failure "
        "age: two filters for one reading on one page is the drift this file keeps "
        "correcting, and the head of the Step is where the command belongs")
    # The line that dates a failure population carries BOTH sides of the comparison the
    # reading rule turns on: `last_failure` older than `last_completed` is what separates
    # a closed burst from a live one, and a line with only the failure side sends the
    # reader back to the payload for the other half.
    assert ".health.last_completed" in first, (
        "the fleet dater prints the failure age without the success it is compared "
        "against, so the closed-burst rule below cannot be read off the line this Step "
        "tells you to run")

    # Every documented unfiltered program is graded, not `dating[0]`: a page that
    # later grows a second one has to date the fleet from it too, and a check pinned to
    # position zero would go on passing while the line an operator pastes — the last in
    # the block — quietly rotted.
    for prog in dating:
        rc, out, err = _jq_run(prog, json.dumps(_STEP3B_SEED))
        assert rc == 0, (
            f"Step 3b's dating filter errors on a payload shaped like the live one "
            f"(rc {rc}, one line per source expected):\n{err[:400]}\nprogram:\n{prog}")
        lines = [ln for ln in out.splitlines() if ln.strip()]
        assert len(lines) == len(_STEP3B_SEED["sources"]), (
            f"the dating filter printed {len(lines)} line(s) for "
            f"{len(_STEP3B_SEED['sources'])} sources — it drops a row or dies on one")
        for src in _STEP3B_SEED["sources"]:
            health = src.get("health") or {}
            line = next((ln for ln in lines if ln.startswith(src["name"] + ":")), None)
            assert line is not None, f"the filter printed no line for {src['name']}"
            stamp = health.get("last_failure")
            if stamp:
                assert stamp in line, (
                    f"{src['name']}: the filter printed {line!r} but its payload's "
                    f"`last_failure` is {stamp!r} — the date is not the payload's")
            else:
                # Absence has to PRINT as absence, not vanish: a source whose failures
                # are unknown and one that has none are different facts, and a line
                # that omits the field reads as the first. And it must print no DATE,
                # which is what separates a real sentinel from a program that echoes
                # one string for every row.
                assert ("none" in line.lower() or "—" in line
                        or "no failure" in line.lower()), (
                    f"{src['name']}: nothing to date, and the line says nothing about "
                    f"it either: {line!r}")
                # Scoped to the failure field's own segment: since #3640 the line also
                # prints `newest success`, which legitimately carries a date on a source
                # that ran cleanly. The sentinel proved here is that the FAILURE slot
                # prints no date, not that the whole line is date-free.
                seg = re.search(r"last failure(.*?)(?: · |$)", line)
                assert seg and not re.search(r"\d{4}-\d{2}-\d{2}", seg.group(1)), (
                    f"{src['name']}: `last_failure` is null and the failure field still "
                    f"carries a date: {line!r}")
            tail = re.search(r"consecutive[^0-9]*(-?\d+)\s*$", line)
            assert tail is not None, (
                f"{src['name']}: no line carries the tail streak: {line!r}")
            assert int(tail.group(1)) == int(health.get("consecutive_failures") or 0), (
                f"{src['name']}: printed streak {tail.group(1)} for a payload streak "
                f"of {health.get('consecutive_failures')!r}")
        # One seeded row's streak IS 3, so a program hardcoded to `consecutive 0` — the
        # value the other rows happen to share — cannot print its way past this.
        assert any(re.search(r"consecutive[^0-9]*[1-9]\d*\s*$", ln) for ln in lines), (
            "not one seeded line shows a non-zero tail streak, so the printed streak "
            f"is not the payload's: {lines}")

    # Then the same programs over the LIVE payload — the half a seeded fixture cannot
    # give, because it is the field's real producer, microsecond offsets and all.
    live = json.loads(_live_workers_health())
    assert live.get("sources"), "the live payload carries no sources to date"
    newest = max((s["health"]["last_failure"] for s in live["sources"]
                  if s.get("health") and s["health"].get("last_failure")),
                 default=None)
    assert newest, "no source in the live window has a failure to date"
    for prog in dating:
        rc, out, err = _jq_run(prog, json.dumps(live))
        assert rc == 0, f"Step 3b's dating filter errors on the LIVE payload: {err[:400]}"
        assert newest in out, (
            f"the live payload's newest `last_failure` ({newest}) does not appear in "
            "its own program's output — the filter is not printing the field. "
            f"First lines: {out.splitlines()[:3]}")
        for name in [s["name"] for s in live["sources"] if not s.get("health")]:
            line = next((ln for ln in out.splitlines()
                         if ln.startswith(name + ":")), None)
            assert line is not None, (
                f"{name} has `health: null` in the live payload and the filter printed "
                "no line for it — Step 3b would stop naming sources at that row")
            assert not re.search(r"\d{4}-\d{2}-\d{2}", line), (
                f"{name} has no health block at all and the line still printed a "
                f"date: {line!r}")


def test_step3b_states_the_closed_burst_rule_in_payload_terms():
    """Clause 2: the prose says which rate is a defect and which one is history.

    The payload terms must appear WITH the verdict, because the verdict is the thing
    #3523 got wrong: a `fail_rate` ≥ 0.5 whose `last_failure` is older than
    `last_completed` with `consecutive_failures` 0 is a closed burst and must not be
    filed as a live defect. And its inverse is asserted too — a high rate whose streak
    is non-zero IS live — so the rule cannot be softened into "ignore high rates".
    """
    step = _step3b_section()
    low = step.lower()
    for term in ("fail_rate", "last_failure", "last_completed",
                 "consecutive_failures"):
        assert term in step, f"the rule is not in payload terms: `{term}` is gone"
    assert "closed burst" in low, "Step 3b never names the closed burst"
    assert "live defect" in low, (
        "Step 3b never contrasts the closed burst with a live defect, which is the "
        "half that would have kept #3523 off the board at `high`")
    assert ("must not file" in low or "do not file" in low or "no item" in low), (
        "the rule stops at a description and never reaches what the watchdog does "
        "about it")
    assert "consecutive_failures` > 0" in step or "consecutive_failures > 0" in step, (
        "Step 3b never says which high rate IS live, so the rule would suppress the "
        "alarm as easily as the false alarm")


# ── #3070: the stall list has to say which of its stalls are rulings ───────────
#
# This payload was the fleet's one parked-blind surface. The watchdog puts the
# task's OWN `parked:` declaration on every stall row
# (`workers/fleet_watchdog.py:653`) and counts declared parks separately in the
# alert it sends (`:825-826`, `:857-858`), and Mission Control exempts a
# dispatch-stopping status only where `parked_declaration` says the file
# declares the park (`app/routers/dashboard.py:707-708`, #3016). The health
# payload carried neither half, so its three readers disagreed about which stalls
# were decisions. Measured live 2026-10-20T11:18:23Z at repo aa7e29e0,
# `GET /api/autonomy/health?days=1` returned stalled ids ['100', '101', '68',
# '98'] and every row's key set was ['expected_interval_seconds', 'fail_rate',
# 'frequency', 'gap_ratio', 'hold', 'hours_past_next_run', 'hours_since_last_run',
# 'name', 'never_run', 'runs_in_window', 'status', 'task_id'] — no `parked` —
# while #68 (`~/obsidian/autonomy/68-morning-brief-triage.md:18`, Alan parked it
# 2026-09-17) and #98 (`98-retag-untagged-facts.md:34`, ruled spent 2026-10-17)
# state a ruling in their own front matter and #100/#101 state nothing.
#
# `hold` cannot answer this, which is why the key is new and not a re-read:
# `hold_reason` returns the bare status string for any status but `up_next`
# (`app/autonomy.py:2712-2713`), so all four live rows read `hold: 'draft'` —
# the same inference #1121 forbids.
#
# THE FIELD IS A LABEL, NEVER A FILTER. `stalled` exists because #68 went dark for
# ~50 cycles while every surface called it the healthiest job on the board, and a
# `parked` key that suppressed a row would re-create exactly that on the model of
# Alan's standing #68 ruling. So the value and the membership are pinned
# together below: a row that loses its declaration fails one node, and a board
# that loses a row fails another.
#
# Clause → node, one graded clause to one node, all three in this file:
#   clause 1 (every row carries its own declaration, read through
#            `app.autonomy.parked_declaration`) →
#            test_every_stalled_row_carries_its_own_parked_declaration
#   clause 2 (the field labels and never filters: one declared park and one
#            undeclared gap, both stay listed) →
#            test_the_parked_field_labels_a_stall_and_never_filters_one
#   clause 3 (membership is the shared predicate alone, at one instant) →
#            test_the_stalled_membership_is_the_shared_predicate_and_nothing_else
# Clause 4 is a no-op guard on purpose and is deliberately NOT built here: the MCP
# `autonomy_health` description (`agent_mcp/autonomy.py:655-675`) names no
# `stalled`-row key at all, so the pre-existing
# `test_the_autonomy_health_tool_describes_fields_the_payload_actually_has` above
# passes whether or not the description ever mentions the new key, and the
# description is untouched by this diff.

#: Alan's ruling on #68, byte-for-byte the value `parked:` parses to in
#: `~/obsidian/autonomy/68-morning-brief-triage.md:18` (308 characters, measured
#: 2026-10-20 through the same yaml the scheduler reads). The node below seeds a
#: temp file with exactly this string and requires the payload to hand it back
#: unaltered, which is clause 1's "verbatim" half: a row whose value was
#: truncated, re-wrapped or re-derived fails on it character by character.
PARK_SENTENCE = (
    "Alan parked this task on purpose on 2026-09-17: do not restore it to up_next "
    "and do not re-file an item to re-enable it. The row stays status: draft until "
    "he says otherwise. This key is the stall-alert suppression (#1592): it is "
    "what tells the next_run stall scan that this gap is a decision and not a "
    "stall.")


def _seed_parked_board(dirn: Path) -> None:
    """One board holding both kinds of stall, at the pinned instant `PIN`.

    68 and 98 are the two live declared parks in both spellings — a ruling
    sentence, and a bare `parked: true`. 100 and 101 are today's un-armed
    hand-downs: `status: draft` past its `next_run` with nothing declaring the
    gap, one spelling the key absent and one spelling it `parked: false`, which
    `parked_declaration` also reads as undeclared. 102 is on cadence and 103
    carries no stamps at all, so `next_run_gap` answers `past_next_run: False`
    for both and neither belongs in the list.
    """
    late = (PIN - dt.timedelta(hours=12, minutes=15)).isoformat()
    _task_file(dirn, 68, "Morning Brief Triage", "draft",
               last_run=late, next_run=late, parked=PARK_SENTENCE)
    _task_file(dirn, 98, "Retag Untagged Facts", "draft",
               last_run=late, next_run=late, parked=True)
    _task_file(dirn, 100, "Chain Hand Down", "draft", last_run=late, next_run=late)
    _task_file(dirn, 101, "Second Hand Down", "draft",
               last_run=late, next_run=late, parked=False)
    _task_file(dirn, 102, "On Cadence", "up_next",
               last_run=(PIN - dt.timedelta(minutes=15)).isoformat(),
               next_run=(PIN + dt.timedelta(minutes=15)).isoformat())
    _task_file(dirn, 103, "Never Stamped", "draft")


def test_every_stalled_row_carries_its_own_parked_declaration(client, autonomy_dir):
    """#3070 clause 1: declared parks split from undeclared gaps in the payload.

    All four spellings of the key are read, because the accessor has three
    answers and the payload has to carry them: the sentence verbatim, `'true'`
    for a bare `parked: true`, and `''` for a file whose key is absent or false.
    The loop asserts the key is on EVERY row rather than on the interesting ones,
    because a consumer that prints it unconditionally dies on the row that lacks
    it — the shape the idle-task node above already refuses for
    `script_alarm_runs`.
    """
    _seed_parked_board(autonomy_dir)
    body = client.get("/api/autonomy/health", params={"days": 1}).json()
    assert "error" not in body, body
    stalled = {s["task_id"]: s for s in body["stalled"]}
    assert stalled, "the seeded board produced no stalled rows to read"

    for tid, expected in (("68", PARK_SENTENCE), ("98", "true"),
                          ("100", ""), ("101", "")):
        assert tid in stalled, (
            f"task {tid} is absent from the seeded stalls: {sorted(stalled)}")
        assert "parked" in stalled[tid], (
            f"row {tid} carries no `parked` key, so this payload is still "
            f"parked-blind. Its keys are {sorted(stalled[tid])}")
        assert stalled[tid]["parked"] == expected, (
            f"row {tid} reported {stalled[tid]['parked']!r}, expected "
            f"{expected!r}: the value must be the task file's own declaration "
            "read through app.autonomy.parked_declaration")

    assert all("parked" in s for s in body["stalled"]), (
        "a stalled row reached the payload with no `parked` key at all")
    assert stalled["68"]["parked"] != stalled["68"]["hold"], (
        "`parked` was filled from the status, which is the inference `hold` "
        "already makes and the one app/autonomy.py:2712-2713 is written to")


def test_the_parked_field_labels_a_stall_and_never_filters_one(client, autonomy_dir):
    """#3070 clause 2: the label may not buy a quieter stall list.

    Both kinds are on the same board, so a change that dropped declared parks
    (the tempting edit, because it makes the alert shorter) and a change that
    dropped undeclared gaps both fail here naming the id it lost. The undeclared
    half is also pinned on its own, unchanged by this diff, by
    `test_the_health_endpoint_reports_a_draft_task_as_stalled` above — #68's real
    row shape with no declaration in the file, which is the case the ~50 dark
    cycles of #1121 were about.
    """
    _seed_parked_board(autonomy_dir)
    body = client.get("/api/autonomy/health", params={"days": 1}).json()
    assert "error" not in body, body
    ids = {s["task_id"] for s in body["stalled"]}

    assert {"68", "100"} <= ids, (
        f"the new label dropped a row — declared park 68 and undeclared gap 100 "
        f"must both stay listed: {sorted(ids)}")
    assert ids == {"68", "98", "100", "101"}, (
        f"membership moved with the new field: {sorted(ids)}")
    declared = {s["task_id"] for s in body["stalled"] if s["parked"]}
    assert declared == {"68", "98"}, (
        f"the payload cannot split the two kinds of stall from its own fields: "
        f"declared={sorted(declared)}")


def test_the_stalled_membership_is_the_shared_predicate_and_nothing_else(
        client, autonomy_dir):
    """#3070 clause 3: this node's node — at one instant the ids are exactly the
    tasks `next_run_gap(task, now=PIN)['past_next_run']` is true for.

    The falsifiable assertion is the literal one, stated first: the four seeded
    stalls, and the two non-stalls named as absent. It fails on a payload that
    adds a task, drops one, or lists all six. The set equality after it is the
    cross-check that the list and the predicate answer with ONE verdict — it
    compares the payload against production's own accessor over the same six
    files, so on its own it cannot fail (both sides would move together), and it
    is here because clause 3 is written in exactly those terms and a reader
    should see the pair, not one half of it.

    The two absentees matter as much as the four members: 102 is on cadence and
    103 carries no `next_run` stamp at all — the #99 shape this item deliberately
    does not widen for, because a chain-filed hand-down arrives as `status:
    draft` by design and an alarm on "draft and never ran" lights permanently.
    """
    _seed_parked_board(autonomy_dir)
    body = client.get("/api/autonomy/health", params={"days": 1}).json()
    assert "error" not in body, body
    ids = {s["task_id"] for s in body["stalled"]}

    assert ids == {"68", "98", "100", "101"}, (
        f"membership is no longer the four seeded stalls: {sorted(ids)}")
    assert not (ids & {"102", "103"}), (
        f"a task that is on cadence or carries no next_run stamp reached the "
        f"list: {sorted(ids & {'102', '103'})}")

    expected = {str(t.get("id")) for t in A._iter_task_files()
                if A.next_run_gap(t, now=PIN)["past_next_run"]}
    assert ids == expected, (
        f"the payload's stalls {sorted(ids)} are not the tasks "
        f"next_run_gap(...)['past_next_run'] flags {sorted(expected)}")


# ── #3625: an id-less task file cannot render the literal 'None' into this payload ──
#
# The row that started this was `task_id: 'None'`. The builder is
# `{"task_id": str(t.get("id")), ...}` at `app/autonomy.py:5929`, so the value was
# `str(None)` — the literal a task dict with no `id` key produces. The file behind it
# (`105-check-health-census-weekly.md`) carried its number under `task_id:` rather than
# `id:`; that one-key edit is already landed (`8c781006`, 2026-10-31 01:12), and the
# board is clean today, so this section cannot prove the fix by checking for absence: it
# builds the offender as a fixture. Three numbered files, none declaring `id:`, driven
# through the route exactly as `105` was — `_iter_task_files()` → `compute_health` →
# this JSON. What the payload must show is that each file is keyed by the number in its
# OWN NAME: an id-bearing field of this payload may be wrong about a task, but it may
# not read as a human-shaped word for one.


def _orphan_file(dirn: Path, task_id: int, name: str, status: str, **extra) -> Path:
    """A numbered task file whose front matter declares no `id:`.

    Same shape as `_task_file` minus the one key under test, so the fixture differs
    from a healthy task in exactly the respect this item is about.
    """
    fm = {"type": "autonomy", "segment": "autonomy", "name": name, "status": status,
          "frequency": "daily"}
    fm.update(extra)
    path = dirn / f"{task_id}-{name.lower().replace(' ', '-')}.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n{TASK_BODY}",
                    encoding="utf-8")
    return path


def test_an_id_less_task_file_is_keyed_by_its_own_name_in_every_id_bearing_field(
        client, autonomy_dir, queue):
    """Clause 1: no id-bearing value in the payload is the string 'None'.

    One file per destination field, because a task has one `status` and the id-bearing
    fields this clause names are not all reachable from one row: `999-orphan` is
    `up_next` two periods past its `next_run` (so it is idle over zero rows AND
    stalled), `997-broken` is `failed`, `998-halted` is `paused`. `998` also carries the
    window's only run row — the per-task `tasks` rollup is built from rows, so with zero
    rows it is `[]` and a check against it grades nothing — and that same row is why
    `998` is absent from `idle_tasks` below rather than present. The whole-body
    assertion is the load-bearing one: `'None'` anywhere in the serialised payload IS the
    defect, whichever field produced it. The keyed assertions say what the fix must
    produce instead of merely what it must not suppress.
    """
    overdue = (PIN - dt.timedelta(days=2)).isoformat()
    _orphan_file(autonomy_dir, 999, "Orphan", "up_next", next_run=overdue)
    _orphan_file(autonomy_dir, 997, "Broken", "failed", next_run=overdue)
    _orphan_file(autonomy_dir, 998, "Halted", "paused", next_run=overdue)
    _seed_run(queue, PIN, "998")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    assert '"None"' not in json.dumps(body), (
        "an id-bearing field rendered the literal 'None' again — the payload a human "
        "reads as 'a task called None'")

    assert "999" in {s["task_id"] for s in body["stalled"]}, (
        f"999-orphan is two daily periods past its next_run and not in the stall list: "
        f"{sorted(s['task_id'] for s in body['stalled'])}")
    idle = {r["task_id"] for r in body["idle_tasks"]}
    assert {"999", "997"} <= idle, (
        f"an id-less file with no runs in the window dropped out of the idle rollup: "
        f"{sorted(idle)}")
    fleet = body["fleet"]
    assert fleet["failed_tasks"] == ["997"], (
        f"997-broken is status failed and renders as {fleet['failed_tasks']}: the file's "
        "own number is the only id it can be keyed by")
    assert fleet["paused_tasks"] == ["998"], (
        f"998-halted is status paused and renders as {fleet['paused_tasks']}")
    assert "998" in {t["task_id"] for t in body["tasks"]}, (
        "the per-task rollup lost the one id-less file that ran, so its row is keyed by "
        f"something else: {sorted(t['task_id'] for t in body['tasks'])}")


# ── one id, two jobs: where the count comes from (#3730) ─────────────────────
#
# The row a human reads to decide whether to arm a stalled job was, on 2026-11-03,
# `task_id=104 name='scheduled-ceiling flip-gate daily record' status=draft
# never_run=True runs_in_window=5` — a job that had never run reported as having run
# five times, because two task files declared `id: 104` and the run rollup is keyed by
# that id alone. These two nodes are the two halves of clause 4: the derivation is
# stated where a reader of the payload's source will meet it, and the contradiction is
# reproducible from fixtures so the claim is not prose about a one-off.

def _task(*, tid: int, name: str, status: str, frequency: str,
          last_run=None, next_run=None) -> dict:
    """A task dict in the shape `compute_health` is handed: the loader's own keys and
    no others, because a fixture carrying a field the loader does not emit would let a
    test pass on a key the payload never has.
    """
    return {"id": tid, "name": name, "status": status, "frequency": frequency,
            "last_run": last_run, "next_run": next_run}


def _run_row(task_id: int, *, status: str = "success") -> dict:
    """One worker run record naming `task_id`, as `compute_health` receives it.

    Only the fields the tally loop reads are set. A row's `task_id` is the whole
    identity the rollup has — that is the fact under test, so it is spelled out here
    rather than derived from a fixture task.
    """
    return {"task_id": str(task_id), "status": status, "meta_json": "{}",
            "summary": "", "response_json": "", "duration_seconds": 1.0}


def _sync(*, last_run) -> dict:
    """ArtCraft as it stood live: armed, `up_next`, and run 2026-11-02T16:28:38Z."""
    return _task(tid=104, name="ArtCraft Repo Sync", status="up_next",
                 frequency="daily", last_run=last_run,
                 next_run=(PIN - dt.timedelta(hours=7)).isoformat())


def _flip_gate() -> dict:
    """The flip-gate draft: never armed, never run, `next_run` 50 h past, so a
    gap_ratio of 50/24 = 2.08 over its own declared daily period."""
    return _task(tid=104, name="scheduled-ceiling flip-gate daily record",
                 status="draft", frequency="daily", last_run=None,
                 next_run=(PIN - dt.timedelta(hours=50)).isoformat())


def test_compute_health_documents_the_run_record_key_its_counts_come_from():
    """Clause 4: the docstring names the store the counts are counted from.

    `runs_in_window` beside a `never_run=True` read as a stall bug for five days
    because nothing said the number is this row's own `runs` again, keyed by the task
    id that also names the record directory on disk. Stating the key is what turns the
    row into evidence: a reader who knows `autonomy-runs/<task_id>/` is the SAME key can
    tell a merged history from a stalled job in one look at the pair.
    """
    doc = A.compute_health.__doc__ or ""
    assert "autonomy-runs/<task_id>/" in doc, doc[-1400:]
    assert "_row_task_id" in doc, "the key of the tally has to be named"
    assert "runs_in_window" in doc, doc[-1400:]
    assert "#3730" in doc, "the incident that forced the sentence has to be cited"
    # The load-bearing part is that the two fields are ONE number seen twice. A
    # docstring that listed both without saying so would not make the contradiction
    # legible, which is the whole use of the sentence.
    assert "again" in doc, doc[-1400:]


def test_one_id_two_files_puts_the_other_jobs_runs_behind_the_drafts_name():
    """The merged row, built from fixtures, as the live payload showed it.

    Five run records for id 104, two files declaring that id, and the row that comes
    back carries the DRAFT's name and `last_run: null` over the SYNC's five runs —
    `task_by_id` is a dict comprehension, so the later glob match wins. The
    contradiction a reader can act on is `never_run=True` beside `runs_in_window=5`;
    and the armed sync is named by no row in the payload at all, so nothing in the
    report says a job is running five times a week under someone else's number.
    """
    report = A.compute_health([_run_row(104) for _ in range(5)],
                              [_sync(last_run=(PIN - dt.timedelta(hours=20)).isoformat()),
                               _flip_gate()],
                              7, now=PIN)

    rows = [t for t in report["tasks"] if t["task_id"] == "104"]
    assert len(rows) == 1, f"two files, one id, one row: {rows}"
    assert rows[0]["name"] == "scheduled-ceiling flip-gate daily record", rows[0]
    assert rows[0]["runs"] == 5, rows[0]
    assert rows[0]["last_run"] is None, rows[0]

    stalled = [s for s in report["stalled"] if s["task_id"] == "104"]
    assert len(stalled) == 1, report["stalled"]
    assert stalled[0]["never_run"] is True, stalled[0]
    assert stalled[0]["runs_in_window"] == 5, stalled[0]

    named = ([t["name"] for t in report["tasks"]]
             + [s["name"] for s in report["stalled"]]
             + [i.get("name") for i in report["idle_tasks"]])
    assert "ArtCraft Repo Sync" not in named, (
        "the job that ran five times in the window is named nowhere in the report")


def test_a_shared_id_also_drops_the_second_file_out_of_idle_tasks():
    """The second absorption, which is a different line of code: `seen` is built from
    emitted task-ids, so a file whose id is already on the page cannot be reported
    idle either — it is invisible in all three arrays, not merely merged into a row.

    Both files here look never-run, so the only row is the merged one and neither
    file can reach `idle_tasks`. #3730's live case needed no second fixture: its sync
    had run recently, so it was never idle to begin with, and the drop is asserted
    where it is the only mechanism at work.
    """
    report = A.compute_health([_run_row(104)],
                              [_sync(last_run=None), _flip_gate()], 7, now=PIN)

    assert [t["task_id"] for t in report["tasks"]] == ["104"], report["tasks"]
    assert [i for i in report["idle_tasks"] if str(i.get("id")) == "104"] == [], (
        "the id is already in `seen`, so the second file is filtered out too")


# ── #4544: the alarm line has to be pinned by EXECUTING the watchdog's script ─────
#
# `test_the_watchdog_skill_prints_the_alarm_field` above is a prose grep of the live
# `SKILL.md`, and since #4186 moved the printing code into the folder-skill script
# (`~/obsidian/skills/queue-health-check/fleet_health.py:165`) the literal survives in
# that file only as a sentence. So the only thing between this box and a silently
# missing alarm is a character budget: `SKILL_BODY_CHAR_CAP = 12_000`
# (`scripts/automod/vault_round.py:2980`) with a growth-only refusal (`:3091`), against a
# body the gate's own measure (`_skill_desc_and_body`) puts at 11,942 chars today — 58
# characters of headroom — while a naive post-frontmatter `wc -c` reads the same file as
# 12,022, already over. Either instrument says the same thing operationally: a skill at
# its cap takes no addition worth making, so the next editor pays for anything new by
# deleting something, and a sentence is the cheapest thing on the block to delete.
# That is not hypothetical: vault `c73d21c99` (#4330) cut
# the two carrying lines earlier today and took this file's node down with
# `tests/test_autonomy_run_record.py`'s, which is red-main item #4543.
#
# Re-measured, and both arms of the falsifier are what this section is built to invert.
# `sed 's/script_alarm_runs/NOT_THE_FIELD/g'` over a copy of the live `SKILL.md`, with
# `LLOYD_OBSIDIAN_VAULT` pointed at that scratch copy, gives `1 failed, 19 passed` at this
# round's base — the failure is the prose node, with the printing code untouched. The same
# scratch copy against the two nodes below gives `1 failed, 21 passed`: the prose node
# still falls, because it is a prose guard and clause 3 keeps it byte-unchanged, and
# neither node here moves. That asymmetry IS the fix: the alarm stops depending on the
# sentence.
#
# The other half is worse, because nothing catches it at all. `git grep -n fleet_health`
# at this base returns two hits, both prose or a fixture string
# (`tests/test_skill_sibling_reachability.py:253`, `tests/test_workers_router.py:3445`):
# no node in this suite executes the script. So a regression in the print code is
# invisible here, and the specific mutant is worse than printing nothing — with `sa=0`
# substituted for the sum at `fleet_health.py:163` the script still prints
# `script-alarm runs: 0 across 2 tasks: 60,76` for a payload carrying four alarm runs
# across two tasks, because the id list comes from a separate expression (`san`, `:164`).
# A line that names the right tasks while lying about how many runs alarmed reads as a
# performed check: a false green of the shape the `#2619` header above argues against, one
# floor down — and with SKILL.md still byte-identical to live, its sentence still true.
# Run that mutant: `diff -q` against the vault says the prose is untouched, the prose node
# passes, and the executed node below is the only thing on the box that goes red, on
# `4` versus `0`.
#
# Executing the script fixes both directions at once, and it is the pattern this file's
# own `#3640` header argues for ("Executed rather than grepped"). The seam already exists
# in the suite — `tests/test_system_health_check_frontend_endpoint.py:47-49` resolves a
# vault skill script and `:154-157` runs it with `sys.executable` — and this file already
# resolves this skill's directory in `_skill_path()`, `LLOYD_OBSIDIAN_VAULT` honoured.
# The cost to the vault is zero characters, which is the point: a pin that needs headroom
# is a pin that eventually gets cut.
#
# UNMARKED on purpose, like every other node in this skill's section: the gate runs
# `-m "not live_vault and not fault_injection"`, so a marked node pins nothing. The
# fixture is written to the node's own `tmp_path` and fed on stdin, so nothing here needs
# a live backend or a live data root — and the run passes no `--staged-pile-note`, which
# is Step 5's mode (`fleet_health.py:129`): it GETs `/api/workers/health` itself and
# appends to today's daily note, so a node that passed it would write a real line into
# Alan's notes on every gate.

#: The watchdog's Step 1 script, on the live board this box's jobs load from. The code
#: half: SKILL.md's fenced block is documentation of this file, not the thing that runs.
def _skill_script_path() -> Path:
    """Where the watchdog's fleet script is, resolved exactly like `_skill_path()`.

    Same `LLOYD_OBSIDIAN_VAULT` honour and the same reason: a node that reports what a
    running job prints has to read the tree the job reads, and a failure that names the
    path is the only way a later reader can tell "the skill lost its alarm" from "this
    run was pointed at somebody's scratch vault".
    """
    import os
    root = os.environ.get("LLOYD_OBSIDIAN_VAULT") or (Path.home() / "obsidian")
    return Path(root) / "skills" / "queue-health-check" / "fleet_health.py"


def _require_skill_script() -> Path:
    """The script, or a FAIL naming the path — never a skip, never a pass.

    `_skill_text()`'s shape, deliberately: a skipped node is how the false green above
    survived, because a box missing the file reads as a box with nothing to check.
    """
    script = _skill_script_path()
    if not script.is_file():
        pytest.fail(f"no queue-health-check fleet script on this box at {script} — the "
                    "job that reads this endpoint runs it from here, so there is "
                    "nothing left pinning its alarm line")
    return script


def _alarm_payload(task_alarms: dict) -> dict:
    """A `GET /api/autonomy/health` body, carrying only what Step 1's table reads.

    `task_id` is a STRING because that is what `compute_health` publishes — the node
    above this section asserts `["104"]`, not `[104]` — and `fleet_health.py:165` joins
    those ids with `','.join(san)`, which raises on an int. A fixture with integer ids
    would fail inside the script for a reason the production payload never has.

    `days`, the ten `fleet` keys and the per-task keys are exactly the ones the stdin
    branch names; the endpoint publishes more (`task_failures`, the `claims_*` trio), and
    Step 1 prints none of those, so they are absent here rather than invented.
    `window_clamped_to_hours` is None because an unclamped window is the common case and
    prints no parentheses; clamping is `#3640`'s subject, not this one.
    """
    return {
        "days": 7,
        "fleet": {
            "window_clamped_to_hours": None, "oldest_input": None,
            "runs": 412, "failures": 19, "fail_rate": 0.046, "gpu_hours": 3.2,
            "wasted_hours": 0.4, "timeout_runs": 2, "empty_runs": 1,
            "failed_tasks": [], "paused_tasks": [],
        },
        "tasks": [
            {"task_id": tid, "name": name, "runs": 40, "fail_rate": 0.025,
             "timeouts": 1, "empty": 0, "silent_rate": 0.0, "gpu_hours": 0.4,
             "wasted_hours": 0.1, "consecutive_failures": 0,
             "script_alarm_runs": task_alarms[tid]}
            for tid, name in (("60", "Nightly Reflection"),
                              ("76", "Email and Calendar Triage"),
                              ("31", "Knowledge Health Report"))
        ],
    }


def _run_watchdog(script: Path, payload: dict, tmp_path: Path) -> str:
    """Run the watchdog's Step 1 leg over `payload` and return its stdout.

    The payload goes to the node's own `tmp_path` and arrives on stdin, which is the
    documented invocation — SKILL.md Step 1 pipes `curl …/api/autonomy/health` into the
    script — so no backend is started and no data root is named, and the node runs on a
    box with neither. `cwd` is the tmp path for the same reason the flag is absent: the
    script must have nothing to reach.
    """
    body = tmp_path / "health.json"
    body.write_text(json.dumps(payload), encoding="utf-8")
    argv = [sys.executable, str(script)]           # never "--staged-pile-note": Step 5
    with body.open(encoding="utf-8") as handle:    # mode, which writes today's note
        run = subprocess.run(argv, stdin=handle, capture_output=True, text=True,
                             timeout=120, cwd=str(tmp_path))
    assert run.returncode == 0, (
        f"the watchdog's Step 1 leg exited {run.returncode} on a well-formed payload: "
        f"{run.stderr[:400]}")
    assert "FLEET 7d:" in run.stdout, (
        "the script printed no fleet line, so it did not take the stdin leg it is "
        f"invoked for — stdout was: {run.stdout[:400]}")
    return run.stdout


def test_executing_the_watchdog_script_prints_the_alarm_count_and_its_task_ids(tmp_path):
    """The alarm reaches the human report, pinned by running the thing that prints it.

    Three tasks, two of them alarming: 60 with 3 alarm runs and 76 with 1, and 31 clean
    with 0. Four facts, each with its own message because they fail differently:

      * exactly one `script-alarm runs:` line — the fleet total, summed over ALL tasks
        rather than the 15 rows the table prints, which is what kept task 60's three
        alarm nights visible at all (task 60 never reached the table: `fail_rate` 0.0);
      * the COUNT is 4, the sum of 3 and 1. This is the assert that catches the `sa=0`
        mutant no prose grep can see, because that mutant leaves the id list intact while
        the number it prints goes false;
      * the alarming ids are `60,76`, in payload order;
      * the clean task's id is NOT on the line — a watchdog that listed every task as
        alarming would otherwise read identically to this one.

    The expected line is the shipped output, measured against the live script before this
    node was written rather than inferred from it: piping this payload into
    `~/obsidian/skills/queue-health-check/fleet_health.py` printed `script-alarm runs: 4
    across 2 tasks: 60,76` and exited 0.
    """
    out = _run_watchdog(_require_skill_script(),
                        _alarm_payload({"60": 3, "76": 1, "31": 0}), tmp_path)

    hits = [ln for ln in out.splitlines() if "script-alarm runs:" in ln]
    assert len(hits) == 1, (
        "expected exactly one script-alarm fleet line in the watchdog's report: "
        f"{hits!r}")
    line = hits[0]
    assert line == "script-alarm runs: 4 across 2 tasks: 60,76", (
        f"the watchdog's alarm line reads {line!r}; the shipped form is 'script-alarm "
        "runs: <summed runs> across <n tasks>: <ids>', and the count and the id list are "
        "computed from separate expressions, so either can go false alone")
    assert "runs: 4 " in line, f"the summed alarm count is not 4: {line!r}"
    assert ": 60,76" in line, f"the alarming task ids are not 60,76: {line!r}"
    assert "31" not in line, f"the clean task is named as alarming: {line!r}"


def test_a_box_with_no_watchdog_script_fails_the_pin_by_name(tmp_path, monkeypatch):
    """The absent-script shape, which is the other way this pin could go quietly green.

    `LLOYD_OBSIDIAN_VAULT` pointed at a vault holding no skill at all: the node must
    FAIL, naming the path it looked for. Not a skip and not a pass, because both of those
    report a box with no alarm problem while the job that reads this endpoint has no Step
    1 to run — the same reason `_skill_text()` fails instead of skipping, and the reason
    this node is UNMARKED: the gate's runner excludes marked nodes, so a pin that only
    runs when a vault is handy pins nothing.

    Asserted through `_require_skill_script()` rather than by reading this file's source:
    the failure has to come from the code that would have run.
    """
    missing = (tmp_path / "no-vault-here" / "skills" / "queue-health-check"
               / "fleet_health.py")
    monkeypatch.setenv("LLOYD_OBSIDIAN_VAULT", str(tmp_path / "no-vault-here"))
    assert not missing.is_file(), "the fixture vault must not hold the script"

    with pytest.raises(pytest.fail.Exception) as excinfo:     # pytest.fail, not a skip
        _require_skill_script()
    assert str(missing) in str(excinfo.value), (
        f"the failure does not name the path it looked for: {excinfo.value}")


# ── #4664: a turn-cap cut-off has to move a FLEET number ──────────────────────
#
# `run_74_20261126_193105` and `run_74_20261127_190007` each record `status:
# success` beside `stop_reason: max_turns` and `num_turns: 61` — 1,260.3 s and
# 1,769.7 s against the task file's declared `timeout_seconds: 3000`, so no
# wall-clock cap explains either end. #74 declares no `max_turns`, so both runs
# inherited the global `agent.max_turns` of 60 and died one turn over it.
#
# That verdict is #3596 plus #3623's design and this round does NOT undo it:
# `_cap_out_gap` returns `(None, {})` for a task declaring no `output_artifact`
# — "nothing to weigh: untouched" — and the run falls through to
# `status="success"` with `failure_count=0`. What was missing is the visibility
# half. The cap is counted PER TASK (`max_turns_runs` in the row rollup, keyed
# off `meta["stop_reason"]`), but the `fleet` block names `empty_runs`,
# `script_alarm_runs` and `timeout_runs` and no cap count, `git grep
# max_turns_runs -- web/` answers one line (the type at `web/src/api.ts:878`,
# rendered by no component), and this skill printed none of it. So two
# consecutive cap deaths moved no fleet-level number at all and the watchdog
# reported a clean night — the exact condition #2619's comment on
# `script_alarm_runs` describes as "moves this count and no other fleet number".
#
# Hence the assert that carries the weight here is the CONTROL: `failures`,
# `timeout_runs` and `empty_runs` must keep the values they have today. A change
# that flipped the verdict as well would leave the new count proving nothing
# about the gap it exists to close, and the item's own triage rejects branch (a)
# on measurement: #74's `run-log-2026-11-27.md` is 19,195 B with mtime 19:18 UTC
# against a 19:00:07 UTC run start, so declaring that file as its artifact would
# have changed neither cited record.
#
# Falsifier, measured at this round's base (commit 7721c04f) with these four
# nodes added and nothing else changed: `4 failed, 22 passed`. The two route
# nodes were red on `KeyError: 'max_turns_runs'` — once on the fleet key, once on
# the idle row — the executed-script node on an empty `cap-out runs:` filter
# (the leg ran, exit 0, printed no such line), and the prose node on
# `step1.count("max_turns_runs") == 0`. The 22 that stayed green include both
# #2619 nodes: this adds a column to the same table, it re-decides nothing in it.
#
# The acceptance check's live arm, on the running backend at the same base:
# `curl -s http://127.0.0.1:8080/api/autonomy/health?days=7` answers 200 with
# `'max_turns_runs' in fleet` False, while its `tasks` rows already carry
# `max_turns_runs` 2 for task 74 and 1 for task 24 — the per-task count exists
# and the fleet total does not, which is the whole gap in one response.

#: What a turn-cap cut-off leaves in the run row's `meta_json`. `status` stays
#: `success` in the row itself: the marker sits beside it, never inside it.
CAP_OUT_META = {"stop_reason": "max_turns", "num_turns": 61, "tool_errors": 0}


def _seed_cap_run(queue, when: dt.datetime, task_id: str,
                  meta: dict | None = None) -> str:
    """One `scheduled-task` row recorded `success`, with `meta` in `meta_json`.

    `_seed_script_run`'s shape with a cap-out's duration (1,260.3 s, the real
    figure from `run_74_20261126_193105`) so `gpu_hours` and `wasted_hours` are
    window-realistic and the control asserts below cannot pass by fluke.
    """
    stamp = when.isoformat()
    queue.record_run(
        run_id=f"run-cap-{task_id}-{stamp}", queue_id=None,
        source="scheduled-task", status="success",
        started_at=stamp, completed_at=stamp, duration_seconds=1260.3,
        summary="kg mention sweep", task_id=task_id,
        meta_json=json.dumps(meta) if meta is not None else "")
    return stamp


def test_a_cap_out_on_an_artifact_free_task_moves_the_fleet_cap_count(
        client, queue, autonomy_dir):
    """Clause 1: the fleet block counts a run that ended on its iteration budget.

    #74's own shape — a task file declaring no `output_artifact`, no
    `artifact_complete_marker` and no `max_turns` — with two rows carrying
    `stop_reason: max_turns` and one clean `end_turn`, all three `status:
    success`: 2026-11-26 and 2026-11-27 plus the night that finished. A second
    task (96) with one cap-out shares the window, so the fleet number can only
    come out 3 if it is SUMMED over the per-task rows rather than taken from the
    first task that has one; task 74's own row says 2.
    """
    _task_file(autonomy_dir, 74, "KG Mention Classifier", "up_next")
    _task_file(autonomy_dir, 96, "djev Name Prior Probe", "up_next")
    for back in (1, 2, 3):
        _seed_cap_run(queue, PIN - dt.timedelta(days=back), "74",
                      CAP_OUT_META if back <= 2 else {"stop_reason": "end_turn"})
    _seed_cap_run(queue, PIN - dt.timedelta(days=1), "96", CAP_OUT_META)

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert "error" not in body, body
    row = next(t for t in body["tasks"] if t["task_id"] == "74")

    assert row["max_turns_runs"] == 2, (
        f"two cap-outs on task 74 in the window, the row said "
        f"{row.get('max_turns_runs')!r}")
    assert body["fleet"]["max_turns_runs"] == 3, (
        f"fleet total {body['fleet'].get('max_turns_runs')!r}, expected 3 = 2 "
        "(task 74) + 1 (task 96): the fleet number is the sum of the per-task "
        "rows, the way `script_alarm_runs` is")
    assert row["fail_rate"] == 0.0 and row["consecutive_failures"] == 0, (
        "the control: these rows are successes on the verdict rule this round "
        "leaves alone, and if the cap count arrived by making them failures it "
        "is not measuring the gap it claims to")
    assert body["fleet"]["failures"] == 0, (
        f"fleet failures {body['fleet']['failures']!r} — the verdict moved")
    assert body["fleet"]["timeout_runs"] == 0 and body["fleet"]["empty_runs"] == 0, (
        f"timeout_runs {body['fleet']['timeout_runs']!r} / empty_runs "
        f"{body['fleet']['empty_runs']!r}: a cap-out is neither a timeout nor an "
        "empty run, and those two numbers have to keep the values they have today")


def test_a_window_with_no_cap_out_reports_the_cap_count_as_zero(
        client, queue, autonomy_dir):
    """The field is in the table's SHAPE, so the watchdog can print it unconditionally.

    Three shapes, one failure mode: a reader must be able to print
    `max_turns_runs` without first asking whether the row predates the marker.
    (a) a run whose `meta_json` is empty, and one whose `meta_json` names some
    other `stop_reason` — neither counts, and the fleet key still exists at 0,
    because a fleet that never hit the cap and a payload that never said are
    different answers and only one of them is `KeyError`;
    (b) an idle task with no run at all, which carries the same key set a row
    with runs does — #2619's `script_alarm_runs` node names why.
    """
    _task_file(autonomy_dir, 75, "Some Sweep", "up_next")
    _seed_cap_run(queue, PIN - dt.timedelta(hours=3), "75", None)
    _seed_cap_run(queue, PIN - dt.timedelta(hours=4), "75",
                  {"stop_reason": "end_turn", "num_turns": 12})
    _task_file(autonomy_dir, 77, "Never Ran", "up_next")

    body = client.get("/api/autonomy/health", params={"days": 7}).json()
    assert body["fleet"]["max_turns_runs"] == 0, (
        f"two non-cap rows produced {body['fleet']['max_turns_runs']!r} — an "
        "absent or different `stop_reason` read as a cap-out")
    row = next(t for t in body["tasks"] if t["task_id"] == "75")
    assert row["max_turns_runs"] == 0, (
        f"per-task count {row['max_turns_runs']!r} on the same rows")
    idle = next(t for t in body["idle_tasks"] if t["task_id"] == "77")
    assert idle["max_turns_runs"] == 0, (
        "an idle task carries no `max_turns_runs`, so a watchdog printing the "
        "field for every row dies on the idle rows")


def _cap_payload(fleet_cap: int | None, task_caps: dict) -> dict:
    """A health body for the watchdog's Step 1 leg, varying only the cap counts.

    `_alarm_payload`'s key set plus `max_turns_runs`: `fleet_cap=None` omits the
    fleet key outright, which is what an endpoint older than this change sends,
    and the script must then fall back to summing the rows rather than dying.
    Task ids are STRINGS for the reason `_alarm_payload` gives.
    """
    fleet = {"window_clamped_to_hours": None, "oldest_input": None,
             "runs": 120, "failures": 0, "fail_rate": 0.0, "gpu_hours": 2.1,
             "wasted_hours": 0.0, "timeout_runs": 0, "empty_runs": 0,
             "failed_tasks": [], "paused_tasks": []}
    if fleet_cap is not None:
        fleet["max_turns_runs"] = fleet_cap
    return {
        "days": 7,
        "fleet": fleet,
        "tasks": [
            {"task_id": tid, "name": name, "runs": 20, "fail_rate": 0.0,
             "timeouts": 0, "empty": 0, "silent_rate": 0.0, "gpu_hours": 0.35,
             "wasted_hours": 0.0, "consecutive_failures": 0,
             "script_alarm_runs": 0, "max_turns_runs": task_caps[tid]}
            for tid, name in (("74", "KG Mention Classifier"),
                              ("96", "djev Name Prior Probe"),
                              ("31", "Knowledge Health Report"))
        ],
    }


def test_executing_the_watchdog_script_prints_the_cap_out_count_and_its_ids(tmp_path):
    """Clause 2's code half: the cap count reaches the human report, by running it.

    Two arms, because the failure modes differ. (a) A payload that carries the
    fleet total: the line must name the SUMMED count and only the offending ids
    — 3 across 74 and 96, with clean task 31 absent — the same shape
    #4544 pinned for the alarm line, where the count and the id list are
    separate expressions and either can go false alone. (b) A payload from an
    endpoint that publishes no fleet key: the leg must still exit 0 and print
    the count summed from the rows, because the watchdog runs on a box whose
    backend may predate the field, and a KeyError here is a Step 1 that silently
    never ran.
    """
    script = _require_skill_script()

    out = _run_watchdog(script, _cap_payload(3, {"74": 2, "96": 1, "31": 0}),
                        tmp_path)
    hits = [ln for ln in out.splitlines() if "cap-out runs:" in ln]
    assert len(hits) == 1, (
        "expected exactly one cap-out fleet line in the watchdog's report: "
        f"{hits!r}")
    assert hits[0] == "cap-out runs: 3 across 2 tasks: 74,96", (
        f"the watchdog's cap-out line reads {hits[0]!r}; the shipped form is "
        "'cap-out runs: <fleet total> across <n tasks>: <ids>'")

    out_no_key = _run_watchdog(script, _cap_payload(None, {"74": 2, "96": 1,
                                                           "31": 0}), tmp_path)
    no_key = [ln for ln in out_no_key.splitlines() if "cap-out runs:" in ln]
    assert no_key == ["cap-out runs: 3 across 2 tasks: 74,96"], (
        f"an endpoint publishing no fleet `max_turns_runs` gave {no_key!r}: the "
        "script has to sum the rows rather than die on a key it does not have")

    clean = _run_watchdog(script, _cap_payload(0, {"74": 0, "96": 0, "31": 0}),
                          tmp_path)
    clean_line = [ln for ln in clean.splitlines() if "cap-out runs:" in ln]
    assert clean_line == ["cap-out runs: 0 across 0 tasks"], (
        f"a window with no cap-out printed {clean_line!r}; the zero form names "
        "no ids, the way the alarm line's zero form does")


def test_the_watchdog_skill_names_the_cap_out_total_it_prints():
    """Clause 2's procedure half: `max_turns_runs` is one of the numbers Step 1 reports.

    Read off the live skill for the reason `_skill_path()` gives — a claim about
    what a running job prints is only worth what it says about the file the job
    loads — and unmarked for the reason its comment gives. Step 1 is the leg
    that prints the fleet totals, so this is the sentence a reader of the report
    is told those numbers are; a cap death that no line of the procedure names is
    a cap death reported as a clean night, which is what #74's two were.
    """
    text = _skill_text()
    step1, _, _ = text.partition("## Step 2")
    assert step1.count("max_turns_runs") >= 1, (
        "Step 1 does not name `max_turns_runs`, so the fleet total this "
        "endpoint now publishes is in no report a human reads")


# ── #5219 + #5224: a `dashboard.py:NNN` citation here is a claim about live code ───
#
# Four sentences — two in this file, two in `app/autonomy.py` — point at
# `app/routers/dashboard.py` by line number: the window-fields precedent
# (`window_hours` beside `window_start`) and Mission Control's park exemption
# (`parked_declaration`). All four were true when written and all four had drifted. At
# 7e5294d6 that file was 1075 lines: `window_hours` was the line at :458 and
# `parked_declaration` was at :645, inside the :643-646 the park sentences named. The
# file is 1288 lines at the commit that added this pin (the grader below reads the live
# count, so that figure is history and not a number the suite depends on), and every one
# of those citations now lands on unrelated code: the supervisor-status table, and a
# duplicate-effects docstring. Following the first one is what produced the false
# "second clamp site in dashboard.py" claim on #5180.
#
# No rail in the tree graded that. The one anchor sweep that exists,
# `test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition` in
# `tests/test_architecture_coverage_doc_claims.py`, scopes its corpus to
# `architecture/*.md`, so a `path:NNN` citation written inside CODE prose is outside
# every sweep in the tree. These two files are where that defect kept recurring: this is
# the first pin of its kind for them.
#
# #5224 widened that first pin from two files to nine. The census at 582bb0d83 counted
# fourteen `dashboard.py:N` citations across ten files: four inside the two files above,
# ten outside them, and the grader run over those ten as they stood graded ZERO of them
# while objecting to every site — six landing on a bare `continue`, an `out: list`
# declaration, a `try:`, a docstring comment and two lines of docstring prose. Six are
# now re-pointed to a line their own sentence names, one per file: the `by_source` split
# (`_run_outcomes` builds it and returns it), the state read's `headers=`, the cached
# `automod` row, `_gather`'s worker thread, the dashboard's `isdigit` name gate, and the
# `S.LEDGER_PATH` read. Two more are records of drift rather than claims about a line,
# and they sit on the exemption list below instead of being deleted.
#
# The ninth file with such a citation, `architecture/autonomy.md`, is deliberately NOT
# in this corpus: its two sentences name `_TASK_NAME_RE` and `_autonomy`, and the
# dashboard defines neither on the line it cites, so the identifier rule below would
# grade it RED forever however accurate the number was. Its prose was re-pointed by hand
# and whether the doc joins a graded corpus at all is a scope call this pin does not
# make. The sweep that could take it is opt-in per doc, and its own docstring calls
# adding a doc the scope call owed elsewhere.
#
# The check needs no table of expected line numbers, and that is the point: a citation
# has to land on a line holding at least one identifier the prose around it names in
# backticks, so a re-point stays green however far the code moves while a number that no
# longer holds its identifier goes red — which is what a drifted citation IS. What it
# cannot see is prose that names no identifier at all, and that case is reported as a
# failure to grade rather than folded into the pass: an edit that quietly dropped the
# named accessor would otherwise leave the tree reading clean.

#: Every prose file whose dashboard citations are graded — the two #5219 started with
#: plus the six #5224 re-pointed. Each is a file a round editing the dashboard's health
#: payload is plausibly editing too, and none is in the architecture-doc corpus.
_CITATION_BEARING_FILES = (
    "app/autonomy.py",
    "tests/test_autonomy_health_stall_api.py",
    "tests/test_dashboard_sections.py",
    "tests/test_mcp_transport.py",
    "scripts/automod/scorecard.py",
    "tests/test_dashboard_cold_render.py",
    "tests/test_mc_summarize_autonomy_gate.py",
    "tests/test_dashboard_yaml_loader.py",
    "tests/test_dashboard_doc_claims.py",
)

#: Citations this pin is NOT allowed to call stale, keyed by (citing file, cited line),
#: each with why. These are records of a number that used to be true, kept because the
#: sentence around them is about the drift: deleting them to get green would destroy the
#: evidence that the drift happened, and re-pointing them would make the sentence
#: unreadable. Keyed by the CITED line rather than by the citing file's own line number
#: because any edit above a site shifts the latter, and an exemption that silently
#: stopped applying is the same silent-green failure this whole section exists to kill —
#: the grader refuses an exemption whose citation is not in the corpus it was handed.
_CITATION_EXEMPTIONS: dict[tuple[str, int], str] = {
    ("tests/test_dashboard_yaml_loader.py", 118):
        "the sentence is a census of labels that had drifted off the definitions they "
        "named at #2069's triage (this one pointed at 118, the def was at 112); the "
        "number IS the finding, so the record stays",
    ("tests/test_dashboard_doc_claims.py", 56):
        "names the literal comment #1204 removed, quoted as the negative fixture of a "
        "latency-claim check — that comment is gone from the file by design, and the "
        "check is testing that the pattern still flags it",
}

#: The file they cite.
_CITED_FILE = "app/routers/dashboard.py"

#: The repo root these paths resolve against.
_REPO_ROOT = Path(__file__).resolve().parents[1]

#: A citation, range included, as a pattern string rather than a compiled object: this
#: module imports `re` inside the functions that need it (`_step3b_jq_programs` is one),
#: and a top-level import beside those is a fresh pyflakes finding on a file the gate's
#: `static` rung lints as a delta. The match starts at `dashboard.py`, not at the
#: directory, because prose spells the path both ways and a matcher that required the
#: prefix would grade nothing on the short spelling and report that as clean — the
#: vacuity this section also refuses. A bare `:458` with no filename, as used below for
#: the historical measurements, is deliberately NOT a citation: it points at no file, so
#: nothing could check it.
_CITATION_RX = r"dashboard\.py:(\d{1,4})(?:-(\d{1,4}))?"

#: How many lines either side of a citation may hold the identifier it names. Four is
#: what the four live sites need: the window sentence in `app/autonomy.py` names
#: `window_hours` on the line BELOW its citation, and the park sentence here names
#: `parked_declaration` one line ABOVE its own.
_CONTEXT_LINES = 4


def _citable_identifiers(text: str) -> list[str]:
    """Every identifier a backticked span in `text` names, as its last dotted segment.

    A span holding a `/` or a `:` is skipped: those are file paths and line citations,
    not the thing a citation is supposed to land on. Without that, the leading directory
    segment of every path-with-a-line-number span would become an identifier the cited
    lines are then required to contain, and the pin would be red on prose that never
    erred. A span with a space is a quoted phrase or a literal list, not a name.
    """
    import re
    out: list[str] = []
    for span in re.findall(r"`([^`\n]+)`", text):
        if "/" in span or ":" in span or " " in span:
            continue
        # The name is what runs up to the first character that cannot be in one: a span
        # spelled `parked_declaration(fm)` is a CALL, and `autonomy.parked_declaration`
        # is qualified, so the last dotted segment is what the cited line has to hold.
        head = re.match(r"[A-Za-z0-9_.]+", span)
        if head and len(head.group(0)) >= 3:
            out.append(head.group(0).rsplit(".", 1)[-1])
    return out


def _span_text(dead: tuple[int, int]) -> str:
    """How a cited span is written and then reported: one number, or `lo-hi`."""
    lo, hi = dead
    return f"{lo}-{hi}" if hi != lo else str(lo)


def _grade_dashboard_citations(corpus: dict[str, str],
                              cited_lines: list[str],
                              exemptions: dict[tuple[str, int], str] | None = None,
                              ) -> tuple[int, list[str]]:
    """Return (citations graded, reasons the graded ones are wrong), over `corpus`.

    `corpus` maps a repo-relative path to its source text; `cited_lines` is
    `_CITED_FILE` split into lines. Every citation must (a) fall inside the file, and
    (b) land on a line that holds at least one identifier its own sentence names. Zero
    graded is itself a failure: an extractor that matched nothing — a renamed file, a
    respelled path, a regex that lost the range arm — would otherwise hand the next
    reader a clean report over a tree with nothing pinned.

    `exemptions` defaults to `_CITATION_EXEMPTIONS` and skips the records of drift it
    names rather than counting them as graded — a shielded citation is neither a pass
    nor a failure, so it cannot inflate the count the node below asserts exactly. An
    exemption whose citation is absent from the corpus is itself a failure, but only for
    a file the corpus actually holds: the stale-range node below hands this grader one
    file at a time, and the other files' exemptions are not that run's business.
    """
    import re
    graded: list[str] = []
    failures: list[str] = []
    exempt = _CITATION_EXEMPTIONS if exemptions is None else exemptions
    shielded: set[tuple[str, int]] = set()
    for rel, text in corpus.items():
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            for hit in re.finditer(_CITATION_RX, line):
                start = int(hit.group(1))
                end = int(hit.group(2) or hit.group(1))
                if (rel, start) in exempt:
                    shielded.add((rel, start))
                    continue
                span = _span_text((start, end))
                site = f"{rel}:{idx + 1} cites {_CITED_FILE}:{span}"
                if end > len(cited_lines):
                    failures.append(
                        f"{site}, but {_CITED_FILE} has only {len(cited_lines)} lines")
                    continue
                around = "\n".join(
                    lines[max(0, idx - _CONTEXT_LINES):idx + _CONTEXT_LINES + 1])
                names = _citable_identifiers(around)
                if not names:
                    failures.append(
                        f"{site}: nothing to grade — the prose around it names no "
                        "backticked identifier, so no check can tell it from a stray "
                        "number. Name the symbol the lines hold.")
                    continue
                cited = "\n".join(cited_lines[start - 1:end])
                if not any(re.search(rf"\b{re.escape(n)}\b", cited) for n in names):
                    failures.append(
                        f"{site} and names {sorted(set(names))}, none of which is on "
                        f"those lines — the prose is stale. Re-point it at where the "
                        f"identifier lives now ({_CITED_FILE} is "
                        f"{len(cited_lines)} lines today).")
                    continue
                graded.append(site)
    if not graded:
        failures.append(
            f"graded ZERO citations across {sorted(corpus)}: the extractor matched "
            "nothing, which is a broken pin, not a clean tree")
    for rel, cited in sorted(set(exempt) - shielded):
        if rel in corpus:
            failures.append(
                f"{rel} is in the graded corpus but no longer cites "
                f"{_CITED_FILE}:{cited}, so the exemption for that pair shields "
                "nothing — either the historical record it covers is back, or the "
                "exemption is now cover for whatever number lands on that file next")
    return len(graded), failures


def test_every_dashboard_citation_in_the_health_prose_lands_where_it_points():
    """#5219 clause 3 widened by #5224 clause 2: every graded `dashboard.py:N(-N)?`
    citation lands on an identifier its own sentence names.

    Eleven sites across the nine files of `_CITATION_BEARING_FILES`, and the count is
    asserted exactly rather than as a floor: a site that silently disappeared (prose
    deleted, path respelled, a re-pointed file dropped from the corpus) is precisely the
    drift this node exists for, so it has to be visible as a count and not just as a
    green run over what is left. A twelfth correct citation is a deliberate edit and
    this message says so. The two exempted records of drift are not in that number: a
    shielded citation is graded by neither this node nor the grader's identifier rule.
    """
    corpus = {rel: (_REPO_ROOT / rel).read_text(encoding="utf-8")
              for rel in _CITATION_BEARING_FILES}
    cited = (_REPO_ROOT / _CITED_FILE).read_text(encoding="utf-8").splitlines()
    graded, failures = _grade_dashboard_citations(corpus, cited)
    assert graded == 11, (
        f"expected 11 graded citations across {_CITATION_BEARING_FILES}, got {graded} — "
        "a citation that vanished from one of these files, or a file that left the "
        "corpus, means this node is no longer seeing it, and a new one is a deliberate "
        "edit that should be counted here")
    assert failures == [], "\n".join(failures)


def test_every_file_5224_repointed_is_in_the_graded_corpus():
    """#5224 clause 2: the six re-pointed files are read by the node above, and the one
    file that cannot be graded is kept out for a stated reason.

    Prose that is correct but unread is how these ten sites stayed dead: the citations
    were accurate on the day #5224 re-pointed them and nothing in the tree was obliged
    to keep looking at them. So membership of the corpus is asserted file by file rather
    than inferred from the count — a count can be held by dropping a file and a site
    together. `architecture/autonomy.md` is asserted ABSENT: its sentences name
    `_TASK_NAME_RE` and `_autonomy`, which the dashboard does not define on the line it
    cites, so the identifier rule grades it RED whatever the number is. Measured at
    582bb0d83: both of its citations fail on that rule even re-pointed to the right
    lines. Putting that doc under a rail that can grade cross-file names is the scope
    call owed on #5224, not a decision this node makes.
    """
    for rel in ("tests/test_dashboard_sections.py",
                "tests/test_mcp_transport.py",
                "scripts/automod/scorecard.py",
                "tests/test_dashboard_cold_render.py",
                "tests/test_mc_summarize_autonomy_gate.py",
                "tests/test_dashboard_yaml_loader.py"):
        assert rel in _CITATION_BEARING_FILES, (
            f"{rel} holds a dashboard line citation that #5224 re-pointed but is not in "
            "the graded corpus, so nothing keeps that number honest")
    assert "architecture/autonomy.md" not in _CITATION_BEARING_FILES, (
        "the architecture doc joined a corpus whose identifier rule cannot grade its "
        "cross-file sentences — that is the owed scope call, not a green fix")


def test_the_stale_citation_exemptions_shield_only_the_two_drift_records():
    """#5224 clause 4: the exemption list is non-empty, holds both drift records, and
    every entry names a citation that is really still in the file it names.

    An exemption is the one place this pin lets a wrong number stand, so it is exactly
    what a later round is tempted to widen. Three things are pinned rather than
    commented: the list is not empty (an emptied list turns the two historical records
    into failures and invites deleting the records to get green), each of the two known
    records is on it with a reason, and no entry has drifted into a shield for nothing —
    a key whose citation has been deleted would otherwise sit there covering whatever
    number lands on that file next.
    """
    import re
    assert _CITATION_EXEMPTIONS, (
        "the exemption list is empty, so the two historical drift records are either "
        "back in the graded corpus or gone from the tree")
    assert {("tests/test_dashboard_yaml_loader.py", 118),
            ("tests/test_dashboard_doc_claims.py", 56)} <= set(_CITATION_EXEMPTIONS), (
        f"the two drift records #5224 exempted are not both listed: "
        f"{sorted(_CITATION_EXEMPTIONS)}")
    assert all(reason.strip() for reason in _CITATION_EXEMPTIONS.values()), (
        "an exemption with no reason is indistinguishable from a suppression")
    for (rel, cited), _reason in sorted(_CITATION_EXEMPTIONS.items()):
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        hits = sorted({int(m.group(1)) for m in re.finditer(_CITATION_RX, text)})
        assert cited in hits, (
            f"{rel} no longer cites {_CITED_FILE}:{cited} — it cites {hits} today, so "
            "this exemption is shielding a citation that has left the tree")


#: Every range this prose has carried and been found wrong: the two #5219 re-pointed,
#: plus the six #5224 did. Held as numbers rather than spelled out because the item's own
#: check is that the spelled form is absent from the whole tree — writing `dashboard.py:`
#: and the digits as one literal would re-file the very defect the node above measures
#: against, and this file would fail it on its own fixture. Same shape as
#: `tests/test_constant_quotes.py`'s two-piece phantom-name assembly, and the same shape
#: `tests/test_dashboard_sections.py` uses for its own dead pair.
_STALE_RANGES = {
    "window_fields": (458, 462),
    "park_exemption": (643, 646),
    "by_source_split": (452, 476),
    "state_read_headers": (177, 178),
    "automod_cache_ttl": (712, 712),
    "gather_worker_thread": (937, 937),
    "mc_task_name_gate": (668, 668),
    "ledger_path_read": (721, 721),
}


def _write_range_back(text: str, which: str, nth: int) -> str:
    """Rewrite the `nth` citation in `text` to the stale range `which`, and nothing else."""
    import re
    dead = _STALE_RANGES[which]
    stale = f"dashboard.py:{_span_text(dead)}"
    seen = {"n": 0}

    def _sub(m):
        seen["n"] += 1
        return stale if seen["n"] == nth else m.group(0)

    out = re.sub(_CITATION_RX, _sub, text)
    assert seen["n"] >= nth, f"the file holds only {seen['n']} citations"
    assert out != text, "writing the stale range back changed nothing"
    assert stale in out, "the stale range did not make it into the doctored text"
    return out


#: The six sites #5224 re-pointed, with the ordinal of the citation to doctor inside
#: that file. `ledger_path_read` is the file's SECOND citation: its first is the exempted
#: #2069 drift record, which survives the doctoring and so keeps the exemption honest.
_REPOINTED_SITES = [
    ("tests/test_dashboard_sections.py", "by_source_split", 1),
    ("tests/test_mcp_transport.py", "state_read_headers", 1),
    ("scripts/automod/scorecard.py", "automod_cache_ttl", 1),
    ("tests/test_dashboard_cold_render.py", "gather_worker_thread", 1),
    ("tests/test_mc_summarize_autonomy_gate.py", "mc_task_name_gate", 1),
    ("tests/test_dashboard_yaml_loader.py", "ledger_path_read", 2),
]


@pytest.mark.parametrize("rel, which, nth", [
    ("app/autonomy.py", "window_fields", 1),
    ("app/autonomy.py", "park_exemption", 2),
    ("tests/test_autonomy_health_stall_api.py", "window_fields", 1),
    ("tests/test_autonomy_health_stall_api.py", "park_exemption", 2),
    *_REPOINTED_SITES,
])
def test_writing_a_stale_range_back_turns_the_pin_red(rel, which, nth):
    """The pin can fail, measured on every range that made these two items.

    A citation check that cannot go red is how this defect survived 213 lines of drift in
    the first place, so each of the ten sites is doctored back to the number its prose
    carried when it was found wrong — the four of #5219 to the ranges at 7e5294d6, the six
    of #5224 to the dead ones at 582bb0d83 — and the grader is asked again. Everything
    else about the prose is untouched, the only difference is the number, so a green here
    would mean the node is grading something other than where the number lands.
    """
    text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
    doctored = _write_range_back(text, which, nth)
    cited = (_REPO_ROOT / _CITED_FILE).read_text(encoding="utf-8").splitlines()
    graded, failures = _grade_dashboard_citations({rel: doctored}, cited)
    dead = _span_text(_STALE_RANGES[which])
    assert any(f"{_CITED_FILE}:{dead}" in f for f in failures), (
        f"restoring the stale {which} range into {rel} left the pin green "
        f"({graded} graded, {failures}) — the check is not looking at where the "
        "citation lands")


def test_the_pin_refuses_to_report_a_tree_it_did_not_grade():
    """#5219 clause 4: zero citations graded is a failure, never a clean report.

    Two ways a citation pin goes silently vacuous, both fabricated here rather than
    trusted to a comment: the extractor matches nothing (so the corpus is empty and the
    only honest answer is 'I graded nothing'), and the extractor finds a citation whose
    sentence names no identifier (so there is nothing to compare the number against).
    The third way — a cited file that is gone — needs no fabrication: reading it raises,
    which fails the node rather than passing it.
    """
    lines = ["first line", "second line"]
    graded, failures = _grade_dashboard_citations({}, lines)
    assert graded == 0, f"an empty corpus graded {graded} citations"
    assert any("ZERO" in f for f in failures), (
        f"an empty corpus returned no failure at all: {failures}")

    # Assembled at runtime: spelled as one literal it would be a citation in THIS file,
    # and the node above would have to grade the fiction the node below is fabricating.
    fabricated = ("the precedent is dashboard.py:" + str(len(lines) - 1)
                  + " and that is all it says")
    graded, failures = _grade_dashboard_citations({"app/autonomy.py": fabricated}, lines)
    assert graded == 0, (
        f"a citation naming no identifier was counted as graded: {graded}")
    assert any("nothing to grade" in f for f in failures), (
        f"a citation naming no identifier produced no failure: {failures}")
    assert any("ZERO" in f for f in failures), (
        "the vacuous-corpus guard has to fire alongside it, or a run that graded "
        f"nothing can still look like one that found a problem: {failures}")
