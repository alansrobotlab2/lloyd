"""`WorkerPool` — the run-record contract, and staying off the event loop.

The pool had two tests before this file, both in `test_autonomy_scheduler.py`
and both about scheduled-task's timeout. Everything here is about the parts no
test covered: what a source's return value means, what happens when it means
nothing, and the rule that keeps a worker from freezing the backend.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ast
import inspect
from types import SimpleNamespace

import pytest

from datetime import datetime, timedelta, timezone

from workers import dispatch_watch
from workers.pool import WorkerPool, normalize_result
from workers.queue import QueueItem, WorkQueue


def _item(source: str = "s", payload: dict | None = None, **kw) -> QueueItem:
    base = dict(id=1, source=source, kind="k", priority=50, payload=payload or {},
                dedup_key=None, state="running", attempts=1,
                enqueued_at="", claimed_at=None, claimed_by=None,
                completed_at=None, error=None)
    base.update(kw)
    return QueueItem(**base)


@pytest.fixture
def q(tmp_path) -> WorkQueue:
    return WorkQueue(tmp_path / "workers.db")


# ---------------------------------------------------------------------------
# The run-record contract
# ---------------------------------------------------------------------------


def test_a_bare_result_is_a_success():
    """Most sources finish by returning their artifact and never mention it."""
    out = normalize_result(_item(), {"summary": "wrote a note", "artifact_path": "/x.md"})
    assert out["status"] == "success"
    assert out["summary"] == "wrote a note"


@pytest.mark.parametrize("status", ["success", "failed", "skipped"])
def test_a_declared_status_is_honoured(status):
    assert normalize_result(_item(), {"status": status, "summary": "s"})["status"] == status


def test_an_unknown_status_falls_back_to_success_and_is_logged(caplog):
    with caplog.at_level("WARNING"):
        out = normalize_result(_item(), {"status": "finished-ish", "summary": "s"})
    assert out["status"] == "success"
    assert "unknown status" in caplog.text


def test_a_bare_skipped_key_is_a_skip_not_a_success():
    """The regression: `automod-regression` reports "cannot evaluate" this way.

    It returns `{"skipped": "<reason>"}` — a key where a status belongs — and
    all 22 of its runs were therefore recorded as successes with an empty
    summary. For a detector whose own docstring insists that a missing noise
    floor means *cannot evaluate*, never *no regression*, a skip recorded as a
    success is the failure it exists to prevent, and it is invisible on the
    dashboard and in the runs table alike.
    """
    out = normalize_result(_item(), {"skipped": "no promotion to check"})
    assert out["status"] == "skipped"
    assert out["summary"] == "no promotion to check", "the reason must reach the record"


def test_a_result_with_nothing_readable_in_it_is_logged(caplog):
    with caplog.at_level("WARNING"):
        normalize_result(_item(), {})
    assert "unreadable" in caplog.text


def test_a_non_dict_result_does_not_crash_the_worker(caplog):
    with caplog.at_level("WARNING"):
        out = normalize_result(_item(), "I am not a dict")
    assert out["status"] == "success" and out["summary"] == ""
    assert "not a dict" in caplog.text


def test_none_is_tolerated_quietly():
    assert normalize_result(_item(), None)["status"] == "success"


def test_record_fields_are_bounded_before_they_reach_the_database():
    out = normalize_result(_item(), {"summary": "s" * 900, "response": "r" * 99999})
    assert len(out["summary"]) == 500
    assert len(out["response"]) == 50000


def test_meta_must_be_a_mapping():
    assert normalize_result(_item(), {"summary": "s", "meta": ["not", "a", "dict"]})["meta"] == {}
    assert normalize_result(_item(), {"summary": "s", "meta": {"a": 1}})["meta"] == {"a": 1}


def test_the_task_id_prefers_the_result_then_the_payload():
    """A per-task view can only find a run that carries the id.

    Omitting it on the timeout and exception branches is what left 237 runs
    and 73.6 GPU-hours unattributable in this table.
    """
    item = _item(payload={"task_id": 36})
    assert normalize_result(item, {"summary": "s"})["task_id"] == "36"
    assert normalize_result(item, {"summary": "s", "task_id": 99})["task_id"] == "99"
    assert normalize_result(_item(), {"summary": "s"})["task_id"] is None


# ---------------------------------------------------------------------------
# Draining
# ---------------------------------------------------------------------------


async def _drain_one(q, monkeypatch, source_module, *, source_name="s", cfg=None,
                     extra_cfg=None, wait_for=None, settle=0.3):
    """Run exactly one item through a real pool, then stop it.

    `extra_cfg` adds further sources to the config the pool sees WITHOUT running
    them: the pool is asked for work by registered sources only, so a second
    entry here is a config a completion hook can read (the cost-outlier trigger's
    #2510 store paths and cooldown) while the registry still holds one executor.

    `wait_for` is a zero-arg predicate polled every 20 ms against a 60-second
    deadline; the pool is stopped when it holds. The default waits for the first
    run ROW to exist, which is the right signal for a run whose record is the
    result — and the wrong one for a completion hook, which is what #2510's
    trigger is: a hook's effect is a queue row the source did not enqueue, so the
    predicate has to name THAT. It polls a deadline rather than a fixed tick
    count because the gate runs 8 of these processes at once, and a budget sized
    for an idle box stops the pool before a loaded one has claimed the item — the
    exact `got 0` the first gate of this round reported.

    `settle` is only ever a grace for an awaited-but-not-yet-visible hand-off
    (the hook runs in a worker thread after the row is marked completed). A
    negative assertion needs one; it must never be the thing being measured.
    """
    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {source_name: source_module},
                        raising=False)
    conf = {source_name: cfg or {"max_duration_seconds": 30}}
    conf.update(extra_cfg or {})
    monkeypatch.setattr(sources, "get_sources_config", lambda: conf, raising=False)
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 60.0
    try:
        while loop.time() < deadline:
            if wait_for() if wait_for else q.list_runs(limit=5):
                break
            await asyncio.sleep(0.02)
        if settle:
            await asyncio.sleep(settle)
    finally:
        await pool.stop()
    return q.list_runs(limit=5)


async def test_a_successful_run_completes_its_queue_row(q, monkeypatch):
    async def execute(item):
        return {"summary": "did the thing", "artifact_path": "/tmp/x.md"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert runs[0]["status"] == "success" and runs[0]["summary"] == "did the thing"
    assert q.get(1).state == "completed"


async def test_a_round_the_source_reports_lands_on_the_run_row_and_absence_omits_it(
        q, monkeypatch):
    """#2573 clause 1: `meta_json.round_id` is written at record time, or absent.

    An autocode run knows which self-modification round it opened and has returned
    that id at the top level of its result ever since; nothing read the key, so the
    run row held `session_ids`, `scratchpad` and `num_turns` and no round, and
    `scripts/automod/landed_outcomes.py` could only re-derive the round by regexing
    it out of the free-text summary. The seam this crosses is exactly the one that
    lost it — a source's return dict, through `normalize_result`, into the `runs`
    row the pool writes — so the node runs a real item through a real pool and reads
    the stored row back instead of asserting on a dict.

    The no-round half is the half that fails silently: the key is OMITTED when the
    run opened no round, never `"round_id": null`, because the instrument over the
    field is `meta_json LIKE '%round_id%'`, and a null would make a run that
    recorded "no round was opened" read identically to a run written before the key
    existed. `_bind_step_count` holds `num_turns` to the same rule for the same
    reason, and a source that reports its own `num_turns` keeps it — which is what
    the fixture asserts by carrying one.
    """
    round_id = "SM_20260927_010203"

    async def execute(item):
        return {"summary": f"#2001: round {round_id}", "round_id": round_id,
                "meta": {"num_turns": 7}}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = json.loads(runs[0]["meta_json"])
    assert meta["round_id"] == round_id
    assert meta["num_turns"] == 7, "the source's own step count was overwritten"
    assert {"session_ids", "scratchpad"} <= set(meta), (
        "round_id did not land beside the keys the pool composes around it")

    async def no_round(item):
        return {"summary": "nothing to open here", "round_id": None}

    q.enqueue("s", "k2")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=no_round),
                            wait_for=lambda: len(q.list_runs(limit=5)) >= 2)
    meta = json.loads(runs[0]["meta_json"])
    assert "round_id" not in meta, f"a nameless run stored {json.dumps(meta)!r}"
    assert meta["session_ids"] == [], "the run row lost the keys it always had"


async def test_an_in_band_failure_does_not_send_the_item_back_for_a_retry(q, monkeypatch):
    """A handler that reports failure by returning is not asking to be re-run.

    Raising sends the item through the queue's retry path, and for a
    scheduled task that means re-running a whole timed-out job up to
    `max_attempts` times before the scheduler's own cooldown is consulted —
    3 x 600s on task #36.
    """
    async def execute(item):
        return {"status": "failed", "summary": "the task itself failed"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert runs[0]["status"] == "failed"
    assert q.get(1).state == "completed", "an in-band failure was retried"


async def test_a_returned_deferral_holds_the_row_out_of_the_next_tick(q, monkeypatch):
    """`defer_seconds` is the third thing a source can ask for (#1714).

    An in-band `{"status": "failed"}` used to have exactly two spacings: the
    queue's backoff, reachable only by RAISING, or the source's own
    `interval_seconds`. `youtube-digest`'s infra branch needed the second to stop
    being the whole story — a primary outage re-offered the same videos every
    300 s with a fresh row and `attempts=1` each time — without taking the first,
    because `mark_failed` counts an attempt against work the engine never got. So
    the run stays recorded and terminal-in-effect while the ROW waits behind
    `not_before`. The control is `test_an_in_band_failure_does_not_send_the_item_back_for_a_retry`
    one test up: a `failed` with no deferral still completes.
    """
    async def execute(item):
        return {"status": "failed", "summary": "turn produced nothing",
                "defer_seconds": 900}

    q.enqueue("s", "k", dedup_key="yd:abc")
    before = datetime.now(timezone.utc)
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))

    assert runs[0]["status"] == "failed", "the deferral changed what the run records"
    row = q.get(1)
    assert row.state == "queued", "a deferred in-band failure completed its row"
    assert row.not_before, "the row was released with no spacing: it is queueable next tick"
    held = (datetime.fromisoformat(row.not_before) - before).total_seconds()
    assert 800 < held <= 905, f"the row waits {held:.0f}s, not the 900 the source asked for"
    assert q.claim_next("w0") is None, "the deferred row was claimable inside its window"
    assert q.enqueue("s", "k", dedup_key="yd:abc") is None, (
        "the deferred row released its dedup key, so the next tick enqueues a second "
        "row for the same work and the bound never applies to one row twice")


async def test_a_deferral_on_a_successful_run_is_ignored(q, monkeypatch, caplog):
    """Deferring a success would re-run finished work: a second note, a second send.

    The field is a source's request, not the pool's policy, so the policy lives
    here — including the junk cases, which must land on the ordinary completion
    path with a warning rather than raise inside a worker.
    """
    async def execute(item):
        return {"status": "success", "summary": "wrote the note", "defer_seconds": 900}

    q.enqueue("s", "k")
    with caplog.at_level("WARNING"):
        await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert q.get(1).state == "completed" and q.get(1).not_before is None
    assert "SUCCESSFUL" in caplog.text, (
        "the pool ignored a deferral on a success silently — the source believes it "
        "backed off when it did not")

    assert normalize_result(_item(), {"status": "failed", "summary": "x",
                                      "defer_seconds": "900"})["defer_seconds"] == 900.0
    for junk in ("soon", [], float("inf"), float("nan"), -5, 0):
        assert normalize_result(_item(), {"status": "failed", "summary": "x",
                                          "defer_seconds": junk})["defer_seconds"] is None, (
            f"defer_seconds={junk!r} was accepted; a non-finite or non-positive value "
            "would park the row for a time nobody stated")
    assert normalize_result(_item(), {"status": "failed", "summary": "x"})["defer_seconds"] is None


async def test_the_digest_infra_turn_end_to_end_leaves_its_row_waiting(q, monkeypatch, tmp_path):
    """One run across all three modules this change touches: source, pool, queue.

    Each layer has its own node, and the seam between them is where #1714 lived —
    the digest module returned a number, the pool had to carry it, the queue had to
    hold the row by it, and the claim query had to honour it. Driving the real
    `youtube_digest.execute` through a real `WorkerPool` against a real
    `WorkQueue` is the only way to see the three agree: any one of them could
    satisfy its own test while the chain still re-offered the video on the tick.
    """
    from workers.sources import youtube_digest as Y
    from tests.test_youtube_digest_source import _Script, _meta, _turn

    monkeypatch.setattr(Y, "BACKLOG_DIR", tmp_path / "backlog")
    monkeypatch.setattr(Y, "_vault_dirty_paths", lambda: set())
    monkeypatch.setattr(Y, "_script", _Script({"ok": True, "meta": _meta(tmp_path)}))
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", stop_reason=None))

    q.enqueue(Y.NAME, "video",
              payload={"channel": "ai-engineer", "video_id": "abc123"},
              dedup_key="youtube-digest:ai-engineer:abc123")
    before = datetime.now(timezone.utc)
    runs = await _drain_one(q, monkeypatch,
                            SimpleNamespace(NAME=Y.NAME, execute=Y.execute),
                            source_name=Y.NAME)

    assert runs[0]["status"] == "failed" and runs[0]["source"] == Y.NAME
    assert json.loads(runs[0]["meta_json"])["infra"] is True, (
        "the run record is the owed check's only evidence of an infra failure")
    row = q.get(1)
    assert row.state == "queued" and row.dedup_key == "youtube-digest:ai-engineer:abc123"
    held = (datetime.fromisoformat(row.not_before) - before).total_seconds()
    assert 800 < held <= 905, (
        f"the row waits {held:.0f}s — the digest asked for {Y.INFRA_DEFER_SECONDS}s "
        "and the pool or the queue dropped it")
    assert q.claim_next("w0") is None, (
        "the row was claimable inside its window: across the three modules the video "
        "would still be re-offered every 300 s tick, which is the bug")


async def test_a_raised_exception_is_recorded_and_requeued(q, monkeypatch):
    async def execute(item):
        raise ValueError("boom")

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert runs[0]["status"] == "failed"
    assert "ValueError: boom" in runs[0]["summary"]
    assert q.get(1).state == "queued", "a raised failure should be retried"


async def test_a_run_that_overruns_its_cap_is_stopped_and_recorded(q, monkeypatch):
    async def execute(item):
        await asyncio.sleep(30)

    q.enqueue("s", "k", payload={"task_id": 7})
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute),
                            cfg={"max_duration_seconds": 1})
    assert runs[0]["status"] == "failed"
    assert "max_duration_seconds=1" in runs[0]["summary"]
    assert runs[0]["task_id"] == "7", "a timed-out run must still name its task"


@pytest.mark.parametrize("opted_in", [True, False])
async def test_a_source_that_opts_in_is_due_again_when_its_run_ends(q, monkeypatch, opted_in):
    """Nothing woke a source when its own job finished, so autocode's next
    round was queued up to `interval_seconds` after the last one ended — a
    run `skipped` in milliseconds idled a free loop for most of 15 minutes."""
    from datetime import datetime, timezone
    import workers.sources as sources

    async def execute(item):
        return {"status": "skipped", "summary": "loop busy"}

    src = SimpleNamespace(NAME="s", execute=execute)
    if opted_in:
        src.REPOLL_ON_COMPLETE = True
    now = datetime.now(timezone.utc).isoformat()
    q.wm_set("s", "last_enqueue_check", now)
    q.enqueue("s", "k")
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {"s": src}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"max_duration_seconds": 30}}, raising=False)
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        for _ in range(200):
            if q.get(1).state == "completed" and not pool.status()["in_flight_count"]:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
    finally:
        await pool.stop()
    stamp = q.wm_get("s", "last_enqueue_check")
    if opted_in:
        assert datetime.fromisoformat(stamp).year == 1970, "not re-armed for the next pass"
    else:
        assert stamp == now, "a source that did not opt in had its clock moved"


def test_the_implement_source_opts_in_to_the_early_repoll():
    from workers.sources import autocode
    assert autocode.REPOLL_ON_COMPLETE is True


async def test_an_unregistered_source_is_poisoned_rather_than_retried(q, monkeypatch):
    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {}, raising=False)

    q.enqueue("ghost", "k")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        for _ in range(200):
            if q.get(1).state == "poisoned":
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()
    assert q.get(1).state == "poisoned"


async def test_a_paused_pool_claims_nothing(q, monkeypatch):
    claimed = []

    async def execute(item):
        claimed.append(item.id)
        return {"summary": "ran"}

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {"s": {}}, raising=False)

    q.enqueue("s", "k")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    pool.pause(True)
    await pool.start()
    try:
        await asyncio.sleep(0.2)
        assert claimed == [], "a paused pool ran an item"
        assert pool.paused is True
        pool.pause(False)
        for _ in range(200):
            if claimed:
                break
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()
    assert claimed == [1], "resuming did not release the item"


# ---------------------------------------------------------------------------
# A pause outlives a restart when a person took it, and not when a landing did
# ---------------------------------------------------------------------------
#
# 2026-09-22: three restarts with the pool paused by hand each came back running
# and claimed 3-6 jobs (4 of them autocode rounds) before a re-pause could land.
# A "restart" here is what it is in production: a new WorkerPool on the same
# workers.db.


async def test_an_operator_pause_survives_a_restart_and_the_new_pool_claims_nothing(q, monkeypatch):
    claimed = []

    async def execute(item):
        claimed.append(item.id)
        return {"summary": "ran"}

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {"s": {}}, raising=False)

    WorkerPool(q, slots=1).pause(True)
    q.enqueue("s", "k")
    reborn = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    assert reborn.paused is True and reborn.paused_by == ["operator"]
    await reborn.start()
    try:
        await asyncio.sleep(0.2)
        assert claimed == [], "the restarted pool claimed work under a persisted pause"
    finally:
        await reborn.stop()


def test_an_operator_resume_is_persisted_too(q):
    WorkerPool(q, slots=1).pause(True)
    WorkerPool(q, slots=1).pause(False)
    assert WorkerPool(q, slots=1).paused is False


def test_an_automod_pause_does_not_survive_a_restart(q):
    """The promoter leaves its pause for the landing's restart to clear
    (`promote._POOL_PAUSED_BY_US`); persisted, every landing would leave the
    pool paused for good."""
    pool = WorkerPool(q, slots=1)
    pool.pause(True, owner="automod")
    assert pool.paused is True and pool.paused_by == ["automod"]
    assert WorkerPool(q, slots=1).paused is False


def test_an_automod_pause_lapses_unless_it_is_re_taken(q, monkeypatch):
    """A promoter SIGKILLed in its idle wait never releases its pause, and the
    backend restart that would clear it is the one the paused loop no longer
    produces. The pause lapses after its TTL; a refresh keeps it; a person's
    pause has no TTL."""
    import workers.pool as WP
    clock = {"t": 1000.0}
    monkeypatch.setattr(WP.time, "monotonic", lambda: clock["t"])
    pool = WorkerPool(q, slots=1)
    pool.pause(True, owner="automod")
    clock["t"] += WP.AUTOMOD_PAUSE_TTL_SECONDS - 1
    assert pool.paused is True
    pool.pause(True, owner="automod")             # the promoter's refresh
    clock["t"] += WP.AUTOMOD_PAUSE_TTL_SECONDS - 1
    assert pool.paused is True and pool.paused_by == ["automod"]
    clock["t"] += 2                               # ...and then it died
    assert pool.paused is False and pool.paused_by == []
    pool.pause(True)                              # a person's pause
    clock["t"] += 10 * WP.AUTOMOD_PAUSE_TTL_SECONDS
    assert pool.paused is True and pool.paused_by == ["operator"]


def test_an_automod_resume_does_not_lift_a_persons_pause(q):
    pool = WorkerPool(q, slots=1)
    pool.pause(True, owner="automod")
    pool.pause(True)                        # a person pauses during the landing
    pool.pause(False, owner="automod")      # the landing gives up and releases its own
    assert pool.paused is True and pool.paused_by == ["operator"]
    assert WorkerPool(q, slots=1).paused is True


def test_an_operator_resume_lifts_both(q):
    pool = WorkerPool(q, slots=1)
    pool.pause(True, owner="automod")
    pool.pause(True)
    pool.pause(False)
    assert pool.paused is False and pool.paused_by == []


def test_the_promoter_pauses_as_automod(monkeypatch):
    from scripts.automod import promote
    sent = []
    monkeypatch.setattr(promote, "_post", lambda url, payload, timeout=5.0: sent.append(payload) or True)
    promote.set_pool_paused(True)
    assert sent == [{"paused": True, "owner": "automod"}]


# ---------------------------------------------------------------------------
# #2498 clauses 2-4 — a machine's hold is reconciled at startup; a person's never is
#
# `(_pool, operator_paused)` was two bytes with no owner-kind, so a hold taken by a
# process and left by that process's death was indistinguishable from a person's.
# Measured: 2026-10-09, held 20 h 52 m, across the 17:37 reboot, and the only
# surface that named it was a line in a daily note. The fix is a holder kind plus a
# lease, and the constraint is that `29d88695`'s durability for a PERSON is
# untouched — so every node below states which kind it is holding.
# ---------------------------------------------------------------------------


async def test_a_machine_pause_whose_lease_went_stale_is_released_at_startup(q, monkeypatch,
                                                                            caplog):
    """The incident replay: seeded machine hold, stale lease, a pool starts, claims resume.

    Before #2498 this same replay resumed nothing — the new pool re-engaged the
    halt exactly as it re-engages a person's, and the only output was a line in a
    daily note. Six minutes is over the 300 s the pool will believe a machine's
    hold without evidence of life, and a setter that missed its lease by that much
    cannot have survived the restart that is now reloading it.
    """
    import logging

    claimed = []

    async def execute(item):
        claimed.append(item.id)
        return {"summary": "ran"}

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {"s": {}}, raising=False)

    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE
    _hold_pause(q, "machine", lease_age_s=360.0)
    q.enqueue("s", "k")

    caplog.set_level(logging.INFO)
    reborn = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    assert reborn.paused is False, (
        "a machine hold whose lease lapsed 6 minutes ago is held by nothing, and "
        "nothing is not a reason to stop the fleet")
    assert reborn.paused_by == []
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "0", (
        "the release must be the durable write, or the next pool re-halts")

    await reborn.start()
    try:
        await asyncio.sleep(0.2)
        assert claimed == [1], "dispatch did not resume over a dead machine's hold"
        released = [r.getMessage() for r in caplog.records
                    if "releasing the machine pause" in r.getMessage()]
        assert len(released) == 1, caplog.text
        # The clause names what the line must carry: the kind, and the last
        # refresh. The age is PARSED rather than matched against the seed: the row
        # is stamped 360 s old at the SQL write and printed through `%.0f` a moment
        # later, so demanding the literal "360 s" fails on a loaded runner that
        # aged the stamp past the rounding boundary — a scheduling failure, not a
        # behavioural one. The claim that survives drift is the number's range.
        import re

        assert "machine" in released[0], released[0]
        stated_age_m = re.search(r"last refreshed (\d+) s before this boot", released[0])
        assert stated_age_m, released[0]
        assert 360 <= int(stated_age_m.group(1)) <= 375, (
            "the release line must name the lease age it judged: seeded at 360 s, "
            f"and a row cannot get younger between the write and the read — {released[0]}")
    finally:
        await reborn.stop()


def test_a_machine_pause_with_a_fresh_lease_holds_the_pool_across_a_restart(q):
    """The protection the operator pause used to be the only way to get.

    A harness that is alive and beating its lease must keep its measurement window
    through a landing's backend restart, or the machine kind would be a downgrade
    for the very runs that need the hold. Both cases here sit a minute clear of the
    300 s line, and deliberately so: the lease is a SQL stamp this node writes and
    the pool then reads, so a case parked one second from the boundary fails on a
    loaded runner for reasons of scheduling. The exact boundary belongs to
    `test_the_lease_window_is_300_seconds_and_the_boundary_is_pinned_without_a_clock`,
    which judges `lease_is_stale` on an argument instead of a wall clock.
    """
    from workers.pool import MACHINE_LEASE_STALE_SECONDS

    _hold_pause(q, "machine", held_for_hours=0.5, lease_age_s=30.0)
    reborn = WorkerPool(q, slots=1)
    assert reborn.paused is True and reborn.paused_by == ["operator"], (
        "a live harness's window was reconciled away by a restart")
    assert reborn.holder_kind == "machine"
    # `machine_lease_age_s` is Optional by contract — None means "this hold is
    # never judged by age" — so the window is checked after that is ruled out.
    inherited_age_s = reborn.machine_lease_age_s
    assert inherited_age_s is not None and 28.0 <= inherited_age_s <= 90.0, inherited_age_s

    # A minute of slack inside the window: still believed, and not a case that can
    # age out between this write and the pool's read.
    _hold_pause(q, "machine", held_for_hours=0.5,
                lease_age_s=MACHINE_LEASE_STALE_SECONDS - 60.0)
    assert WorkerPool(q, slots=1).paused is True, (
        f"a lease {MACHINE_LEASE_STALE_SECONDS - 60:.0f} s old is inside the "
        f"{MACHINE_LEASE_STALE_SECONDS:.0f} s window and must still be believed")


def test_the_lease_window_is_300_seconds_and_the_boundary_is_pinned_without_a_clock():
    """The number clause 2 names, pinned on the function that decides it.

    `lease_is_stale` takes the age as an argument, so this node can sit exactly on
    the line the pool-level nodes have to keep a minute clear of: 300 s is believed,
    301 s is not, and a lease with no readable stamp at all is treated as a dead
    setter — the claim "a machine holds this and it is alive" needs positive
    evidence, and on 2026-10-09 the expensive failure was the halt, not the claim.
    """
    from workers.pool import MACHINE_LEASE_STALE_SECONDS, lease_is_stale

    assert MACHINE_LEASE_STALE_SECONDS == 300, (
        "clause 2 says 300 s; a different number here is a different contract")
    assert lease_is_stale(0.0) is False
    assert lease_is_stale(MACHINE_LEASE_STALE_SECONDS) is False
    assert lease_is_stale(MACHINE_LEASE_STALE_SECONDS + 1.0) is True
    assert lease_is_stale(360.0) is True      # the incident replay's own age
    assert lease_is_stale(None) is True


def test_a_persons_pause_is_never_reconciled_however_old_the_hold_is(q):
    """#2498 must not touch `29d88695`: for a person, durability IS the point.

    The 20 h 52 m halt of 2026-10-09 was a machine's. A person's hold of the same
    age, on the same row, in the same boot, has to re-engage exactly as it did
    before the change — the shape `29d88695` shipped after three restarts came back
    claiming jobs under a hand-taken pause.
    """
    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE

    since = _hold_pause(q, "person", held_for_hours=20.87)   # the incident's own age
    reborn = WorkerPool(q, slots=1)
    assert reborn.paused is True and reborn.paused_by == ["operator"]
    assert reborn.holder_kind == "person"
    assert reborn.paused_since == since
    assert reborn.machine_lease_age_s is None, (
        "a person's hold reports no lease age at all: it is never judged by one")
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "1", (
        "a startup wrote off a halt a person took")


def test_a_pause_row_with_no_holder_kind_at_all_is_a_persons_pause(q):
    """The pre-#2498 database, and the guardian's vault trip, land on the safe side.

    `(_pool, operator_pause_holder)` did not exist until this change, so a hold
    recorded by an older build — or by a guardian trip, which posts an actor but no
    kind (#2846) and by design waits for a human
    (`agent-services/guardian/vaultwatch.py` prints the resume curl) — is one row and no
    kind. Reading that silence as `machine`
    would let the first boot after landing silently resume halts people took on
    purpose, which is the opposite of what this item is for.
    """
    WorkerPool(q, slots=1).pause(True)
    _forget_holder_kind(q)

    reborn = WorkerPool(q, slots=1)
    assert reborn.paused is True and reborn.paused_by == ["operator"], (
        "an unattributed hold was reconciled as though a machine took it")
    assert reborn.holder_kind == "person"


async def test_a_boot_over_an_inherited_hold_names_the_hold_not_just_the_slots(q, caplog):
    """#2498 clause 4 for the log, and #2773 clauses 1, 2 and 4 for the fan-out.

    Inside the 20 h gap of 2026-10-09 the log carries bare
    `Worker pool started with 6 slots` lines (`server.err.4:8149,8357,8489`) and the
    halt is visible only as the absence of runs. One line per boot, naming the
    kind, the instant, and what this boot decided about it — and one announcement per
    boot carrying the same verdict, because a log line reaches whoever goes looking in
    `server.err` and nothing else said a word: `poolwatch` rules a pause OUT of the
    pool-silence alert by ruling (`agent-services/guardian/poolwatch.py`, the "Alert on a
    pause" bullet), and
    the trip that alerts, `vaultwatch`, fires only when a hold is TAKEN.

    The seam is COUNTED, not inspected: an implementation that writes the log line and
    returns without publishing satisfies every assertion above and fails the four
    below.
    """
    import logging
    caplog.set_level(logging.INFO)

    cases = [
        # (kind, lease age at this boot, what the LOG must say about reconciling,
        #  what the ANNOUNCEMENT must name on top of kind + since)
        ("machine", 30.0, "no (lease still fresh", "not reconcile"),
        ("machine", 900.0, "yes (released at startup", "lease"),
        ("person", None, "no (a person's hold is durable", "not reconcile"),
    ]
    for kind, lease_age_s, verdict, announce_must in cases:
        since = _hold_pause(q, kind, held_for_hours=3.0, lease_age_s=lease_age_s)
        _cleared_announce_floor(q)
        calls: list[dict] = []
        caplog.clear()
        pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01,
                          announce=_recording_announce(calls))
        await pool.start()
        try:
            lines = [r.getMessage() for r in caplog.records if "inherited a" in r.getMessage()]
            assert len(lines) == 1, (kind, lease_age_s, caplog.text)
            line = lines[0]
            assert f"inherited a {kind} pause" in line, line
            assert f"since={since}" in line, line
            assert verdict in line, line

            assert len(calls) == 1, ("expected one fan-out call for this boot",
                                     kind, lease_age_s, calls)
            published = calls[0]["title"] + "\n" + calls[0]["body"]
            assert kind in published, (kind, calls)
            assert str(since) in published, (since, calls)
            assert announce_must in published, (announce_must, calls)
            if lease_age_s is not None:
                # Clause 2's figure: the release quotes the age it judged stale.
                assert _names_the_lease_age(published, lease_age_s), (lease_age_s, calls)
            if lease_age_s is not None and lease_age_s > 300:
                # That figure has to be the release's OWN reading, not a fresh one.
                # Releasing the hold rewrites the lease watermark, so an announcement
                # that re-derived the age after the release would report 0 s for a hold
                # it had just called stale — the two claims in one sentence. The
                # watermark is zeroed under the announcement and it still says 900 s.
                pool._inherited_pause["lease_age_s"] = 0.0
                _cleared_announce_floor(q)
                pool._announce_inherited_pause()
                assert len(calls) == 2, calls
                late = calls[1]
                assert late["level"] == "info", late
                assert _names_the_lease_age(late["body"], 900.0, tol_s=30), late["body"]
                assert not re.search(r"lease_age=0 s", late["body"]), late["body"]
        finally:
            await pool.stop()


async def test_the_announce_floor_survives_process_death_so_a_restart_storm_is_one_call(q):
    """#2773 clause 3: the floor has to be durable, because a per-process one is a no-op.

    `_announce_inherited_pause` already runs exactly once per process, so a backend
    that crash-loops over a hold — the shape of 2026-10-09, which logged three bare
    boots inside the halt — produces one fan-out call per restart if the throttle is
    keyed on anything that dies with the process. Three boots here therefore run over
    THREE `WorkQueue` objects on one database file, which is what a second process is
    from the inside: the only thing they share is the row.

    And the second half of the clause is what keeps the floor from being a mute: after
    the window a boot announces again, and the hold is still engaged throughout,
    because the floor throttles the BELL and never the halt.
    """
    import sqlite3
    from datetime import timedelta

    from workers.pool import (PAUSE_ANNOUNCE_FLOOR_SECONDS, PAUSE_ANNOUNCE_WM_KEY,
                              PAUSE_WM_SOURCE)
    _hold_pause(q, "person", held_for_hours=3.0)

    calls: list[dict] = []
    for _ in range(3):
        pool = WorkerPool(WorkQueue(q.db_path), slots=1, poll_idle_seconds=0.01,
                          announce=_recording_announce(calls))
        await pool.start()
        try:
            assert pool.paused is True and pool.paused_by == ["operator"]
        finally:
            await pool.stop()
    assert len(calls) == 1, ("a restart storm announced more than once", calls)

    def _age_the_stamp(seconds: float) -> None:
        now = datetime.now(timezone.utc)
        with sqlite3.connect(str(q.db_path)) as conn:
            conn.execute("UPDATE watermarks SET updated_at=? "
                         "WHERE source=? AND key=?",
                         ((now - timedelta(seconds=seconds)).isoformat(),
                          PAUSE_WM_SOURCE, PAUSE_ANNOUNCE_WM_KEY))
            conn.commit()

    _age_the_stamp(PAUSE_ANNOUNCE_FLOOR_SECONDS + 60)
    later = WorkerPool(WorkQueue(q.db_path), slots=1, poll_idle_seconds=0.01,
                       announce=_recording_announce(calls))
    await later.start()
    try:
        assert later.paused is True
    finally:
        await later.stop()
    assert len(calls) == 2, ("a boot after the window stayed muted", calls)


async def test_an_announcement_that_raises_cannot_break_boot_or_lift_the_hold(q, caplog):
    """#2773 clause 5: the bell is not allowed to be the reason a boot fails.

    The chain a boot's call goes down is `dispatch_watch.guardian_announce` →
    `service_probe.guardian_announce` (imports `gstate`/`policy`/`notify`, then builds a
    `Notifier`) → `Notifier.announce`, and three links in it can raise on a box whose
    guardian tree is broken: the imports, the constructor, or the journal append at
    `agent-services/guardian/notify.py:293`. Only the toast subprocess is already
    swallowed — `notify._run` returns False instead of propagating — so the raise that
    matters is the one that reaches `start()`, which would take the pool down with it:
    a halt that stopped being audible would also stop the fleet starting at all, and a
    half-started pool reports as a dead backend.
    """
    import logging
    caplog.set_level(logging.INFO)

    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE
    _hold_pause(q, "machine", held_for_hours=3.0, lease_age_s=30.0)
    _cleared_announce_floor(q)
    calls: list[dict] = []

    def exploding_announce(title: str, body: str, level: str) -> dict:
        calls.append({"title": title, "body": body, "level": level})
        raise RuntimeError("notify-send: connection refused")

    pool = WorkerPool(q, slots=3, poll_idle_seconds=0.01, announce=exploding_announce)
    await pool.start()
    try:
        assert len(pool.worker_ids) == 3 and len(pool._workers) == 3, (
            "the raise reached start() and the pool came up short of its slots")
        assert any("Worker pool started with 3 slots" in r.getMessage()
                   for r in caplog.records), caplog.text
        assert pool.paused is True and pool.paused_by == ["operator"], (
            "a failed announcement lifted the halt it failed to announce")
        assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "1", (
            "the durable hold row was rewritten by a boot that could not talk about it")
        assert len(calls) == 1, calls
        assert any("inherited a machine pause" in r.getMessage()
                   for r in caplog.records), (
            "the log line is the fallback channel and must be written anyway")
        assert any("could not announce" in r.getMessage() for r in caplog.records), (
            caplog.text)
        assert not _announce_stamp(q), (
            "the floor was stamped for a fan-out that raised, so the failure bought "
            "the hold an hour of silence exactly while its alert path is broken")
    finally:
        await pool.stop()


async def test_in_flight_state_is_reported_while_a_job_runs_and_cleared_after(q, monkeypatch):
    """The dashboard's live worker panel reads exactly this."""
    running = asyncio.Event()
    release = asyncio.Event()

    async def execute(item):
        running.set()
        await release.wait()
        return {"summary": "ran"}

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"max_duration_seconds": 30}}, raising=False)

    q.enqueue("s", "k")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        status = pool.status()
        assert status["in_flight_count"] == 1
        # The bare queue-id key plus these three fields are the whole shape that
        # `app/routers/dashboard.py` and `scripts/automod/promote.py` read today, so
        # #2790 was only allowed to ADD to them (#2790 clause 3).
        assert status["in_flight"]["1"]["source"] == "s"
        assert status["in_flight"]["1"]["kind"] == "k"
        assert status["in_flight"]["1"]["started_at"]
        release.set()
        for _ in range(200):
            if pool.status()["in_flight_count"] == 0:
                break
            await asyncio.sleep(0.02)
    finally:
        release.set()
        await pool.stop()
    assert pool.status()["in_flight"] == {}
    assert pool.status()["in_flight_count"] == 0


async def test_an_in_flight_entry_names_its_queue_id_and_the_worker_that_claimed_it(
    q, monkeypatch, caplog,
):
    """#2790 clauses 1-2: a live slot has to say what its own key is.

    `in_flight` is keyed by the `queue` rowid, but nothing in the payload said so, so
    a reader who took the key for a process id and ran `ps -p <key>` got an empty
    answer for every HEALTHY slot and called it a leak. That misread is what filed
    #2788, and the round it sent the next reader to write spent its wall clock waiting
    on a drain its own turn was blocking. The entry now re-states its key as
    `queue_id` and names the `worker-N` loop that owns the turn — the pool already
    stored that id; the projection used to drop it.
    """
    import logging
    caplog.set_level(logging.INFO)
    running = asyncio.Event()
    release = asyncio.Event()

    async def execute(item):
        running.set()
        await release.wait()
        return {"summary": "ran"}

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"max_duration_seconds": 30}}, raising=False)

    q.enqueue("s", "k")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        entries = pool.status()["in_flight"]
        assert len(entries) == 1, entries
        key, entry = next(iter(entries.items()))

        # Clause 1: the key is named inside the value it keys, so `str(queue_id)`
        # is the same string a reader is looking at in `in_flight`.
        assert str(entry["queue_id"]) == key, (key, entry)
        # Clause 2: the entry names the loop that claimed the row — proven against
        # the row itself and against the `[worker-N] running …` line that id printed.
        assert entry["worker"], f"the worker field came back empty: {entry}"
        assert entry["worker"] in pool.worker_ids, (entry, pool.worker_ids)
        row = q.get(int(key))
        assert row is not None and row.claimed_by == entry["worker"], (row, entry)
        assert any(r.getMessage().startswith(f"[{entry['worker']}] running ")
                   for r in caplog.records), caplog.text
        release.set()
        for _ in range(200):
            if pool.status()["in_flight_count"] == 0:
                break
            await asyncio.sleep(0.02)
    finally:
        release.set()
        await pool.stop()


async def test_starting_recovers_everything_a_dead_pool_was_holding(q, monkeypatch):
    """Not just the slot names this pool is about to use — see
    `test_workers_queue.test_recovery_releases_rows_claimed_by_slots_that_no_longer_exist`."""
    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {}, raising=False)

    q.enqueue("s", "k")
    stranded = q.claim_next("worker-9")
    q.mark_running(stranded.id)

    pool = WorkerPool(q, slots=2, poll_idle_seconds=0.01)
    await pool.start()
    try:
        assert q.get(stranded.id).state == "queued"
    finally:
        await pool.stop()


async def test_the_scheduler_survives_a_broken_config(q, monkeypatch):
    """The regression: `interval` was assigned inside the try block.

    The `sleep` that uses it is outside, so the very first raise from
    `get_sources_config()` fell through to a `NameError` and killed the only
    task that enqueues work — silently, since the exception died with it.
    """
    calls = {"n": 0}

    def exploding_config():
        calls["n"] += 1
        raise RuntimeError("config is broken")

    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config", exploding_config, raising=False)

    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    await pool.start()
    try:
        await asyncio.sleep(0.2)
        assert calls["n"] >= 1, "the scheduler never read the config"
        # It sleeps for `interval` between passes, so what matters is that it
        # reached the sleep at all rather than dying on the way there.
        assert not pool._scheduler_task.done(), (
            "the scheduler task exited on a bad config read: "
            f"{pool._scheduler_task.exception() if pool._scheduler_task.done() else ''}")
    finally:
        await pool.stop()


def _age_of_watermark(q, source: str) -> float:
    from datetime import datetime, timezone
    stamp = q.wm_get(source, "last_enqueue_check")
    return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()


async def _one_pass(q, monkeypatch, outcome, cfg):
    import workers.sources as sources
    calls = []

    async def enqueue_if_due(queue, src_cfg):
        calls.append(src_cfg)
        return outcome

    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", enqueue_if_due=enqueue_if_due)},
                        raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {"s": cfg}, raising=False)
    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    await pool._scheduler_pass()
    return calls


async def test_a_declined_check_is_due_again_in_retry_seconds(q, monkeypatch):
    """The 900 s clock idled the loop: a poll that could not start a round
    (a promotion under observation) stamped the watermark like one that did,
    and the next look was a full interval later — ~12 h of a free loop over
    fifty rounds."""
    from datetime import datetime, timedelta
    import workers.sources as sources
    cfg = {"enabled": True, "interval_seconds": 900, "retry_seconds": 60}
    assert len(await _one_pass(q, monkeypatch, sources.DECLINED, cfg)) == 1
    age = _age_of_watermark(q, "s")
    assert 835 <= age <= 845, f"stamped {age:.0f}s ago; due again in {900 - age:.0f}s"
    assert await _one_pass(q, monkeypatch, sources.DECLINED, cfg) == [], "not inside the minute"
    # A minute later it is due, and the source is asked again.
    stamp = datetime.fromisoformat(q.wm_get("s", "last_enqueue_check"))
    q.wm_set("s", "last_enqueue_check", (stamp - timedelta(seconds=61)).isoformat())
    assert len(await _one_pass(q, monkeypatch, sources.DECLINED, cfg)) == 1


@pytest.mark.parametrize("outcome", [None, "enqueued", "declined-without-retry"])
async def test_every_other_outcome_advances_the_full_interval(q, monkeypatch, outcome):
    import workers.sources as sources
    cfg = {"enabled": True, "interval_seconds": 900, "retry_seconds": 60}
    if outcome == "declined-without-retry":
        outcome, cfg = sources.DECLINED, {"enabled": True, "interval_seconds": 900}
    await _one_pass(q, monkeypatch, outcome, cfg)
    assert _age_of_watermark(q, "s") < 5
    # ...and not due again yet.
    assert await _one_pass(q, monkeypatch, outcome, cfg) == []


async def test_a_broken_retry_seconds_costs_the_fast_retry_not_the_pass(q, monkeypatch):
    import workers.sources as sources
    cfg = {"enabled": True, "interval_seconds": 900, "retry_seconds": "soon"}
    await _one_pass(q, monkeypatch, sources.DECLINED, cfg)
    assert _age_of_watermark(q, "s") < 5


# ---------------------------------------------------------------------------
# Event-loop discipline
# ---------------------------------------------------------------------------


def test_no_source_blocks_the_event_loop_in_execute():
    """`execute` runs on the backend's one event loop.

    That loop serves every HTTP request and streams every chat turn, so a
    source that calls `subprocess.run` from it does not slow the pool down —
    it stops Lloyd answering. `automod_regression.execute` did exactly that,
    with two 900-second eval arms and a `git worktree add` between them, and
    the 109-second run in its history is 109 seconds of dead backend.

    The rule is mechanical: a blocking call inside an `async def execute` is a
    bug, and moving the body to a helper the coroutine hands to
    `asyncio.to_thread` is the fix.
    """
    import workers.sources as sources_pkg

    blocking = ("subprocess.run", "subprocess.check_output", "subprocess.call",
                "time.sleep(", "urlopen(")
    offenders = []
    for name, mod in sources_pkg.SOURCE_REGISTRY.items():
        execute = getattr(mod, "execute", None)
        if execute is None:
            continue
        src = inspect.getsource(execute)
        for pattern in blocking:
            if pattern in src:
                offenders.append(f"{name}.execute calls {pattern}")
    assert not offenders, "; ".join(offenders)


def test_every_registered_source_has_the_interface_the_pool_calls():
    import workers.sources as sources_pkg

    assert sources_pkg.SOURCE_REGISTRY, "no sources registered"
    for name, mod in sources_pkg.SOURCE_REGISTRY.items():
        assert getattr(mod, "NAME", None) == name
        assert inspect.iscoroutinefunction(mod.execute), f"{name}.execute is not async"
        assert inspect.iscoroutinefunction(mod.enqueue_if_due), \
            f"{name}.enqueue_if_due is not async"
        assert isinstance(getattr(mod, "DEFAULT_PRIORITY", None), int)


def test_the_pool_and_its_startup_hook_agree_on_the_default_slot_count():
    """They disagreed (4 in the class, 8 in the router), so "how many workers
    with no `workers.slots` set" had two answers depending on which you read."""
    import app.routers.workers as router

    class_default = inspect.signature(WorkerPool.__init__).parameters["slots"].default
    assert f'cfg.get("slots", {class_default})' in inspect.getsource(router.start_worker_pool)


# ---------------------------------------------------------------------------
# A run killed by a restart (#1137)
# ---------------------------------------------------------------------------


async def test_a_run_killed_by_a_pool_restart_is_recorded_under_its_logged_run_id(
        q, monkeypatch, caplog):
    """The death this item is about, through the real pool. `stop()` calls
    `task.cancel()` on the worker, `CancelledError` is a `BaseException`, and
    neither of `_run_item`'s two recording arms catches a `BaseException` — so
    the attempt ends with the queue row left `running` and no `runs` row at all.
    The next pool's startup sweep is the only thing that still knows it happened,
    and from that moment on the killed attempt is a queryable fact."""
    import workers.sources as sources

    started = asyncio.Event()

    async def execute(item):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"max_duration_seconds": 300}}, raising=False)
    q.enqueue("s", "k")

    caplog.set_level(logging.INFO, logger="lloyd-workers.pool")
    first = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await first.start()
    await asyncio.wait_for(started.wait(), timeout=10)
    await first.stop()

    assert q.list_runs() == [], "the killed attempt wrote a run row after all"
    assert q.get(1).state == "running", "the row was not left stranded"

    second = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await second.start()
    try:
        rows = [r for r in q.list_runs() if r["status"] == "interrupted"]
    finally:
        await second.stop()

    assert len(rows) == 1, "the startup sweep did not record the killed attempt"
    assert rows[0]["queue_id"] == 1
    assert rows[0]["duration_seconds"] > 0

    # The seam this item is actually about: the log named a run_id, and the row
    # is written under THAT id — so the logged-run_id-vs-`SELECT run_id FROM
    # runs` cross-check stops producing new logged-but-unrecorded runs. Before
    # the row carried its id, the sweep minted a fresh one and the run in the log
    # stayed missing from the table forever.
    logged = re.findall(r"run_id=(\S+)", caplog.text)
    assert logged, "the pool never logged the attempt starting"
    assert logged[0] == rows[0]["run_id"], (
        f"log named {logged[0]}, the table recorded {rows[0]['run_id']}")


# ── GET /api/workers/status carries the mitigation block (#703) ─────────────

async def _status_body(q, monkeypatch) -> dict:
    import json

    import app.routers.workers as W
    monkeypatch.setattr(W, "get_queue", lambda: q)
    monkeypatch.setattr(W, "get_pool", lambda: None)
    return json.loads((await W.workers_status()).body)


async def test_the_status_says_the_drill_never_ran_when_it_has_not(q, monkeypatch, tmp_path):
    import app.paths as paths
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", tmp_path / "absent.json")
    body = await _status_body(q, monkeypatch)
    assert body["mitigation"] == {"state": "never-run"}


async def test_an_unreadable_drill_state_is_reported_not_raised(q, monkeypatch, tmp_path):
    import app.paths as paths
    bad = tmp_path / "mitigation_drill.json"
    bad.write_text("{not json")
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", bad)
    body = await _status_body(q, monkeypatch)
    assert body["mitigation"]["state"] == "never-run"
    assert body["mitigation"]["error"]


async def test_the_status_carries_each_surfaces_last_measured_mitigation(q, monkeypatch, tmp_path):
    import app.paths as paths
    from app import mitigation_state
    state = tmp_path / "mitigation_drill.json"
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", state)
    mitigation_state.record(
        [{"surface": "session_cancel", "classification": "in-flight", "seconds": 0.021, "ok": True},
         {"surface": "pool_pause", "classification": "dispatch-only", "seconds": None, "ok": True}],
        at="2026-09-24T20:00:00+00:00")
    body = await _status_body(q, monkeypatch)
    # #2153: every surface entry now carries the aggregate over its history too.
    # This fixture records once, so the median IS that reading and n is 1 — the
    # exact-equality form is kept deliberately, because one more key here is one more
    # thing `/api/workers/status` sends on every call, and a null median for a
    # dispatch-only control is the honest answer rather than a missing measurement
    # (`seconds: None` already says a pause times no stop).
    # #2431 added `spaced_firings`: one reading is one firing. #2551 added
    # `distinct_pids`, and a fixture recorded by this test process has one writer.
    assert body["mitigation"] == {
        "session_cancel": {"classification": "in-flight", "seconds": 0.021,
                           "at": "2026-09-24T20:00:00+00:00",
                           "median_seconds": 0.021, "n": 1, "spaced_firings": 1,
                           "distinct_pids": 1},
        "pool_pause": {"classification": "dispatch-only", "seconds": None,
                       "at": "2026-09-24T20:00:00+00:00",
                       "median_seconds": None, "n": 1, "spaced_firings": 1,
                       "distinct_pids": 1},
    }


async def test_the_route_still_publishes_last_median_and_n_for_a_reading_with_no_pid(
        q, monkeypatch, tmp_path):
    """#2431 clause 5: the shape the route published before, still published.

    A hand-written reading carrying the four keys the pre-#2431 writer emitted —
    no `pid`, no `invocation`, no `history` — must still come back with its
    `classification`, `seconds` and `at`, `n: 1` and a usable `median_seconds`.
    This is the file that exists on the box right now: the change ships to a tree
    whose state file was written by the previous writer, and if the route went
    quiet, or reported n=0, on those bytes the drill series would restart from
    nothing at exactly the moment it is being re-observed.

    And the burst the route could not previously disown, published: 20 readings
    stamped inside ten seconds is `n: 20` AND `spaced_firings: 1`, so the owed
    check's `n >= 5` can no longer be satisfied by one process looping.
    """
    import app.paths as paths
    import json
    from app import mitigation_state

    state = tmp_path / "mitigation_drill.json"
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", state)

    state.write_text(json.dumps({"surfaces": {
        "session_cancel": {"classification": "in-flight", "seconds": 0.07,
                           "ok": True, "at": "2026-10-08T17:17:44+00:00"}}}),
        encoding="utf-8")
    legacy = (await _status_body(q, monkeypatch))["mitigation"]["session_cancel"]
    assert (legacy["classification"], legacy["seconds"], legacy["at"]) == (
        "in-flight", 0.07, "2026-10-08T17:17:44+00:00"), legacy
    assert (legacy["n"], legacy["median_seconds"], legacy["spaced_firings"]) == (
        1, 0.07, 1), f"a pre-#2431 reading reads as {legacy}"
    assert legacy["distinct_pids"] == 0, (
        "a reading with no pid has no writer to count, and #2551 published a count "
        "that says 0 rather than one that raises or guesses 1"
    )

    for i in range(20):
        mitigation_state.record(
            [{"surface": "session_cancel", "classification": "in-flight",
              "seconds": 0.2, "ok": True}],
            at=f"2026-10-08T17:17:{40 + i // 2:02d}+00:00")
    burst = (await _status_body(q, monkeypatch))["mitigation"]["session_cancel"]
    assert (burst["n"], burst["spaced_firings"]) == (20, 1), (
        f"20 readings inside ten seconds published {burst}: `n` is the readings, "
        "`spaced_firings` is the firings they could have come from, and a check "
        "that wants five hourly firings has to read the second"
    )
    assert burst["at"] == "2026-10-08T17:17:49+00:00", (
        "the newest reading is still the one published beside the counts"
    )
    assert burst["distinct_pids"] == 1, (
        f"those twenty readings were written by this one test process and must "
        f"publish one writer: {burst}"
    )


async def test_the_route_publishes_how_many_pids_wrote_a_surfaces_readings(
        q, monkeypatch, tmp_path):
    """`GET /api/workers/status` makes a multi-pid burst visible in the bytes (#2551).

    `spaced_firings` says 1 for a burst, which is what stopped #2431's `n >= 5` from
    being satisfied by 20 rows. It was not enough. The file this item was filed over
    held 20 readings per surface from **20 distinct pids** inside 22 seconds —
    `scripts/mitigation_drill.py`'s synthetic pool runs the maintenance seat, so every
    drill spawned a drill — and spacing cannot tell twenty processes drilling each
    other from one process looping: both are one cluster of stamps.

    So the route publishes a third count, and it has to be the number that separates
    the two readings that are otherwise identical. The node above and this one are the
    same shape — 20 readings, `spaced_firings: 1` — and the only thing that tells them
    apart is 1 writer there against 20 here, which is precisely the live reading the
    item says must stop reproducing: `n: 20, spaced_firings: 1` with 20 distinct pids
    inside one minute.

    The pids are rewritten into the file rather than faked in `record`, because what
    the route reports is what the BYTES say — the same rule #2431 pinned for a reading
    with no pid at all.
    """
    import app.paths as paths
    import json
    from app import mitigation_state

    state = tmp_path / "mitigation_drill.json"
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", state)
    mitigation_state.record(
        [{"surface": "session_cancel", "classification": "in-flight",
          "seconds": 0.2, "ok": True} for _ in range(20)], path=state)
    doc = json.loads(state.read_text(encoding="utf-8"))
    hist = doc["surfaces"]["session_cancel"]["history"]
    assert len(hist) == 20, "the fixture has to hold twenty readings to count over"
    for i, r in enumerate(hist):
        r["pid"] = 4_100_000 + i
        r["ppid"] = 4_000_000
    state.write_text(json.dumps(doc), encoding="utf-8")

    sec = (await _status_body(q, monkeypatch))["mitigation"]["session_cancel"]
    assert (sec["n"], sec["spaced_firings"], sec["distinct_pids"]) == (20, 1, 20), (
        f"a 20-pid burst must publish n 20, spaced_firings 1 and 20 distinct writers: "
        f"{sec}"
    )


async def test_the_status_median_is_the_history_and_not_the_last_drill(q, monkeypatch, tmp_path):
    """#2153 clause 4's other half: the route publishes the aggregate, so the
    number an operator reads is the control's typical stop-time and not whatever
    the newest drill happened to measure.

    Five readings at 0.010 … 0.050 s, then a sixth at 9 s. `seconds` — the latest
    reading — moves to 9.0; `median_seconds` does not, because six values median
    to the mean of their middle pair, (0.030 + 0.040) / 2 = 0.035, and one slow
    drill is not a regression in the control. Read the latest value instead of
    the median and this goes red on 0.035 against 9.0, which is the whole
    difference between the two numbers.
    """
    import app.paths as paths
    from app import mitigation_state

    state = tmp_path / "mitigation_drill.json"
    monkeypatch.setattr(paths, "MITIGATION_DRILL_STATE", state)
    for i, seconds in enumerate((0.010, 0.020, 0.030, 0.040, 0.050), start=1):
        mitigation_state.record(
            [{"surface": "session_cancel", "classification": "in-flight",
              "seconds": seconds, "ok": True}], at=f"2026-10-0{i}T00:00:00+00:00")
    mitigation_state.record(
        [{"surface": "session_cancel", "classification": "in-flight",
          "seconds": 9.0, "ok": True}], at="2026-10-06T00:00:00+00:00")

    entry = (await _status_body(q, monkeypatch))["mitigation"]["session_cancel"]
    assert entry["median_seconds"] == pytest.approx(0.035), entry
    assert entry["n"] == 6, "six drills recorded, six counted"
    assert entry["seconds"] == 9.0, "the latest reading is still published beside it"


# ---------------------------------------------------------------------------
# #1550 — the alarm's pause verdict is the database's, not this process's
#
# An operator pause is persisted (`29d88695`) precisely so a restart cannot
# resume a pool a person stopped. The same durability is what makes it invisible:
# a 16.5 h hold on 2026-09-24/25 produced eight `autonomy scheduler may be
# stalled` alerts and not one mention of the pause, because the alarm read
# nothing but queue ages and task files. These tests pin where the alert's answer
# comes from.
# ---------------------------------------------------------------------------


def _age_a_queued_row(q, *, age_min: int) -> int:
    """A queued scheduled-task row `age_min` minutes old, by hand.

    Raw SQL because the age IS the fixture: `enqueue` stamps `enqueued_at` with
    the wall clock. 990 min is the item's queue row 510, eleven times the
    starving threshold (3 x `max_duration_seconds` = 90 min at the 1800 s the
    tests below pass in).
    """
    import datetime as _dt
    import sqlite3
    row_id = q.enqueue(source="scheduled-task", kind="autonomy-task",
                       payload={"task_id": 510})
    aged = (_dt.datetime.now(_dt.timezone.utc)
            - _dt.timedelta(minutes=age_min)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (aged, row_id))
        conn.commit()
    return row_id


def _hold_operator_pause(q, *, hours: float) -> str:
    """Pause as an operator, then wind the persisted row's `updated_at` back.

    Only the timestamp is wound back — `pause()` and its `wm_set` are the real
    writers, so the row is the production one in every other respect. That is
    what makes the assertion below a test of provenance: a fix that read the
    pause from process memory, or stamped its own start instant, could not report
    16.5 h for a pool that has existed for milliseconds.
    """
    import datetime as _dt
    import sqlite3
    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE
    WorkerPool(q, slots=1).pause(True)
    since = (_dt.datetime.now(_dt.timezone.utc)
             - _dt.timedelta(hours=hours)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? "
                     "WHERE source=? AND key=?", (since, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
        conn.commit()
    return since


def _hold_pause(q, kind: str, *, held_for_hours: float = 0.0,
                lease_age_s: float | None = None) -> str:
    """Take a durable hold of `kind` (`person` / `machine`) and age its two rows.

    Both rows come from the real writer — `WorkerPool.pause(..., holder_kind=kind)`
    — and only their `updated_at` stamps are wound back, so each is the production
    row in every other respect. `held_for_hours` ages the HOLD (the instant
    `paused_since` reports); `lease_age_s` ages the LEASE. The two are separate
    arguments because the whole of #2498 is that the two rows can disagree: the
    2026-10-09 halt was 20 h old and unrefreshed for 20 h, while a live harness's
    window is 30 s old and refreshed 30 s ago. Returns the hold's start instant.
    """
    import datetime as _dt
    import sqlite3

    from workers.pool import PAUSE_WM_HOLDER_KEY, PAUSE_WM_KEY, PAUSE_WM_SOURCE
    now = _dt.datetime.now(_dt.timezone.utc)
    WorkerPool(q, slots=1).pause(True, holder_kind=kind)
    since = (now - _dt.timedelta(hours=held_for_hours)).isoformat()
    lease = (now - _dt.timedelta(seconds=lease_age_s)).isoformat() \
        if lease_age_s is not None else since
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? "
                     "WHERE source=? AND key=?", (since, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
        conn.execute("UPDATE watermarks SET updated_at=? "
                     "WHERE source=? AND key=?", (lease, PAUSE_WM_SOURCE,
                                                  PAUSE_WM_HOLDER_KEY))
        conn.commit()
    return since


def _forget_holder_kind(q) -> None:
    """Delete the holder row, leaving the hold exactly as a pre-#2498 build wrote it."""
    import sqlite3

    from workers.pool import PAUSE_WM_HOLDER_KEY, PAUSE_WM_SOURCE
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("DELETE FROM watermarks WHERE source=? AND key=?",
                     (PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
        conn.commit()


def _recording_announce(calls: list[dict]):
    """A stand-in for the guardian fan-out that COUNTS, so a log-only change cannot
    pass an announcement clause.

    Called with the real route's shape — `workers.dispatch_watch.guardian_announce
    (title, body, level)`, which is what `workers/pool.py` reaches for when a test has
    not installed this — and returning the same empty receipt the real route returns
    when its `Notifier` reports itself not `external`.
    """
    def _announce(title: str, body: str, level: str) -> dict:
        calls.append({"title": title, "body": body, "level": level})
        return {}
    return _announce


def _cleared_announce_floor(q) -> None:
    """Forget that any boot has announced, so the next boot is judged as a first boot.

    The floor is durable state (#2773 clause 3), which means the three cases of
    `test_a_boot_over_an_inherited_hold_...` sharing one queue would announce once and
    suppress twice without this between them. It deletes the ROW the way
    `_forget_holder_kind` does, not a process attribute: a fixture that reset a field
    would pass a floor that could not survive a restart, which is the whole clause.
    """
    import sqlite3

    from workers.pool import PAUSE_ANNOUNCE_WM_KEY, PAUSE_WM_SOURCE
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("DELETE FROM watermarks WHERE source=? AND key=?",
                     (PAUSE_WM_SOURCE, PAUSE_ANNOUNCE_WM_KEY))
        conn.commit()


def _code_only_source(module) -> str:
    """`module`'s source with every docstring and comment removed.

    A test that bans a name from a file is really banning it from the file's CODE:
    prose is where a module explains what it declined to do, and `workers/pool.py`
    names `harness.prefix_miss.announce_voice` in a docstring precisely to say it does
    NOT read it. Banning the substring across the whole file would pass a real
    `get_config()["harness"]["prefix_miss"]` line the moment somebody added an
    explanation next to it — so the tree is parsed, each docstring dropped, and the
    rest re-emitted (`ast.unparse` drops comments on its own).
    """
    import ast

    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def _announce_stamp(q) -> bool:
    """Is there an announce-floor row at all? True means a boot has told somebody."""
    from workers.pool import PAUSE_ANNOUNCE_WM_KEY, PAUSE_WM_SOURCE
    return q.wm_updated_at(PAUSE_WM_SOURCE, PAUSE_ANNOUNCE_WM_KEY) is not None


def _names_the_lease_age(text: str, age_s: float, tol_s: float = 5.0) -> bool:
    """Whether `text` quotes the lease age a release judged stale.

    The pool prints an age as `{:.0f} s`, and the seconds between winding a row back
    and reading it are the boot's own, so this is a tolerance over the `N s` figures in
    the text rather than a fixed string — `"900 s" in text` would fail on a slow box
    and say nothing about the change.
    """
    return any(abs(float(found) - age_s) <= tol_s
               for found in re.findall(r"(\d+) s", text))


async def test_the_boot_announcement_takes_the_workers_route_and_adds_no_key(q, monkeypatch):
    """#2773's routing, pinned: the fan-out is `workers`' own, and voice stays off.

    The item proposed `app/prefix_miss.py:418`, but that `_announce` reads
    prefix_miss's own `_cfg`, including `harness.prefix_miss.announce_voice`
    (`config.yaml:648`) — reading a `harness.prefix_miss.*` key from `workers/pool.py`
    would be the wrong coupling, and adding a pool-side voice switch is the new key the
    item forbids. `workers` already has its route: `service_probe.guardian_announce`
    builds its `Notifier` with `voice=False` (`workers/service_probe.py:254`), so voice
    is off BY CONSTRUCTION and no key decides it — the same conclusion Alan's
    2026-10-15 owed-check ruling reaches from the other direction (journal + toast, not
    voice). `tests/test_service_probe.py:174` already pins that the pool wires exactly
    that callable for the scheduler's probe; this pins the boot path does too.
    """
    from workers import service_probe

    # 1. With no seam installed, the default resolves to the workers route — the same
    #    callable the scheduler's service probe announces through.
    pool = WorkerPool(q, slots=1)
    assert pool._pause_announce_seam() is dispatch_watch.guardian_announce, (
        "the boot announcement is not on the route the pool already uses")
    # `dispatch_watch.guardian_announce` is a wrapper that imports
    # `service_probe.guardian_announce` INSIDE its body (workers/dispatch_watch.py:368),
    # so identity cannot be the test — delegation is. Patching the far end and calling
    # the near end is what proves the boot's call lands on `workers`' route and its
    # `voice=False` constructor, not on a second copy of a shim.
    delegated: list[dict] = []
    monkeypatch.setattr(service_probe, "guardian_announce",
                        _recording_announce(delegated))
    dispatch_watch.guardian_announce("t", "b", "warning")
    assert len(delegated) == 1, delegated
    # 3. The ban has to be on the CODE. `workers/pool.py` names
    # `harness.prefix_miss.announce_voice` in a docstring to explain why it does not
    # read that key, so a substring ban over the file bans the explanation and would
    # pass the coupling: a later `get_config()["harness"]["prefix_miss"]` line is the
    # thing to catch. Docstrings and comments are stripped, then the rest is searched.
    code = _code_only_source(inspect.getmodule(WorkerPool))
    assert "announce_voice" not in code, (
        "workers/pool.py now reads prefix_miss's voice key")
    assert "prefix_miss" not in code, (
        "workers/pool.py now imports or reaches the app-layer fan-out")

    # 2. And the boot path resolves the seam through the MODULE attribute on every
    #    call, so this patch is the route being exercised and not a copy taken at
    #    import time.
    seen: list[dict] = []
    monkeypatch.setattr(dispatch_watch, "guardian_announce",
                        _recording_announce(seen))
    _hold_pause(q, "person", held_for_hours=3.0)
    _cleared_announce_floor(q)
    booted = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await booted.start()
    try:
        assert len(seen) == 1, ("start() did not go through dispatch_watch's attribute",
                                seen)
    finally:
        await booted.stop()


async def _starving_alerts(q, monkeypatch, tmp_path):
    """One real scheduler-loop pass over `q`; returns the stall alerts it posted.

    The pass is the loop's own order — `fleet_watchdog.tick` (the alarms, seated on
    the loop itself by #1682) and then `enqueue_if_due` (the dispatch half) — because
    the starving clause is not in the dispatch call any more: a test that ran only
    `enqueue_if_due` would see no alert and would be measuring the split, not the
    alarm.

    The task dir is pointed at an EMPTY directory, so the alert under test can
    only be the starving clause: with no task files neither `overdue` nor the
    `next_run` scan has anything to name. That isolation is load-bearing here —
    the alternative is a tick that scans and re-arms the LIVE board.

    The engine-build arm is replaced for this helper only. A fresh queue has no
    recorded build, so its first tick can report the live engine's current DRIFT
    and add an unrelated alert to an assertion about the stall clause. The arm's
    own tests call the real `_check_engine_build` directly; replacing it here
    isolates this helper without disabling DRIFT detection in production.

    "Fresh process" has meant both halves of the due-ness instant since #2662. The
    `_state` patch below clears the in-process one, but the instant's cooldown now also
    lives in this very queue's watermark table, which is exactly what survives a
    restart — and this file's caller asks twice over ONE `q` fixture
    (`test_a_pool_built_fresh_on_a_paused_database_alerts_by_the_pause`: paused alert,
    then the resumed control), so a second call that left the row in place would be a
    process that had already alerted and must stay silent. That hold is the behaviour
    #2662 installs, tested in tests/test_fleet_watchdog.py; here it would read as the
    resume falling back to the age-only sentence never happening. Cleared through the
    queue's public API, the same API the alarm reads.
    """
    from app import autonomy
    import workers.fleet_watchdog as fw
    import workers.sources.scheduled_task as st
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", tmp_path / "tasks")
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    (tmp_path / "tasks").mkdir(exist_ok=True)
    monkeypatch.setattr(st, "_vllm_healthy", lambda *a, **k: True)
    monkeypatch.setattr(fw, "_state", {**fw._state, "unparseable_scan_at": None,
                                       "stall_streak": fw._STALL_ALARM_TICKS,
                                       "stall_alerted_at": None,
                                       "nextrun_streak": 0,
                                       "nextrun_alerted_at": None})
    q.wm_delete(fw.NAME, fw._STALL_WM_KEY)
    alerts: list[str] = []

    async def _capture(msg):
        alerts.append(msg)

    async def _isolated_engine_build(*_args, **_kwargs):
        return None

    monkeypatch.setattr(fw, "_alert", _capture)
    monkeypatch.setattr(fw, "_check_engine_build", _isolated_engine_build)
    await fw.tick(q)
    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})
    return alerts


async def test_a_pool_built_fresh_on_a_paused_database_alerts_by_the_pause(
        q, monkeypatch, tmp_path):
    """Clause 2: the restart analogue still produces the pause-named alert.

    The pause is taken by one pool and the alert is produced after a SECOND
    `WorkerPool` is constructed over the same database — the way a backend
    restart leaves it — with the first pool dropped. `_load_operator_pause` is
    the only thing that could carry the hold across that gap, and the alert must
    agree with it rather than with whatever the new process happened to remember.
    The control at the end is what makes the first assertion non-vacuous: the
    same fresh pool, resumed, must go back to the age-only sentence.
    """
    _age_a_queued_row(q, age_min=990)
    since = _hold_operator_pause(q, hours=16.5)

    fresh = WorkerPool(q, slots=1)
    assert fresh.paused_by == ["operator"], "the restart analogue lost the hold"
    assert fresh.paused_since == since, (
        f"status() does not report the persisted pause instant: {fresh.status()}")

    alerts = await _starving_alerts(q, monkeypatch, tmp_path)
    assert all("Engine build drift" not in alert for alert in alerts), (
        f"an unrelated engine-drift alert contaminated the stall assertion: {alerts}")
    assert len(alerts) == 1, alerts
    msg = alerts[0]
    assert "operator" in msg, f"the alert does not name the pause: {msg}"
    assert "16.5 h" in msg, f"the alert does not state the held duration: {msg}"
    assert since in msg, f"the alert does not quote the pause instant: {msg}"
    assert "oldest claimable queue item is 990 min old" in msg, msg

    fresh.pause(False)
    alerts = await _starving_alerts(q, monkeypatch, tmp_path)
    assert alerts == ["autonomy scheduler may be stalled: "
                      "oldest claimable queue item is 990 min old"], (
        f"after the resume the alert must fall back to today's text: {alerts}")


#: ── #1554: the run record carries its scratchpad tally ───────────────────────
#:
#: Step 1 of #1554 asks whether scratchpad write-rate predicts an outcome. That is
#: only a query if the number is on the run row: `meta_json.scratchpad` joined to
#: `runs.status` over `duration_seconds` is the whole experiment, and no new
#: instrument is needed. A run that wrote nothing records zeros rather than an
#: absent key, because a missing key is a question a later reader has to guess at —
#: and "the scratchpad never caught on" and "nobody recorded" look identical in a
#: count of nulls.
#:
#: The source below writes the notes through the real `app.scratchpad.append` and
#: registers its session through the real `app.sessions_io.note_run_session`, so the
#: test crosses the seam the feature actually uses: the pool reads totals back from
#: disk at record time, which is the only thing that can be true when the append
#: happens in another process.


@pytest.fixture
def scratch_root(tmp_path, monkeypatch):
    import app.scratchpad as sp
    root = tmp_path / "data"
    monkeypatch.setattr(sp, "DATA_ROOT", root)
    return root


async def test_a_finished_run_records_its_scratchpad_writes_beside_duration(
        q, monkeypatch, scratch_root):
    """Clause 5. The source writes three notes totalling a known byte count for the
    session it registers, and the run row has to say exactly that, next to the
    duration the rate is divided by."""
    import app.scratchpad as sp
    from app.sessions_io import note_run_session

    sid = "worker:s:aaa111"

    async def execute(item):
        note_run_session(sid)                    # what the worker driver does
        for text in ("ruled out the 4k window", "hypothesis: kv gate", "next: 8k"):
            sp.append(sid, text)
        return {"summary": "did the thing"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = json.loads(runs[0]["meta_json"])
    assert meta["session_ids"] == [sid], meta
    sp_meta = meta["scratchpad"]
    assert sp_meta["writes"] == 3, sp_meta
    assert sp_meta["bytes"] == len(
        "ruled out the 4k window") + len("hypothesis: kv gate") + len("next: 8k"), sp_meta
    assert sp_meta["sessions"] == 1, sp_meta
    assert runs[0]["duration_seconds"] is not None, (
        "the tally is meant to be divided by this; a run row without it cannot "
        "answer writes-per-active-hour")


async def test_a_run_that_never_used_the_scratchpad_records_zeros(
        q, monkeypatch, scratch_root):
    """The control arm of the same query. Two thirds of the fleet will never touch
    the tool, and if their rows simply omit the key then "no correlation" and "no
    data" are the same shape — the ambiguity that made the earlier autonomy
    telemetry unreadable."""
    async def execute(item):
        return {"summary": "no notes taken"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = json.loads(runs[0]["meta_json"])
    assert meta["scratchpad"] == {"writes": 0, "bytes": 0, "sessions": 0}, meta


async def test_a_timed_out_run_still_records_how_much_it_had_externalised(
        q, monkeypatch, scratch_root):
    """The population the item is about. A run killed at its cap is the row whose
    write-rate means something — how much had it written down by the moment it died
    is the comparison — and this branch is where that row is written. The 1 s window
    is the pool's real timeout path, the same one #1050's tests drive."""
    import app.scratchpad as sp
    from app.sessions_io import note_run_session

    sid = "worker:s:tim101"

    async def execute(item):
        note_run_session(sid)
        sp.append(sid, "halfway through the corpus, still on pass 2")
        await asyncio.sleep(5)                   # past the 1 s pool timeout
        return {"summary": "never reaches here"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute),
                            cfg={"max_duration_seconds": 1})
    meta = json.loads(runs[0]["meta_json"])
    assert meta["pool_timeout"] is True, meta
    assert meta["scratchpad"]["writes"] == 1, meta
    assert meta["scratchpad"]["bytes"] == len(
        "halfway through the corpus, still on pass 2"), meta


async def test_a_totals_failure_never_loses_the_run_record(q, monkeypatch, scratch_root):
    """The tally is a reader of someone else's file, on the way to writing this
    row. If it ever raises, the run's own record must still be written: a run that
    died is the run whose tally we most want and least want to lose, and losing the
    whole row to save a key is the wrong trade."""
    import app.scratchpad as sp

    def _boom(session_ids):
        raise RuntimeError("data root unreadable")

    monkeypatch.setattr(sp, "summarize", _boom, raising=False)
    # `summarize` is imported inside the helper, so patch the attribute it resolves.
    monkeypatch.setattr("app.scratchpad.summarize", _boom, raising=False)

    async def execute(item):
        return {"summary": "still recorded"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert runs[0]["status"] == "success", runs[0]
    assert json.loads(runs[0]["meta_json"])["scratchpad"] == {
        "writes": 0, "bytes": 0, "sessions": 0}


# ── dispatch watermark pair: attempt vs clean return (#1681) ───────────────
#
# `last_enqueue_check` is the interval clock and has to advance whatever the
# call does, or a source raising every tick is retried every tick. That is why
# it cannot also be the signal that dispatch works — which is what
# `workers/dispatch_watch.py` reads, and what the tests below pin from either side of
# the swallow at `workers/pool.py`. (#1681 brought the first four; #3061 added the
# per-process-grace and downtime nodes, and the count is deliberately not kept as a
# claim that the next edit has to maintain.)


async def _one_pass_with(q, monkeypatch, *, raiser, cfg, repoll=False):
    """Run one scheduler pass over a single source named `s`.

    `raiser` is the point of these tests: `_one_pass` above can only return an
    outcome, so the raise path — the one the whole item is about — had no test
    and no harness. `repoll` puts REPOLL_ON_COMPLETE on the fake source, which
    is what makes `_repoll_on_complete` re-arm the attempt stamp to the epoch.
    """
    import workers.sources as sources

    async def enqueue_if_due(queue, src_cfg):
        if raiser:
            raise RuntimeError("ImportError inside the alarm code")
        return None

    monkeypatch.setattr(
        sources, "SOURCE_REGISTRY",
        {"s": SimpleNamespace(NAME="s", enqueue_if_due=enqueue_if_due,
                              REPOLL_ON_COMPLETE=repoll)},
        raising=False)
    monkeypatch.setattr(sources, "get_sources_config", lambda: {"s": cfg},
                        raising=False)
    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    return pool, await pool._scheduler_pass()


async def test_a_raising_enqueue_advances_the_attempt_stamp_only(q, monkeypatch):
    """Clause 1: the swallow stamps the interval clock and leaves the clean
    stamp alone, which is the only way the two can disagree — and a source
    that raises on every tick must read OLDER, never fresher, than one merely
    between intervals."""
    cfg = {"enabled": True, "interval_seconds": 60}
    pool, _ = await _one_pass_with(q, monkeypatch, raiser=True, cfg=cfg)
    assert pool._dispatch_watch is None, "the tick belongs to the loop, not the pass"

    await pool._watch_dispatch()
    row = pool._dispatch_watch.rows()["s"]
    # `pending`, not `unmeasured`: the attempt stamp proves the pool is ASKING and
    # the missing clean stamp proves the answer is not arriving. Before this pair
    # existed there was no state to distinguish that from a healthy source —
    # `unmeasured` is a source with neither stamp, which is what a fresh install
    # reports and what silence about a dead dispatcher used to look like.
    assert row["state"] == dispatch_watch.STATE_PENDING, row
    assert row["stalled"] is False, row
    assert q.wm_get("s", "last_enqueue_check") is not None, (
        "the interval clock stopped, so a raising source is retried every tick")
    assert q.wm_get("s", dispatch_watch.OK_WM_KEY) is None, (
        "a raise was recorded as a clean return")

    age = _age_of_watermark(q, "s")
    assert age < 5, f"attempt stamp should be ~now, is {age:.0f}s old"


async def test_a_clean_return_advances_the_success_stamp_in_all_three_forms(
        q, monkeypatch):
    """Clause 2: None, an enqueue result and DECLINED are three different
    returns and all three prove the call ran, so all three stamp. DECLINED
    matters most: it is the one outcome whose ATTEMPT stamp is back-dated, so
    it is the case where the two stamps deliberately differ."""
    import workers.sources as sources
    from datetime import datetime

    for label, outcome in (("none", None), ("declined", sources.DECLINED)):
        q.wm_set("s", dispatch_watch.OK_WM_KEY, "2020-01-01T00:00:00+00:00")
        # Both stamps back to an old day first: the first pass through the loop
        # stamps the attempt clock at `now`, and the interval arithmetic would
        # otherwise skip the second pass as not-yet-due and leave the success
        # stamp at 2020 — which is the right behaviour for a real source and the
        # wrong result for this assertion.
        q.wm_set("s", "last_enqueue_check", "2020-01-01T00:00:00+00:00")

        async def enqueue_if_due(queue, src_cfg):
            return outcome

        monkeypatch.setattr(
            sources, "SOURCE_REGISTRY",
            {"s": SimpleNamespace(NAME="s", enqueue_if_due=enqueue_if_due)},
            raising=False)
        monkeypatch.setattr(
            sources, "get_sources_config",
            lambda: {"s": {"enabled": True, "interval_seconds": 900,
                           "retry_seconds": 60}}, raising=False)
        pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
        await pool._scheduler_pass()

        ok = datetime.fromisoformat(q.wm_get("s", dispatch_watch.OK_WM_KEY))
        age = (datetime.now(timezone.utc) - ok).total_seconds()
        assert age < 5, f"{label}: success stamp is {age:.0f}s old, should be now"
        if label == "declined":
            assert _age_of_watermark(q, "s") > 800, (
                "the DECLINED back-dating that clause 1 depends on has moved")
            assert age < _age_of_watermark(q, "s"), (
                "the clean stamp must not be back-dated too; it is the only "
                "stamp that says the call worked")


async def test_the_watch_runs_from_the_loop_seat_and_names_a_stalled_source(
        q, monkeypatch, caplog):
    """Clause 3: the reader sits beside _maybe_sweep_poisoned/_probe_services,
    outside the try that swallows a raising pass, and calls a source stalled
    once its clean stamp passes 3x its own interval."""
    src = inspect.getsource(WorkerPool._scheduler_loop)
    watch_at = src.index("await self._watch_dispatch()")
    pass_at = src.index("await self._scheduler_pass()")
    try_at = src.index("try:")
    assert watch_at < pass_at, "the reader runs after the pass it measures"
    assert watch_at < try_at or watch_at > src.index("except Exception"), \
        "the reader is inside the try that can skip the pass"
    loop_src = inspect.getsource(WorkerPool._watch_dispatch)
    assert "except Exception" in loop_src, "the seat's never-raises contract"

    cfg = {"enabled": True, "interval_seconds": 60}
    pool, _ = await _one_pass_with(q, monkeypatch, raiser=True, cfg=cfg)
    from datetime import datetime, timedelta
    old = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    q.wm_set("s", dispatch_watch.OK_WM_KEY, old)

    pool._dispatch_watch = dispatch_watch.DispatchWatch(
        queue=q, sources=lambda: {"s": cfg}, announce=None,
        repoll=set())
    row = pool._dispatch_watch.rows()["s"]
    assert row["stalled"] is True, row
    assert row["state"] == dispatch_watch.STATE_STALLED, row
    assert row["threshold_seconds"] == 180.0, row
    assert row["age_seconds"] > 180, row

    # Fresh inside the window: the same source, one tick younger in effect.
    q.wm_set("s", dispatch_watch.OK_WM_KEY,
             datetime.now(timezone.utc).isoformat())
    row = pool._dispatch_watch.rows()["s"]
    assert row["stalled"] is False and row["state"] == dispatch_watch.STATE_OK, row


async def test_the_watch_is_silent_on_a_re_armed_or_disabled_source(q, monkeypatch):
    """Clause 4: two states that make the ATTEMPT stamp meaningless, and one of
    them is a trap the fix would have walked straight into.
    _repoll_on_complete back-dates `last_enqueue_check` to the epoch for a
    source with REPOLL_ON_COMPLETE, so a reader watching that stamp would call
    autocode stalled for the whole of its next interval after every run. A
    source disabled in config is skipped before either stamp is written, so its
    stamps go stale forever."""
    from datetime import datetime, timedelta
    cfg = {"enabled": True, "interval_seconds": 900}

    pool, _ = await _one_pass_with(q, monkeypatch, raiser=False, cfg=cfg,
                                   repoll=True)
    q.wm_delete("s", "last_enqueue_check")
    q.wm_set("s", "last_enqueue_check",
             datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat())
    q.wm_delete("s", dispatch_watch.OK_WM_KEY)
    watch = dispatch_watch.DispatchWatch(
        queue=q, sources=lambda: {"s": cfg}, announce=None, repoll={"s"})
    row = watch.rows()["s"]
    assert row["repoll_on_complete"] is True, row
    assert row["stalled"] is False, row
    assert row["state"] == dispatch_watch.STATE_UNMEASURED, row
    assert "re-arm" in row["detail"], row

    # The same two stamps, without the declaration: `never_succeeded`, and
    # stalled. So the exemption above is doing real work on the state the epoch
    # stamp would otherwise produce, and is not a blanket silence — a repoll
    # source with a clean stamp that has gone stale IS still called stalled, the
    # first branch of `verdict` running before this one.
    # The same two stamps on a source that does NOT re-arm: the epoch attempt
    # stamp reads as "raised for 57 years", so the exemption above is doing real
    # work on exactly the state that stamp produces, and is not a blanket
    # silence — `plain` is the false positive clause 4 exists to prevent.
    plain = dispatch_watch.DispatchWatch(
        queue=q, sources=lambda: {"s": cfg}, announce=None, repoll=set())
    assert plain.rows()["s"]["stalled"] is True, plain.rows()["s"]
    assert (plain.rows()["s"]["state"]
            == dispatch_watch.STATE_NEVER_SUCCEEDED), plain.rows()["s"]

    # The state the re-arm actually leaves a WORKING repoll source in: attempt
    # stamp at the epoch, clean stamp seconds old, because the re-arm follows a
    # run and a run means the enqueue returned cleanly.
    q.wm_set("s", dispatch_watch.OK_WM_KEY, datetime.now(timezone.utc).isoformat())
    row = watch.rows()["s"]
    assert row["stalled"] is False and row["state"] == dispatch_watch.STATE_OK, row

    # And a re-armed source whose clean stamp DOES go stale is still caught: the
    # exemption covers the meaningless stamp, never the meaningful one.
    q.wm_set("s", dispatch_watch.OK_WM_KEY,
             (datetime.now(timezone.utc) - timedelta(seconds=3000)).isoformat())
    assert watch.rows()["s"]["stalled"] is True, watch.rows()["s"]
    q.wm_set("s", dispatch_watch.OK_WM_KEY, datetime.now(timezone.utc).isoformat())

    # Disabled, with a stamp two days old: not judged at all.
    q.wm_set("s", dispatch_watch.OK_WM_KEY,
             (datetime.now(timezone.utc) - timedelta(days=2)).isoformat())
    off = dispatch_watch.DispatchWatch(
        queue=q, sources=lambda: {"s": {**cfg, "enabled": False}},
        announce=None, repoll=set())
    row = off.rows()["s"]
    assert (row["stalled"] is False
            and row["state"] == dispatch_watch.STATE_DISABLED), row

    # And the ticks over a stall: the first one in this process says nothing, the
    # second announces once, later ones stay quiet, and the recovery is announced
    # when it comes — a steady fault must not become a recurring alarm. On the
    # 60-second source, which is `scheduled-task`'s real shape: 200 s old is
    # past its 180 s threshold, where the same stamp is inside the 900 s cfg
    # used by every block above.
    #
    # The leading empty tick is #3061: this is the boot shape — a watch built after
    # the stamps were already old — and the first measurement it takes cannot tell
    # a broken dispatcher from a restarted one. It used to be `len(...) == 1` here,
    # asserting the burst as correct.
    #
    # The attempt stamp is re-stamped first because the blocks above left it at the
    # epoch for the REPOLL_ON_COMPLETE case. `live` runs without that declaration, and
    # a clean stamp AND an attempt stamp both past the window is the downtime verdict
    # #3061 adds, not a stall — so leaving the epoch stamp here would have set a scene
    # of a pool that was never asking, which is not the fault this sequence is about.
    q.wm_set("s", "last_enqueue_check", datetime.now(timezone.utc).isoformat())
    q.wm_set("s", dispatch_watch.OK_WM_KEY,
             (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat())
    said = []
    live = dispatch_watch.DispatchWatch(
        queue=q, sources=lambda: {"s": {"enabled": True, "interval_seconds": 60}},
        announce=lambda *a: said.append(a), repoll=set())
    assert live.tick() == [], (
        "the measurement that merely FOUND a stall announced it, which on a restart "
        "is an announcement about the process that just died")
    assert len(live.tick()) == 1
    assert live.tick() == [] and live.tick() == []
    q.wm_set("s", dispatch_watch.OK_WM_KEY, datetime.now(timezone.utc).isoformat())
    assert len(live.tick()) == 1
    assert [s[2] for s in said] == ["warn", "info"], said


# ── a boot must be silent: the per-process grace (#3061) ────────────────────
#
# `_scheduler_loop` calls `_watch_dispatch()` three lines before `_scheduler_pass()`
# writes the first stamp of any kind, so the watch a process builds on its first tick
# judges stamps the PREVIOUS process left, and their age measures how long that one was
# alive. Correlating the retained `server.err*` files over 2026-10-16 05:55 →
# 2026-10-19 23:07: 50 pool starts, 34 stall events, 28 of them within 60 s of a
# "Worker pool started" line, 0 `enqueue_if_due failed` anywhere in the window, and 25
# of the 34 followed by a `dispatch recovered` inside 180 s. Zero raising sources means
# every one of those announcements was about downtime. The nodes below pin the rail
# `workers/service_probe.py` has always had for the same failure (:138 a monotonic
# clock, :165-168 the first measurement emits nothing, :170-171 announce only past a
# grace) and the downtime discriminator that tells a dead pool from a dead dispatcher.


def _one_stalled_source(q, *, age_s: float = 200.0, interval: int = 60,
                        repoll=None):
    """A watch over one source whose clean stamp is `age_s` old, and nothing else.

    200 s on a 60 s source is `scheduled-task`'s real shape: past its 180 s threshold.
    That is what makes the silence asserted below worth asserting — the alternative is
    a node that passes because nothing was ever wrong.
    """
    from datetime import timedelta
    q.wm_set("s", dispatch_watch.OK_WM_KEY,
             (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat())
    said: list = []
    watch = dispatch_watch.DispatchWatch(
        queue=q,
        sources=lambda: {"s": {"enabled": True, "interval_seconds": interval}},
        announce=lambda *a: said.append(a),
        repoll=set() if repoll is None else repoll)
    return watch, said


async def test_the_first_measurement_of_a_boot_announces_nothing(q):
    """#3061 clauses 1 and 3: the boot shape is silent, both ways.

    The watermarks a fresh `DispatchWatch` reads were stamped by the process that just
    died, so the first tick in a process cannot distinguish "this dispatcher stopped
    answering" from "the pool was restarted 200 s after its last clean enqueue" — and
    on this box the second reading is the only true one: 28 of 34 stall events landed
    within 60 s of a start line with no failed enqueue in the window at all.

    So the tick that FINDS the stall says nothing, and the row it judged is still
    asserted to be a stall, because otherwise the silence below would be proving the
    threshold changed rather than proving the grace holds. The second half is the
    consequence people actually read: 25 of those 34 events were followed by
    `dispatch recovered` inside 180 s, and a recovery is only an honest line about a
    fault that has ended if somebody was told about the fault.
    """
    watch, said = _one_stalled_source(q)
    row = watch.rows()["s"]
    assert row["stalled"] is True and row["state"] == dispatch_watch.STATE_STALLED, (
        "the scene is not set — this source is not stalled, so any silence at all "
        f"would satisfy the assertions below: {row}")

    assert watch.tick() == [], (
        "a boot announced a stall on the one measurement that cannot separate the "
        "previous process's stamps from a live fault")
    assert said == [], f"the bell rang on the finding pass, not a crossing: {said}"

    # The source was fine all along: the pass after the grace stamps it cleanly, and
    # the un-announced stall must not resurface as a recovery.
    q.wm_set("s", dispatch_watch.OK_WM_KEY, datetime.now(timezone.utc).isoformat())
    assert watch.tick() == [], (
        "an unannounced stall came back as a recovery, which reports the end of a "
        "fault nobody was told began")
    assert said == [], said


async def test_a_stall_still_measured_on_the_next_pass_is_announced_then(q):
    """#3061 clause 2: the grace delays a real stall by one pass and cannot hide one.

    Same watch, same stamp, still 200 s against a 60 s interval. In production the
    measurement in between is `_scheduler_pass` itself, which either refreshes the
    clean stamp — the node above proves that path — or leaves it ageing. A silence here
    would be the blindness this module was written for with a 60 s delay bolted on, so
    what is asserted is the announcement, its level, and that it still says itself only
    once.
    """
    watch, said = _one_stalled_source(q)
    assert watch.tick() == []                       # the grace pass
    events = watch.tick()
    assert len(events) == 1, f"a stall measured twice announced {events}"
    assert events[0].startswith("dispatch stalled: s — "), events[0]
    assert [a[2] for a in said] == ["warn"], (
        f"the delayed stall was announced at the wrong level: {said}")
    assert watch.tick() == [] and watch.tick() == [], (
        "a steady fault became a recurring alarm, the other way this module turns "
        "into the noise it exists to remove")


async def test_a_stamp_that_aged_only_because_the_pool_was_down_is_downtime(q):
    """#3061 clause 4: an old clean stamp is not a stall when nothing ASKED either.

    `verdict` judged the clean stamp's age and nothing else, so a pool that spent an
    hour stopped — the restart itself, or a halt — reads on its next boot as a source
    that stopped dispatching. The attempt stamp separates the two because the pool
    writes it on EVERY outcome, including the raise (`workers/pool.py:1661-1636`, after
    the `except` at :1628-1630): a live-but-failing source keeps it fresh, and only an
    absent pool lets both stamps age together past the window. The DECLINED back-date
    cannot fake the second shape either — it moves the attempt stamp by
    `interval - retry`, at most one interval, never the three the window needs.

    The exemption that has to survive is `REPOLL_ON_COMPLETE`
    (`workers/sources/autocode.py:86`): that declaration re-arms the attempt stamp to
    the epoch after every finished run, so "older than the window" is permanently true
    for the one source this rule must never quiet.
    """
    from datetime import timedelta
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    q.wm_set("s", "last_enqueue_check",
             (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat())
    watch, _ = _one_stalled_source(q)               # clean stamp 200 s old, 60 s source

    both_aged = watch.rows()["s"]
    assert both_aged["state"] == dispatch_watch.STATE_DOWNTIME, both_aged
    assert both_aged["stalled"] is False, both_aged
    assert "downtime" in both_aged["detail"], both_aged
    assert watch.tick() == [], (
        "a verdict that says the pool was not running was announced as a source that "
        "stopped dispatching")

    # The fault the module exists for: still asking, no longer answering.
    q.wm_set("s", "last_enqueue_check", datetime.now(timezone.utc).isoformat())
    row = watch.rows()["s"]
    assert row["stalled"] is True and row["state"] == dispatch_watch.STATE_STALLED, row

    # Declined-and-back-dated is the benign in-between: on a 900 s interval with
    # `retry_seconds: 60` the pool pulls the attempt stamp back by the 840 s difference
    # (`workers/pool.py:1659-1634`), which is inside that source's 2700 s window, so a
    # clean stamp past the window is still read as a stall and not as downtime.
    wide, _ = _one_stalled_source(q, age_s=3000.0, interval=900)
    q.wm_set("s", "last_enqueue_check",
             (datetime.now(timezone.utc) - timedelta(seconds=840)).isoformat())
    row = wide.rows()["s"]
    assert row["threshold_seconds"] == 2700.0 and row["stalled"] is True, row

    # A re-armed attempt stamp is not evidence of downtime. Same stamps, declaration on.
    q.wm_set("s", "last_enqueue_check", epoch.isoformat())
    repolling, _ = _one_stalled_source(q, repoll={"s"})
    row = repolling.rows()["s"]
    assert row["repoll_on_complete"] is True, row
    assert row["stalled"] is True and row["state"] == dispatch_watch.STATE_STALLED, (
        "the epoch re-arm bought a real stall the silence the grace exists for: "
        f"{row}")

    # No attempt stamp at all is the absence of evidence, not evidence of a stopped
    # pool: the burden stays with the stale clean stamp.
    q.wm_delete("s", "last_enqueue_check")
    row = watch.rows()["s"]
    assert row["stalled"] is True and row["state"] == dispatch_watch.STATE_STALLED, row


async def test_one_announced_stall_leaves_one_log_line(q, monkeypatch, caplog):
    """#3061 clause 5: one event, one line, at the level the module chose.

    `tick()` logs every event it returns and then returns it, and `_watch_dispatch`
    logged each one AGAIN at INFO under the identical `dispatch_watch:` prefix — 12 ms
    apart in `server.err`, the 2026-10-19 17:54:45,587 WARNING and the 17:54:45,772
    INFO for one `owed-check` stall. A person counting how often a source stalled
    greps one prefix and gets double, and the same sentence sitting on two levels means
    a warning filter and an info filter disagree about whether it happened at all.
    """
    import workers.sources as sources
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"enabled": True, "interval_seconds": 60}},
                        raising=False)
    pool = WorkerPool(q, slots=0, poll_idle_seconds=0.01)
    watch, _ = _one_stalled_source(q)
    pool._dispatch_watch = watch                    # the seat's own lazily-built slot
    caplog.set_level(logging.INFO)

    await pool._watch_dispatch()                    # the grace pass
    await pool._watch_dispatch()                    # the crossing

    logged = [(r.levelno, r.getMessage()) for r in caplog.records
              if "dispatch_watch:" in r.getMessage()]
    assert len(logged) == 1, f"one announced event left {len(logged)} lines: {logged}"
    assert logged[0][1].startswith("dispatch_watch: dispatch stalled: s — "), logged[0]
    assert [lvl for lvl, _ in logged] == [logging.WARNING], (
        f"the surviving line is not the module's own WARNING: {logged}")


# ---------------------------------------------------------------------------
# #1606 — the summary is cut on a word, and says so
# ---------------------------------------------------------------------------
#
# `runs.summary` is 500 characters wide and every reader of a run — the
# dashboard cell, the fleet-watchdog alert, the `grep` over a day of rows — reads
# that string alone. The cap was a byte slice, so 77 of board-steward's 154 rows
# sit at exactly 500 characters and 63 of them stop inside a word — one ends
# "…remain under guardian observati". The reader cannot tell a truncated record
# from a complete one, and neither could the source. `"word "` is 5 characters,
# so a blind `[:497]` lands on the 'r' of a word, which is what the assertions
# below catch.


def test_a_summary_that_fits_is_stored_exactly_as_the_source_wrote_it():
    from workers.queue import SUMMARY_MARKER, SUMMARY_MAX_CHARS

    fits = "wrote the note; 3 claims checked"
    assert normalize_result(_item(), {"summary": fits})["summary"] == fits

    # Exactly 500 characters still "fits": the boundary is `<=`, not `<`. A cap
    # that fires at `>=` would append a marker to a record with nothing missing,
    # and the marker would stop meaning anything.
    exact = "word " * (SUMMARY_MAX_CHARS // 5)
    assert len(exact) == SUMMARY_MAX_CHARS
    stored = normalize_result(_item(), {"summary": exact})["summary"]
    assert stored == exact, "a full-width summary must not be told it overflowed"
    assert not stored.endswith(SUMMARY_MARKER)


def test_a_summary_over_the_cap_is_cut_at_a_word_boundary_and_marked():
    from workers.queue import SUMMARY_MARKER, SUMMARY_MAX_CHARS

    text = "word " * 180                       # 900 characters, all whole words
    stored = normalize_result(_item(), {"summary": text})["summary"]

    assert stored.endswith(SUMMARY_MARKER), "a truncated record must say so"
    kept = stored[:-len(SUMMARY_MARKER)]
    assert len(stored) <= SUMMARY_MAX_CHARS, "the marker counts against the cap"
    assert text.startswith(kept)
    assert kept and text[len(kept)].isspace(), \
        f"cut landed inside a word: ...{kept[-8:]!r}"
    # 5-character words, so a prefix ending on a whole word is 5n-1 characters:
    # an arithmetic statement of "word boundary" that a byte slice cannot satisfy
    # (497 and 500 are both ≡ 2 mod 5).
    assert len(kept) % 5 == 4
    # The two byte slices this replaces, named rather than implied: neither the
    # raw cap nor the cap minus the marker is what a word-boundary cut produces.
    assert kept != text[:SUMMARY_MAX_CHARS]
    assert kept != text[:SUMMARY_MAX_CHARS - len(SUMMARY_MARKER)]


def test_a_900_character_wordy_summary_records_complete_words_plus_the_marker():
    """Clause 2 of #1606, at the width the clause names.

    900 characters of space-separated words must come back as at most 500
    characters whose last real word is complete, marker included — the record a
    person can quote without inventing the rest of a word.
    """
    from workers.queue import SUMMARY_MARKER, SUMMARY_MAX_CHARS

    stored = normalize_result(_item(), {"summary": "word " * 180})["summary"]

    assert len(stored) <= SUMMARY_MAX_CHARS
    assert stored.endswith(SUMMARY_MARKER)
    kept = stored[:-len(SUMMARY_MARKER)]
    assert kept.endswith("word"), f"final token is not a complete word: {kept[-10:]!r}"
    # Truncation is a length rule, not an excuse to drop most of the record: a
    # cut that kept 60 characters would satisfy "≤ 500" just as well.
    assert len(kept) > SUMMARY_MAX_CHARS - 20, "threw away more than the marker needed"


# ---------------------------------------------------------------------------
# #1684 — the fleet's health gate probes the endpoint config names
#
# `WorkerPool._scheduler_loop` → `scheduled_task.enqueue_if_due` is the one pass
# that decides whether ANY autonomy task may be enqueued, and until now the URL it
# probed on that pass was a literal baked into the source file. Moving the
# primary's port under `models:` therefore stopped dispatch on an endpoint the
# engine never served, and nothing on this path could see the disagreement. The
# tick below is the pool's real call into the source, so what it records is what
# the fleet's verdict is actually made of.
# ---------------------------------------------------------------------------


async def test_one_tick_probes_the_endpoint_config_says_the_primary_lives_on(
        q, monkeypatch, tmp_path):
    """Clause 3: the recorded probe carries the config-derived URL, not the literal.

    The task dir is redirected to an EMPTY directory, as `_starving_alerts` does,
    so the tick scans nothing live; the probe is the only thing under test and it
    refuses. Pre-fix the recorded call is `()` — `_vllm_healthy` was invoked with
    no URL at all and fell through to the module constant — so this fails on the
    first assertion, not on a string comparison someone could retarget.
    """
    from app import autonomy, config as cfg
    import workers.sources.scheduled_task as st

    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", tmp_path / "tasks")
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    (tmp_path / "tasks").mkdir(exist_ok=True)
    # The outage accounting is process-global; snapshot it through monkeypatch so
    # this tick's bookkeeping cannot make a later test's first tick a "recovery".
    monkeypatch.setitem(st._state, "vllm_down_logged", False)
    monkeypatch.setitem(st._state, "vllm_down_since", None)
    monkeypatch.setitem(st._state, "vllm_down_alerted", False)
    monkeypatch.setitem(cfg.MODEL_CONFIGS["primary"], "base_url",
                        "http://127.0.0.1:9999")

    probes: list = []
    monkeypatch.setattr(st, "_vllm_healthy",
                        lambda *a, **k: probes.append(a) or False)

    await st.enqueue_if_due(q, {"max_duration_seconds": 1800})

    assert len(probes) == 1, f"the fleet gate probed {len(probes)} times"
    assert probes[0] == (4.0, "http://127.0.0.1:9999/health"), (
        f"the fleet gate probed {probes[0]!r}, not the config-derived endpoint")
    assert probes[0][1] != st._VLLM_HEALTH_URL, (
        "the URL that gates every dispatch is still the module's literal")
    assert q.list_items(source=st.NAME) == [], (
        "dispatch enqueued while its own health probe was refusing")


# ---------------------------------------------------------------------------
# A death that never reached the task file (#2037)
#
# `scheduled_task.execute()` opens with three imports outside any try, and
# `run_task` runs ~270 lines before its first failure-recording try. A death in
# either stretch passes `WorkerPool._run_item`'s `except Exception` arm and
# nothing else: no `_record_failure`, so `failure_count` never moved, so the
# scheduler kept offering the task, so the row re-claimed every ~minute until the
# poison sweep took it. Task #74 measured 41 failed runs behind 14 queue rows in
# 27 minutes on 2026-09-29, every one of them with `meta.failure_kind` NULL —
# that NULL is the signature of a death the task file never saw, and it is what
# the nodes below replace.
# ---------------------------------------------------------------------------


@pytest.fixture
def task_board(tmp_path, monkeypatch):
    """One real task file and runs tree, both redirected off the live vault.

    The charge this section exercises lives in `app.autonomy` and resolves every
    path it writes through two module globals, so redirecting them is what keeps
    a death charged against task #74 here from landing in `~/obsidian/autonomy`
    or the live data root. `discord_notify.discord_alert` is patched at its
    source because the disable arm imports it inside its own try block.
    """
    import yaml
    from app import autonomy
    import app.discord_notify as discord_notify

    tasks = tmp_path / "autonomy"
    tasks.mkdir()
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", tasks)
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "autonomy-runs")

    async def _no_alert(*_a, **_k):
        return None

    monkeypatch.setattr(discord_notify, "discord_alert", _no_alert)

    def write(task_id: int, **over) -> None:
        fm = {"id": task_id, "name": f"task{task_id}", "type": "autonomy",
              "status": "up_next", "frequency": "hourly", "priority": "low",
              "skill_name": "some-skill", "max_retries": 3, "failure_count": 0}
        fm.update(over)
        (tasks / f"{task_id}-task{task_id}.md").write_text(
            f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# task\n\n"
            "## Activity Log\n", encoding="utf-8")

    def read(task_id: int) -> dict:
        return autonomy._parse_task_file(autonomy._find_task_file(task_id))

    return SimpleNamespace(write=write, read=read, tasks=tasks, autonomy=autonomy)


def _death_source(exc, *, name: str = "scheduled-task", charge: bool = True,
                  verdict_recorded: bool = False):
    """A source that dies the way `scheduled_task.execute` dies on import.

    `charge` is the source's opt-in (`CHARGE_TASK_ON_DEATH`).
    `verdict_recorded` models the one death that must NOT be charged: `run_task`
    returned, wrote this attempt's verdict through the real `_record_failure`, and
    the adapter then died in its own post-processing. The verdict is recorded
    through production code rather than simulated, so the budget really has moved
    once by the time the death is handled — and a second unit from the pool is a
    number the caller can see.
    """
    async def execute(item):
        if verdict_recorded:
            from datetime import datetime, timezone
            from app import autonomy
            from workers.pool import mark_task_verdict

            path = autonomy._find_task_file(item.payload["task_id"])
            task = autonomy._parse_task_file(path)
            now = datetime.now(timezone.utc)
            await autonomy._record_failure(
                task, task["id"], "run_74_verdict_20261001", now.isoformat(), now,
                summary="RuntimeError: engine refused the prompt",
                body="## Prompt\n\n(test)\n", kind="task")
            mark_task_verdict()
        raise exc

    src = SimpleNamespace(NAME=name, execute=execute)
    if charge:
        src.CHARGE_TASK_ON_DEATH = True
    return src


def _meta_of(runs_row: dict) -> dict:
    return json.loads(runs_row["meta_json"] or "{}")


async def _drain_deaths(q, monkeypatch, src, *, count: int = 1, task_id: int = 74,
                        source_name: str = "scheduled-task", max_attempts: int = 1,
                        dedup_key: str | None = None) -> list[dict]:
    """`count` deaths, each its own queue row, through one real pool.

    One row, one attempt, by `max_attempts=1`: the queue re-claims a failed row up
    to its own cap, and every claim is a death that owes exactly one budget unit.
    Leaving that cap at its default of 3 would fold a row's retries into a count
    the assertions could not attribute to anything. Rows are enqueued and awaited
    one at a time, so `count` is exact — and a row poisoned at the cap NULLs its
    dedup key and hands it to the next row, which is the churn under test, not a
    race to avoid.
    """
    import workers.sources as sources
    monkeypatch.setattr(sources, "SOURCE_REGISTRY", {source_name: src}, raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {source_name: {"max_duration_seconds": 30}},
                        raising=False)
    pool = WorkerPool(q, slots=1, max_attempts=max_attempts,
                      poll_idle_seconds=0.01)
    await pool.start()
    try:
        for i in range(count):
            q.enqueue(source_name, "run", payload={"task_id": task_id},
                      dedup_key=dedup_key)
            for _ in range(400):
                if len(q.list_runs(limit=50)) >= i + 1:
                    break
                await asyncio.sleep(0.02)
    finally:
        await pool.stop()
    return q.list_runs(limit=50)


async def test_a_death_with_no_verdict_charges_the_task_retry_budget(
        q, monkeypatch, task_board):
    """Clause 1: one death the task file never saw costs that file exactly 1.

    Driven through a real `WorkerPool` and a real queue rather than by calling
    the charge directly, because the seam IS the pool's `except Exception` arm —
    the one place that ever saw task #74's `ModuleNotFoundError`.
    """
    task_board.write(74)
    runs = await _drain_deaths(
        q, monkeypatch,
        _death_source(ModuleNotFoundError("No module named 'app.discord_notify'")),
        dedup_key="scheduled-task:74")

    assert runs[0]["status"] == "failed" and runs[0]["task_id"] == "74"
    fm = task_board.read(74)
    assert fm["failure_count"] == 1, (
        f"failure_count is {fm['failure_count']!r}: the death spent no budget, so "
        "the scheduler offers the task again and the loop outlives the sweep")
    assert fm["status"] == "up_next", "one death of three already stopped the task"
    assert fm["next_run"], (
        "the charge wrote no cooldown, so `hourly` is due again on the next tick")


async def test_charged_deaths_reach_max_retries_and_the_task_reads_failed(
        q, monkeypatch, task_board):
    """Clause 2, first half: three charged deaths retire a `max_retries: 3` task.

    Three separate queue rows, because the queue bound is per ROW: `mark_failed`
    NULLs the dedup key when it poisons, and the source re-enqueues under
    `scheduled-task:74` every poll, which is how 14 rows carried 41 runs.
    """
    task_board.write(74, max_retries=3)
    await _drain_deaths(q, monkeypatch, _death_source(RuntimeError("boom")), count=3)

    fm = task_board.read(74)
    assert fm["failure_count"] == 3, (
        f"three deaths moved failure_count to {fm['failure_count']!r}")
    assert fm["status"] == "failed", (
        "the retry budget was never reached, so `get_due_tasks` still offers it")


async def test_the_failed_row_of_a_charged_death_names_its_failure_kind(
        q, monkeypatch, task_board):
    """Clause 4: the exception path writes no NULL-kind row for a charged death.

    `meta.failure_kind` is the key `app/autonomy.py` already writes on the
    verdict path; 42 failed `scheduled-task` rows carried none of it, which is
    how a week of a task dying every minute stayed invisible to every reader
    that groups runs by kind.
    """
    task_board.write(74)
    runs = await _drain_deaths(q, monkeypatch, _death_source(RuntimeError("boom")))

    meta = _meta_of(runs[0])
    assert meta.get("failure_kind") == "task", (
        f"the row carries {meta.get('failure_kind')!r}; a NULL is what made the "
        "09-29 loop uncountable")
    assert meta.get("task_budget_charged") is True, (
        "the row says a death happened but not that anything was charged for it")


async def test_three_pool_deaths_put_one_fast_failure_line_in_the_daily_note(
        q, monkeypatch, task_board, tmp_path):
    """The alert seam reached FROM THE POOL, so the chain is not wired by prose.

    `tests/test_autonomy_failure_alert.py::test_four_charged_pool_deaths_append_exactly_one_fast_failure_line`
    pins the seam itself — one line per streak, that writer's format — by calling
    the charge directly. This node pins the link the clause is actually about:
    three real deaths through this pool append exactly one line naming #74 to
    today's note. Delete the pool's charge and this goes red while the direct-call
    node stays green; that pairing is what makes "the silence is the defect"
    (#1085) checkable end to end rather than by two halves that never meet.

    `LLOYD_DAILY_NOTE_DIR` is pointed at this test's own directory: the conftest
    default is a dir the whole session shares, and a count of alert lines needs a
    note only this test wrote in.
    """
    from app import autonomy

    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(tmp_path / "notes"))
    task_board.write(74, max_retries=9)
    await _drain_deaths(q, monkeypatch,
                        _death_source(ModuleNotFoundError("No module named 'x'")),
                        count=3)

    notes = sorted((tmp_path / "notes").glob("*.md"))
    assert len(notes) == 1, f"notes written: {[str(p.name) for p in notes]}"
    lines = [ln for ln in notes[0].read_text().splitlines() if "Autonomy #" in ln]
    assert len(lines) == 1, (
        f"the note carries {len(lines)} alert lines for a 3-death streak: {lines}")
    assert "#74" in lines[0], lines[0]
    assert autonomy._FAST_FAILURE_ALERT_STREAK == 3, (
        "the threshold this node counts one line at has moved; the assertion above "
        "is pinned to it, not to a number copied here")


@pytest.mark.parametrize("charge,verdict,expected",
                         [(False, False, 0), (True, True, 1)],
                         ids=["source-did-not-opt-in", "verdict-already-written"])
async def test_a_death_the_pool_must_not_charge_is_still_classified(
        q, monkeypatch, task_board, charge, verdict, expected):
    """The two deaths that must not spend a budget, and must still be countable.

    `source-did-not-opt-in` is the case `bench-mine` is in: its payload carries a
    `task_id` naming an autonomy task it is MINING, not a task this run is, so
    charging from the payload alone would retire someone else's schedule — the
    file has to read 0. `verdict-already-written` is a source that died AFTER
    `run_task` had already recorded this attempt's verdict through the real
    `_record_failure`, so the file has to read exactly the 1 the verdict booked:
    a second unit from the pool would retire a task at half its `max_retries`.

    Both cases still classify, which is the half that stops the change trading one
    silence for another: `meta.failure_kind` is written for every exception from
    every source, charged or not.
    """
    task_board.write(74, max_retries=9)
    runs = await _drain_deaths(
        q, monkeypatch,
        _death_source(ModuleNotFoundError("No module named 'x'"),
                      charge=charge, verdict_recorded=verdict))

    got = task_board.read(74)["failure_count"]
    assert got == expected, (
        f"failure_count is {got}, expected {expected} — a death that is not this "
        "pool's to charge still moved the task's budget")
    assert _meta_of(runs[0]).get("failure_kind") == "task", (
        "not charging is not the same as not classifying: the row still has to be "
        "countable, or the same silence is back under a different name")
    assert "task_budget_charged" not in _meta_of(runs[0]), (
        "the row claims a charge the task file never saw")


# ── #2087: the run row carries the step count of the turns it ran ─────────────
#
#: `runs.meta_json.num_turns` existed on 6 of the 15 sources and on NONE of the
#: four highest-volume ones — autotriage 1,702 runs, autocode 688, owed-check 591,
#: board-steward 366, zero between them — because each of those four reads the
#: count off the terminal event and then only writes it when it happens to build a
#: `meta` dict at all. The fix collects rather than reports: `workers/pool.py` binds
#: an empty bucket around the claimed job, every turn path in
#: `workers/sources/_common.py` appends what it read, and the pool reads it back at
#: all three `record_run` sites.
#:
#: So every test below drives the REAL `run_prompt_in_session`, and only its
#: transport is swapped onto a stubbed SSE `done` event — the same shape
#: `tests/conftest.py::worker_turn_post` uses and for the same reason: the number
#: must be produced by the parse the four sources actually read it from, not handed
#: to the pool by the test. A test that called `note_run_turns` itself would still
#: pass if the note were deleted from `_common.py`, which is precisely the drop this
#: item is about.


async def test_a_turn_that_reported_its_steps_puts_them_on_the_run_row(q, monkeypatch, worker_turn_post):
    """Clause 1, in the shape of the sources that were missing it.

    The handler returns no `meta` key at all — autotriage.py and autocode.py both
    return `{"summary": ..., "artifact_path": ...}` and nothing else — so the only
    way this number can reach the row is by being collected. The count itself comes
    from the real SSE parse inside the real `run_prompt_in_session`.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(7)

    async def execute(item):
        run = await run_prompt_in_session("classify the queue",
                                          title="triage", source="s")
        assert run["num_turns"] == 7, (
            "the stub turn did not report 7 steps through the real parser, so "
            "this is no longer measuring the drop this item is about")
        return {"summary": "verdicts written"}      # no `meta` key, like autotriage

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    assert _meta_of(runs[0]).get("num_turns") == 7, (
        f"the row does not carry the 7 steps its one turn reported: {_meta_of(runs[0])}")
    # And the turn was a real loopback POST rather than a call stubbed at both
    # ends: its body carried the instruction, so the count on the row is
    # downstream of the same request a live autotriage tick sends.
    assert worker_turn_post[0]["text"] == "classify the queue", (
        "the turn was asked something else, so this step count did not arrive on "
        f"the payload a real run sends: {worker_turn_post[0].get('text')!r}")


async def test_a_two_turn_job_records_the_sum_and_not_the_last_turn(q, monkeypatch, worker_turn_post):
    """Clause 2: 3 then 5 is 8, because the field is the job's steps.

    #583 wants to predict how long a job will take, and a job whose turns are
    3 and 5 took eight steps. Reading the last turn only would have been the
    lazier implementation and would have passed clause 1, so this is the test that
    tells the two apart — owed_check.py runs a turn per owed item, and board_steward
    likewise, so multi-turn jobs are ordinary here, not a corner.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(3, 5)

    async def execute(item):
        first = await run_prompt_in_session("first pass", title="p1", source="s")
        second = await run_prompt_in_session("second pass", title="p2", source="s")
        assert (first["num_turns"], second["num_turns"]) == (3, 5)
        return {"summary": "two passes"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = _meta_of(runs[0])
    assert meta.get("num_turns") == 8, (
        f"a job whose turns reported 3 and 5 must record 8 steps, got {meta}")


async def test_a_run_killed_at_its_cap_keeps_the_steps_it_already_took(q, monkeypatch, worker_turn_post):
    """Clause 3, timeout arm: the count of the turns that FINISHED, on the same key.

    A run killed at `max_duration_seconds` is the population #583 and #1554 both
    want a denominator for, and it is the arm that has no handler return to read a
    number from. One real turn reports 6 steps, the job then sleeps past the 1 s cap
    the way `test_a_timed_out_run_still_records_how_much_it_had_externalised` drives
    the same path — so 6 is exactly how far the run got, and the turn still in
    flight when the cap fired contributes nothing rather than a zero.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(6)

    async def execute(item):
        run = await run_prompt_in_session("long haul", title="slow", source="s")
        assert run["num_turns"] == 6
        await asyncio.sleep(5)                    # past the 1 s pool timeout
        return {"summary": "never reaches here"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute),
                            cfg={"max_duration_seconds": 1})
    meta = _meta_of(runs[0])
    assert meta.get("pool_timeout") is True, f"this is not the timeout arm: {meta}"
    assert meta.get("num_turns") == 6, (
        f"a run killed after one finished turn of 6 steps must record 6, got {meta}")


async def test_a_run_that_raised_keeps_the_steps_it_already_took(q, monkeypatch, worker_turn_post):
    """Clause 3, exception arm — the other death, and the one with no return value.

    Same 6 steps from one real finished turn, then the handler raises. This is the
    arm #2037 exists for: a death used to record the exception and nothing else, so
    how far the run got was not on the row at all.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(6)

    async def execute(item):
        run = await run_prompt_in_session("doomed pass", title="die", source="s")
        assert run["num_turns"] == 6
        raise RuntimeError("engine refused the prompt")

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = _meta_of(runs[0])
    assert meta.get("exception") == "RuntimeError", f"not the death arm: {meta}"
    assert meta.get("num_turns") == 6, (
        f"a run that died after one finished turn of 6 steps must record 6, got {meta}")


async def test_a_job_that_ran_no_turn_omits_the_count_rather_than_calling_it_zero(
        q, monkeypatch):
    """Clause 4: "not measured" must stay a different shape from "took no steps".

    A `skipped` run is most of what autotriage and board_steward produce on a quiet
    tick, and this is the query the item's own check runs:
    `SUM(CASE WHEN meta_json LIKE '%num_turns%' THEN 1 ELSE 0 END)`. Writing a
    `"num_turns": null` onto every one of those rows would make that count non-zero
    for the emptiest possible reason — it would count rows that measured nothing —
    which is the ambiguity the zero set was. So the key is absent here, and the
    test asserts absence rather than a particular null, because the difference is
    the whole content of this clause.
    """
    async def execute(item):
        return {"status": "skipped", "summary": "nothing owed"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = _meta_of(runs[0])
    assert "num_turns" not in meta, (
        f"a job that ran no harness turn must not be stamped with a step count; "
        f"a null or a 0 here reads as a measurement: {meta}")
    assert runs[0]["status"] == "skipped", runs[0]


async def test_a_turn_that_reported_no_count_leaves_the_key_absent(q, monkeypatch, worker_turn_post):
    """Clause 4's other edge: the turn ran, and the harness never said how long.

    A `done` event with no `num_turns` is not a turn that took zero steps. This is
    the arm a wedged engine produces, and a `0` would be the one value a later
    reader could not tell apart from an idle job.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(None)

    async def execute(item):
        run = await run_prompt_in_session("wedged", title="wedged", source="s")
        assert run["num_turns"] is None, "the stub turn reported a count after all"
        return {"summary": "turn ended without a count"}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = _meta_of(runs[0])
    assert "num_turns" not in meta, (
        f"a turn that never reported a count must leave the key absent, not 0: {meta}")


async def test_a_source_that_reports_its_own_count_keeps_it(q, monkeypatch, worker_turn_post):
    """Clause 5: the collector fills gaps, it does not overrule a report.

    Six sources already write `num_turns` into the meta they return
    (`workers/sources/youtube_digest.py:901`, `bench_mine.py:920`,
    `session_distill.py:342`, `arch_review.py:1957`, `deep_research.py:639` and the
    autonomy path at `app/autonomy.py:4393`), and some report a subset of the job's
    turns — youtube_digest reports one turn's count, not a sum. Overwriting those
    with the collected aggregate would silently change the meaning of every row they
    already wrote — 661 of them in the committed witness, from its own
    `SUM(CASE WHEN meta_json LIKE '%num_turns%' THEN 1 ELSE 0 END)` — so the reported
    value wins. Here the turn really reports 4 and the handler says 11; the row has
    to read 11.
    """
    from workers.sources._common import run_prompt_in_session

    worker_turn_post.report(4)

    async def execute(item):
        run = await run_prompt_in_session("self-reported", title="own", source="s")
        assert run["num_turns"] == 4, (
            "the collected count would be 4, so this test needs the turn to "
            "actually report 4 before the handler's 11 can overrule it")
        return {"summary": "reported myself",
                "meta": {"num_turns": run["num_turns"] + 7}}

    q.enqueue("s", "k")
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))
    meta = _meta_of(runs[0])
    assert meta.get("num_turns") == 11, (
        f"a source that reported 11 kept {meta.get('num_turns')!r} — the collected "
        "4 must fill a gap, not overwrite a report")


def test_the_committed_witness_bytes_reproduce_the_zero_set_this_item_is_about():
    """Clause 6: the report is re-derivable from committed bytes, read-only.

    `backlog/data/workers-runs-2087.db` is an extract of `runs` for
    `started_at >= '2026-09-03'` whose 13 columns are identical to the live store.
    The live store is retention-pruned, so without it the claim that autotriage,
    autocode, owed-check and board-steward carried `num_turns` on ZERO of their
    runs would be a sentence about a table nobody can open again — and this round's
    own fix starts making that query non-zero, so after landing it could never be
    re-checked at all.

    Read `mode=ro`, in place, for the same reason the companion witness test does:
    a test must not write the artifact it certifies. Two assertions, and the second
    one is the load-bearing half — a query whose `LIKE` pattern had silently broken
    would report zero for the four AND zero for everyone else, and read as a clean
    result. `scheduled-task` and `bench-mine` carrying counts in the same bytes is
    what proves the instrument distinguishes the two states.

    The exact per-source figures live in `workers-runs-2087.witness.md` and are not
    asserted here: the extract is frozen so those cannot drift, and pinning them
    again in Python would only mean a future re-extract trips a test that is not
    grading anything.
    """
    import sqlite3
    from pathlib import Path

    path = (Path.home() / "obsidian" / "backlog" / "data"
            / "workers-runs-2087.db")
    if not path.exists():
        pytest.skip(f"no vault witness at {path} on this machine")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = dict(conn.execute(
            "SELECT source, SUM(CASE WHEN meta_json LIKE '%num_turns%' "
            "THEN 1 ELSE 0 END) FROM runs WHERE started_at >= '2026-09-03' "
            "GROUP BY source").fetchall())
        totals = dict(conn.execute(
            "SELECT source, COUNT(*) FROM runs WHERE started_at >= '2026-09-03' "
            "GROUP BY source").fetchall())
    finally:
        conn.close()

    for source in ("autotriage", "autocode", "owed-check", "board-steward"):
        assert totals.get(source, 0) > 0, (
            f"{source} has no runs in the witness at all, so its zero below is "
            "an empty result dressed as a measurement")
        assert rows.get(source, 0) == 0, (
            f"{source} carries num_turns on {rows[source]} of {totals[source]} "
            "witnessed runs, so this is no longer the zero set the item filed")

    populated = {s: rows[s] for s in ("scheduled-task", "bench-mine")
                 if rows.get(s, 0) > 0}
    assert len(populated) == 2, (
        f"positive control failed: no `num_turns` in the bytes for scheduled-task "
        f"or bench-mine ({rows}), so the LIKE pattern is measuring nothing and the "
        "four zeros above prove nothing either")


# ---------------------------------------------------------------------------
# #2510 — the completion hook: an outlier run arms one diagnostic, once.
#
# This is the process boundary the item actually turns on: `pool.py` has already
# written the run record, and now something has to happen AFTER it, in the pool's
# own loop, that no source asked for. A library function tested alone cannot see
# whether the pool ever calls it — which is precisely how `failure_ledger`'s
# daily investigations sat unrunnable for weeks (#2079): the writer existed, no
# one resolved its source name, and every row went out poisoned. So the positive
# node below drives a real `WorkerPool` and reads the queue back.
# ---------------------------------------------------------------------------

def _seed_window(q, *, source, n=44, tokens=100_000, usage_db):
    """`n` successful runs of `source`, each attributed to its own session.

    Built through `record_run` and `usage_store.record_usage` rather than SQL, so
    the distribution the hook reads is the distribution the shipped writers make.
    """
    from datetime import timedelta
    from app import usage_store
    from workers.queue import new_run_id
    now = datetime.now(timezone.utc)
    for i in range(n):
        at = now - timedelta(days=i * 0.3)
        item_id = q.enqueue(source, "k")
        q.claim_next(worker_id="w1")
        q.mark_running(item_id)
        sid = f"worker:{source}:seed{i:04d}"
        q.record_run(run_id=new_run_id(source), queue_id=item_id, source=source,
                     status="success", started_at=at.isoformat(),
                     completed_at=at.isoformat(), duration_seconds=90.0,
                     summary="ok", meta_json=json.dumps({"session_ids": [sid]}))
        # Completed too, not just recorded: a seeded row left in `running` is
        # exactly what the pool's restart reconciliation requeues on start, and
        # then the item that gets run is a seeded one, not the outlier under test.
        q.mark_completed(item_id)
        usage_store.record_usage(session_id=sid, model="primary",
                                 input_tokens=tokens, output_tokens=tokens // 2)


@pytest.fixture
def cost_stores(tmp_path, monkeypatch):
    """A scratch usage.db for the hook, isolated from the live store.

    `app.paths.USAGE_DB` is the default the hook reads, and a test that left it
    default would arm against the real fleet's bill.
    """
    from app import paths
    import app.usage_store as us
    udb = tmp_path / "usage.db"
    monkeypatch.setattr(us, "DB_PATH", udb)
    monkeypatch.setattr(paths, "USAGE_DB", udb)
    return udb


async def _wait_until(predicate, *, seconds: float = 30.0) -> bool:
    """Poll `predicate` every 20 ms up to `seconds`. True as soon as it holds.

    Shared by the three #2510 nodes because both directions need it and for the
    same reason: a positive assertion that polls is correct and fast, and a
    NEGATIVE one is only meaningful if the nothing it asserts had a real window in
    which to arrive. `assert not thing_yet()` right after stopping a thread is not
    an assertion about the rule, it is an assertion about scheduling.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def _cost_jobs(q, **want):
    """Queued rows the trigger wrote, optionally filtered on payload keys."""
    from app import cost_outlier as CO
    out = [i for i in q.list_items(limit=200) if i.source == CO.SOURCE]
    for k, v in want.items():
        out = [i for i in out if i.payload.get(k) == v]
    return out


async def test_an_outlier_run_enqueues_one_diagnostic_under_its_own_source(
        q, monkeypatch, cost_stores):
    """Clause 3: one arming, one job, under the trigger's own source, at low priority.

    44 seeded `autocode` runs clear the 40-sample floor; the run the pool is about
    to finish spends 4M tokens against a ~150k P90. The job must land under
    `cost-investigate` and not under `autocode`, because a diagnostic recorded as
    a run of the source it is auditing would enter that source's own distribution
    and move the threshold that watches it.
    """
    from app import cost_outlier as CO
    _seed_window(q, source="autocode", usage_db=cost_stores)

    sid = "worker:autocode:outlier-turn"

    async def execute(item):
        from app.sessions_io import note_run_session
        import app.usage_store as us
        note_run_session(sid)
        us.record_usage(session_id=sid, model="primary",
                        input_tokens=3_000_000, output_tokens=1_000_000)
        return {"summary": "spent a great deal"}

    q.enqueue("autocode", "k")
    await _drain_one(q, monkeypatch, SimpleNamespace(NAME="autocode", execute=execute),
                     source_name="autocode", settle=0.0,
                     wait_for=lambda: bool(_cost_jobs(q)),
                     extra_cfg={CO.SOURCE: {"cooldown_seconds": 21600}})

    jobs = _cost_jobs(q)
    assert len(jobs) == 1, f"expected exactly one diagnostic job, got {len(jobs)}"
    assert jobs[0].priority == CO.DEFAULT_PRIORITY, (
        f"the diagnostic must be the least urgent thing in the queue: "
        f"{jobs[0].priority} vs default {CO.DEFAULT_PRIORITY}")
    assert jobs[0].payload["run_id"], jobs[0].payload
    assert jobs[0].payload["subject_source"] == "autocode", jobs[0].payload
    assert jobs[0].payload["tokens"] > 1_000_000, jobs[0].payload


async def test_a_second_outlier_of_the_same_source_in_the_cooldown_enqueues_nothing(
        q, monkeypatch, cost_stores):
    """Clause 3's second half, and the reason the cooldown is per subject source.

    Same pool path, two enormous runs. The second must not enqueue: without a
    cooldown a chatty source in a bad week spends the GPU on self-investigation
    that a human reads as a firehose, and the whole loop is meant to be worth
    less than what it explains.

    The second run's completion is waited for explicitly, and then a 3-second
    grace is spent CONFIRMING the second job never arrives. Both are load-bearing:
    the first gate of this round stopped the pool before the loaded box had run
    the second item at all, and a `len(jobs) == 1` read in that state is a green
    node that proves nothing about the cooldown.
    """
    from app import cost_outlier as CO
    _seed_window(q, source="autocode", usage_db=cost_stores)

    async def make_exec(sid, tokens):
        async def execute(item):
            from app.sessions_io import note_run_session
            import app.usage_store as us
            note_run_session(sid)
            us.record_usage(session_id=sid, model="primary",
                            input_tokens=tokens, output_tokens=0)
            return {"summary": "spent again"}
        return execute

    q.enqueue("autocode", "k")
    await _drain_one(q, monkeypatch,
                     SimpleNamespace(NAME="autocode",
                                     execute=await make_exec("worker:autocode:f1",
                                                             4_000_000)),
                     source_name="autocode", settle=0.0,
                     wait_for=lambda: len(_cost_jobs(q)) == 1,
                     extra_cfg={CO.SOURCE: {"cooldown_seconds": 21600}})
    assert len(_cost_jobs(q)) == 1, "the FIRST outlier did not arm"

    second_id = q.enqueue("autocode", "k")
    await _drain_one(q, monkeypatch,
                     SimpleNamespace(NAME="autocode",
                                     execute=await make_exec("worker:autocode:f2",
                                                             5_000_000)),
                     source_name="autocode", settle=0.0,
                     wait_for=lambda: q.get(second_id).state == "completed",
                     extra_cfg={CO.SOURCE: {"cooldown_seconds": 21600}})

    arrived = await _wait_until(lambda: len(_cost_jobs(q)) == 2, seconds=3.0)
    assert not arrived, (
        "a second arming inside the 6 h cooldown enqueued a second job "
        f"({len(_cost_jobs(q))}): the bound is what makes this loop affordable")
    assert len(_cost_jobs(q)) == 1


async def test_a_diagnostic_run_never_arms_another_diagnostic_from_the_pool(
        q, monkeypatch, cost_stores):
    """Clause 4 from the pool's side: the hook declines the investigator's own runs.

    The same enormous spend, twice, through the same pool path — `autocode` arms,
    `cost-investigate` does not. This is the regression the talk this came from
    never addresses: the investigation is the run most likely to be an outlier, so
    an unguarded hook turns one expensive audit into a chain of them.
    """
    from app import cost_outlier as CO
    _seed_window(q, source="autocode", usage_db=cost_stores)
    _seed_window(q, source=CO.SOURCE, n=44, tokens=200_000, usage_db=cost_stores)

    async def execute(item):
        from app.sessions_io import note_run_session
        import app.usage_store as us
        note_run_session("worker:cost-investigate:self")
        us.record_usage(session_id="worker:cost-investigate:self", model="primary",
                        input_tokens=6_000_000, output_tokens=0)
        return {"summary": "an expensive audit"}

    q_id = q.enqueue(CO.SOURCE, "cost-investigate")
    await _drain_one(q, monkeypatch,
                     SimpleNamespace(NAME=CO.SOURCE, execute=execute),
                     source_name=CO.SOURCE, settle=0.0,
                     wait_for=lambda: q.get(q_id).state == "completed",
                     extra_cfg={CO.SOURCE: {"cooldown_seconds": 21600}})
    # Give an armed hook a real window to write the row it must not write.
    arrived = await _wait_until(
        lambda: bool(_cost_jobs(q, subject_source=CO.SOURCE)), seconds=3.0)
    assert not arrived, (
        "the investigator armed itself: its own run entered the distribution "
        "that watches it, which is the recursion the item's risk list names")


# ---------------------------------------------------------------------------
# #2615 — the hold journal. The two `(_pool, operator_paused /
# operator_pause_holder)` rows are the current state and can only ever hold the
# LAST flip (PRIMARY KEY (source, key)); three fleet holds on 2026-10-11..12
# therefore left no count, no actor and no per-hold duration on disk, and the
# only surviving evidence was a 95.6-minute hole in the hourly claim histogram.
# These tests run against a `tmp_path` workers.db (`q` is
# `WorkQueue(tmp_path / "workers.db")`), never the live store.
# ---------------------------------------------------------------------------


def _journal(q):
    """Every journal row, oldest first, as plain tuples."""
    import sqlite3
    with sqlite3.connect(str(q.db_path)) as conn:
        return conn.execute(
            "SELECT id, value, holder_kind, actor, hold_id FROM pause_journal "
            "ORDER BY id"
        ).fetchall()


def test_taking_and_lifting_the_pause_appends_one_journal_row_per_transition(q):
    """Clause 1: a transition is an APPEND, so the flips survive each other.

    One take and one lift are two rows, and each carries the four things the
    watermark row could never carry at once: its instant, the new value, the kind
    that held, and who named it. The value is the same `'1'`/`'0'` spelling as the
    row, so a reader can join the two stores without a mapping table.
    """
    pool = WorkerPool(q, slots=1)
    pool.pause(True, actor="mission-control:al")
    pool.pause(False, actor="mission-control:al")

    rows = _journal(q)
    assert len(rows) == 2, f"two transitions, two rows: {rows}"
    (take_id, take_value, take_kind, take_actor, take_hold), \
        (_, lift_value, lift_kind, lift_actor, lift_hold) = rows
    assert (take_value, take_kind, take_actor) == ("1", "person", "mission-control:al"), rows
    assert (lift_value, lift_kind, lift_actor) == ("0", "person", "mission-control:al"), rows
    assert take_hold is None, "a take row is an OPEN hold until a lift points at it"
    assert lift_hold == take_id, (
        f"the lift row must name the take it closes, not just its own id: "
        f"lift hold_id={lift_hold}, take id={take_id}")


def test_a_pause_and_a_resume_that_change_nothing_append_nothing(q):
    """Clause 1's other half: a lease refresh is not a hold, so it is not a row.

    A machine hold re-calls `pause(True)` about every 60 seconds, and on stderr
    that is one more identical `paused by operator` line each time — 16 lines for
    the single 09:14:21Z-09:27:24Z hold on 2026-10-12, which is why counting holds
    by grepping that log over-counts by an order of magnitude. The journal counts
    transitions, so `COUNT(*)` is the number of holds without a dedup step, and a
    double take or a double resume stays invisible exactly as it should be.
    """
    pool = WorkerPool(q, slots=1)
    pool.pause(True, holder_kind="machine", actor="eval-window")
    before = _journal(q)
    assert len(before) == 1, before

    pool.pause(True, holder_kind="machine", actor="eval-window")   # lease beat
    pool.pause(True, holder_kind="machine", actor="eval-window")   # and another
    pool.pause(False, holder_kind="machine", actor="eval-window")
    pool.pause(False, holder_kind="machine", actor="eval-window")  # already resumed

    rows = _journal(q)
    assert len(rows) == 2, (
        "two beats and a double resume must add no rows; the journal holds "
        f"transitions: {rows}")
    assert [r[1] for r in rows] == ["1", "0"], rows
    assert {r[2] for r in rows} == {"machine"}, rows


def test_the_holds_in_a_window_come_back_with_start_end_duration_and_actor(q):
    """Clause 1's question, as ONE call: how many holds, each one's bounds, who.

    Replays the shape of the 2026-10-11..12 series — a person's hold and a
    machine's hold, each closed, plus one still open — and asks the store what it
    knows. This is the query that was unanswerable on disk: "how many times was the
    pool held this week" and each hold's duration existed only as a gap in the
    hourly claim histogram.
    """
    pool = WorkerPool(q, slots=1)
    pool.pause(True, actor="mission-control:al")
    pool.pause(False, actor="mission-control:al")
    pool.pause(True, holder_kind="machine", actor="eval-window")
    pool.pause(False, holder_kind="machine", actor="eval-window")
    pool.pause(True, actor="guardian-vault-trip")            # never lifted

    holds = q.pause_journal_holds()
    assert len(holds) == 3, f"three holds taken, three holds reported: {holds}"
    assert [h["actor"] for h in holds] == ["mission-control:al", "eval-window",
                                           "guardian-vault-trip"], holds
    assert [h["holder_kind"] for h in holds] == ["person", "machine", "person"], holds
    closed, machine, open_hold = holds
    assert closed["ended_at"] is not None and closed["duration_s"] >= 0, closed
    assert machine["started_at"] >= closed["started_at"], "window order is hold order"
    assert open_hold["ended_at"] is None and open_hold["duration_s"] is None, (
        f"a hold nobody lifted is OPEN, not zero-length: {open_hold}")
    assert all(h["started_at"] for h in holds), holds


def test_the_journal_sits_beside_the_current_state_rows_and_not_instead_of_them(q):
    """Acceptance 1's other clause: the two watermark rows still answer current state.

    `operator_paused`'s `updated_at` is what the stall alarm turns into "held N h"
    and what `lease_age_s` turns into a machine's heartbeat, so the journal may
    never become the source those readers use. After a full hold cycle the rows are
    back to `'0'`/current-state and stamped, and the history is the only place a
    count lives.
    """
    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE, operator_pause_state

    pool = WorkerPool(q, slots=1)
    pool.pause(True, actor="mission-control:al")
    assert operator_pause_state(q)["paused"] is True
    assert operator_pause_state(q)["holder"] == "person"
    assert q.wm_updated_at(PAUSE_WM_SOURCE, PAUSE_WM_KEY), (
        "the pause row's updated_at IS the hold's start instant for the alarm")

    pool.pause(False, actor="mission-control:al")
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "0"
    assert operator_pause_state(q)["paused"] is False
    assert operator_pause_state(q)["since"] is None
    assert len(_journal(q)) == 2, "the history, and nothing about it lives in the rows"


def test_an_operator_resume_leaves_the_holder_row_naming_the_kind_that_held(q):
    """Clause 2, first release path: `pause(False)` stops writing `0` over the holder.

    `0` was not a neutral "no holder" marker: `_holder_kind` maps any value other
    than `"machine"` — the sentinel included — to `person`, so the row could never
    tell "nobody held this" from "a person held this", and a machine's hold that
    was released by hand lost the one fact that distinguished it. The row keeps
    naming the kind; the lift row in the journal is what says the hold is over.
    """
    from workers.pool import PAUSE_WM_HOLDER_KEY, PAUSE_WM_SOURCE

    pool = WorkerPool(q, slots=1)
    pool.pause(True, holder_kind="machine", actor="eval-window")
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY) == "machine"

    pool.pause(False, holder_kind="machine", actor="eval-window")
    held = q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY)
    assert held == "machine", (
        f"the resume erased who held the fleet; row reads {held!r}")
    rows = _journal(q)
    assert [r[1] for r in rows] == ["1", "0"], rows
    assert rows[1][4] == rows[0][0], "the lift row still points at the take it closed"


def test_the_startup_reconciliation_of_a_dead_machines_hold_keeps_its_attribution(q):
    """Clause 2, second release path — the one `pause(False)` never sees.

    `_release_dead_machine_pause` is the release nobody chose, and it used to write
    `0` to BOTH rows, so the hold that most needed an explanation was the one whose
    trace was destroyed. After the reconciliation the holder row still reads
    `machine`, and the journal's lift row carries `actor=startup-reconcile`, which
    is how a later reader tells a reconciled release from a clicked one.
    """
    from workers.pool import PAUSE_WM_HOLDER_KEY, PAUSE_WM_KEY, PAUSE_WM_SOURCE

    _hold_pause(q, "machine", held_for_hours=0.0, lease_age_s=360.0)
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY) == "machine"
    seeded = _journal(q)
    assert len(seeded) == 1 and seeded[0][1] == "1", seeded

    WorkerPool(q, slots=1)                       # a boot reconciles at construction
    assert q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "0", "the fleet resumed"
    held = q.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY)
    assert held == "machine", (
        f"startup reconciliation erased the kind that held; row reads {held!r}")

    rows = _journal(q)
    assert len(rows) == 2, f"the reconciled release is a transition: {rows}"
    assert rows[1][1] == "0" and rows[1][2] == "machine", rows
    assert rows[1][3] == "startup-reconcile", rows


def _stall_factor_comment() -> str:
    """The `#:` block that documents ``STALL_FACTOR``, de-commented and collapsed.

    Same shape as `_ban_section_header` in `tests/test_egress_window_unit.py:1345`,
    for the same reason: a comment that wraps at ~79 columns cannot be needle-checked
    line by line, because the phrase you want straddles a newline. Collapsing the
    whitespace means a rewrap of the comment never breaks the pin, and a pin that
    breaks on a rewrap gets deleted instead of respected.
    """
    lines = inspect.getsource(dispatch_watch).splitlines()
    try:
        idx = next(i for i, ln in enumerate(lines)
                   if ln.startswith("STALL_FACTOR ="))
    except StopIteration:
        raise AssertionError(
            "STALL_FACTOR is no longer a module-level assignment, so the comment "
            "that records its ruling is no longer readable where it is documented")
    end = idx
    while end > 0 and lines[end - 1].lstrip().startswith("#:"):
        end -= 1
    assert end < idx, "STALL_FACTOR has no `#:` comment block above it at all"
    header = " ".join(ln.lstrip()[2:].strip() for ln in lines[end:idx])
    return " ".join(header.split())


def test_stall_factor_comment_records_the_ruling_and_not_the_question():
    """#3307: the ~190 s alarm question is CLOSED in the comment, with its ruling.

    #3061's owed-check pass `20261025_060328_owedcheck_b7fe` (2026-10-25,
    `follow_up: 3307`) ruled that a ~190 s whole-process event-loop block gets no
    alarm, and the block above `STALL_FACTOR` still described that as a question
    waiting on someone. An open question written into a hot-path module is a question
    the next owed-check pass re-files — which is exactly what produced this item — so
    what is pinned here is the DECISION and the reasons a reader needs so the factor
    is not re-litigated from memory:

    * no alarm for a transient block, because the streak rail drops a source that
      reads clean at the next measurement (`self._since.pop(name)`), so what announces
      is a stall read past the window twice running — and a whole-process block never
      reaches that shape at all, because it ages both stamps together and reads
      ``downtime``, which is not a stall (#3457; the bullet used to say a block merely
      had to be "measured twice past the window before it can announce", which the
      code has never done);
    * 3.0 held BY RULING, with its price named — a factor of 4 moves the 60 s
      source's real-stall delay from 180 s to 240 s to buy silence the grace already
      gives;
    * the >=240 s case is a different failure and belongs outside the loop;
    * the falsification that opened the question survives (six events, 2026-10-17 to
      2026-10-19, 186-209 s), because a decision that erases the evidence for the
      question reads as a decision that never needed making;
    * and the ruling is PROSPECTIVE — 0 log gaps >=150 s in the 4.2 post-landing days
      — which the comment says rather than lets a reader assume.
    """
    header = _stall_factor_comment()

    # Clause 1: the question is not left open anywhere in the block.
    assert "owed ruling" not in header, (
        "the STALL_FACTOR comment still defers the ~190 s alarm question to an owed "
        "ruling, which is the sentence that made the next owed-check pass file #3307")
    # Scoped to sentences about THIS question. A whole-block substring sweep would
    # fail on any unrelated future sentence — "the 900 s source is untouched by this"
    # is a legitimate sentence in the same block — and a node that fails for unrelated
    # reasons is a node that gets deleted rather than respected.
    sentences = [s.strip() for s in header.split(". ") if s.strip()]
    open_phrases = ("still open", "remains open", "is open", "open question",
                    "undecided", "unresolved", "untouched", "to be decided", "TBD")
    about = [s for s in sentences
             if "alarm" in s or "question" in s or "factor" in s]
    assert about, (
        "no sentence in the block mentions the alarm, the question or the factor, so "
        "this node has nothing to check — the ruling paragraph has been restructured "
        "out of existence")
    for sentence in about:
        for open_phrase in open_phrases:
            assert open_phrase not in sentence, (
                f"the block still calls the alarm question {open_phrase!r}: "
                f"{sentence!r} — a recorded decision has to read as one, or the next "
                "triage pass re-files it")
    assert "ruled" in header, (
        "the block no longer says the question was ruled on, so a reader cannot tell "
        "a settled threshold from an unexamined default")

    # Clause 2: the decision and the mechanism that carries it.
    assert "get NO alarm" in header, (
        "the block does not state the decision affirmatively (a ~190 s whole-process "
        "event-loop block gets NO alarm)")
    assert "self._since.pop(name)" in header, (
        "the block dropped the mechanism the ruling rests on: the per-process streak "
        "rail forgets a source whose age reads clean at the next measurement, so a "
        "one-pass stall cannot announce — cite the call, not a line number, because a "
        "line number here moves on the next unrelated edit")
    # #3457: the OLD sentence here read "only a block measured twice past the window
    # can announce", which the code has never done. A whole-process block ages BOTH
    # watermarks, so `verdict` answers ``downtime`` with `stalled: False`
    # (`workers/dispatch_watch.py:248-258`) and `tick()` pops `_since` and `continue`s
    # on a non-stalled row (`:433-438`) — pinned as behaviour by
    # ``test_a_stamp_that_aged_only_because_the_pool_was_down_is_downtime``, which
    # asserts exactly `state == STATE_DOWNTIME`, `stalled is False` and
    # ``watch.tick() == []``. What announces is a source still being ASKED (attempt
    # stamp fresh) that keeps no clean return, read STALLED on two consecutive ticks.
    assert "announce condition is a stall measured twice" in header, (
        "the block no longer states the real announce condition: a source that keeps "
        "reading STALLED across two consecutive ticks")
    assert "measured twice past the window" not in header, (
        "the false claim is back: a block measured twice past the window CANNOT "
        "announce, because ageing both watermarks makes the row `downtime`, which is "
        "not a stall — the claim already produced one unconfirmable owed check")
    assert "ages BOTH watermarks" in header and "``downtime``" in header, (
        "the block no longer says what a whole-process block actually does: both "
        "stamps age, the verdict reads downtime, and nothing is announced")
    assert "``stalled: False``" in header and "silent" in header and "at ANY length" in header, (
        "the block must say the block case is silent here at any length, not merely "
        "quiet on one pass — that is the sentence a reader needs before touching the "
        "factor")
    # …and the block has to name the ONE source class for which the silence above does
    # not hold, or "silent at ANY length" reads as a universal. `verdict` skips the
    # downtime branch for a `REPOLL_ON_COMPLETE` source (its attempt stamp is re-armed
    # to the epoch), so a block on such a source does read a stall and does announce —
    # the exemption the behaviour node at
    # ``test_a_stamp_that_aged_only_because_the_pool_was_down_is_downtime`` also holds.
    assert "REPOLL_ON_COMPLETE" in header, (
        "the block claims a block is silent at any length without naming the "
        "REPOLL_ON_COMPLETE sources it is false for, which are exactly the ones the "
        "downtime branch must never quiet")
    assert "DispatchWatch.tick" in header, (
        "the block no longer names the rail that retires the transient shape")
    # And the symbol it names has to exist. The first draft of this citation said
    # `WorkerPool._check_stalls`, a method this repo has never had — the gate's review
    # caught it, and a reader following it would have found nothing. A comment that
    # cites a mechanism is only worth pinning if the mechanism is real, so the
    # citation is resolved against the module rather than against my memory.
    tree = ast.parse(inspect.getsource(dispatch_watch))
    klass = next((n for n in tree.body
                  if isinstance(n, ast.ClassDef) and n.name == "DispatchWatch"), None)
    assert klass is not None, (
        "there is no DispatchWatch class, so the comment's rail citation is stale")
    assert any(isinstance(n, ast.FunctionDef) and n.name == "tick" for n in klass.body), (
        "`DispatchWatch.tick` does not exist: the comment cites a rail that is not in "
        "the module, which is how a documented mechanism becomes folklore")

    # Clause 3: held by ruling, and the price that ruled it.
    assert "BY RULING" in header, (
        "3.0 must read as held BY RULING, not as the untouched default #3061 left it")
    assert "Raising the factor to 4" in header, (
        "the block no longer names the alternative that was weighed and refused")
    assert "from 180 s to 240 s" in header, (
        "the ruling's whole argument is a price: a factor of 4 delays the 60 s "
        "source's real-stall announcement from 180 s to 240 s. Without the number a "
        "future reader re-raises the factor for free")
    assert "buy silence the grace already provides" in header, (
        "the block must say what the extra delay would have bought: silence the "
        "grace pass already provides")

    # Clause 4: the ledger entry, so a settled ruling is distinguishable from a
    # remembered one.
    assert "20261025_060328_owedcheck_b7fe" in header, (
        "the block must name the owed-check entry that decided this; an uncited "
        "decision is indistinguishable from a developer's preference")

    # Clause 5: the falsification survives, and the value did not move.
    assert "186-209 s" in header, (
        "the falsifying measurements were deleted with the question they falsified")
    assert "2026-10-17" in header and "2026-10-19" in header, (
        "the falsification lost its dates, so it can no longer be re-checked")
    assert "no boot and no failed enqueue behind them" in header, (
        "the falsification lost what ruled out the two innocent explanations")
    assert "each recovering on the next pass" in header, (
        "the falsification lost the recovery that makes these events the shape the "
        "grace rail exists to swallow")
    # #3457 clause 3: the boundary is structural. The old text implied the >=240 s
    # case was merely the length at which a block starts to survive the grace rail, so
    # a reader could conclude a different factor would catch a dead loop. It cannot:
    # under the window a block reads ``ok``, over it reads ``downtime``, and both
    # branches return `stalled: False` — there is no owner for the class in this
    # module at any factor, which is the argument for the outside watchdog.
    assert "no multiple of this factor can make a block announce" in header, (
        "the >=240 s boundary is stated as if tuning it could reach the dead-loop "
        "class; no multiple can, and the block has to say so or the next reader "
        "re-raises the factor to catch a stopped loop")
    assert "reads ``ok``" in header and "reads ``downtime``" in header, (
        "the block must give both sides of the boundary, since the two together are "
        "why the class has no owner here")
    assert "watchdog outside the loop" in header, (
        "the block no longer says where a dead loop belongs (>=240 s on the 60 s "
        "source), which is the boundary that keeps this threshold from being asked to "
        "cover a loop that is not running")
    assert "Prospective rather than measured" in header and "0 log gaps >=150 s" in header, (
        "the ruling is prospective by its own record; the comment has to say so or a "
        "reader takes it for a measured tolerance")

    # Comment-only change: the constant is still the ruled value, read out of the
    # AST rather than by line number.
    tree = ast.parse(inspect.getsource(dispatch_watch))
    value = next((node for node in tree.body
                  if isinstance(node, ast.Assign)
                  and any(getattr(t, "id", "") == "STALL_FACTOR" for t in node.targets)),
                 None)
    assert value is not None, "the STALL_FACTOR assignment disappeared"
    assert isinstance(value.value, ast.Constant) and value.value.value == 3.0, (
        "STALL_FACTOR moved off 3.0: this item records a ruling that KEPT the value, "
        "so any drift here is a behaviour change smuggled into a comment edit")
    assert dispatch_watch.STALL_FACTOR == 3.0


# ---------------------------------------------------------------------------
# #3526 — the pool is the writer that knows which function it ran
# ---------------------------------------------------------------------------


async def test_a_successful_run_stores_the_kind_it_was_claimed_under(q, monkeypatch):
    """Clause 1's writer, across the real boundary: a claimed item goes through a
    real pool and the stored row names its kind.

    Everything up to this node asserted on a `record_run` call made by a test. The
    caller in production is `workers/pool.py`, which holds a `QueueItem` and is the
    only party that can say which of a source's two functions ran — `youtube-digest`
    its videos and its paper children, both arriving on one source name. The kind
    has to survive the hand-off from `item` into the row, because everything
    downstream (the rollup's split, the health payload's `by_kind`, and the owed
    ruling on whether the paper half should become its own source) reads a number
    that comes from this line and not from a join.

    The kind is deliberately NOT the default the existing tests use: `"paper"` on a
    source named `youtube-digest` is the case where a writer that reached for
    `item.source` instead of `item.kind` would still store a plausible-looking
    string, so the assertion is on the exact value and not on non-emptiness.
    """
    async def execute(item):
        return {"summary": "digested 2511.00001"}

    q.enqueue("youtube-digest", "paper", payload={"arxiv_id": "2511.00001"})
    runs = await _drain_one(
        q, monkeypatch, SimpleNamespace(NAME="youtube-digest", execute=execute),
        source_name="youtube-digest")

    assert runs[0]["kind"] == "paper", (
        "the pool wrote a run row that cannot say which of the source's functions "
        f"it was: kind={runs[0]['kind']!r}")


async def test_a_raised_failure_stores_the_kind_because_that_is_the_run_an_alarm_fires_on(
        q, monkeypatch):
    """The exception arm, and the reason all three arms have to carry the key.

    A run that died is the run a fail rate is about, so a `paper` attempt that
    raised has to land in the paper tally — leaving the key off this arm would
    leave the failures unkinded and the per-kind rate blind in exactly the place it
    was added to see. The masked figure this closes is measured, not hypothetical:
    on the live store on 2026-11-04 `youtube-digest` published one health row of
    `total: 50, failed: 1, fail_rate: 0.02`, and the single failure inside it was a
    paper run, whose own half of that window was 7 runs and 1 failure — 1 in 7.
    """
    async def execute(item):
        raise ValueError("arxiv fetch failed")

    q.enqueue("youtube-digest", "paper", payload={"arxiv_id": "2511.00002"})
    runs = await _drain_one(
        q, monkeypatch, SimpleNamespace(NAME="youtube-digest", execute=execute),
        source_name="youtube-digest")

    assert runs[0]["status"] == "failed"
    assert runs[0]["kind"] == "paper", (
        "the failed arm lost the kind, so a paper failure would be counted against "
        "the video half")


async def test_a_timed_out_run_stores_the_kind_too(q, monkeypatch):
    """The third arm: the overrun. Same key, different `record_run` call site.

    The three arms of the pool's completion path are three separate calls, and the
    one that reads as the odd case — a cancelled coroutine, a summary the pool
    wrote itself — is the one most likely to be re-typed without the extra
    argument. A cap of 1 second and a 30-second sleep is the same fixture
    `test_a_run_that_overruns_its_cap_is_stopped_and_recorded` uses, so nothing
    here depends on a new kind of timing.
    """
    async def execute(item):
        await asyncio.sleep(30)

    q.enqueue("youtube-digest", "paper", payload={"arxiv_id": "2511.00003"})
    runs = await _drain_one(
        q, monkeypatch, SimpleNamespace(NAME="youtube-digest", execute=execute),
        source_name="youtube-digest", cfg={"max_duration_seconds": 1})

    assert runs[0]["status"] == "failed"
    assert "max_duration_seconds=1" in runs[0]["summary"]
    assert runs[0]["kind"] == "paper", (
        "the timeout arm's row lost the kind its item was claimed under")


# ---------------------------------------------------------------------------
# How old the claimed row was, published on the run row (#4035)
# ---------------------------------------------------------------------------


def _backdate(q, item_id: int, seconds: int) -> datetime:
    """Age a row by `seconds`, the way a held pool ages one without trying.

    Returns the `enqueued_at` this wrote, so the caller can freeze the claim clock
    to the instant the row is exactly `seconds` old — see `_freeze_claim_clock`.

    Composed in Python, not with SQLite's `strftime(... '%f' ...)`: SQLite's `%f` is
    `SS.SSS`, not microseconds, so that route stores something like
    `2026-11-10T14:56:27.27.657Z`, which is no timestamp at all. The field under
    test publishes nothing for a stamp it cannot read, so a helper that mangles the
    format fails as a missing key and reads as an implementation bug.
    """
    born = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    with q._connect() as c:
        c.execute("UPDATE queue SET enqueued_at = ? WHERE id = ?",
                  (born.isoformat().replace("+00:00", "Z"), item_id))
    return born


def _freeze_claim_clock(monkeypatch, at: datetime) -> None:
    """Pin every stamp `claim_next` writes to one instant.

    Without it an expected age is a difference of two wall-clock readings, and the
    second one is whenever the pool happened to get to the row. `_drain_one` gives
    the claim a 60-second deadline, and the gate runs eight of these processes on
    one box, so the gap is not zero: measured 2026-11-11, a 1.5 s gap between
    stamping `enqueued_at` and the claim publishes 87738 where the node asserts
    87737. Freezing makes the expected age the difference of two stamps THIS file
    wrote, which is what `tests/test_workers_queue.py` already does for the same
    field.
    """
    from workers import queue as queue_mod

    monkeypatch.setattr(queue_mod, "_now_iso", lambda: at.isoformat())


def _unreadable_enqueued_at(q, item_id: int) -> None:
    """Give the row a stamp no parser accepts, which is the row's other failure.

    `enqueued_at` is a plain TEXT column, so a writer outside this module can put
    anything in it. The published answer must then be absence, not 0.
    """
    with q._connect() as c:
        c.execute("UPDATE queue SET enqueued_at = ? WHERE id = ?",
                  ("yesterday-ish", item_id))


def _run_record_front_matter(path) -> dict:
    """The front matter of one run record, parsed the way a reader parses it."""
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1])


async def test_a_run_row_carries_the_age_of_the_row_that_produced_it(q, monkeypatch):
    """A replay of a dead cycle has to be readable in the runs table.

    The `person` hold of 2026-11-10T03:59:26Z → 2026-11-11T06:23:09Z left every
    `scheduled-task` row enqueued during it sitting `queued`, and the release
    claimed them hours later: task #38's row went in at 2026-11-10T06:00:54Z and was
    taken at 2026-11-11T06:23:11Z — 24 h 22 m 17 s, older than that task's own
    `frequency: daily` period — so the 2026-11-10 nightly cycle ran on 2026-11-11.
    The run row said nothing about it: `meta_json` held `session_ids`, `scratchpad`
    and `num_turns`, and every one of those describes the run, not the dispatch.

    This is the boundary the field has to cross: the pool holds the claimed item,
    `WorkQueue.record_run` writes the row, and no source is in the loop to pass the
    number on. 87737 s is that claim's age exactly — and because "exactly" is only
    measurable against a frozen claim clock, the node freezes one rather than
    trusting when the pool got around to the row.
    """
    async def execute(item):
        return {"status": "success", "summary": "cycle ran"}

    item_id = q.enqueue("s", "task", payload={"task_id": "38"})
    born = _backdate(q, item_id, 87737)
    _freeze_claim_clock(monkeypatch, born + timedelta(seconds=87737))

    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))

    meta = json.loads(runs[0]["meta_json"])
    assert meta["queue_age_seconds"] == 87737, (
        "the run row does not say how long its queue row waited: "
        f"{meta.get('queue_age_seconds')!r}")
    assert {"session_ids", "scratchpad"} <= set(meta), (
        "the age arrived but the keys the row always had did not")


async def test_the_death_row_of_a_stale_run_keeps_its_age_beside_failure_kind(
        q, monkeypatch):
    """The arm that spreads `**death` last must not lose the age.

    Task #42 died of `StreamStalledError` at 1260.4 s of its 1800 s cap on a row
    claimed 12 h 12 m 17 s after it was enqueued (43937 s). `failure_kind: infra` on
    its own reads as "the engine hiccuped"; with the age it reads as an
    already-dead cycle's run dying late. The two keys are only useful together, and
    the exception arm is the one where a spread order can silently drop one. The
    claim clock is frozen so the asserted 43937 is this file's arithmetic, not a
    race with the pool.
    """
    async def execute(item):
        raise RuntimeError("StreamStalledError: no token for 1200s")

    item_id = q.enqueue("s", "task", payload={"task_id": "42"})
    born = _backdate(q, item_id, 43937)
    _freeze_claim_clock(monkeypatch, born + timedelta(seconds=43937))

    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))

    meta = json.loads(runs[0]["meta_json"])
    assert meta["exception"] == "RuntimeError"
    assert "failure_kind" in meta, "the death arm stopped naming how the run died"
    assert meta["queue_age_seconds"] == 43937, (
        f"`**death` shadowed the age: {meta.get('queue_age_seconds')!r}")


async def test_the_bound_age_reaches_the_run_record_across_the_pools_task(
        q, monkeypatch, tmp_path):
    """The record is written three frames away, inside the task `wait_for` creates.

    `_bind_queue_age` runs in the worker coroutine (`workers/pool.py:2062`); the
    source's `execute` runs one line later INSIDE the task `asyncio.wait_for` makes,
    and `app.autonomy.run_task`'s `_records_trigger` decorator reads `RUN_QUEUE_AGE`
    from there, three frames deeper still. A `ContextVar` set before that hop is
    visible inside the task's copied context, while a set made inside never comes
    back out — so the whole run-record half of #4035 rests on that one asymmetry, and
    nothing in the tree crossed it before this node: the run-record file's nodes bind
    the variable in the same coroutine that reads it, which passes whatever order the
    pool binds in.

    Everything here is the real thing — a real claimed row, the pool's real binder,
    the pool's real `wait_for`, the real decorator, the real writer — with only the
    model turn absent. 87737 s is task #38's claim at 2026-11-11T06:23:11Z against a
    row enqueued 2026-11-10T06:00:54Z.
    """
    from app import autonomy

    written: list = []

    async def execute(item):
        @autonomy._records_trigger
        async def run_body():
            return autonomy._write_run_record(
                task_id=38, run_id="run_38_20261111_062311", status="success",
                started_at="2026-11-11T06:23:11Z",
                completed_at="2026-11-11T06:35:11Z", duration_seconds=720.0,
                summary="nightly cycle", body="## Response\n\nok\n")

        written.append(await run_body())
        return {"status": "success", "summary": "cycle ran"}

    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    item_id = q.enqueue("s", "task", payload={"task_id": "38"})
    born = _backdate(q, item_id, 87737)
    _freeze_claim_clock(monkeypatch, born + timedelta(seconds=87737))

    await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute))

    assert written and written[0] is not None, (
        "the run body never got as far as a readable record, so it proves nothing "
        "about what it wrote")
    fm = _run_record_front_matter(written[0])
    assert fm["queue_age_seconds"] == 87737, (
        "the age bound in the worker coroutine did not survive into the task the "
        f"source's body ran inside: {fm.get('queue_age_seconds')!r}")
    assert "trigger" in fm, (
        "`_records_trigger` seeds `trigger` and `queue_age_seconds` from one read of "
        f"one dict, so a record with neither names the hop as missing, not the age: "
        f"{sorted(fm)!r}")


async def test_an_unreadable_claim_stamp_reaches_the_record_with_no_age_key(
        q, monkeypatch, tmp_path):
    """Absence crosses the same hop, and the sibling key proves the block landed.

    `_bind_queue_age` binds `None` for a row whose `enqueued_at` it cannot read, the
    decorator seeds that `None`, and `_write_run_record` skips a `None` value — so the
    record says nothing about the wait instead of publishing 0, which is the reading
    "claimed the instant it was enqueued" and the one a stale row must never be filed
    into. Same shape as the node above with only the stamp changed: that pair is one
    test of the mechanism and one of the value.
    """
    from app import autonomy

    written: list = []

    async def execute(item):
        @autonomy._records_trigger
        async def run_body():
            return autonomy._write_run_record(
                task_id=100, run_id="run_100_20261111_090059", status="success",
                started_at="2026-11-11T09:00:59Z",
                completed_at="2026-11-11T09:12:59Z", duration_seconds=720.0,
                summary="nightly cycle", body="## Response\n\nok\n")

        written.append(await run_body())
        return {"status": "success", "summary": "cycle ran"}

    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    item_id = q.enqueue("s", "task", payload={"task_id": "100"})
    _unreadable_enqueued_at(q, item_id)

    runs = await _drain_one(q, monkeypatch,
                            SimpleNamespace(NAME="s", execute=execute))

    assert written and written[0] is not None, "no record, so nothing to weigh"
    fm = _run_record_front_matter(written[0])
    assert "queue_age_seconds" not in fm, (
        f"an unreadable stamp published an age: {fm['queue_age_seconds']!r}")
    assert "trigger" in fm, (
        "the age must be the only thing the unreadable stamp took away")
    assert "queue_age_seconds" not in json.loads(runs[0]["meta_json"]), (
        "the run row and the run record disagree about a row that cannot be read")


# ---------------------------------------------------------------------------
# #4103 — one cap, read once, and the fallback visible on the row
#
# The pair this replaces: `workers/pool.py` enforced 900 on a missing
# `max_duration_seconds` while `scheduled_task.execute` sized `run_task`'s own
# deadline from a second default of 1800, under a configured 3600. A missing key
# therefore gave an inner 1770 s under an outer 900 s kill — the pool winning by
# 870 s, which `architecture/autonomy.md` ("Two timeouts, and the thirty seconds
# between them") records as 309 cancelled runs with no run record and 96.9
# GPU-hours. The caps are now one call:
# `workers.pool.source_max_duration_seconds`.
# ---------------------------------------------------------------------------

import workers.pool as worker_pool  # noqa: E402  (section-local: the accessor this pins)
from tests.test_workers_sources import CAP_STATES, _cap_handed_to_run_task


def _config_that_raises():
    """The fifth state: the config store itself is unreadable."""
    raise RuntimeError("config.yaml could not be read")


#: The four states of the contract, plus the reader that raises. A state absent
#: from this table is a state in which the two timers have never been compared.
POOL_CAP_STATES = [*CAP_STATES,
                   ("config-unreadable", _config_that_raises, 900, "config_unreadable")]


def _task_side_timeout(declared: int, cap: int) -> int:
    """`max(60, min(declared, cap - 30))` — the expression inside `app.autonomy.run_task`.

    A copy, not an import, for the reason `tests/test_autonomy_timeout.py` states:
    the expression is inline in `run_task`, which needs the whole harness to invoke,
    and that file pins the expression itself. What THIS node pins is which cap the
    expression is fed, and what the pool would have done at the same moment.
    """
    from app import autonomy
    return max(60, min(declared, int(cap) - autonomy._POOL_TIMEOUT_MARGIN))


@pytest.mark.parametrize("state,src_cfg,want_cap,want_reason", POOL_CAP_STATES,
                         ids=[s[0] for s in POOL_CAP_STATES])
def test_no_config_state_puts_the_two_timers_in_the_same_order(
        monkeypatch, tmp_path, state, src_cfg, want_cap, want_reason):
    """Clause 2: the task-side deadline sits strictly inside the pool's kill, every state.

    Equal caps is what caused the 309 lost runs; the pair this round replaced was
    WORSE than equal, because the inner timer was the longer one and the pool's
    cancel landed 870 s early with no handler left to write a record. Both figures
    are production's own — the inner from the kwarg `scheduled_task.execute`
    actually passes, the outer from `source_max_duration_seconds`, which is the value
    `WorkerPool._worker_loop` hands to `asyncio.wait_for`. `declared=7200` is the
    longer-than-the-cap case, where the cap is the only thing deciding the figure.
    """
    handed, _out = _cap_handed_to_run_task(monkeypatch, tmp_path, src_cfg)
    enforced, reason = worker_pool.source_max_duration_seconds("scheduled-task")
    inner = _task_side_timeout(declared=7200, cap=handed)

    assert handed == enforced == want_cap, (
        f"{state}: `execute` sized the run from {handed} s while the pool would kill at "
        f"{enforced} s (both expected {want_cap} s) — the pool wins, `run_task`'s handler "
        "never runs, and no run record is written")
    assert reason == want_reason, f"{state}: fallback reason {reason!r}, expected {want_reason!r}"
    assert inner < enforced, (
        f"{state}: a task-side timeout of {inner} s is not strictly under the pool's "
        f"{enforced} s cap, so the pool cancels `run_task` before its own handler runs")
    assert inner == (3570 if want_cap == 3600 else 870), (
        f"{state}: the effective task-side timeout moved to {inner} s, which is the "
        "number architecture/autonomy.md states for this state")


@pytest.mark.parametrize("state,src_cfg,want_cap,want_reason", CAP_STATES,
                         ids=[s[0] for s in CAP_STATES])
def test_the_handed_cap_leaves_room_under_the_timer_the_pool_actually_reads(
        monkeypatch, tmp_path, state, src_cfg, want_cap, want_reason):
    """Clause 2's numeric falsifier: the pair, measured with no new symbol in sight.

    The table above fails at base only with an `ImportError` about
    `source_max_duration_seconds`, which says the accessor is missing and not that
    the two timers disagreed — a rename of the accessor would blind it. This node
    therefore reads the OUTER cap the way `WorkerPool._worker_loop` read it before
    #4103 (the retired expression, spelled out below, deliberately not imported) and
    weighs the inner deadline against it. At base the `key-absent-from-block` row
    gives 1800 handed against 900 enforced — `max(60, min(7200, 1800 − 30))` = 1770 s
    of task under a 900 s kill — and fails with those numbers. After, every row's
    inner figure is the configured-or-fallback cap minus 30, strictly inside.
    """
    handed, _out = _cap_handed_to_run_task(monkeypatch, tmp_path, src_cfg)

    # The retired outer read, verbatim, so this node cannot be satisfied by a function
    # name: it is a claim about the number, not about who computed it.
    block = src_cfg.get("scheduled-task", {}) if isinstance(src_cfg, dict) else {}
    try:
        outer = int(block.get("max_duration_seconds",
                              worker_pool._DEFAULT_MAX_DURATION_SECONDS))
    except (TypeError, ValueError):
        # The retired read raised HERE, and the pool's outer try/except turned that
        # raise into a `failed` item before the source ran at all — a config typo
        # taking the source down, with no run record either. The accessor falls back
        # instead, so all that is left to weigh on this row is the fallback's room.
        outer = worker_pool._DEFAULT_MAX_DURATION_SECONDS
    inner = _task_side_timeout(declared=7200, cap=handed)

    assert inner < outer, (
        f"{state}: `execute` sized the run from {handed} s (effective {inner} s) while the "
        f"pool's own read of the same key gives {outer} s — the pool cancels `run_task` "
        f"{inner - outer} s before its handler runs, and the run leaves no record behind")
    assert handed == want_cap, (
        f"{state}: the cap handed to `run_task` is {handed}, expected {want_cap}")


async def test_a_run_sized_by_the_fallback_cap_carries_it_on_the_row(q, monkeypatch,
                                                                    caplog, tmp_path):
    """Clause 4, across the real seam: `runs.meta_json` holds the token, and only when the fallback fired.

    A source's return dict is not the record — `normalize_result` and the pool's own
    merge write the row — so this runs one item through a real pool and reads the
    stored row back, the way the `round_id` node above pins its own crossing. The
    contrast half is what keeps the instrument readable: on a block that names the
    cap the key must be ABSENT, or every healthy run carries it and "the fleet lost
    its cap" is once again indistinguishable from a normal week.
    """
    async def execute(item):
        return {"summary": "ran under a cap that was not in config"}

    q.enqueue("s", "k")
    with caplog.at_level(logging.WARNING, logger="lloyd-workers.pool"):
        runs = await _drain_one(q, monkeypatch,
                               SimpleNamespace(NAME="s", execute=execute),
                               cfg={"enabled": True})   # block present, key gone

    meta = json.loads(runs[0]["meta_json"])
    assert meta.get(worker_pool.CAP_FALLBACK_META_KEY) == "key_absent", (
        f"the row does not say its {worker_pool._DEFAULT_MAX_DURATION_SECONDS} s cap "
        f"was a fallback, so a halved budget reads as a task that timed out early: {meta}")
    assert "no readable max_duration_seconds for source s" in caplog.text, (
        f"the pool enforced the fallback without warning: {caplog.text}")

    q2 = WorkQueue(tmp_path / "workers-cap-named.db")
    q2.enqueue("s", "k")
    runs2 = await _drain_one(q2, monkeypatch, SimpleNamespace(NAME="s", execute=execute),
                             cfg={"max_duration_seconds": 30})
    meta2 = json.loads(runs2[0]["meta_json"])
    assert worker_pool.CAP_FALLBACK_META_KEY not in meta2, (
        f"a run whose cap came from config still names a fallback: {meta2}")


async def test_a_run_killed_under_a_fallback_cap_names_the_fallback(q, monkeypatch):
    """The timeout arm — the row a person actually reads after a kill.

    `max_duration_seconds` alone on that row cannot say whether the cap that killed
    the run was configured or guessed, which is the difference between "this task
    wants a longer budget" and "every source in the fleet is being cut at the pool
    fallback". No test may wait the 900 s the fallback is, so the constant is patched
    to 1 s: the state under test (the cap is the fallback, not config) is unchanged,
    only its size.
    """
    monkeypatch.setattr(worker_pool, "_DEFAULT_MAX_DURATION_SECONDS", 1)

    async def execute(item):
        await asyncio.sleep(30)

    q.enqueue("s", "k", payload={"task_id": 7})
    runs = await _drain_one(q, monkeypatch, SimpleNamespace(NAME="s", execute=execute),
                            cfg={"enabled": True})

    meta = json.loads(runs[0]["meta_json"])
    assert meta["pool_timeout"] is True and meta["max_duration_seconds"] == 1, meta
    assert meta.get(worker_pool.CAP_FALLBACK_META_KEY) == "key_absent", (
        f"a run killed at a guessed cap left no trace of it being guessed: {meta}")
    assert "TimeoutError" in runs[0]["summary"], runs[0]["summary"]


# ---------------------------------------------------------------------------
# #4381: a source's reply has to reach `runs.response_json`
# ---------------------------------------------------------------------------
#
# `pool.py:2427` books `response_json=norm["response"]`, and `normalize_result`
# defaults a missing key at `pool.py:526` with `str(result.get("response") or "")`, so
# a source that never sets the key is stored as an empty string and nothing anywhere
# errors. That is how all 913 board-steward rows came to hold nothing, and why
# `workers/board_disagreement.py:317` can publish "the model's raw reply is stored
# nowhere" as a known limit. `autoresearch` has always set it (`sources/autoresearch.py:107`)
# and its 160 rows are all non-empty, which is what makes this a missing key rather
# than an unreachable column. These two nodes run the REAL source through the REAL
# pool writer and read the stored row back, because the boundary is the pool.


_STEWARD_REPLY = "Item 7 is confirmed with an acceptance, so it goes up_next."
_STEWARD_ANSWER = {
    "moves": [{"item_id": 7, "status": "up_next", "note": "confirmed, ready",
               "tags_add": [], "tags_remove": []}],
    "next_pick": 7, "next_pick_reason": "oldest confirmed item",
    "summary": "1 move, nothing held"}


async def _one_steward_run(q, tmp_path, monkeypatch, *,
                           text=_STEWARD_REPLY, answer=_STEWARD_ANSWER,
                           structured_error=""):
    """One board-steward run through a real pool, with the engine turn the only fake.

    The board and ledger are `test_board_steward`'s own fixture and helpers, imported
    rather than re-implemented: a second copy of the board writer here would be a
    fixture that can drift from the source's own tests and quietly stop exercising
    the path. `run_prompt_in_session` is faked because this cannot boot an engine;
    the parse, the returned record, `normalize_result` and the INSERT are production.
    """
    from scripts.automod import backlog as B
    from workers.sources import _common as C
    from workers.sources import board_steward as BS
    from tests.test_board_steward import S, _ten_item_board

    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "STATE_DIR", tmp_path / "state")
    _ten_item_board(d)

    async def turn(prompt, **kw):
        return {"text": text, "session_id": "sess-steward", "stop_reason": "stop",
                "num_turns": 3, "structured": answer,
                "structured_error": structured_error}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)

    q.enqueue(BS.NAME, "tick", payload={"apply": False})
    return await _drain_one(q, monkeypatch, BS, source_name=BS.NAME)


def _json_valid(db_path, source):
    """`json_valid()` as the fleet measures it — the predicate `WorkQueue.run_rollup_by_source` uses."""
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "select count(*) from runs where source=? and json_valid(response_json)",
            (source,)).fetchone()[0]
    finally:
        conn.close()


async def test_a_board_steward_run_stores_its_reply_where_sql_can_read_it(
        q, tmp_path, monkeypatch):
    """#4381 clause 2: the stored row, not the returned dict.

    The reader that wanted this is `workers/board_disagreement.py`, which files a
    steward/state-machine disagreement and can only attach the steward's `moves` and
    the machine's `disagree_sides` — ruling either side needs the reply, and today
    every board-steward row answers `""`. Asserted through `json_valid` rather than
    `json.loads` alone because the fleet's own liveness measure is that SQL predicate
    (`WorkQueue.run_rollup_by_source`): a value that is not JSON is invisible to the check the
    column exists to satisfy.

    The `source` name is asserted too, and in both spellings: the run row is
    `board-steward` with a hyphen and the ledger event kind is `board_steward`, so a
    query written with the underscored one returns 0 rows and reads as "no
    board-steward runs exist".
    """
    runs = await _one_steward_run(q, tmp_path, monkeypatch)

    assert runs[0]["status"] == "success", runs[0]["status"]
    stored = runs[0]["response_json"]
    assert stored, (
        "the empty string every board-steward row has held: the source set no "
        "`response` key and `normalize_result` defaults it to \"\"")
    doc = json.loads(stored)
    assert doc["text"] == _STEWARD_REPLY, "the raw reply, not the summary"
    assert doc["structured"]["next_pick"] == 7
    assert doc["structured"]["summary"] == "1 move, nothing held"
    assert doc["structured"]["moves"][0]["item_id"] == 7

    assert q.list_runs(source="board-steward", limit=5), "the row's source is hyphenated"
    assert not q.list_runs(source="board_steward", limit=5), (
        "an underscored source name matches no run row — the naming trap the item "
        "warns about, kept in the assertion so a future reader meets it here")
    assert _json_valid(q.db_path, "board-steward") == 1, (
        "the reply has to satisfy the same predicate the fleet counts liveness with")


async def test_an_over_long_board_steward_reply_is_cut_and_the_run_still_succeeds(
        q, tmp_path, monkeypatch):
    """#4381 clause 4: the bound, end to end, with the run kept.

    `queue.record_run` slices `response_json[:50000]` blind, and `normalize_result`
    slices at the same width one frame earlier: a long reply used to be cut at
    whatever character 50000 happened to be, which for a JSON document means
    `json_valid()` goes to 0 — the row is lost exactly when it is biggest. Now the
    source fits its own payload inside the bound and shortens the prose, so the
    stored row still parses, still says it was cut, and the run is still booked
    `success` rather than raising inside a worker.
    """
    runs = await _one_steward_run(q, tmp_path, monkeypatch, text="q" * 60_000)

    assert runs[0]["status"] == "success", runs[0]["status"]
    stored = runs[0]["response_json"]
    assert len(stored) <= 50_000, f"{len(stored)} characters stored over the bound"
    doc = json.loads(stored)
    from workers.sources import board_steward as BS
    assert doc["truncated"] is True and doc["text"].endswith(BS.RESPONSE_TRUNCATED_MARK)
    assert doc["structured"]["summary"] == "1 move, nothing held", (
        "the prose is the field that pays for the bound, not the answer")
    assert _json_valid(q.db_path, "board-steward") == 1, (
        "a cut that breaks the JSON is a row the fleet's liveness measure stops seeing")


# ---------------------------------------------------------------------------
# The infra refund (#5096)
#
# 2026-12-10: `hold_journal` id 1809 engaged `primary_hold` at 01:29:06Z with
# held_sources `["autocode"]` and detail "no answer (connection refused or timed
# out)"; id 1812 released it at 01:34:00Z with "HTTP 200". INSIDE that window three
# queue rows — 31925, 31943, 31952, every one of them `session-distill` — died three
# times each on `ConnectError: All connection attempts failed`, reached the cap of 3,
# and poisoned; their eventual success runs at 03:04:39Z / 03:04:54Z / 03:51:47Z came
# off the dead-letter pile through `Queue.revive`, not from a surviving attempt. The
# gate was not missing: `_primary_hold_held` runs before every claim and had already
# answered "the engine is not answering". A row whose source the hold does not name
# (`session-distill` self-enqueues and is not LONG_LIVED, so it is in neither half of
# the coverage) still dies, and `claim_next` in `workers/queue.py` raises `attempts` at
# the CLAIM itself — so an outage spent three attempts on work that never got
# to run. `_failure_kind_of` in `app/autonomy.py` rules for the autonomy lane that "an infra failure
# must not spend the retry budget so an outage can't disable the whole fleet", bounded
# by `_INFRA_CEILING = 5` because the same ruling without a ceiling loops forever. These
# nodes pin the queue-side half: the refund, its condition, and its ceiling of 2.
# ---------------------------------------------------------------------------

#: The stub is the journal's own answer, not a fiction: `primary_engine_answering` is
#: the seam `_primary_hold_held` reads, and the 2026-12-10 window read "no answer
#: (connection refused or timed out)".
def _primary_down(monkeypatch):
    import workers.pool as pool_mod
    monkeypatch.setattr(
        pool_mod, "primary_engine_answering",
        lambda timeout=2.0: (False, "no answer (stub: connection refused)"))


def _primary_up(monkeypatch):
    import workers.pool as pool_mod
    monkeypatch.setattr(
        pool_mod, "primary_engine_answering",
        lambda timeout=2.0: (True, "HTTP 200"))


def _hold_stands(monkeypatch, *, answering: bool) -> None:
    """Make the primary hold LIVE for this node, and answering the way the incident did.

    `tests/conftest.py::_primary_engine_probe_is_not_consulted` is autouse and sets
    `primary_hold_config` to `{"enabled": False}` for every test, because an unreachable
    engine is the hold's ON state and leaving it live would engage the gate in all 127
    nodes of this file. A #5096 node has to undo that or it measures the wrong thing: the
    refund's second condition is `self._primary_hold.get("engaged")`, and with the gate
    disabled `_primary_hold_held` returns before it ever probes, so the state stays False,
    the refund never fires, and a red node reads as "the fix does not work" when what it
    found was a fixture that switched the mechanism off. `tests/test_round_hold.py` is the
    file that already re-enables it the same way, and its docstring says so.

    Only `enabled` is re-decided here. `sources` is left at the shipped default —
    `DEFAULT_PRIMARY_HOLD_SOURCES`, which is `(autocode,)`, the same answer production
    gives because `config.yaml` has no `workers.primary_hold` block — so the hold these
    nodes stand up holds the source production holds and nothing else. That is the
    incident's exact coverage: the dead rows' source was outside it, which is why it was
    claimed at all inside an engaged hold. The probe is rate-limited to the moment of the
    claim by `probe_seconds`, and the node that checks the journal reads an engage, not a
    re-probe.
    """
    import workers.pool as pool_mod
    (
        _primary_up(monkeypatch) if answering else _primary_down(monkeypatch)
    )
    monkeypatch.setattr(
        pool_mod, "primary_hold_config",
        lambda: {"enabled": True, "probe_seconds": 0.0,
                 "min_claims_between_probes": 0, "max_hold_seconds": 900},
        raising=False)


class ConnectError(Exception):
    """The exception the 2026-12-10 rows actually died on, by NAME.

    `app.autonomy._failure_kind_of` decides on `type(exc).__name__` against
    `_INFRA_EXC_NAMES`, and the store's rows for queue_id 31925 / 31943 / 31952 carry
    `ConnectError` there with `$.failure_kind` = `infra`. The built-in `ConnectionError`
    is NOT in that set — raising it here would classify the death as `task`, take the
    refund path out of the test, and the node would pass by refusing the refund for the
    wrong reason. So the class is named for the store, not for the builtin.
    """


def _dies(exc_factory, name: str = "session-distill"):
    """A source whose only move is to die the way the incident's died.

    Deliberately NOT `LONG_LIVED`: that is production `session-distill`'s shape too, and
    it is why the 2026-12-10 rows were claimable at all inside an engaged hold. The hold
    in this harness is stood up by `_hold_holder()`, a separate silent source.
    """
    async def execute(item):
        raise exc_factory()
    return SimpleNamespace(NAME=name, execute=execute)


def _hold_holder():
    """The source that lets `primary_hold` engage: long-lived AND configured, like
    production `autocode`, and never given any work here.

    `_primary_hold_held` intersects `long_lived_sources(registry)` with the source config
    and returns before engaging when that intersection is empty, so a harness holding
    only a non-long-lived stub cannot reproduce the incident's precondition — it would
    measure "no hold, no refund" and read it as the fix not working.
    """
    async def execute(item):
        return {"summary": "the holder is never claimed in these nodes"}
    return SimpleNamespace(NAME="autocode", LONG_LIVED=True, execute=execute)


class _DeathRig:
    """A pool, one queue row that dies every time it is claimed, and the hold shaped like production's.

    Two things `_drain_one` cannot do, both of them the incident's shape. It patches the registry
    to a SINGLE entry, and with one non-long-lived source the hold's intersection is empty so it
    never engages; and it leaves `primary_hold_config` as the autouse fixture set it, which is
    disabled. So this re-enables the hold on the shipped source default (the silent
    long-lived `autocode` entry is what the hold then names) and adds a second source that is
    the one being claimed and dying — which is the uncovered case: the death's source is on
    the queue and the hold is standing, and neither half of the gate covers that pair.

    Each death brings its own pool and stops it again once the outcome is on disk, so a death
    is a whole process generation: that is clause 4's restart leg on every cycle, which is
    where the bound has to be measured because the bound is read off the row's run rows and not
    out of anything a pool remembers. Two hazards sit either side of it and both are why the
    stop is timed the way it is. Stop BEFORE the outcome is recorded and `claim()`'s `running`
    row is left for the next pool's startup recovery to finalise as `interrupted` — a walk
    counting refunds then reads `attempt_charged: None` where its second death should be. Leave
    a pool running across cycles and its worker takes the next claim as soon as the refunded row
    is claimable, so the walk reads the queue row in the middle of the following death.
    """

    def __init__(self, q, monkeypatch, dies, item_id: int, *, max_duration: int = 30):
        self.q = q
        self.monkeypatch = monkeypatch
        self.dies = dies
        self.item_id = item_id
        self.max_duration = max_duration
        self.pool = None
        self._seen = 0

    async def start(self) -> None:
        import workers.sources as sources
        from workers.pool import WorkerPool
        self.monkeypatch.setattr(
            sources, "SOURCE_REGISTRY",
            {"autocode": _hold_holder(), self.dies.NAME: self.dies}, raising=False)
        self.monkeypatch.setattr(
            sources, "get_sources_config",
            lambda: {"autocode": {"max_duration_seconds": 30},
                     self.dies.NAME: {"max_duration_seconds": self.max_duration}},
            raising=False)
        self.pool = WorkerPool(self.q, slots=1, poll_idle_seconds=0.01)
        await self.pool.start()

    async def stop(self) -> None:
        # The handle survives: `test_the_hold_that_engaged_in_the_harness_...` reads the hold
        # state off the pool that died, and `stop()` returning a fresh None would make that node
        # assert about an object it never had.
        if self.pool is not None:
            await self.pool.stop()

    async def death(self, *, answering: bool) -> dict:
        """One claim, one death, one pool: the run row that death wrote.

        The pool is started here and stopped before this returns, so a death is a whole
        process generation and nothing else is claiming the row while the walk reads the
        queue row afterwards. A long-lived pool makes the walk unwatchable: its worker takes
        the next claim as soon as the refunded row is claimable, and the reading lands inside
        the next death. Stopping only AFTER the outcome is recorded is what keeps the
        interrupted-run recovery out of the walk — it fires on a row still `running` at pool
        start, and there is never one by then.
        """
        _hold_stands(self.monkeypatch, answering=answering)
        _claimable_now(self.q, self.item_id)
        await self.start()
        try:
            return await self._wait_finished()
        finally:
            await self.stop()

    async def _wait_finished(self) -> dict:
        # Waited for the DEATH, not for a row. `claim()` already inserts the run row as
        # `running` with a `completed_at` stamped at claim time, so neither the row's existence
        # nor a non-null completion marks an outcome — the STATUS leaves `running`, and it is
        # `mark_failed` that writes it in the same UPDATE as the refund or the charge.
        # `rowid > self._seen` then makes it exactly one cycle of this item.
        #
        # The QUEUE row is waited on as well, and that second wait is not decoration:
        # `mark_failed` writes the run row and the queue row in two statements, so a node that
        # reads the moment the run row settles can catch the row still `running`, which is the
        # intermittently-failing shape this harness had — a walk asserting
        # `('queued', 0)` reading `('running', 1)`. `state != 'running'` is the whole cycle:
        # refund and charge both write `queued`/`poisoned`/`done` and nothing writes `running`
        # after the outcome.
        import sqlite3
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60.0
        while loop.time() < deadline:
            with sqlite3.connect(str(self.q.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT *, rowid AS _rid FROM runs WHERE rowid > ? AND queue_id = ? "
                    "AND status <> 'running' ORDER BY rowid LIMIT 1",
                    (self._seen, self.item_id)).fetchone()
                settled = conn.execute(
                    "SELECT state FROM queue WHERE id = ?", (self.item_id,)).fetchone()
            if row is not None and settled is not None and settled["state"] != "running":
                self._seen = row["_rid"]
                return dict(row)
            await asyncio.sleep(0.02)
        raise AssertionError(
            f"no run row for queue row {self.item_id} reached an outcome within 60 s: the claim "
            "refused the row, or the death never reached mark_failed, so nothing was refunded "
            f"or charged (rows so far: {_arms_of(self.q, self.item_id)})")
async def _one_death(q, monkeypatch, dies, item_id: int, *, answering: bool,
                     max_duration: int = 30) -> dict:
    """A single claim-and-death through `_DeathRig`, for the nodes that need only one.

    `max_duration` is the source's own cap, and a node that wants the cap to fire needs a small
    one — the same reason the fallback-cap node shrinks `_DEFAULT_MAX_DURATION_SECONDS` rather
    than waiting 900 s: the state under test is the cap firing, not its size.
    """
    return await _DeathRig(q, monkeypatch, dies, item_id,
                           max_duration=max_duration).death(answering=answering)



def _charged_of(q, item_id: int) -> list:
    """`attempt_charged` from every run row of this queue row, oldest first.

    A direct read of `runs.meta_json`, which is the shape the owed check has to take after
    an outage window has closed — the pool's log line is rolled away by then. It also says
    why `queue_id` is stored rather than derived: without it, nothing in the store answers
    "what did this row's death do to its budget" once the row itself has moved on, and
    #5096's filing had to reconstruct that by matching timestamps by hand.
    """
    import sqlite3
    con = sqlite3.connect(str(q.db_path))
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT meta_json FROM runs WHERE queue_id=? ORDER BY rowid",
            (item_id,)).fetchall()
    finally:
        con.close()
    return [json.loads(r["meta_json"] or "{}").get("attempt_charged") for r in rows]


def _arms_of(q, item_id: int) -> list:
    """Every run row of this queue row, oldest first, with the arm that wrote it.

    `attempt_charged` is absent from a row a death wrote through some other arm, so a bare
    `None` in `_charged_of` says only that the run did not come from the one this item is
    about; the status and summary name which one it did come from.
    """
    import sqlite3
    con = sqlite3.connect(str(q.db_path))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT status, summary FROM runs WHERE queue_id=? ORDER BY rowid",
            (item_id,)).fetchall()]
    finally:
        con.close()


def _claimable_now(q, item_id: int) -> None:
    """Drop the backoff a refunded or charged row is sitting on, between cycles.

    The wait is itself pinned in `tests/test_workers_queue.py`; a node that walks several
    attempts has to lift it deliberately rather than arrange for it never to exist. This is
    the raw statement of that: `not_before` is the only thing standing between a refunded
    row and the next claim, so clearing it is what makes "the third death charged" a real
    observation and not a row that simply was not claimable yet. Whether the row really was
    claimable is not taken on trust either — each cycle asserts a run row appeared, which
    only happens if `claim()` took it.
    """
    import sqlite3
    con = sqlite3.connect(str(q.db_path))
    con.execute("UPDATE queue SET not_before=NULL WHERE id=?", (item_id,))
    con.commit()
    con.close()


async def test_an_infra_death_while_the_primary_hold_stands_refunds_the_claim(
        q, monkeypatch):
    """Clause 3, the refund arm: failure kind `infra` AND the hold standing ⇒ the row goes
    back to `queued` with the count the CLAIM raised put back.

    The refund is decided by those two conditions and by nothing else — not by the
    exception's name and not by the source's name. `session-distill` is deliberately the
    dead row's source, the one neither gate covers, because the claim that the fix reaches
    the uncovered source has to be observed here rather than argued.
    """
    item_id = q.enqueue("session-distill", "distill")
    dies = _dies(lambda: ConnectError("All connection attempts failed"))
    run = await _one_death(q, monkeypatch, dies, item_id, answering=False)
    item = q.get(item_id)
    assert run["status"] == "failed", "the death is still recorded as a failed run"
    meta = json.loads(run["meta_json"])
    assert meta["failure_kind"] == "infra", meta
    assert meta["attempt_charged"] is False, (
        f"the run row says {meta.get('attempt_charged')!r}; an uncharged requeue that "
        "does not say so on the row is uncountable once the outage window closes")
    assert run["queue_id"] == item_id, (
        f"the run row belongs to queue_id {run['queue_id']}, so the count below is not "
        "this row's")
    assert item.attempts == 0, (
        f"attempts={item.attempts}. The 2026-12-10 rows reached attempts=3 and poisoned on "
        "exactly this: a claim that died inside an engaged primary hold still cost an attempt")
    assert item.state == "queued", item.state


async def test_an_infra_death_with_the_engine_answering_still_costs_the_attempt(
        q, monkeypatch):
    """Clause 3's other arm: the refund is keyed on the HOLD, not on the exception name. An
    infra-shaped death while the engine answers is an ordinary failure and the budget still
    moves, or a genuinely broken dependency never poisons.

    The hold is ENABLED in this node exactly as it is in the refund node — only the probe's
    answer differs — so a refund keyed on `failure_kind` alone cannot pass by sitting in a
    fixture where the gate was never on.
    """
    item_id = q.enqueue("session-distill", "distill")
    run = await _one_death(q, monkeypatch,
                           _dies(lambda: ConnectError("All connection attempts failed")),
                           item_id, answering=True)
    meta = json.loads(run["meta_json"])
    assert meta["failure_kind"] == "infra", meta
    assert meta["attempt_charged"] is True, meta
    assert q.get(item_id).attempts == 1, (
        "with no hold standing there is nothing to refund; this is today's behaviour")


async def test_a_task_kind_death_costs_the_attempt_even_while_the_hold_stands(
        q, monkeypatch):
    """Clause 3 from the task side: an outage is not an excuse for the work's own bug.
    `RuntimeError` is what the pre-existing death nodes use for a task failure, and the hold
    is standing here just as it is in the refund node — only the classification differs.

    This is the pair that makes the two conditions an AND: the refund node changes the hold
    and keeps the exception, this one keeps the hold and changes the exception.
    """
    item_id = q.enqueue("session-distill", "distill")
    run = await _one_death(q, monkeypatch,
                           _dies(lambda: RuntimeError("the round's own bug")),
                           item_id, answering=False)
    meta = json.loads(run["meta_json"])
    assert meta["failure_kind"] == "task", meta
    assert meta.get("attempt_charged") is True, (
        "a charged death must say so on the row too, or the refund count below reads "
        "every infra-looking death as already refunded")
    assert q.get(item_id).attempts == 1, q.get(item_id).attempts


async def test_two_refunds_are_each_recorded_on_their_own_run_row(q, monkeypatch):
    """Clause 5's first half on its own: TWO refunds, and both run rows carry
    `attempt_charged: false`.

    One refund per node would pass with the flag written only on the first death, which is
    exactly how a bounded mechanism looks healthy while it stops recording. The pool is also
    restarted between the two deaths, so the second refund is shown finding the first one in
    the store rather than in something the first pool kept in memory.
    """
    item_id = q.enqueue("session-distill", "distill")
    dies = _dies(lambda: ConnectError("All connection attempts failed"))
    rig = _DeathRig(q, monkeypatch, dies, item_id)
    await rig.death(answering=False)
    await rig.death(answering=False)
    assert _charged_of(q, item_id) == [False, False], _charged_of(q, item_id)
    row = q.get(item_id)
    assert (row.state, row.attempts) == ("queued", 0), row


async def test_the_refunds_stop_at_two_and_the_row_then_poisons_at_its_cap(q, monkeypatch):
    """Clause 4, the ceiling: at most two infra requeues are uncharged for one row.

    Five deaths inside one standing hold, the 2026-12-10 incident replayed with the bound in
    place — those three rows died three times each inside an engaged hold and reached
    `attempts=3` and the poison: two refunds, then charges, and the row poisons at the cap
    of 3 (`DEFAULT_MAX_ATTEMPTS`) exactly as it does today. So the refund changes when the
    attempts are spent, never whether the cap holds — an unbound refund would re-admit a
    broken row forever, which is why `app/autonomy.py` gave its own half `_INFRA_CEILING = 5`.

    The bound counts refunds off the row's own run rows, and `_DeathRig` gives every death its
    own pool, so all five charges and refunds below are made by five different processes and the
    bound is shown surviving exactly what a restart is. The alternative — a counter in the pool —
    would hand every row a fresh allowance each time the backend came back, which during a boot
    loop is every few minutes.
    """
    item_id = q.enqueue("session-distill", "distill")
    dies = _dies(lambda: ConnectError("All connection attempts failed"))
    rig = _DeathRig(q, monkeypatch, dies, item_id)
    for step in range(4):
        await rig.death(answering=False)
        assert _charged_of(q, item_id)[:step + 1] == [False, False, True, True][:step + 1], (
            f"death {step + 1} charged differently than the bound of 2 refunds promises: "
            f"{_charged_of(q, item_id)} written by "
            f"{[(r['status'], (r['summary'] or '')[:38]) for r in _arms_of(q, item_id)]}")
    assert q.get(item_id).attempts == 2, (
        f"attempts={q.get(item_id).attempts} after two refunds and two charges; the refund "
        "must put back exactly the one the claim raised, no more")
    # The fifth death is the one the cap stops, and it stops it as a poison — the dead-letter
    # population #5038 pinned, un-softened by the refund.
    await rig.death(answering=False)
    row = q.get(item_id)
    assert row.state == "poisoned", (
        f"state={row.state} attempts={row.attempts} after the refunds ran out: an unbound "
        f"refund would re-admit a row forever. rows="
        f"{[(r['status'], (r['summary'] or '')[:30]) for r in _arms_of(q, item_id)]}")
    assert row.attempts == 3, row.attempts
    # The death is still recorded as the death: the refund path changes the attempt count and
    # nothing else, so the poisoned row reads like any other at-cap failure to the dead-letter
    # sweep and to whoever has to explain it. (`queue.error` carries the exception line, not
    # the `max_attempts=` claim refusal, because this row was refused by its own failure and
    # not by a later claim — the claim-side message is pinned in tests/test_workers_queue.py.)
    assert row.error and row.error.startswith("ConnectError"), row.error


async def test_a_timeout_during_a_standing_hold_is_still_charged(q, monkeypatch):
    """Clause 5's second half: the pool's own timeout arm is not a refund candidate.

    A run that hangs for its whole `max_duration_seconds` during an outage still costs an
    attempt, because that death is not evidence about the primary being unreachable — it is
    evidence about the RUN, and a refund on it would let a task that never finishes sit on
    the queue forever while the engine looked healthy. The arm's own contract is that the
    attempt was consumed and the budget is the only backstop.

    The source's cap is shrunk to 1 s for the same reason the fallback-cap node shrinks
    `_DEFAULT_MAX_DURATION_SECONDS`: the state under test is the cap firing, not its size.
    """
    class _Hangs:
        NAME = "session-distill"

        async def execute(self, item):
            await asyncio.sleep(30)

    item_id = q.enqueue("session-distill", "distill")
    run = await _one_death(q, monkeypatch, _Hangs(), item_id,
                           answering=False, max_duration=1)
    meta = json.loads(run["meta_json"])
    assert meta.get("pool_timeout") is True, (
        f"this is not the timeout arm: {meta}. The node proves nothing about refunds if the "
        "death arrived by the exception path instead")
    assert meta.get("attempt_charged") is not False, (
        f"a run the pool timed out refunded its attempt: {meta}. The timeout arm is not a "
        "refund candidate even with a hold standing")
    assert q.get(item_id).attempts == 1, q.get(item_id).attempts


async def test_the_hold_that_engaged_in_the_harness_is_the_one_the_refund_read(
        q, monkeypatch):
    """Co-occurrence, not assertion: the hold must have ENGAGED in this run.

    The 2026-12-10 finding was that the pool's `hold_journal` row 1809 engaged
    `primary_hold` at 01:29:06Z while the three rows died inside it. A node that only patched
    the probe and never saw an engage would pass with the refund keyed on the exception name
    alone — which is the version that charges nothing ever and the version that poisons
    nothing either.

    The read is the real table, not a stand-in: `_journal_gate` writes through
    `self.queue.hold_journal_append`, so with the fixture's queue the engage lands in this
    node's own store, in the same table and columns the incident was read out of. (The
    suite-wide guard `conftest::_isolate_worker_journal_writes` exists to stop a pool writing
    into the PRODUCTION store, and it does that for `pause_journal_writes` and `event_writes`,
    which are module attributes; `_journal_gate` is a method on the pool reached through the
    queue, so its patch is a no-op and this node has nothing to restore.)
    """
    item_id = q.enqueue("session-distill", "distill")
    await _one_death(q, monkeypatch,
                     _dies(lambda: ConnectError("All connection attempts failed")),
                     item_id, answering=False)
    import sqlite3
    con = sqlite3.connect(str(q.db_path))
    try:
        rows = con.execute(
            "SELECT value, held_sources FROM hold_journal WHERE gate='primary_hold' "
            "ORDER BY rowid").fetchall()
    finally:
        con.close()
    actions = [r[0] for r in rows]
    assert "engage" in actions, (
        f"hold_journal values {actions}: no engage was journalled, so this node proved "
        "nothing about a death co-occurring with a hold — the exact shape of the incident")
    held = json.loads(rows[0][1])
    assert held == ["autocode"], (
        f"the hold that engaged holds {held}. Production's held set is DEFAULT_PRIMARY_HOLD_"
        "SOURCES, and an engaged hold over some other list is not the one the incident "
        "journalled")
    assert q.get(item_id).attempts == 0, q.get(item_id).attempts


# ── #5180: one window-clamp definition, one store-age statement ────────────────────────
#
# `workers.db:runs` is a rolling store: the retention sweep deletes rows past
# `WORKER_RUN_MAX_AGE_DAYS` (scripts/groundskeeper/retention-sweep.py:34-40), so its depth
# drifts between ~28 and ~30 days — measured 2026-12-13 at oldest completed_at
# 2026-11-15T03:58:11.578668+00:00 over 12,137 rows, 27.9 days. The health endpoint already
# published that depth as `oldest_input` / `window_clamped_to_hours`; the three instruments
# that read the same table by direct SQL published figures whose wording implies a period
# with no clamp at all, so a 90-day ask over a 28-day store read as a 90-day measurement.
# These nodes pin the two things that make the split impossible to re-create: ONE arithmetic
# function, and ONE store-age statement.


def test_the_health_endpoint_and_the_instruments_share_one_clamp_definition():
    """Clause 1 of #5180: `_health_window_fields` is a delegation, not a second copy.

    The pair's shape is the one #1401 settled — `{oldest_input, window_clamped_to_hours}`,
    both null when the store covers the window — and the arithmetic behind it now lives in
    `app/window_clamp.py`, which a census script can import without importing the engine.
    The numbers are the live store: 30 days asked over a store whose oldest run completed
    2026-11-15T03:58:11.578668+00:00 is 687.03 h seen of the 720.0 h asked. A second copy
    of that subtraction is how a clamped window came to read as a full one, so this asserts
    the endpoint's body CONTAINS the call and NOT the span arithmetic.
    """
    from app import autonomy as A
    from app import window_clamp as WC

    body = inspect.getsource(A._health_window_fields)
    assert "health_window_fields(now, days, oldest_input, observed)" in body, body
    for rederived in ("total_seconds()", "timedelta(", "1e-9"):
        assert rederived not in body, f"the endpoint re-derives the span ({rederived})"

    now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
    oldest = "2026-11-15T03:58:11.578668+00:00"
    assert A._health_window_fields(now, 30, oldest, True) == {
        "oldest_input": oldest, "window_clamped_to_hours": 687.03}
    assert A._health_window_fields(now, 2, oldest, True) == {
        "oldest_input": None, "window_clamped_to_hours": None}, \
        "a store deeper than the window must publish the null pair, not 0"
    assert A._health_window_fields(now, 30, oldest, False) == {
        "oldest_input": oldest, "window_clamped_to_hours": 0.0}, \
        "a window that returned no row saw NOTHING, which is 0 h and not 'unknown'"
    assert A._health_window_fields(now, 30, None, True) == {
        "oldest_input": None, "window_clamped_to_hours": None}

    reach = WC.window_reach(now, 30, oldest, True)
    assert (reach["window_seen_hours"], reach["window_requested_hours"]) == (687.03, 720.0)
    assert reach["window_clamped"] is True
    assert WC.health_window_fields(now, 30, oldest, True) == {
        "oldest_input": oldest, "window_clamped_to_hours": 687.03}
    # A naive stored stamp means UTC here exactly as it does in the endpoint (#1517).
    assert WC.window_reach(now, 30, "2026-11-15T03:58:11.578668", True)[
        "window_seen_hours"] == 687.03


def test_the_store_has_one_age_statement_and_the_read_only_reader_agrees_with_it(tmp_path):
    """Clause 1's other half: every publisher takes the store's age from the queue's own
    accessor, and that accessor is one SQL string (#5180).

    `workers.queue.oldest_run_completed_at(db_path)` exists because a census script cannot
    build a `WorkQueue` to ask a question: the constructor runs `_init_db()` and
    `PRAGMA journal_mode=WAL`, so pointing one at `~/lloyd-data/workers.db` would write to
    the production queue from an instrument that only reads — and `landed_outcomes`,
    `bench_drop_watch` and `reasoning_by_job_class` all keep their read-only, never-create
    discipline. Both routes must therefore answer from the SAME statement: a second `MIN()`
    over `started_at` would have `/api/workers/health` and the instruments publish two ages
    for one store, which is the argument nobody can settle after the fact.
    """
    import sqlite3
    from pathlib import Path

    from workers import queue as WQ

    db = tmp_path / "workers.db"
    q = WorkQueue(db)
    con = sqlite3.connect(str(db))
    for run_id, stamp in (("r-early", "2026-11-15T03:58:11.578668+00:00"),
                          ("r-late", "2026-12-13T09:00:00+00:00")):
        con.execute(
            "insert into runs (run_id, source, status, started_at, completed_at,"
            " duration_seconds) values (?, 'autocode', 'succeeded', ?, ?, 60)",
            (run_id, stamp, stamp))
    con.commit()
    con.close()

    oldest = "2026-11-15T03:58:11.578668+00:00"
    assert q.oldest_run_completed_at() == oldest
    assert WQ.oldest_run_completed_at(db) == oldest, "the two routes disagree"
    assert WQ.oldest_run_completed_at(db, "autotriage") is None
    assert WQ.OLDEST_RUN_SQL == "SELECT MIN(completed_at) FROM runs"
    assert Path(WQ.__file__).read_text(encoding="utf-8").count(
        '"SELECT MIN(completed_at) FROM runs"') == 1, \
        "a second spelling of the store-age statement appeared in queue.py"

    # Read-only, in the two senses that matter: it never creates, and it never writes.
    missing = tmp_path / "absent" / "workers.db"
    assert WQ.oldest_run_completed_at(missing) is None
    assert not missing.exists(), "the read-only reader created a store"
    before = sorted(p.name for p in tmp_path.iterdir())
    size = db.stat().st_size
    assert WQ.oldest_run_completed_at(db) == oldest
    assert sorted(p.name for p in tmp_path.iterdir()) == before, "asking wrote a sidecar"
    assert db.stat().st_size == size


def test_no_instrument_computes_its_own_store_age_and_each_publishes_the_pair():
    """The acceptance check for #5180, pinned as a node: the clamp words are present in all
    three direct-SQL readers, and none of them reaches for `MIN(started_at)` of its own.

    The first half is the grep triage ran to confirm the item (`grep -nE
    "oldest_input|window_clamp|window_seen|window_clamped"` over the three scripts, 0
    matches before this round). The second half is the one that keeps the two publishers
    comparable: `min(started_at)` is a real number over the same rows and a DIFFERENT age —
    the health endpoint's oldest row is `completed_at`-based, and the item's own proving
    command reads `min(started_at)`, which is precisely the drift this round refuses to
    publish twice.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    readers = ("scripts/automod/landed_outcomes.py", "scripts/util/bench_drop_watch.py",
               "scripts/reasoning_by_job_class.py")
    for rel in readers:
        text = (root / rel).read_text(encoding="utf-8")
        assert "oldest_input" in text, f"{rel} publishes no store age"
        assert "window_seen_hours" in text, f"{rel} publishes no seen span"
        assert "min(started_at)" not in text.lower(), f"{rel} invents its own store age"
        assert "from app.window_clamp import" in text, f"{rel} does not use the one definition"
    assert (root / "app/routers/workers.py").read_text(encoding="utf-8").count(
        "min(started_at)") == 0


def test_the_clamp_import_stays_out_of_module_scope_because_anchors_are_cited():
    """Clause 5 of #5180, pinned at the mechanism that protects it: the clamp import lives
    inside `_health_window_fields`, not at module scope.

    The architecture docs cite `app/autonomy.py` by line number, and
    `test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition` grades those
    citations against the file's own syntax tree. A previous round of this item added
    `from app.window_clamp import health_window_fields` to the import block near line 92 and
    six anchor assertions in `architecture/autonomy-jobs.md`, `architecture/skills.md` and
    `architecture/workers-jobs.md` went red on a diff that had not touched a definition: the
    insertion shifted every line below it. A function-body import costs one lookup per health
    call and moves no line above it, so this asserts the import is absent from everything
    before the first definition after the import block, and present inside the delegation.
    """
    from pathlib import Path

    from app import autonomy as A

    root = Path(__file__).resolve().parents[1]
    text = (root / "app/autonomy.py").read_text(encoding="utf-8")
    head = text.split("\ndef recover_stuck_tasks", 1)[0]
    assert "from app.window_clamp import" not in head, \
        "a module-scope clamp import moved every line anchor below the import block"
    assert "from app.window_clamp import health_window_fields" in inspect.getsource(
        A._health_window_fields), "the delegation no longer imports what it delegates to"
