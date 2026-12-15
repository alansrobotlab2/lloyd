"""Dashboard section aggregation.

Three pieces of judgment are encoded here and all three are easy to get wrong
in a way that looks fine:

* **Overdue is not "next up."** Sorting every scheduled task by `next_run`
  ascending and labelling the head "next up" makes a fleet whose ticker
  is months behind read as a healthy schedule — the most overdue task is
  displayed exactly where the soonest one belongs.
* **`completed` is not open work.** The queue's depth table is dominated
  by lifetime `completed` rows (3,400+ on this box). Summing it into a
  backlog figure buries the handful of items actually waiting.
* **Queue depth is not run outcomes.** A queue row is a slot that gets
  re-used, so its state says nothing about how many runs went wrong. The
  workers section publishes both, named apart (#1092).
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.routers import dashboard as dash


@pytest.fixture(autouse=True)
def _clear_cache():
    """Sections that walk the vault are TTL-cached; the cache is
    module-global and would leak fixtures between tests."""
    dash._cache.clear()
    yield
    dash._cache.clear()


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """Point `Path.home()` at a scratch tree with the two vault dirs."""
    (tmp_path / "obsidian" / "autonomy").mkdir(parents=True)
    (tmp_path / "obsidian" / "backlog").mkdir(parents=True)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    # `board_health` reads the ledger too, and its path is bound at import.
    monkeypatch.setattr("scripts.automod.state.LEDGER_PATH", tmp_path / "ledger.jsonl")
    return tmp_path


def _iso(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def _task(vault, name, **fm):
    """Write one autonomy task file. Only NN-*.md files are tasks.

    `skill_name` and `frequency` default to something runnable because
    `hold_reason` refuses a task that has neither — a task with no skill can
    never dispatch, so without these every fixture would classify as *held*
    and the overdue tests would pass while testing nothing.
    """
    fm = {"skill_name": "demo", "frequency": "daily", **fm}
    body = "\n".join(f"{k}: {v}" for k, v in fm.items())
    path = vault / "obsidian" / "autonomy" / f"{len(list((vault / 'obsidian' / 'autonomy').glob('*.md'))) + 1:02d}-{name}.md"
    path.write_text(f"---\nname: {name}\n{body}\n---\n\nbody\n")
    return path


def _backlog_item(vault, n, name, status, board="lloyd", tags=()):
    path = vault / "obsidian" / "backlog" / f"{n}-{name}.md"
    path.write_text(f"---\nname: {name}\nstatus: {status}\nboard: {board}\ntags: {list(tags)}\n---\n\n# {name}\n")
    return path


# ── Autonomy ───────────────────────────────────────────────────────────


def test_overdue_tasks_are_not_reported_as_upcoming(vault):
    """The regression this split exists for: a task whose next_run passed
    months ago must not head the "next up" list."""
    _task(vault, "stale", status="up_next", frequency="daily", next_run=_iso(days=-70))
    _task(vault, "soon", status="up_next", frequency="daily", next_run=_iso(hours=8))

    out = dash._autonomy()
    assert [t["name"] for t in out["overdue"]] == ["stale"]
    assert [t["name"] for t in out["upcoming"]] == ["soon"]
    assert out["overdue_count"] == 1


def test_overdue_is_worst_first_and_upcoming_is_soonest_first(vault):
    _task(vault, "late-a", status="up_next", next_run=_iso(days=-2))
    _task(vault, "late-b", status="up_next", next_run=_iso(days=-30))
    _task(vault, "next-a", status="up_next", next_run=_iso(hours=20))
    _task(vault, "next-b", status="up_next", next_run=_iso(hours=2))

    out = dash._autonomy()
    assert [t["name"] for t in out["overdue"]] == ["late-b", "late-a"]
    assert [t["name"] for t in out["upcoming"]] == ["next-b", "next-a"]


def test_failed_tasks_are_separated_from_the_schedule(vault):
    """A failed task is not waiting to run; it needs attention."""
    _task(vault, "broken", status="failed", next_run=_iso(days=-1), last_run=_iso(days=-1))
    _task(vault, "fine", status="up_next", next_run=_iso(hours=5))

    out = dash._autonomy()
    assert [t["name"] for t in out["failing"]] == ["broken"]
    assert [t["name"] for t in out["overdue"]] == []
    assert [t["name"] for t in out["upcoming"]] == ["fine"]
    assert out["by_status"] == {"failed": 1, "up_next": 1}


def test_non_task_files_are_ignored(vault):
    """_config.md, reports and notes live in the same directory."""
    _task(vault, "real", status="up_next", next_run=_iso(hours=1))
    (vault / "obsidian" / "autonomy" / "_config.md").write_text("---\nfoo: 1\n---\n")
    (vault / "obsidian" / "autonomy" / "report-2026.md").write_text("---\nstatus: failed\n---\n")

    out = dash._autonomy()
    assert out["total"] == 1
    assert out["by_status"] == {"up_next": 1}


def test_a_task_with_no_next_run_is_neither_overdue_nor_upcoming(vault):
    _task(vault, "unscheduled", status="paused")
    out = dash._autonomy()
    assert out["total"] == 1
    assert out["overdue"] == [] and out["upcoming"] == []


def test_missing_autonomy_directory_is_empty_not_an_error(vault, monkeypatch):
    # A missing directory is an empty fleet, not a different shape. The
    # page reads `overdue`, `held` and `classifier` unguarded; on 2026-09-10
    # the vault was gone and a four-key early return here was the
    # `Cannot read properties of undefined` that blanked Mission Control
    # on its landing tab.
    _task(vault, "present", status="paused")
    populated = dash._autonomy()
    dash._cache.clear()
    shutil.rmtree(vault / "obsidian" / "autonomy")
    out = dash._autonomy()
    assert out["total"] == 0
    assert out["by_status"] == {}
    assert set(out) == set(populated)
    assert out["overdue"] == [] and out["held"] == [] and out["upcoming"] == []
    assert out["overdue_count"] == 0 and out["held_count"] == 0


# ── Held is not overdue ────────────────────────────────────────────────
#
# The second half of the "overdue is not next up" lesson. A task can be
# past its next_run for a wholly deliberate reason — a park its own file declares,
# outside its preferred_hours, waiting on an upstream task — and calling that overdue
# keeps the counter permanently lit, which buries the one task that really
# did miss. On 2026-09-06 the panel showed six overdue while the scheduler
# considered none of them late.


def test_a_declared_paused_task_is_held_not_overdue(vault):
    """A hand-stopped job three days dark is held — because its file says so.

    Narrowed by #3016, in the second file that carried this conflation (the first is
    `tests/test_dashboard_overdue_held.py`). A bare `status: paused` three days past
    `next_run` is no longer exempt on the status alone: `parked:` is what records a stop
    as a decision, and the exemption now reads it through `autonomy.parked_declaration`
    — the accessor `workers/fleet_watchdog.py:653` already suppresses its stall alert
    on. A held task is still not a missed task, which is the lesson this section header
    records from 2026-09-06; what changed is that holding now has to be stated somewhere
    a machine can read, instead of inferred from a status that chain-filed hand-downs
    arrive in too.
    """
    _task(vault, "paused-job", status="paused", next_run=_iso(days=-3),
          parked="stopped by hand for the GPU move; the gap is the plan.")
    out = dash._autonomy()
    assert out["overdue"] == [] and out["overdue_count"] == 0
    assert [t["name"] for t in out["held"]] == ["paused-job"]
    assert out["held"][0]["blocked"] == "paused"


def test_a_nightly_task_outside_its_window_is_held(vault, monkeypatch):
    """A daily job pinned to 03:00 is past due for most of every day."""
    from app import autonomy

    monkeypatch.setattr(autonomy, "_local_hour", lambda: 14)
    _task(vault, "nightly", status="up_next", next_run=_iso(hours=-9),
          preferred_hours="[3]")

    out = dash._autonomy()
    assert out["overdue_count"] == 0
    assert out["held"][0]["blocked"] == "outside hours 03"

    monkeypatch.setattr(autonomy, "_local_hour", lambda: 3)
    dash._cache.clear()
    out = dash._autonomy()
    assert [t["name"] for t in out["overdue"]] == ["nightly"]
    assert out["held"] == []


def test_a_task_waiting_on_a_dependency_is_held(vault):
    _task(vault, "upstream", status="up_next", next_run=_iso(hours=4))
    _task(vault, "downstream", status="up_next", next_run=_iso(hours=-2),
          depends_on=1, last_run=_iso(days=-1))
    # `_task` numbers files in creation order, so upstream is id-less in the
    # frontmatter; give it the id the dependency names.
    up = sorted((vault / "obsidian" / "autonomy").glob("*.md"))[0]
    up.write_text(up.read_text().replace("name: upstream", "name: upstream\nid: 1"))

    out = dash._autonomy()
    assert out["overdue_count"] == 0
    assert out["held"][0]["blocked"] == "waiting on #1"


def test_a_task_with_no_skill_can_never_run_and_says_so(vault):
    """`_is_task_due` warns once and skips forever; the board is where
    that silence should end."""
    _task(vault, "orphan", status="up_next", next_run=_iso(days=-5), skill_name="")
    out = dash._autonomy()
    # #1519 clause 1 moved this row, and only this row, out of `held`. Five
    # days past a `daily` cadence is five of the task's own periods, and the
    # clause is that a hold which has outlived its period is a miss that keeps
    # its reason — so the bucket changed and the assertion about the reason did
    # not. `held[0]` here was pinning the pre-#1519 rule that a hold of any
    # length is normal, which is the behaviour #1519's acceptance says is wrong.
    assert out["overdue"][0]["blocked"] == "no skill"
    assert out["held"] == []


def test_an_unheld_past_due_task_is_still_overdue(vault):
    """The classification must not swallow real misses."""
    _task(vault, "genuinely-late", status="up_next", next_run=_iso(days=-2))
    out = dash._autonomy()
    assert [t["name"] for t in out["overdue"]] == ["genuinely-late"]
    assert out["held"] == []
    assert out["overdue"][0]["blocked"] is None


def test_the_classifier_names_itself(vault):
    """A downgrade that looks like success is the failure mode here: with
    no classifier every held task reappears as overdue, and the panel has
    to say so rather than quietly mis-colouring six rows."""
    _task(vault, "paused-job", status="paused", next_run=_iso(days=-3))
    assert dash._autonomy()["classifier"] == "autonomy"


def test_hold_windows_collapse_runs_but_keep_gaps():
    from app import autonomy

    assert autonomy._hour_windows([23, 0, 1, 2, 3, 4]) == "00-04,23"
    assert autonomy._hour_windows([6]) == "06"
    assert autonomy._hour_windows([1, 5, 6, 7, 20]) == "01,05-07,20"
    assert autonomy._hour_windows([]) == ""


# ── Front matter ───────────────────────────────────────────────────────


def test_long_front_matter_is_not_truncated(vault):
    """A byte-capped prefix scan dropped five backlog items, and the bias
    was causal rather than random: an item grows its `activity_log` by
    being worked on, so the ones that vanished were the `in_progress`
    ones. A board that hides whatever is most active is worse than none."""
    log = "\n".join(f"  - '2026-09-06 entry {i} " + "x" * 120 + "'" for i in range(80))
    path = vault / "obsidian" / "backlog" / "363-busy.md"
    path.write_text(
        f"---\nname: busy\nboard: lloyd\nstatus: in_progress\n"
        f"activity_log:\n{log}\n---\n\n# busy\n")
    assert len(path.read_text()) > 10000

    out = dash._backlog()
    assert out["total"] == 1
    assert out["by_status"] == {"in_progress": 1}


def test_a_horizontal_rule_in_the_body_does_not_close_the_block(vault):
    """`split("---")` also fires on prose. The closing delimiter is a
    line of its own, and only that."""
    path = vault / "obsidian" / "backlog" / "1-ruled.md"
    path.write_text("---\nname: ruled\nstatus: up_next\nboard: lloyd\n"
                    "note: 'see A---B for context'\n---\n\n# ruled\n\n---\n\ntext\n")
    out = dash._backlog()
    assert out["by_status"] == {"up_next": 1}


def test_front_matter_with_no_closing_delimiter_is_not_front_matter(vault):
    path = vault / "obsidian" / "backlog" / "2-broken.md"
    path.write_text("---\nname: broken\nstatus: up_next\n" + "filler: x\n" * 200)
    assert dash._backlog()["total"] == 0


def test_a_yaml_list_is_not_front_matter(vault):
    """A block that parses to a list would blow up on the caller's .get."""
    path = vault / "obsidian" / "backlog" / "3-listy.md"
    path.write_text("---\n- one\n- two\n---\n\n# listy\n")
    assert dash._backlog()["total"] == 0


# ── Backlog ────────────────────────────────────────────────────────────


def test_open_count_excludes_closed_statuses(vault):
    for i, status in enumerate(["done", "done", "closed", "up_next", "draft", "review"]):
        _backlog_item(vault, 100 + i, f"t{i}", status)

    out = dash._backlog()
    assert out["total"] == 6
    # done x2 + closed x1 are off the board.
    assert out["open_total"] == 3
    assert out["by_status"]["done"] == 2


def test_boards_are_ranked_by_open_work(vault):
    _backlog_item(vault, 1, "a", "up_next", board="lloyd")
    _backlog_item(vault, 2, "b", "up_next", board="lloyd")
    _backlog_item(vault, 3, "c", "up_next", board="alfie")
    _backlog_item(vault, 4, "d", "done", board="alfie")

    out = dash._backlog()
    assert [b["board"] for b in out["by_board"]] == ["lloyd", "alfie"]
    assert out["by_board"][0] == {"board": "lloyd", "open": 2, "total": 2}
    # A board whose items are all done still appears, with open 0.
    assert out["by_board"][1] == {"board": "alfie", "open": 1, "total": 2}


def test_recently_touched_lists_only_open_items(vault):
    _backlog_item(vault, 1, "shipped", "done")
    _backlog_item(vault, 2, "active", "up_next")

    out = dash._backlog()
    assert [t["name"] for t in out["recent_open"]] == ["active"]


# ── Caching ────────────────────────────────────────────────────────────


def test_missing_backlog_directory_has_the_full_shape(vault):
    # Same rule as the autonomy section: the early return dropped
    # `recent_open`, which the panel maps over without a guard.
    _backlog_item(vault, 1, "a", "up_next")
    populated = dash._backlog()
    dash._cache.clear()
    shutil.rmtree(vault / "obsidian" / "backlog")
    out = dash._backlog()
    assert out["total"] == 0 and out["open_total"] == 0
    assert set(out) == set(populated)
    assert out["by_board"] == [] and out["recent_open"] == []


def test_vault_scans_are_cached_between_polls(vault):
    """331 markdown files must not be re-read every 2 seconds."""
    _backlog_item(vault, 1, "a", "up_next")
    first = dash._backlog()
    assert first["total"] == 1

    _backlog_item(vault, 2, "b", "up_next")
    assert dash._backlog()["total"] == 1, "second poll should hit the cache"

    dash._cache.clear()
    assert dash._backlog()["total"] == 2


# ── Workers ────────────────────────────────────────────────────────────


def test_open_states_exclude_completed():
    """`completed` is the dominant depth key; counting it as open work
    would report thousands of items waiting."""
    assert "completed" not in dash._OPEN_STATES
    assert "queued" in dash._OPEN_STATES and "running" in dash._OPEN_STATES


# ── Workers: run outcomes vs queue depth (#1092) ─────────────────────────
#
# Two tables answer two questions and the panel published only the first under
# the word "failed". A `queue` row is a slot that gets re-used:
# `WorkQueue.mark_failed` puts it back on `queued` (or `poisoned` once attempts
# run out) and no code path writes `state='failed'` at all, so the queue-state
# failure count of a source whose every run failed stays 0 forever. Measured
# live 2026-09-18T10:40Z: 13 configured sources each reporting `failed: 0` while
# `run_rollup_by_source` counted 90 failed runs over an exact 48 h window (98
# from the wider `date('now','-2 day')`); the one queue row behind the published
# `failed: 1` was a 2026-09-09 `domain-research` item belonging to no configured
# source. Run *outcomes* live in `runs`.
#
# Every fixture below is a real `WorkQueue` on a scratch database, because each
# figure under test is the output of a real `GROUP BY` over a real lifecycle —
# a mocked queue would pin the mock and leave the SQL unpinned.

@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A real WorkQueue on a scratch db, wired where the section reads it."""
    from workers.queue import WorkQueue

    q = WorkQueue(tmp_path / "workers.db")
    monkeypatch.setattr("workers.queue.get_queue", lambda db_path=None: q)
    monkeypatch.setattr(
        "app.config.CONFIG",
        {"workers": {"enabled": True, "sources": {"autocode": {"enabled": True}}}},
    )
    return q


def _run(q, source, status, *, hours_ago=1.0, duration=60.0):
    """One `runs` row at a stated age, written the way the pool writes it."""
    from workers.queue import new_run_id

    at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    q.record_run(new_run_id(source), None, source, status, at, at, duration,
                 summary="boom" if status == "failed" else "")


def _clear_backoff(q, item_id):
    """Skip the 30 s retry backoff `mark_failed` parks an item in.

    Production waits; a test that waited three times would take 90 seconds to
    prove nothing about the counter.
    """
    with q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=NULL WHERE id=?", (item_id,))
        conn.commit()


def _retry_then_recover(q, source, failures):
    """Drive `failures` failed attempts through the real queue lifecycle.

    Each pass claims the item and fails it, which requeues it (`attempts` stays
    under `max_attempts`, so nothing is poisoned); the last pass claims, runs
    and completes it. The queue row therefore ends `completed` with no `failed`
    row anywhere, while `runs` holds `failures` failed outcomes — exactly the
    state the old counter could not see.

    The ceiling is stated on the queue, not only at the `mark_failed` call:
    #765 made `WorkQueue` own it, so a scenario needing `failures + 1` claims
    has to raise the number the claim itself enforces. This is what
    `start_pool(..., max_attempts=…)` does in production.
    """
    q.set_max_attempts(failures + 1)
    q.enqueue(source, "prompt")
    for _ in range(failures):
        item = q.claim_next("w1")
        assert item is not None and item.source == source, "fixture lost the claim race"
        _run(q, source, "failed")
        assert q.mark_failed(item.id, "boom", max_attempts=failures + 1) == "queued"
        _clear_backoff(q, item.id)
    item = q.claim_next("w1")
    assert item is not None, "requeued item never became claimable"
    q.mark_running(item.id)
    _run(q, source, "success")
    q.mark_completed(item.id)


def test_recovered_retries_report_run_failures_beside_zero_queue_failures(queue):
    """Three failed runs whose queue item was requeued and later completed
    report 3 run failures while that source's queue-state count is 0 — as two
    distinct fields, because they are two distinct tables."""
    _retry_then_recover(queue, "autocode", 3)

    out = dash._workers()
    (row,) = [s for s in out["sources"] if s["name"] == "autocode"]
    assert row["run_failed"] == 3, "three failed runs must be visible as outcomes"
    assert row["run_total"] == 4, "three failures plus the run that recovered"
    assert row["queue_failed"] == 0, "the item recovered, so no queue row is left failed"
    assert out["depth_by_source"]["autocode"] == {"completed": 1}, (
        "the queue table holds one completed row for that source — no `failed` key"
    )
    assert out["run_outcomes"]["failed"] == 3


def test_run_failure_total_is_window_bounded_and_names_its_window(queue):
    """The workers section carries a run-level failure total bounded by
    `runs.completed_at`, and states the window length, so a failure-prevalence
    denominator is computable from one fetch."""
    _retry_then_recover(queue, "autocode", 2)
    for _ in range(5):
        _run(queue, "autocode", "failed", hours_ago=48 * 7)  # a week old

    out = dash._workers()["run_outcomes"]
    assert out["failed"] == 2, "runs completed before the window are not counted"
    assert out["total"] == 3, "2 failures in window + the run that recovered"
    assert out["skipped"] == 0
    assert out["window_hours"] == dash._RUN_OUTCOME_WINDOW_HOURS == 48
    assert out["fail_rate"] == pytest.approx(2 / 3)
    assert out["sources_failing"] == 1, "one source is failing, not the whole fleet"

    started = datetime.fromisoformat(out["window_start"])
    age_h = (datetime.now(timezone.utc) - started).total_seconds() / 3600.0
    assert 47.9 < age_h < 48.1, "window_start must be the bound the query used"


def test_run_outcomes_cover_sources_the_config_does_not_name(queue):
    """Counts are keyed by `runs.source`, not by configured source name: a
    retired source that failed inside the window has no `sources` row and must
    still be in the totals — the fossil queue row the old payload reported as
    `failed: 1` was exactly such a source."""
    _run(queue, "domain-research", "failed")

    out = dash._workers()
    assert "domain-research" not in [s["name"] for s in out["sources"]]
    assert out["run_outcomes"]["by_source"]["domain-research"]["failed"] == 1
    assert out["run_outcomes"]["failed"] == 1
    assert out["run_outcomes"]["sources_failing"] == 1


def test_the_run_outcome_block_carries_the_two_matrix_causes(queue):
    """#1857's other reader: `_run_outcomes` builds `by_source` from each source's
    rollup dict and embeds it verbatim (`dashboard.py:515` builds it,
    `dashboard.py:539` puts `by_source` in the payload), so the split keys arrive
    here as well — this is the second process boundary the change crosses, the
    2 s `GET /api/dashboard` poll rather than `/api/workers/health`.

    The section itself sums only `total`/`ok`/`failed`/`skipped`, so what this
    pins is the pass-through: a future field filter, or a re-keyed dict
    comprehension in that section, dropping `deadline_cut` and `matrix_shrunk`
    before anything is rendering them.
    """
    from workers.queue import new_run_id

    at = datetime.now(timezone.utc).isoformat()
    for blob in ('{"deadline_stopped": true, "matrix_dropped_tasks": ["bench_017"]}',
                 '{"deadline_stopped": false, "matrix_dropped_tasks": ["bench_017"]}',
                 '{"deadline_stopped": false, "matrix_dropped_tasks": []}'):
        queue.record_run(new_run_id("autoresearch"), None, "autoresearch", "success",
                         at, at, 1500.0, response_json=blob)

    row = dash._workers()["run_outcomes"]["by_source"]["autoresearch"]
    assert (row["total"], row["deadline_cut"], row["matrix_shrunk"],
            row["unfinished_matrix"]) == (3, 1, 1, 2), \
        f"the round carrying both keys is a deadline cut alone, so the two " \
        f"causes stay disjoint in this payload too (read {row})"


def test_no_per_source_field_named_failed_comes_from_queue_state(queue):
    """A queue row parked in `state='failed'` — the fossil shape the live
    payload carried — is still reported, under a queue-labelled name, and
    `by_state` keeps counting queue rows rather than run outcomes."""
    _retry_then_recover(queue, "autocode", 3)
    with queue._connect() as conn:
        conn.execute("UPDATE queue SET state='failed' WHERE source='autocode'")
        conn.commit()

    out = dash._workers()
    (row,) = [s for s in out["sources"] if s["name"] == "autocode"]
    assert "failed" not in row, "no per-source field named `failed` survives"
    assert row["queue_failed"] == 1, "the parked row still shows, as depth"
    assert row["run_failed"] == 3, "and the outcomes are not hidden by it"
    assert out["by_state"].get("failed") == 1, "by_state is queue depth, unchanged"
    assert out["run_outcomes"]["failed"] == 3, "outcomes are the other figure"
    assert [s["name"] for s in out["sources"] if "failed" in s] == []


@pytest.mark.asyncio
async def test_the_endpoint_serialises_run_failures_apart_from_queue_depth(vault, queue):
    """The HTTP seam: what a browser actually receives from
    `GET /api/dashboard` after JSON round-tripping.

    Asserted on the decoded response body rather than on the dict, because the
    contract is about the payload — a field dropped by the serialiser, or a
    per-source `failed` that survives under the new name, is invisible to a test
    that stops at `_workers()`.
    """
    _retry_then_recover(queue, "autocode", 4)

    payload = json.loads((await dash.get_dashboard()).body.decode("utf-8"))
    workers = payload["workers"]
    (row,) = [s for s in workers["sources"] if s["name"] == "autocode"]
    assert row["run_failed"] == 4
    assert row["queue_failed"] == 0
    assert workers["run_outcomes"]["failed"] == 4
    assert workers["run_outcomes"]["total"] == 5
    assert workers["run_outcomes"]["window_hours"] == 48
    assert workers["by_state"].get("completed") == 1, (
        "the queue view is still there, still counting queue rows"
    )
    assert [s for s in workers["sources"] if "failed" in s] == [], (
        "no per-source key survives the round-trip under the bare name `failed`"
    )
    assert "run_failed" in row and "queue_failed" in row


def test_the_router_reaches_run_outcomes_only_through_workqueue():
    """The dashboard must not become a second reader of `workers.db` with SQL
    of its own — one aggregation shared with `/api/workers/health` is what keeps
    the two views from meaning different things by `failed`."""
    src = (Path(__file__).resolve().parents[1] / "app" / "routers" / "dashboard.py").read_text()
    lines = src.count("\n")
    assert lines > 500, f"positive control: read the wrong file, only {lines} lines"
    assert "run_rollup_by_source" in src, "must call through WorkQueue"
    assert "SELECT " not in src.upper(), "no SQL of its own in the router"
    assert "sqlite3" not in src, "no direct sqlite connection in the router"
    assert "execute(" not in src, "no query executed from the router"


# ── Agent panel ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_primary_state_names_sessions_by_title(monkeypatch):
    """The panel renders titles, but the snapshot they decorate must stay
    pure in-memory queue state — it is also the automod promoter's idle
    gate, and a disk read there would put the filesystem in front of a
    restart decision."""
    from app import session_titles

    monkeypatch.setattr(
        dash.sessions_io, "active_sessions_snapshot",
        lambda: [{
            "session_id": "20260906_214751_iv1620",
            "running": True, "turn_id": "t1", "source": "user",
            "started_at": None, "enqueued_at": None, "preempted": False,
            "activity": {"kind": "tool", "label": "Bash",
                         "detail": "pytest -q", "at": "now"},
            "pending_user": 0, "pending_ambient": 0,
        }],
    )
    monkeypatch.setattr(
        session_titles, "titles_for",
        lambda ids: {i: "Setting up TTS with cloned voice" for i in ids},
    )

    state = await dash._primary_state()
    (session,) = state["sessions"]
    assert session["title"] == "Setting up TTS with cloned voice"
    assert session["activity"]["label"] == "Bash"


@pytest.mark.asyncio
async def test_primary_state_without_active_sessions_reads_no_titles(monkeypatch):
    """No running turns means no disk touched — this endpoint is polled
    every 2 seconds all day."""
    from app import session_titles

    monkeypatch.setattr(dash.sessions_io, "active_sessions_snapshot", lambda: [])

    def _never(ids):
        raise AssertionError("titles_for called with no active sessions")

    monkeypatch.setattr(session_titles, "titles_for", _never)
    assert (await dash._primary_state())["sessions"] == []


# ── Degradation ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failing_section_becomes_an_error_payload_not_an_exception():
    """One broken panel must not blank the page — the dashboard is most
    useful exactly when something is broken."""
    async def _boom():
        raise RuntimeError("supervisord is wedged")

    name, value = await dash._gather("services", _boom())
    assert name == "services"
    assert value == {"error": "RuntimeError: supervisord is wedged"}


# ── Recent chats ───────────────────────────────────────────────────────


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """Point SESSIONS_DIR at a scratch tree."""
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr("app.paths.SESSIONS_DIR", d)
    return d


def _session(sessions, session_id, last_active, *, mtime=None, **extra):
    """Write one session file, stamping `last_active` in the shape production writes.

    That shape is local wall clock WITH its UTC offset: `app.sessions_io.
    session_now_iso()` emits `2026-09-24T09:15:02.123456-07:00` since #1154, and
    `tests/test_session_platform_checks.py::test_no_session_body_writer_stamps_a_naive_now`
    keeps every writer to it. What this line used to say — naive local, "as on disk" —
    has not been the shape on disk since 2026-09-24, so the whole file was exercising the
    reader against a writer that no longer exists, and it went green until the autumn
    repeated hour made reading a naive stamp back as local wrong by an hour (#3665).
    `.astimezone()` on a naive `last_active` attaches this host's offset without moving
    the wall clock, which is exactly what `session_now_iso()` does to `datetime.now()`.
    """
    import json
    import os

    data = {
        "session_id": session_id,
        "last_active": last_active.astimezone().isoformat(),
        "preview": "hello",
        "message_count": 2,
        "platform": "mission-control",
        "messages": [],
        **extra,
    }
    path = sessions / f"{session_id}.json"
    path.write_text(json.dumps(data))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _local(**delta):
    return datetime.now() + timedelta(**delta)


@pytest.fixture
def no_live_turns(monkeypatch):
    """For the tests that are about the disk scan, not the run queue."""
    monkeypatch.setattr(dash.sessions_io, "active_sessions_snapshot", lambda: [])


def test_recent_chats_are_ordered_by_last_active_not_mtime(sessions, no_live_turns):
    """A background writer — the titler, post-session capture, TodoWrite —
    touches a session file long after the talking stopped. Under an mtime
    sort each of those silently promotes an old chat to the top."""
    import time

    now = time.time()
    _session(sessions, "old_but_touched", _local(hours=-9), mtime=now)
    _session(sessions, "actually_recent", _local(minutes=-5), mtime=now - 3600)

    out = dash._recent_sessions()
    assert [s["session_id"] for s in out["sessions"]] == [
        "actually_recent",
        "old_but_touched",
    ]


def test_recent_chats_exclude_sessions_with_a_live_turn(sessions, monkeypatch):
    """A running or queued chat is already on the panel beside this one.
    Rendering it in both costs the operator what this half is for."""
    _session(sessions, "live", _local(minutes=-1))
    _session(sessions, "finished", _local(minutes=-2))
    monkeypatch.setattr(
        dash.sessions_io, "active_sessions_snapshot",
        lambda: [{"session_id": "live", "running": True}],
    )

    out = dash._recent_sessions()
    assert [s["session_id"] for s in out["sessions"]] == ["finished"]


def test_a_chat_that_starts_a_turn_leaves_the_panel_immediately(
    sessions, monkeypatch
):
    """The scan is cached for 10s; the live filter must not be, or a chat
    that just started reads as finished until the cache expires."""
    _session(sessions, "a", _local(minutes=-1))
    _session(sessions, "b", _local(minutes=-2))
    live: list[dict] = []
    monkeypatch.setattr(
        dash.sessions_io, "active_sessions_snapshot", lambda: list(live)
    )

    assert [s["session_id"] for s in dash._recent_sessions()["sessions"]] == ["a", "b"]
    live.append({"session_id": "a", "running": True})
    assert [s["session_id"] for s in dash._recent_sessions()["sessions"]] == ["b"]


def test_a_chat_that_starts_a_turn_leaves_the_panel_within_the_poll(
    sessions, monkeypatch
):
    """The scan is cached for 10s; the live filter must not be. Otherwise a
    chat that just started reads as finished until the cache expires."""
    _session(sessions, "a", _local(minutes=-1))
    _session(sessions, "b", _local(minutes=-2))
    live: list[dict] = []
    monkeypatch.setattr(
        dash.sessions_io, "active_sessions_snapshot", lambda: list(live)
    )

    assert [s["session_id"] for s in dash._recent_sessions()["sessions"]] == ["a", "b"]
    live.append({"session_id": "a", "running": True})
    assert [s["session_id"] for s in dash._recent_sessions()["sessions"]] == ["b"]


def test_scheduled_tasks_are_not_chats(sessions, no_live_turns):
    """Autonomy runs have their own panel."""
    _session(sessions, "task", _local(minutes=-1), platform="autonomy")
    _session(sessions, "chat", _local(minutes=-2))

    out = dash._recent_sessions()
    assert [s["session_id"] for s in out["sessions"]] == ["chat"]


def test_last_active_is_serialised_as_explicit_utc(sessions, no_live_turns):
    """A `last_active` stamped with a local offset must reach the browser as
    explicit UTC. Handing the offset form straight to `new Date()` is a parse the
    JavaScript engine may refuse outright, and shifting every row by the box's
    offset is the failure this node was written against — so the panel converts to
    `Z` whichever shape is on disk. Both assertions are the ones this node has
    always made; only the docstring moved, because #3665 put the offset-bearing
    shape it described into the fixture that feeds it."""
    _session(sessions, "chat", _local(minutes=-1))

    stamp = dash._recent_sessions()["sessions"][0]["last_active"]
    assert stamp.endswith("Z")
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds() - 60) < 5


def test_only_two_chats_are_shown(sessions, no_live_turns):
    for i in range(5):
        _session(sessions, f"s{i}", _local(minutes=-i - 1))
    assert len(dash._recent_sessions()["sessions"]) == 2


def test_background_runs_do_not_starve_the_panel(sessions, no_live_turns,
                                                 monkeypatch):
    """The scan used to keep the newest 24 files by mtime and only then drop
    non-user rows. On 2026-09-10, before autonomy runs were recorded at all,
    22 of the newest 24 files were already background; recording adds ~170 a
    day more against ~14 chats, and the panel renders empty.

    Background ids have four underscore-separated parts, so they are skipped
    by NAME without being opened. That is what keeps the walk bounded: it now
    stops at `_RECENT_KEPT` user rows or `sessions_io.SESSION_SCAN_CEILING`
    files opened, neither of which is the fleet's throughput.
    """
    import time
    now = time.time()
    # 30 background runs, all newer than every chat.
    for i in range(30):
        _session(sessions, f"20260910_1200{i:02d}_autocode_ab{i:02d}",
                 _local(minutes=-1), mtime=now, platform="worker",
                 source="autocode")
    for i in range(8):
        _session(sessions, f"20260910_11000{i}_c{i}f2a1",
                 _local(minutes=-10 - i), mtime=now - 3600 - i)

    rows = dash._scan_recent_sessions()
    assert len(rows) == 8, [r["session_id"] for r in rows]
    assert all(r["platform"] == "mission-control" for r in rows)


def test_a_background_platform_is_dropped_even_with_a_chat_shaped_name(
        sessions, no_live_turns):
    """The filename is a fast path, never the authority. A session named like
    a chat but carrying a background `platform` is still not a chat — that is
    what makes it safe for a future producer to name its sessions differently
    without silently leaking them into the history."""
    _session(sessions, "20260910_110000_abc123", _local(minutes=-1),
             platform="autonomy")
    _session(sessions, "20260910_110001_def456", _local(minutes=-2))
    rows = dash._scan_recent_sessions()
    assert [r["session_id"] for r in rows] == ["20260910_110001_def456"]




def test_a_dependency_hidden_by_broken_front_matter_is_still_a_hold(vault):
    """#870, the third caller: the landing strip resolves `depends_on` with the
    scheduler's parser, not its own.

    `_autonomy` used to hand `hold_reason` an `all_fm` list it built with the
    dashboard's own `_frontmatter`, which returns `{}` when YAML cannot parse the
    block. The scheduler's `_parse_task_file` repairs that same file and
    regex-extracts `id` / `status` / `last_run` out of it — the graduated recovery
    that stopped 34 of 40 tasks going dormant on 2026-05-28. So one broken line in
    an upstream's front matter removed the upstream from the list the strip
    resolved against, an unresolvable `depends_on` counts as met, and the landing
    strip showed the dependent as ready in the same second the scheduler held it.
    The rows are still built from the dashboard's own parse — only the resolution
    input is shared — which is why the unreadable upstream is not a row here.

    Placed at the end of the file deliberately: inserted mid-file it shifted the
    pre-existing duplicated chats section below it, and the gate's pyflakes delta
    matches findings by text including the line number, so eight untouched
    `redefinition of unused ... from line NNN` messages counted as new.
    """
    up = _task(vault, "upstream", status="up_next", last_run=_iso(days=-2),
               description="a note that: broke the yaml")
    up.write_text(up.read_text().replace("name: upstream", "name: upstream\nid: 1"))
    _task(vault, "downstream", status="up_next", next_run=_iso(hours=-2),
          depends_on=1, last_run=_iso(days=-1))

    held = {t["name"]: t["blocked"] for t in dash._autonomy()["held"]}
    assert held.get("downstream") == "waiting on #1", (
        f"the strip resolved #2 against a list that had lost its upstream: {held}")
    assert "upstream" not in held, (
        "the dashboard's own parse cannot read this file, so it must not appear "
        "as a row — the verdict has to come from the shared resolution set")


# ── Backlog health ─────────────────────────────────────────────────────


def test_the_backlog_section_carries_board_health_beside_the_raw_counts(vault):
    _backlog_item(vault, 1, "a", "draft")
    _backlog_item(vault, 2, "b", "up_next")
    _backlog_item(vault, 3, "c", "done")
    out = dash._backlog()
    assert out["by_status"] == {"draft": 1, "up_next": 1, "done": 1}
    h = out["health"]
    assert h["draft"]["pool"] == 1 and h["draft"]["total"] == 1
    assert h["up_next"]["total"] == 1 and h["up_next"]["ready"] == 0
    assert h["closed_needs_human"] == 0, "nothing here was landed, so nothing is owed"


def test_a_closed_owed_check_survives_only_in_closed_needs_human(vault):
    """#1210 clause 4. Closing a landed `met` item takes it out of every
    open-side figure `_backlog()` builds — `open_total`, `by_status`'s open
    rows, `boards[*].open`, `recent_open`, `umbrellas`, `grouped` — so the
    number a person's owed checks are counted by has to be a payload field, not
    a key the section happens not to read. This asserts the whole set: the item
    is in `closed_needs_human` and in NO other field of the real payload."""
    _backlog_item(vault, 1, "open-draft", "draft")
    _backlog_item(vault, 2, "landed-and-owed", "done", tags=("backlog", "needs-human"))

    out = dash._backlog()
    h = out["health"]
    assert h is not None, "the health sub-object is what the surviving count rides"
    assert h["closed_needs_human"] == 1

    # Every other figure in the section treats a closed item as finished work.
    assert out["open_total"] == 1
    assert out["by_status"] == {"draft": 1, "done": 1}
    assert out["by_board"] == [{"board": "lloyd", "open": 1, "total": 2}], \
        "the closed item adds to total but not to open"
    assert [r["name"] for r in out["recent_open"]] == ["open-draft"], \
        "the closed item is not in the recent-open list"
    assert out["umbrellas"] == 0 and out["grouped"] == 0
    assert "done" not in h, "board_health keeps no closed-side bucket but this one"


def test_board_decisions_reach_the_backlog_payload_and_the_steward_block(vault):
    """#904 clause 5: the decision figures ride `board_health`, so the
    dashboard's existing backlog payload and the steward's `<board_health>`
    block both carry them — no new job, no new route, the same 60 s TTL."""
    import time
    from workers.sources import board_steward as BS

    _backlog_item(vault, 1, "a", "up_next")
    now = time.time()
    (vault / "ledger.jsonl").write_text(json.dumps(
        {"event": "backlog_triage", "item_id": 1, "verdict": "confirmed", "held": False,
         "closed": False, "ts": now - 3600}) + "\n")
    h = dash._backlog()["health"]
    d = h["decisions"]
    assert d["promotions"]["count"] == 1 and d["promotions"]["by_decider"] == {"triage": 1}
    assert d["promotions"]["outcome"] == {"verdict": "insufficient", "promotions": 1, "min": 5}
    assert len(d["per_day"]) == 8 and "entries" not in d, "the summary, not the listing"

    lines = BS._health_lines(h)
    assert "board decisions 7d: 1 promotions into the pool (triage 1)" in lines
    assert "outcome insufficient (1 < 5)" in lines

    # Same cache, same interval: the figures did not buy themselves a new poll.
    assert dash._SCORECARD_TTL_S == 60.0
    from app.routers.dashboard import router
    assert not [r for r in router.routes if "decision" in getattr(r, "path", "")]


def test_a_failing_decision_join_costs_its_key_only(vault, monkeypatch):
    from scripts.automod import board_decisions as BD
    from workers.sources import board_steward as BS

    def boom(*a, **k):
        raise RuntimeError("join broke")
    monkeypatch.setattr(BD, "board_decisions", boom)
    _backlog_item(vault, 1, "a", "draft")
    h = dash._backlog()["health"]
    assert h is not None and h["decisions"] is None and h["draft"]["pool"] == 1
    assert "board decisions: (unavailable)" in BS._health_lines(h)


def test_a_failing_board_health_costs_the_sub_object_only(vault, monkeypatch):
    from scripts.automod import backlog as B

    def boom(*a, **k):
        raise RuntimeError("ledger unreadable")
    monkeypatch.setattr(B, "board_health", boom)
    _backlog_item(vault, 1, "a", "draft")
    out = dash._backlog()
    assert out["health"] is None
    assert out["by_status"] == {"draft": 1} and out["open_total"] == 1


# ── The file pins itself (#1219) ───────────────────────────────────────


def test_no_module_level_def_in_this_file_is_shadowed_by_a_second_copy():
    """#1219. A second module-level `def` of the same name retires the first
    one without an argument: Python binds the later name, so the earlier
    copy's assertions run zero times while the file still reads as covered
    and the suite stays green. Both copies of the chat-section block arrived
    inside one commit on 2026-09-06, and for two weeks nothing collected the
    earlier one — so this reads its own source with `ast` rather than
    trusting a lint run no gate requires."""
    import ast
    from pathlib import Path

    source = Path(__file__).read_text(encoding="utf-8")
    names = [
        node.name
        for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    shadowed = sorted({name for name in names if names.count(name) > 1})
    assert shadowed == [], (
        f"later module-level defs shadow these earlier ones, so they are "
        f"never collected: {shadowed}"
    )


CHAT_SECTION_TESTS = (
    "test_recent_chats_are_ordered_by_last_active_not_mtime",
    "test_recent_chats_exclude_sessions_with_a_live_turn",
    "test_a_chat_that_starts_a_turn_leaves_the_panel_within_the_poll",
    "test_a_chat_that_starts_a_turn_leaves_the_panel_immediately",
    "test_scheduled_tasks_are_not_chats",
    "test_last_active_is_serialised_as_explicit_utc",
    "test_only_two_chats_are_shown",
    "test_background_runs_do_not_starve_the_panel",
    "test_a_background_platform_is_dropped_even_with_a_chat_shaped_name",
)


def test_every_chat_section_test_survives_as_a_live_def():
    """#1219. Deleting a shadowed copy must not quietly delete coverage with
    it: each chat-section test named here has to be a live module-level
    function. Given no duplicate defs, a live def is exactly what pytest
    collects once — which is the coverage this file claims."""
    missing = [
        name for name in CHAT_SECTION_TESTS
        if not callable(globals().get(name))
    ]
    assert missing == [], f"these chat-section tests are no longer defined: {missing}"


# ── network: the egress destination inventory (#628) ────────────────────────
#
# Clause 2 of #628: the destination rows the four web tools write land in
# `workers.db`, and `/api/dashboard` is where a person can actually read them.
# The item's whole step 1 is "telemetry before enforcement", and telemetry no one
# can see is the same as no telemetry — this section is the difference between a
# table and an inventory.

@pytest.fixture
def egress_db(tmp_path, monkeypatch):
    """A scratch destination table, and a scratch grant store beside it.

    `agent_mcp.egress` defaults both to the live `~/lloyd/workers.db` and writes
    on by default, so a test that did not redirect them would be seeding the real
    inventory the human is meant to review with fixture hosts.
    """
    path = tmp_path / "workers.db"
    monkeypatch.setenv("LLOYD_EGRESS_DB", str(path))
    monkeypatch.setenv("LLOYD_GRANT_DB", str(path))
    from agent_mcp import egress
    monkeypatch.setattr(egress, "config", lambda: {"telemetry": True, "enforce": False,
                                                   "allow": [], "retention_days": 90})
    return path


def test_the_network_section_counts_destinations_and_scopes(egress_db):
    """Both groupings the step-2 decision needs, from rows the real guard wrote.

    The per-scope half is what decides between a per-host allow-list and a
    per-source profile; the per-destination half is the tail (`192 of 240 hosts
    seen <=2x`) that made that question askable. Neither is derivable from a
    total, so a section that returned only a total would not be this section.
    """
    from agent_mcp import egress

    egress.guard("http_fetch", "https://html.duckduckgo.com/html/?q=a")
    egress.guard("http_search", host=egress.SEARCH_BACKEND_HOST)
    egress.guard("http_fetch", "https://api.github.com/repos/x")

    section = dash._network()

    assert section["total"] == 3
    assert section["distinct_hosts"] == 2
    hosts = {row["host"]: row for row in section["per_destination"]}
    assert hosts["html.duckduckgo.com"]["count"] == 2
    assert hosts["api.github.com"]["count"] == 1
    assert set(hosts["api.github.com"]) >= {"destination", "count", "denied",
                                            "grant_required", "scopes", "last_at"}
    assert hosts["api.github.com"]["destination"] == "https://api.github.com"
    (scope_row,) = section["per_scope"]
    assert scope_row["scope"] == "(interactive/unscoped)"
    assert scope_row["total"] == 3 and scope_row["distinct_hosts"] == 2
    assert section["by_decision"] == {"allow": 3, "deny": 0, "grant-required": 0}


def test_the_network_section_reports_the_policy_that_produced_the_rows(egress_db,
                                                                      monkeypatch):
    """A destination table with no flag state attached is a list of outcomes
    whose cause is unrecorded: `deny` under enforcement and `allow` with telemetry
    only look identical in the rows themselves.

    `permanent_allow_entries` is the count the item's acceptance asks to be
    reported rather than hidden, so it is a field and not an absence of ones.

    `bash_record` is in the dict because #4044 made it part of the cause: an
    `allow` row recorded while the Bash arm was off and one recorded while it was on
    describe different inventories, and the whole point of the block is that the flag
    state travels with the figures. Here the config names no `bash_record` at all, so
    the value is the shipped default `False` — which is what the assertion pins: the
    arm that records a destination and the arm that acts on one are two flags, and
    `enforce: True` in this same dict must not be read as having turned the recorder on.
    """
    from agent_mcp import egress

    monkey_state = {"telemetry": True, "enforce": True,
                    "allow": [{"host": "duckduckgo.com", "reason": "search"},
                              {"host": "docs.example.org", "reason": "reviewed",
                               "expires_at": "2099-01-01T00:00:00+00:00"}],
                    "retention_days": 90}
    monkeypatch.setattr(egress, "config", lambda: dict(monkey_state))

    policy = dash._network()["policy"]

    assert policy == {"telemetry": True, "enforce": True, "allow_entries": 2,
                      "permanent_allow_entries": 1, "bash_record": False}


def test_the_network_section_names_its_zero_denominator(egress_db):
    """`total: 0` with a database present means nobody left the box; with none it
    means the writer never ran. Collapsing those two is how a broken telemetry
    path reads as an idle fleet."""
    section = dash._network()

    assert section["total"] == 0
    assert section["database_present"] is False
    assert section["database"].endswith("workers.db")


def test_the_network_section_is_one_of_the_gathered_sections(vault, queue, egress_db):
    """The endpoint seam: a `network` key beside the eleven others a browser reads,
    with its own error row when it fails.

    Asserted through the real `_gather` list rather than by calling `_network()` —
    a section computed and never assembled is exactly what
    `test_every_gathered_section_is_a_key_in_the_payload` exists to catch, and the
    frontend contract test (`DASHBOARD_SECTIONS`) counts this set.
    """
    import asyncio

    from agent_mcp import egress
    egress.guard("http_fetch", "https://example.org/x")

    name, payload = asyncio.run(dash._gather("network", dash._to_thread(dash._network)))
    assert name == "network" and payload["total"] == 1

    async def _boom():
        raise RuntimeError("egress db unreadable")

    failed = asyncio.run(dash._gather("network", _boom()))[1]
    assert failed == {"error": "RuntimeError: egress db unreadable"}, failed


# ---------------------------------------------------------------------------
# The land train on the dashboard: live, never cached. The scorecard half of
# the automod section rides a 60 s TTL, which is fine for a report card and
# useless for "chat is paused right now" — an event that lasts a minute or
# two. `_pending_restart` is read on every poll, and it is file-cheap by
# construction: `flush_due` is two small files and a marker, and the
# git-walking `_live_pending` belongs to the flush itself.


def _train(monkeypatch, entries, *, flushing=False, due=(False, "nothing pending")):
    monkeypatch.setattr("scripts.automod.state.read_pending", lambda: entries)
    monkeypatch.setattr("scripts.automod.state.flush_in_progress",
                        lambda: {"pid": 1} if flushing else None)
    monkeypatch.setattr("scripts.automod.promote.flush_due", lambda rif=None, **k: due)


def test_pending_restart_names_the_waiting_landings(monkeypatch):
    import time as _time
    now = _time.time()
    _train(monkeypatch, [
        {"round_id": "SM_1", "title": "a", "commit": "c" * 40, "restart": True,
         "merged_ts": now - 600},
        {"round_id": "SM_2", "title": "b", "commit": "d" * 40, "restart": False,
         "merged_ts": now - 60},
    ], due=(False, "1 landing(s) wait for a restart"))
    from app.routers import automod as A
    A.set_drain(False)
    out = dash._pending_restart()
    assert out["draining"] is False
    assert [e["round_id"] for e in out["entries"]] == ["SM_1", "SM_2"]
    assert out["restart_needed"] == 1 and out["entries"][0]["commit"] == "c" * 8
    assert 590 < out["oldest_age_s"] < 700
    assert out["stage"] == "pending" and out["flush_why"]


def test_pending_restart_stage_is_chat_paused_while_the_drain_is_armed(monkeypatch):
    _train(monkeypatch, [])
    from app.routers import automod as A
    A.set_drain(True, 30)
    try:
        out = dash._pending_restart()
        assert out["stage"] == "chat-paused" and out["draining"] is True
        assert out["drain_remaining_s"] > 0
    finally:
        A.set_drain(False)


def test_pending_restart_degrades_to_the_drain_flag_alone(monkeypatch):
    def boom():
        raise OSError("state dir gone")
    monkeypatch.setattr("scripts.automod.state.read_pending", boom)
    out = dash._pending_restart()
    assert "draining" in out and "error" in out and "entries" not in out


def test_the_drain_flag_is_never_a_minute_stale(monkeypatch):
    """'Chat paused' must lag the poll, not the scorecard cache."""
    monkeypatch.setattr("scripts.automod.scorecard.compute",
                        lambda since_days=7.0: {"since_days": 7})
    monkeypatch.setattr("scripts.automod.state.read_current", lambda: {})
    monkeypatch.setattr("scripts.automod.state.is_enabled", lambda: False)
    monkeypatch.setattr("scripts.automod.state.is_halted", lambda: False)
    monkeypatch.setattr("scripts.automod.state.is_broken", lambda: False)
    _train(monkeypatch, [])
    from app.routers import automod as A
    A.set_drain(False)
    first = dash._automod()
    A.set_drain(True, 30)
    try:
        second = dash._automod()
    finally:
        A.set_drain(False)
    assert first["pending_restart"]["draining"] is False
    assert second["pending_restart"]["draining"] is True
