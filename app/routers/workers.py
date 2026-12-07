"""Workers router — HTTP surface for the unified work queue.

GET  /api/workers/status           — pool state + queue depth by source
GET  /api/workers/queue            — list queue items (filterable)
GET  /api/workers/runs             — list recent runs (filterable)
POST /api/workers/enqueue          — manually enqueue (for testing / agent hooks)
GET  /api/workers/pause            — who holds the pause, since when (#1550),
                                     and what KIND holds it (#2498)
POST /api/workers/pause            — pause/resume worker draining; `holder_kind`
                                     `machine` marks a process's reconcilable hold
POST /api/workers/enable           — toggle workers.enabled in config.yaml
GET  /api/workers/pending          — list pending-research artifacts
GET  /api/workers/pending/read     — read one artifact's full content
POST /api/workers/pending/promote  — move artifact to a canonical vault location
     (a `bench-mine` artifact lands its bench-TASK block, validated, not its
      staging block — see `_bench_task_block`)
POST /api/workers/pending/reject   — move artifact to pending-research/_rejected/
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app import mitigation_state
from app.config import CONFIG, save_tool_overrides
from app.paths import VAULT_ROOT, VAULT_PENDING_RESEARCH_DIR as PENDING_ROOT
from workers.queue import PENDING_WAIT_BOUND_SECONDS, get_queue
from workers.pool import (
    HOLDER_MACHINE,
    HOLDER_PERSON,
    current_held_source_names as _current_held_source_names,
    get_pool,
)
# The review lane and the producer's `max_staged_pending` bound decide what counts as
# a pending note by ONE read: this parser, this status literal, this count (#3548).
from workers.sources._common import (
    PENDING_REVIEW_STATUS,
    _staged_front_matter,
)

REJECTED_ROOT = PENDING_ROOT / "_rejected"

# Default promotion destination per source (relative to vault root).
# Tuned so "just click Promote" does the right thing for the easy cases.
# Mirrored by DEFAULT_DEST in web/src/components/pages/WorkersPage.tsx. A
# retired source keeps no entry: `domain-research`'s stayed for the 142 notes
# it left staged, and those did not survive the 2026-09-22 data wipe (#1278).
_DEFAULT_DEST: dict[str, str] = {
    "bench-mine": "lloyd/bench",
}

router = APIRouter()
logger = logging.getLogger("lloyd-server")


def _meta_session_ids(meta: object) -> list[str]:
    """Union of the two session keys a run's parsed meta blob can carry."""
    ids: list[str] = []
    if not isinstance(meta, dict):
        return ids
    for key in ("session_ids", "session_id"):
        value = meta.get(key)
        candidates = value if isinstance(value, (list, tuple)) else [value]
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                sid = candidate.strip()
                if sid not in ids:
                    ids.append(sid)
    return ids


def run_session_ids(run: object) -> list[str]:
    """The transcripts one run produced, parsed out of its `meta_json` blob.

    Two writers own the two keys. The pool binds `sessions_io.current_run_sessions`
    around each claimed job and writes the collected list on the normal, timeout
    and exception branches (`workers/pool.py`); a source stamps its own singular
    `session_id` into the same blob (`workers/sources/arch_review.py`,
    `workers/sources/autocode.py`). The field is their union because neither
    writer knows about the other, and it is de-duplicated because the two usually
    name one session: in the live table every row carrying both keys had the
    singular key naming an id the collected list already held, so a naive
    concatenation would offer the same transcript twice per row.

    Collected list first in the result — that is the order the pool recorded, and
    the singular key only ever appends an id the list never held.

    `[]` is the answer for an absent column, an unparseable blob, a JSON value
    that is not an object, and an object naming nothing. That is not a fallback:
    some sources record no transcript by design — `architecture/background-runs.md`
    §12 lists them — and a run that dies before its first `create_session` names
    none. An empty list is their normal value, and every consumer renders it as
    "no transcript".

    No row count is quoted here, on purpose. The `runs` table is pruned at 30 days
    (`workers/maintenance.py`), so any number written into this docstring is stale
    before the next person reads it — one moved twice inside the round that added
    this field. Re-measure instead, against the real file: read-only sqlite over
    the DB at `workers.db_path` — under `LLOYD_DATA`, not beside the checkout —
    grouping `run_session_ids(row)` by `source`.
    """
    raw = run.get("meta_json") if isinstance(run, dict) else None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    return _meta_session_ids(raw)


def _row_with_session_ids(run: object) -> object:
    """A copy of a `list_runs` row with the join lifted into its own field.

    A copy because `list_runs` is shared with `app/routers/dashboard.py` and
    `agent_mcp/autoresearch.py`, which never asked for the key; stamping it into
    the row they were handed would put a UI field in two unrelated readers.
    """
    if not isinstance(run, dict):
        return run
    return {**run, "session_ids": run_session_ids(run)}


@router.get("/api/workers/status")
async def workers_status():
    try:
        q = get_queue()
    except RuntimeError:
        return JSONResponse({"initialized": False})
    pool = get_pool()
    depth = q.depth_by_source()
    sources_cfg = CONFIG.get("workers", {}).get("sources", {}) or {}

    # Compose per-source health row.
    sources = []
    for name, src_cfg in sources_cfg.items():
        sources.append({
            "name": name,
            "enabled": bool(src_cfg.get("enabled", False)),
            "interval_seconds": src_cfg.get("interval_seconds"),
            "max_inflight": src_cfg.get("max_inflight"),
            "depth": depth.get(name, {}),
        })

    return JSONResponse({
        "initialized": True,
        "workers_enabled": bool(CONFIG.get("workers", {}).get("enabled", False)),
        "pool": pool.status() if pool else {"running": False},
        "depth": depth,
        "sources": sources,
        # What each stop control was last measured to stop, and how fast
        # (`scripts/mitigation_drill.py`, #703). Never raises.
        "mitigation": mitigation_state.read(),
    })


@router.get("/api/workers/health")
async def workers_health(days: int = 7, runs: int = 10):
    """Per-source health: config, queue depth, outcome rollup, recent runs.

    The workers' answer to `/api/autonomy/health`, and it exists because
    `/api/workers/status` reports only what a source is *allowed* to do —
    enabled, interval, max_inflight — plus how much is queued. A source that
    failed every run for a week looked identical to one that succeeded at
    every run: nothing anywhere joined a source to its outcomes.

    Degrades a section at a time rather than 503-ing the page, the same rule
    the dashboard follows: a health view is most useful when something is
    broken, so it must not be the second thing to break.

    Top-level `oldest_input` / `window_clamped_to_hours` (#2127) mirror the pair
    `/api/autonomy/health` has carried since #1401, because this endpoint has the
    identical blindness: `days` is a request and not a measurement, so
    a source's `fail_rate` and `gpu_hours` printed under a 90-day label rest on
    however many hours of `runs` the store actually holds. Measured on
    2026-10-03: `?days=90` over a workers.db whose oldest run row was 10.8 days
    old named neither field, while the autonomy route on the same box named
    `window_clamped_to_hours: 257.81` for the same table.

    The pair is a FLEET bound, not a per-source measurement: `oldest_input` is
    `MIN(completed_at)` over every source, so a young source whose own history
    starts days after it can be under-covered while the top-level field still
    reads null. The per-source fields that half owed (#2127 owed item 2) are now
    partly here: `health.last_completed` says how old the source's newest run is,
    and #3527 added `health.last_failure` and `health.consecutive_failures` beside
    it, which is the pair that says where inside the window a rate's failures sit.
    Read `fail_rate` with those three and not alone — a 0.51 whose newest failure
    is four days behind a fresh success and whose tail streak is 0 is a burst that
    already ended, and #3523 was opened at `high` on exactly that payload, because
    until #3527 the only way to date a source's failure population was a
    hand-written aggregate over `workers.db`, which no reader in front of a
    dashboard is going to run. How old the source's own history
    is inside the window is still not published per source, so a young source can
    still be under-covered while the top-level pair reads null.
    """
    import asyncio as _asyncio
    from datetime import timedelta, timezone

    from app.autonomy import _health_window_fields

    days = max(1, min(90, int(days)))
    runs = max(0, min(50, int(runs)))
    sources_cfg = CONFIG.get("workers", {}).get("sources", {}) or {}
    # ONE clock reading, feeding both the query bound and the clamp (#1401's
    # lesson, applied here): the span the clamp reports is measured from this
    # instant, so a second `datetime.now` for the window edge would make the
    # figure describe a window this query did not run.
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()

    try:
        q = get_queue()
    except RuntimeError:
        # No queue yet is not an error: it is a box where the pool has never
        # started. Report the configured sources with empty outcomes rather
        # than an error string the page has to special-case.
        return JSONResponse({
            "initialized": False, "days": days,
            "sources": [{"name": n, "enabled": bool(c.get("enabled", False)),
                         "inner_voice": (None if c.get("inner_voice") is None
                                         else bool(c.get("inner_voice"))),
                         "interval_seconds": c.get("interval_seconds"),
                         "max_inflight": c.get("max_inflight"),
                         "priority": c.get("priority"),
                         "depth": {}, "health": None, "recent": []}
                        for n, c in sources_cfg.items()],
        })

    loop = _asyncio.get_event_loop()
    try:
        rollup = await loop.run_in_executor(None, q.run_rollup_by_source, since)
    except Exception as e:
        logger.warning("workers health rollup failed: %s", e)
        rollup = {}
    try:
        depth = await loop.run_in_executor(None, q.depth_by_source)
    except Exception as e:
        logger.warning("workers health depth failed: %s", e)
        depth = {}
    # #3530: the pile the mining sources bind themselves against. `depth` above is
    # the QUEUE — rows waiting for a worker slot — and it read health for a source
    # whose real backlog was elsewhere: bench-mine's `{completed: 533,
    # quarantined: 9}` said nothing about the 519 notes it had staged for a human
    # who has promoted none in the source's whole life. `staged_pending` is that
    # other figure, and it is the SAME function the source's own
    # `enqueue_if_due` compares against (`workers/sources/_common.py::
    # staged_pending_count`), because a published depth with its own walk of the
    # tree is a second pile that drifts from the one the bound reads.
    #
    # Which sources have a bound is read off their own module constant
    # (`DEFAULT_MAX_STAGED_PENDING`), not a list written here: a source that
    # declares no bound gets no field rather than a `pending_count: 0` that reads
    # as an empty pile behind a bound it never had — the #3089 `judgement`
    # precedent, one field on the rows whose source actually has the gate.
    # `None` for those rows on a failed read, for the same reason a failed
    # `judgement` read is `None` and not an empty aggregate.
    staged_defaults: dict[str, int] = {}
    staged_readings: dict[str, dict] | None = {}
    try:
        from workers.sources import SOURCE_REGISTRY
        from workers.sources._common import staged_pending_cap, staged_pending_count

        staged_defaults = {n: int(d) for n, d in
                           ((n, getattr(m, "DEFAULT_MAX_STAGED_PENDING", 0))
                            for n, m in SOURCE_REGISTRY.items()) if d}

        def _staged_pile_readings() -> dict[str, dict]:
            out = {}
            for src_name, default_cap in staged_defaults.items():
                cap = staged_pending_cap(sources_cfg.get(src_name) or {}, default_cap)
                count = staged_pending_count(src_name)
                out[src_name] = {"pending_count": count, "cap": cap,
                                 "over_cap": count > cap}
            return out

        # The walk is over every date directory a source has staged into — 624
        # files on 2026-10-28 — so it is off the event loop like every other read
        # on this page.
        staged_readings = await loop.run_in_executor(None, _staged_pile_readings)
    except Exception as e:  # noqa: BLE001 - a section, not the page
        logger.warning("workers health staged-pending read failed: %s", e)
        staged_readings = None
    # #2185: how long the oldest still-queued request has been standing, per source.
    # `depth` says how many rows wait and `rollup` how the last runs went, so the two
    # answer "how much work is there" and "how is the work going" — neither answers
    # "how long has the oldest request been waiting", which is how #1526's four-day
    # outage stayed invisible until someone hand-ran a query over `queue.enqueued_at`
    # against `claimed_at` and found an 11 h 10 min gap on `scheduled-task` with no
    # failure anywhere to point at. Read through the queue like every other figure on
    # this page: the router keeps no query of its own, because two readers of one
    # table drift into meaning different things by `queued`.
    try:
        # #3713: the wait is attributed BEFORE it is published. A claim gate takes a
        # source out of the claim query in SQL (`WorkerPool._claim_holds` ->
        # `claim_next(exclude_sources=...)`), so a held lane cannot be claimed and no
        # aging can reach it — and this read used to know nothing about a hold, which
        # is how a round hold that had `owed-check` waiting 8 h 53 m got published as
        # pool starvation on a pool that was neither paused nor saturated. The names
        # come from `current_held_source_names()`, the same list the fleet watchdog
        # passes to the same read, so this payload and the stall alarm cannot disagree.
        held_sources = _current_held_source_names()
        pending = await loop.run_in_executor(
            None, partial(q.pending_wait_by_source, held_sources=held_sources))
    except Exception as e:  # noqa: BLE001 - a section, not the page
        logger.warning("workers health pending-wait read failed: %s", e)
        pending = {}
    # `depth` and `rollup` are both computed from the `runs` table, so between them
    # they answer "how is this source's work going" and cannot answer "is this
    # source still asking": a source whose `enqueue_if_due` raises on every tick
    # keeps showing the shape of its last successful run for as long as that run
    # stays inside `days`. `dispatch` is the second question, read off the two
    # enqueue watermarks by the same verdict the pool announces on, so the page and
    # the announcement cannot disagree about one source. Config-named sources only:
    # a retired one has no interval to be judged on and gets `dispatch: null`
    # rather than a verdict invented from a default (#1681).
    try:
        from workers import dispatch_watch

        dispatch = await loop.run_in_executor(
            None, partial(dispatch_watch.dispatch_health, q, sources_cfg))
    except Exception as e:  # noqa: BLE001 - a section, not the page
        logger.warning("workers health dispatch check failed: %s", e)
        dispatch = {}

    # The store's own age, read UNFILTERED by the window (#2127). It cannot come
    # from `rollup`: that read is `WHERE completed_at >= ?`, so on the store this
    # field exists to expose — every row older than the window — it is empty, and
    # a min over an empty rollup is exactly the absent field that wears the
    # clean bill's face. `oldest_run_completed_at()` with no source is the minimum
    # `completed_at` over every row of `runs`: no date predicate at all. (Reworded:
    # the aggregate's SQL belongs in `workers/queue.py`, where it is, and the
    # no-query-of-its-own pin on this file tests the whole text — prose included —
    # so quoting the statement here would either fail the pin or move SQL into a
    # comment that reads like the router has its own.)
    try:
        oldest_input = await loop.run_in_executor(None, q.oldest_run_completed_at)
    except Exception as e:  # noqa: BLE001 - a section, not the page
        logger.warning("workers health store-age read failed: %s", e)
        oldest_input = None
    # "Did the window return anything that reached the tallies". False here means
    # the rollup came back empty or blank, which is a verdict over nothing — and
    # nothing is shorter than any window, so the clamp reads 0.0 rather than
    # absent. Derived from the rollup rows, never from `oldest_input`: the two
    # questions ("how old is the store", "did this window hold a run") have
    # different answers, and `_health_window_fields` keeps them apart.
    observed = any(int((r or {}).get("total", 0) or 0) for r in rollup.values())
    window_fields = _health_window_fields(now, days, oldest_input, observed)

    # Every source the config names AND every source the runs table knows
    # about. A source removed from config still has history worth reading,
    # and one whose runs all predate the window still has to appear.
    # `pending` too, so a source with a row standing in the queue still reaches the
    # page if the `depth` read failed and came back empty — the one case where a
    # source MUST be listed is the case the failing read would hide it from.
    names = sorted(set(sources_cfg) | set(rollup) | set(depth) | set(pending))

    # #3089: the #1688 `apply`-flip gate, on the row it gates. `agreement()` has
    # carried a per-tick `judged` count since that item landed and nothing read it, so
    # the figure the flip depends on existed only as a hand-run sqlite query over
    # `workers.db` — and a gate nobody can look at is not a gate. Read over the
    # source's OWN 7-day window (`judgement_aggregate`'s default, the window
    # `config.yaml`'s thresholds are stated over) and deliberately NOT over this
    # route's `?days=`, so asking for one day cannot silently narrow the gate. It
    # publishes the number and judges nothing: an unmet gate reads here as unmet
    # instead of being absent until someone misses it. `None` on failure rather than
    # a zero-filled aggregate, because a failed read must not look like a week in
    # which nothing was judged — the two are the pair clause 2 exists to separate.
    judgement = None
    if "board-steward" in names:
        try:
            judgement = await loop.run_in_executor(
                None, partial(dispatch_watch.judgement_aggregate, q))
        except Exception as e:  # noqa: BLE001 - a section, not the page
            logger.warning("workers health judgement aggregate failed: %s", e)
            judgement = None
    out = []
    for name in names:
        cfg = sources_cfg.get(name) or {}
        recent = []
        if runs:
            try:
                recent = await loop.run_in_executor(
                    None, partial(q.list_runs, source=name, limit=runs))
            except Exception:
                recent = []
            # The Sources panel is where a human asks "what did this run
            # actually do", so the join leaves this endpoint already parsed —
            # see `run_session_ids` for why both meta keys are needed.
            recent = [_row_with_session_ids(r) for r in recent]
        out.append({
            "name": name,
            "configured": name in sources_cfg,
            "enabled": bool(cfg.get("enabled", False)),
            # Recording is universal; observation is this switch. Surfaced
            # here because "was anyone watching?" is the first question about
            # a run that went wrong.
            #
            # Tri-state on purpose: `null` means the source does not set it,
            # which for a `run_prompt_on_primary` source is not "off, and you
            # could turn it on" — nothing there can be observed at all, since
            # the observer is wired in the chat endpoint and nowhere else.
            # Reporting a flat False would invite a knob that reads as broken.
            "inner_voice": (None if cfg.get("inner_voice") is None
                            else bool(cfg.get("inner_voice"))),
            "interval_seconds": cfg.get("interval_seconds"),
            "max_inflight": cfg.get("max_inflight"),
            "priority": cfg.get("priority"),
            "depth": depth.get(name, {}),
            # #3530: the queue's `depth` above counts rows waiting for a GPU slot;
            # this counts the markdown notes waiting for a HUMAN, which is the
            # figure `max_staged_pending` is compared against. Present only on a
            # source that declares the bound — see the read above for why a
            # zero-filled field on the others would be a false absence — and
            # `null` there when the read itself failed, so "the pile is empty"
            # and "the pile could not be counted" stay two different payloads.
            **({"staged_pending": (staged_readings or {}).get(name)}
               if name in staged_defaults else {}),
            # #2185: the queue's WAIT, as plain numbers and the bound stated beside
            # them. Zeros for a source with nothing queued — never null — because a
            # missing field renders as a gap a human has to go diagnose by hand,
            # which is the thing this field exists to remove. Its two readers today
            # are the health skill's documented `jq` filter and `web/src/api.ts`'s
            # `WorkerSourceHealth`, which declares all four keys; no panel RENDERs
            # them yet, and this comment is not the place that claims otherwise.
            # `bound_seconds` travels with the count rather than living only in the
            # code so a reader can tell "one row over an hour" from "one row over an
            # hour" measured against some other threshold later.
            #
            # #3713 splits the COUNT by attribution and leaves the AGE alone:
            # `pending_wait_over_bound_count` is the rows that are starving — waiting
            # with no gate holding their lane — and `pending_wait_held_over_bound_count`
            # is the rows a round hold / KV gate / primary hold has taken out of the
            # claim query, which is a decision, not a fault. The skill's filter
            # (`select(.pending_wait_over_bound_count > 0)`) therefore goes quiet
            # during a hold, which is what "the healthy answer prints nothing" means,
            # while #1526's shape still prints because nothing was holding ITS rows.
            # The AGE stays the oldest wait over every queued row of the source, held
            # or not: a lane sitting on six rows for nine hours has an age, and zeroing
            # it would make the held count the only evidence left that anything is
            # waiting at all — a held backlog must stay visible, not become a gap.
            "pending_wait_max_seconds": max(
                float((pending.get(name) or {}).get("max_wait_seconds", 0) or 0),
                float((pending.get(name) or {}).get("held_max_wait_seconds", 0) or 0)),
            "pending_wait_over_bound_count": int(
                (pending.get(name) or {}).get("over_bound_count", 0) or 0),
            "pending_wait_held_over_bound_count": int(
                (pending.get(name) or {}).get("held_over_bound_count", 0) or 0),
            "pending_wait_bound_seconds": PENDING_WAIT_BOUND_SECONDS,
            "health": rollup.get(name),
            # `null` for a source the config does not name: no interval to judge
            # it on, and a verdict manufactured from a default would be a claim
            # about a source nothing is dispatching.
            "dispatch": dispatch.get(name),
            "recent": recent,
            # #3089: present on the board-steward row, absent elsewhere —
            # the gate is that source's, and a zero-filled field on another
            # source would read as a judged week it never had.
            **({"judgement": judgement} if name == "board-steward" else {}),
        })
    return JSONResponse({"initialized": True, "days": days,
                         **window_fields, "sources": out})


@router.get("/api/workers/queue")
async def workers_queue(state: str = "", source: str = "", limit: int = 100):
    try:
        q = get_queue()
    except RuntimeError:
        return JSONResponse({"items": []})
    items = q.list_items(
        state=state or None,
        source=source or None,
        limit=min(max(1, limit), 500),
    )
    return JSONResponse({"items": [i.to_dict() for i in items]})


@router.get("/api/workers/runs")
async def workers_runs(source: str = "", task_id: str = "", limit: int = 50):
    try:
        q = get_queue()
    except RuntimeError:
        return JSONResponse({"runs": []})
    runs = q.list_runs(
        source=source or None,
        task_id=task_id or None,
        limit=min(max(1, limit), 500),
    )
    return JSONResponse({"runs": [_row_with_session_ids(r) for r in runs]})


@router.post("/api/workers/enqueue")
async def workers_enqueue(request: Request):
    try:
        q = get_queue()
    except RuntimeError:
        raise HTTPException(status_code=503, detail="queue not initialized")
    data = await request.json()
    source = data.get("source")
    kind = data.get("kind", "manual")
    if not source:
        raise HTTPException(status_code=400, detail="source required")

    new_id = q.enqueue(
        source=source,
        kind=kind,
        payload=data.get("payload") or {},
        priority=int(data.get("priority", 50)),
        dedup_key=data.get("dedup_key"),
    )
    if new_id is None:
        return JSONResponse({"coalesced": True})
    return JSONResponse({"id": new_id})


@router.get("/api/workers/pause")
async def workers_pause_state():
    """Who holds the pool, and since when — without taking the pause.

    #1550. An operator pause is durable and has no TTL, so "paused by someone" is
    a state a human has to be able to read on its own terms: this returns the
    instant the hold was taken (`paused_since`, the persisted watermark row's
    timestamp), which is what turns "the queue has 990-minute-old rows" into "a
    person paused this 16.5 hours ago" — the duration nothing could state while a
    16.5 h hold on 2026-09-24/25 was being reported as a stalled scheduler.

    It is a separate route because the only pause endpoint was the POST that
    MUTATES it: reading the state required changing it first, which is not a thing
    an alert or a status poll can do. The instant comes from the pool, which reads
    it off `(_pool, operator_paused)` in `workers.db` — the same row
    `WorkerPool._load_operator_pause` re-engages at boot, so a restarted backend
    and this route cannot disagree. No pause is not an error: the honest answer is
    `{"paused": false, "paused_since": null}`, and a hold taken by `automod` (which
    is deliberately transient) reports null rather than an invented instant.

    #2498 adds `holder_kind` beside the other two: `person` or `machine` — what
    KIND of thing took the hold. `paused_by` answers which owner bucket, and the
    persisted one holds both a Mission Control click and an eval's measurement
    window, which is how a harness's halt on 2026-10-09 outlived the harness, held
    the fleet 20 h 52 m, and read as a person's pause to every surface. With it
    comes `machine_lease_age_s`: how long ago a machine hold last refreshed its
    lease, i.e. whether a live process is still behind it. A person's hold reports
    null there, meaning "this hold is never judged by age", not "0 seconds old".

    #4938 adds `declared_release`: the instant the hold says it ends, verbatim from the
    same database the guardian reads, or null when the hold names no end. It is reported
    here as well as in the POST response because a hold's END belongs to the hold, not to
    the call that took it — a minute-old reader and a week-old one must see the same
    answer, and `windowwatch.prefire_notice` bounds an undeclared hold to a 24 h horizon,
    so "null" is itself the fact that decides whether a weekly window gets a page.
    """
    pool = get_pool()
    if not pool:
        raise HTTPException(status_code=503, detail="pool not running")
    return JSONResponse({
        "paused": pool.paused,
        "paused_by": getattr(pool, "paused_by", None),
        "paused_since": getattr(pool, "paused_since", None),
        "holder_kind": getattr(pool, "holder_kind", None),
        "machine_lease_age_s": getattr(pool, "machine_lease_age_s", None),
        "declared_release": getattr(pool, "paused_release", None),
    })


@router.post("/api/workers/pause")
async def workers_pause(request: Request):
    """Take or lift a pause, and record WHAT KIND of holder took it (#2498).

    `holder_kind` is `machine` for a process — an eval's measurement window, a
    replay harness — and defaults to `person` for everything else, because a
    request that names no kind is a Mission Control click, a guardian vault trip,
    or a caller written before this field existed, and none of those may be
    auto-released. The distinction is the whole of #2498: `owner` already said
    which bucket (persisted `operator` vs the promoter's transient `automod`), but
    both a person's deliberate halt and a harness's 15-minute hold are in the
    persisted one, so when the harness died its hold stayed and read, on every
    surface, exactly like a person's. A machine's hold re-POSTing `paused: true`
    refreshes its lease without moving the hold's start instant.

    `actor` (#2615) is the optional third field: who or what named it, as a free
    string the caller owns. It goes to the hold journal, and on a TAKE it is
    persisted beside the holder kind so a later resume that names nobody can say
    whose hold it ended (#4594). A `{"paused": false}` with no `actor` therefore
    journals the name of whoever took the hold — `pause_journal` id 76 lifted id 75
    and said only `unattributed` — while a resume that DOES name itself keeps its own
    name. A take or lift that names nobody over a hold that named nobody is still
    recorded as `unattributed`.

    #4938 adds the two OPTIONAL fields that give a hold an end: `release_at`, an absolute
    instant (ISO-8601 with an offset, or a numeric epoch), or `ttl_minutes`, a number of
    minutes from now. `release_at` wins if both are named; `ttl_minutes` is what a panel
    click should send, because a duration computed server-side cannot be miszoned. What
    they resolve to is persisted on the `_pool|operator_pause_release` watermark and
    echoed back as `declared_release`, which is the value
    `agent-services/guardian/windowwatch.py` reads to decide whether a live hold still
    covers a weekly measurement window's next fire. A take that names NEITHER declares
    nothing, exactly as before this field existed — and a declaration this route cannot
    place is dropped with a warning rather than refusing the hold: losing a fleet-wide
    halt to a mistyped TTL puts the failure on the wrong side, and an undeclared hold is
    the guardian's safer reading, not its silenced one.
    """
    pool = get_pool()
    if not pool:
        raise HTTPException(status_code=503, detail="pool not running")
    data = await request.json() if (await request.body()) else {}
    paused = bool(data.get("paused", True))
    # `owner: automod` is the promoter's transient pause; anything else is an
    # operator's and survives a restart (`WorkerPool.pause`).
    owner = "automod" if data.get("owner") == "automod" else "operator"
    holder_kind = (HOLDER_MACHINE if data.get("holder_kind") == HOLDER_MACHINE
                   else HOLDER_PERSON)
    # #2615: `actor` is who or what named it — a free string the caller owns (a
    # Mission Control user, a harness name, a pid), not a new enum: it reaches the
    # hold journal in workers.db, which is where "who held the fleet, when, for how
    # long" became answerable at all, and on a take it is persisted there alongside
    # the kind so a nameless lift can inherit it (#4594). An empty, missing or
    # whitespace-only name stays UNSET rather than becoming the empty string — that
    # `None` is exactly what tells the pool "this caller named nobody", which on a
    # resume means "say whose hold this was" and on a take means `unattributed`, the
    # name that replaced the `0` this question used to be answered with.
    actor = str(data.get("actor") or "").strip() or None
    # #4938: the declared END, passed through UNPARSED. The route does not validate it,
    # because `workers.pool.pause_release_stamp` is the one reader of these two fields and
    # the pool that owns the row has to be the thing that interprets them — a second parser
    # here is a second opinion about the same instant, which is how the write side and the
    # guardian's read side drift apart. Empty-string and missing both mean "nothing
    # declared", which on a take BLANKS any stamp an earlier hold left behind.
    release_at = data.get("release_at")
    ttl_minutes = data.get("ttl_minutes")
    pool.pause(paused, owner=owner, holder_kind=holder_kind, actor=actor,
               release_at=release_at, ttl_minutes=ttl_minutes)
    return JSONResponse({"paused": pool.paused,
                         "paused_by": getattr(pool, "paused_by", None),
                         # #1550: the response to the click that took the pause is
                         # what the panel renders, so it carries the same instant
                         # GET reports — one hold, one duration, every surface.
                         "paused_since": getattr(pool, "paused_since", None),
                         # #2498: and the same kind, for the same reason — the
                         # caller that took the hold is told what it signed up for.
                         "holder_kind": getattr(pool, "holder_kind", None),
                         "machine_lease_age_s": getattr(pool,
                                                        "machine_lease_age_s", None),
                         # #4938's clause: the echo of what was declared, read
                         # back off the database rather than from the caller's own
                         # string, so a refused (naive or malformed) declaration is visible
                         # as a null here instead of a silent lie in the response.
                         "declared_release": getattr(pool, "paused_release", None)})


@router.post("/api/workers/enable")
async def workers_enable(request: Request):
    """Turn the pool on or off, and make it stick across a restart.

    This used to `yaml.dump(CONFIG)` over `config.yaml`, and each of the three
    things wrong with that was serious on its own. `CONFIG` is the *loaded*
    config, so the dump wrote the expanded values back: `${LIVEKIT_API_SECRET}`
    would have been replaced by the secret itself, in a tracked file. It
    flattened every comment in a 600-line file that is mostly comments. And it
    dirtied the live tree, which `scripts/automod/gate.py` and `promote.py`
    both refuse — so one click here silently stopped the self-modification
    loop until a human committed the damage. That is the identical defect the
    Tools page was moved off `config.yaml` to avoid; this endpoint kept it
    because nothing in the frontend calls it yet.

    So it takes the same route the Tools page does: the UI-mutable slice goes
    to the untracked overrides file, which `app.config` merges at boot.
    """
    data = await request.json() if (await request.body()) else {}
    enabled = bool(data.get("enabled", True))
    CONFIG.setdefault("workers", {})["enabled"] = enabled
    try:
        save_tool_overrides()
    except Exception as e:
        logger.warning("Failed to persist workers.enabled: %s", e)

    # And make it true now, not only after the next restart. A flag that says
    # "off" beside a pool that is still draining the queue is worse than no
    # flag at all.
    pool = get_pool()
    started = False
    if enabled and (pool is None or not pool.status().get("running")):
        await start_worker_pool()
        started = True
    elif not enabled and pool is not None and pool.status().get("running"):
        await pool.stop()

    return JSONResponse({"enabled": enabled, "started": started,
                         "pool": (get_pool().status() if get_pool() else {"running": False})})


# ── Pending-research review surface ──────────────────────────────────────


def _safe_pending_path(path_str: str) -> Path:
    """Resolve a claimed artifact path; 400 unless it's under pending-research/."""
    p = Path(path_str).expanduser().resolve()
    try:
        p.relative_to(PENDING_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="path must be under pending-research/")
    return p


def _safe_vault_dest(rel_or_abs: str) -> Path:
    """Resolve a destination path; 400 unless it stays under the obsidian vault."""
    p = Path(rel_or_abs).expanduser()
    if not p.is_absolute():
        p = VAULT_ROOT / p
    p = p.resolve()
    try:
        p.relative_to(VAULT_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="destination must be under obsidian vault")
    return p


def _parse_frontmatter(content: str) -> tuple[dict, str]:
    if not content.startswith("---\n"):
        return {}, content
    parts = content.split("---\n", 2)
    if len(parts) < 3:
        return {}, content
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except Exception:
        fm = {}
    if not isinstance(fm, dict):
        fm = {}
    return fm, parts[2]


# --- bench-mine promotion (#706) -------------------------------------------
#
# A staged bench-mine note is TWO documents in one file.
# `workers/sources/_common.py::write_staging_note` writes the mining run's
# metadata (`calibration`, `confidence`, `source_refs`, `generated_at`, …) as the
# file's FIRST frontmatter block, and `bench_mine._stage_and_calibrate` puts the
# mining turn's answer — the candidate's own bench-task block, fenced in ```
# whenever the turn pasted a fence anyway; 4 of the 14 files under
# `_pipeline/vault-derived/pending-research/bench-mine/` are fenced — into the
# BODY. Promoting the file as it stands therefore puts the STAGING block on top
# of `lloyd/bench/<file>.md`, and `load_bench_tasks`
# (`scripts/autoresearch/common.py`) reads only that first block as the task: no
# `id`, no `category`, no `prompt`, no `objective_checks`. `bench_runner` then
# posts `task.get("prompt") or task.get("_body")` — the calibration YAML dump —
# as the prompt, and `judge._score_objective` returns 1.0 for a task with no
# checks ("no objective layer → full marks"). So the documented human route
# could satisfy its own acceptance ("the bench goes 11 → >=15") while making the
# bench strictly worse: four guaranteed-pass tasks. #706 moves the judgement the
# human gate exists to make into code the gate can test.

#: Frontmatter keys the staging block owns and a bench task must not carry.
BENCH_STAGING_KEYS: tuple[str, ...] = (
    "calibration", "confidence", "source_refs", "generated_at",
)

#: The same fence-stripping rule `bench_mine._candidate_frontmatter` applies to
#: the raw mining answer, because that answer is what lands in the body verbatim.
_FENCED_TASK_RE = re.compile(
    r"^\s*```(?:markdown|md)?\s*\n(.*)\n```\s*$", re.DOTALL)

#: A bench task id that is also safe as a filename.
_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _bench_task_block(body: str) -> tuple[dict, str]:
    """The candidate's bench-task frontmatter and its prose, out of a staging body.

    Parsed by exactly the rule `load_bench_tasks` applies to a live bench file —
    the text starts with `---` and the first ``\n---\n`` closes the block — so
    what this returns is what the loader will see once it is on top of the
    landed file. Returns ``({}, "")`` when the body carries no task block.
    """
    raw = (body or "").strip()
    fenced = _FENCED_TASK_RE.match(raw)
    if fenced:
        raw = fenced.group(1).strip()
    if not raw.startswith("---"):
        return {}, ""
    end = raw.find("\n---\n", 3)
    if end < 0:
        return {}, ""
    try:
        fm = yaml.safe_load(raw[3:end]) or {}
    except Exception:
        return {}, ""
    if not isinstance(fm, dict):
        return {}, ""
    return fm, raw[end + 5:].strip()


def _bench_task_defect(task_fm: dict) -> str:
    """Why this candidate must not enter the graded bench, or "" when it may.

    The same pair `bench_mine._rejection_reason` refuses to *stage*, applied at
    the other end of the pipeline — a candidate can also reach here by a
    hand-`cp` of a staged file, which bypasses the source's own gate. `prompt`
    and `objective_checks` are what make a task gradeable at all; `category` is
    what the runner records on every row.
    """
    if not task_fm:
        return "no bench-task frontmatter block in the staging body"
    if not str(task_fm.get("prompt") or "").strip():
        return "no prompt to run"
    checks = task_fm.get("objective_checks")
    if not isinstance(checks, list) or not checks:
        return ("no objective_checks — judge._score_objective gives that layer "
                "full marks, so the landed task is a guaranteed pass")
    if not str(task_fm.get("category") or "").strip():
        return "no category — every bench row for it is recorded under 'unknown'"
    return ""


def _bench_assertion_denial(dest_path: Path, claimed_id: str = "") -> str:
    """Why this bench task must not be written, or "" when it may (#2286).

    The sibling of `_bench_task_defect`, and the same split of duties: that one asks
    whether the artifact is a gradeable task at all, this one asks whether anything will
    grade it. A task with no key in `eval/autoresearch_assertions.yaml` is not ungraded —
    `judge.assertions_for` returns None and, with `rubric_mode` at its default `binary`,
    `judge._judge_rubric` falls back to the SCALAR rubric for that task while every keyed
    sibling scores binary, and `aggregate_variant` averages the two into one promotion
    decision. Seven items (#1589, #1724, #1968, #2174, #2228, #2285) each began with the
    resulting `test_every_live_bench_task_has_an_assertion_set` failure; this is the
    writing side, so the candidate is refused here instead of being found out downstream.

    One predicate for all four lanes — `app.harness.bench_authoring.bench_write_defect`,
    answering from `scripts.autoresearch.judge` itself — so the refusal cannot disagree
    with the judge and no lane keeps its own list of permitted ids.
    """
    try:
        from app.harness.bench_authoring import bench_write_defect, record_refusal
        defect = bench_write_defect(str(dest_path), claimed_id=claimed_id)
    except Exception as exc:  # noqa: BLE001 — a rail that cannot run has no pass to give
        return (f"the bench assertion rail could not run ({exc}), so {dest_path.name} is "
                "not being promoted. Report this rather than working around it.")
    if defect:
        record_refusal("dispatch", "workers_promote", str(dest_path), defect)
    return defect


def _bench_default_filename(task_fm: dict, fallback: str) -> str:
    """Default the destination to the candidate's own task id, as `<id>.md`.

    The point is that the landed `id` equals the file's stem, so two candidates
    staged under one id collide on the destination instead of landing as two
    files that both declare it — `load_bench_tasks` keys a task on its
    frontmatter `id`, so a duplicate id means one task graded twice and another
    never at all, while the file count still goes up.
    """
    claimed = str(task_fm.get("id") or "").strip()
    if claimed and _ID_SAFE_RE.match(claimed):
        return f"{claimed}.md"
    return fallback


def _bench_ids_in(dest_dir: Path) -> set[str]:
    """Every id the bench directory already declares, per the real loader."""
    from scripts.autoresearch.common import load_bench_tasks

    try:
        return {str(t.get("id")) for t in load_bench_tasks(dest_dir)}
    except Exception as exc:
        # An unreadable bench must not be reported as an empty one: "no ids in
        # use" is the verdict that lets a duplicate land, and a guard that
        # cannot see its own input has no verdict to give.
        logger.warning("promote: could not scan bench ids in %s: %s", dest_dir, exc)
        raise HTTPException(
            status_code=500,
            detail=f"could not read the existing bench to check ids: {exc}",
        )


#: `?status=` accepts only these two values, so a typo cannot ask for a status that
#: does not exist and have the empty list that answers it read as an empty pile.
#: `labelled` is the complement, not a status the notes carry: it is what
#: `staged_pending_count` leaves out — `out_of_band`, `uncalibrated`, and a note whose
#: review status is missing or whose front matter will not parse.
PENDING_STATUSES = ("pending", "labelled")

#: The one review-lane ceiling. da5c43de made `max_staged_pending` the PRODUCER's
#: bound, so a pending note a reviewer cannot reach is no longer a backlog but a halt:
#: nothing lowers the count but promoting, rejecting or relabelling one. Measured on
#: the live pile 2026-10-29: 647 notes hold 325 pending, and the 300-row window the tab
#: asked for reached 167 of them and dropped 158 back to 2026-09-22.
#:
#: 1000 rather than a number that fits today's pile: at 647 notes the whole pile fits
#: in one request, and the day it does not, `dropped_by_limit` is what says so.
MAX_PENDING_LIMIT = 1000


def _pending_limit(limit: int) -> int:
    """Rows a caller may ask for, clamped to `[1, MAX_PENDING_LIMIT]`.

    One expression feeds both the slice and the `cap` field, so the ceiling the
    response reports cannot drift from the ceiling that actually cut the list — which
    is what would make `dropped_by_limit` a count of a different truncation."""
    return max(1, min(limit, MAX_PENDING_LIMIT))


def _review_status_of(content: str) -> str:
    """`pending` or `labelled`, by the SAME read that gates enqueueing (#3548).

    `workers.sources._common.staged_pending_count` decides a note is pending through
    `_staged_front_matter` + `PENDING_REVIEW_STATUS`, and this takes the `content` the
    route has already read, so the review lane, the health row and the producer's bound
    agree because they are one function rather than two expressions kept in step.

    It cannot be `_parse_frontmatter`'s block instead. A staged note is two documents in
    one file and `write_staging_note` writes the ENVELOPE first, with the candidate
    task's own front matter inside the body after it; `_parse_frontmatter` returns the
    LAST well-formed block, which on such a file is the task's, and the task block
    carries `status: pending` for a grading state that has nothing to do with review.
    The shared parser takes the first block, which is the one holding `review_status`.

    A note whose front matter will not parse, or parses to something that is not a
    mapping, is `labelled` — which is also what the bound declines to count, so an
    unreadable note never blocks the pile from draining."""
    env = _staged_front_matter(content)
    if not isinstance(env, dict):
        return "labelled"
    if str(env.get("review_status", "")).strip() == PENDING_REVIEW_STATUS:
        return "pending"
    return "labelled"


@router.get("/api/workers/pending")
async def workers_pending(source: str = "", limit: int = 200, status: str = ""):
    """List pending-research artifacts with frontmatter + short preview.

    `status=` narrows to the notes the producer's `max_staged_pending` bound counts
    (`pending`) or to the ones it leaves out (`labelled`). The filter runs BEFORE the
    `limit` slice — the whole point: filtering after it would still return 167 of 325
    and call the other 158 unseen. An absent `status` keeps the pre-#3548 response
    exactly: every status, in the same newest-mtime order.

    `pending_count` is how many notes carry `review_status: pending` under `source`,
    the figure `staged_pending_count` publishes on `/api/workers/health`; `cap` is this
    request's own ceiling and `dropped_by_limit` how many MATCHING notes it cut, so a
    truncated list can never read as an empty pile."""
    if status and status not in PENDING_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown status {status!r}; expected one of "
                   f"{', '.join(PENDING_STATUSES)}, or no status at all",
        )

    cap = _pending_limit(limit)
    if not PENDING_ROOT.exists():
        return JSONResponse({"items": [], "sources": [], "pending_count": 0,
                             "matched_count": 0, "dropped_by_limit": 0, "cap": cap})

    items: list[dict] = []
    sources_seen: set[str] = set()
    pending_count = 0
    for src_dir in PENDING_ROOT.iterdir():
        if not src_dir.is_dir() or src_dir.name.startswith("_") or src_dir.name.startswith("."):
            continue
        sources_seen.add(src_dir.name)
        if source and src_dir.name != source:
            continue
        for artifact in src_dir.rglob("*.md"):
            if artifact.name == "README.md":
                continue
            try:
                stat = artifact.stat()
                content = artifact.read_text(encoding="utf-8")
            except OSError:
                continue
            fm, body = _parse_frontmatter(content)
            note_status = _review_status_of(content)
            if note_status == "pending":
                pending_count += 1
            if status and note_status != status:
                continue
            preview = body.strip().split("\n\n", 1)[0].strip()[:220]
            items.append({
                "path": str(artifact),
                "source": src_dir.name,
                "date": artifact.parent.name,
                "filename": artifact.name,
                "size_bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                "frontmatter": fm,
                "preview": preview,
                "status": note_status,
            })

    items.sort(key=lambda i: i["mtime"], reverse=True)
    matched = len(items)
    return JSONResponse({
        "items": items[:cap],
        "sources": sorted(sources_seen),
        "pending_count": pending_count,
        "matched_count": matched,
        "dropped_by_limit": matched - min(matched, cap),
        "cap": cap,
    })


@router.get("/api/workers/pending/read")
async def workers_pending_read(path: str):
    p = _safe_pending_path(path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="not found")
    try:
        content = p.read_text(encoding="utf-8")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"read failed: {e}")
    fm, body = _parse_frontmatter(content)
    return JSONResponse({
        "path": str(p),
        "source": p.relative_to(PENDING_ROOT).parts[0] if PENDING_ROOT in p.parents else None,
        "frontmatter": fm,
        "body": body,
        "raw": content,
    })


@router.post("/api/workers/pending/promote")
async def workers_pending_promote(request: Request):
    """Move a pending artifact to a canonical vault location.

    Body: { path, destination?, filename? }
      - path: artifact to promote (must be under pending-research/)
      - destination: directory under obsidian vault (absolute or relative).
        Defaults per-source — see _DEFAULT_DEST. Required for sources without
        a default (session-distill).
      - filename: override destination filename. Defaults to the artifact's name,
        except for a `bench-mine` artifact, which defaults to `<task id>.md` so
        the landed id and the landed stem are the same string.

    A `bench-mine` artifact is treated as the two documents it is (#706): the
    candidate's bench-TASK block is what lands, the staging block does not, and a
    candidate whose task block cannot be graded (no prompt, no objective_checks,
    no category, no task block at all) is refused with 400 and nothing is
    written — see `_bench_task_defect`. Its `id` is rewritten to the destination
    stem and a stem the bench already declares is refused with 409, so several
    candidates staged under one id cannot all land.
    """
    data = await request.json()
    src = _safe_pending_path(data.get("path", ""))
    if not src.exists():
        raise HTTPException(status_code=404, detail="artifact not found")

    src_name = src.relative_to(PENDING_ROOT).parts[0]
    dest_dir_str = data.get("destination") or _DEFAULT_DEST.get(src_name)
    if not dest_dir_str:
        raise HTTPException(
            status_code=400,
            detail=f"no default destination for source '{src_name}' — provide 'destination'",
        )
    dest_dir = _safe_vault_dest(dest_dir_str)

    filename = data.get("filename") or src.name
    staging_only = src_name == "bench-mine"

    # Read before the destination is resolved: for a bench-mine artifact the
    # default filename comes from inside the file (its own task id).
    try:
        content = src.read_text(encoding="utf-8")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"read failed: {e}")
    fm, body = _parse_frontmatter(content)

    if staging_only:
        task_fm, task_body = _bench_task_block(body)
        defect = _bench_task_defect(task_fm)
        if defect:
            raise HTTPException(
                status_code=400,
                detail=f"bench-mine candidate is not a gradeable bench task: {defect}",
            )
        if not data.get("filename"):
            filename = _bench_default_filename(task_fm, src.name)

    dest_path = _safe_vault_dest(str(dest_dir / filename))

    if dest_path.exists():
        raise HTTPException(status_code=409, detail=f"destination exists: {dest_path}")

    # #2286: the lane the recurrence actually used. `workers/sources/bench_mine.py:537`
    # hands the spawned session a PROMPT telling it to produce a bench task, and this
    # route is what lands the artifact — the `dest_path.write_text` below touches neither
    # `vault_write`, `Write`/`Edit` nor Bash, which is why a rail on the tool lanes alone
    # would have missed all seven filings (#1589 → #2285).
    #
    # The id asked about is the id that will be GRADED, not the one the artifact carried:
    # staging mode rewrites `task_fm["id"]` to the destination stem below, so the stem is
    # the whole truth there and a declared id left behind by a `filename` override would
    # be a false refusal; the non-staging branch writes the artifact's frontmatter
    # through, so `load_bench_tasks` keys on its declared id as well as the stem and both
    # are asked. Above `dest_dir.mkdir` and the write, so a refusal creates no file and
    # consumes no artifact — the candidate stays for the round that adds the row, and
    # nothing half-lands, which is the property a refusal has on every lane.
    _bench_rail = _bench_assertion_denial(
        dest_path, claimed_id="" if staging_only else str(fm.get("id") or ""))
    if _bench_rail:
        raise HTTPException(status_code=400, detail=_bench_rail)

    if staging_only:
        # `load_bench_tasks` keys on the frontmatter `id`, so an id already
        # declared under a DIFFERENT filename (a hand-cp'd staged file, the case
        # the human route also has to survive) is still a duplicate.
        stem = dest_path.stem
        if stem in _bench_ids_in(dest_path.parent):
            raise HTTPException(
                status_code=409,
                detail=f"bench id '{stem}' is already declared under {dest_path.parent}",
            )
        # The landed file is the bench task and nothing else. Where the staging
        # verdict lives after the move: the run record's `meta.calibration` and
        # `artifact_path` (workers.db) already name it, and the source is
        # consumed by this call.
        task_fm["id"] = stem
        task_fm["review_status"] = "promoted"
        task_fm["promoted_at"] = datetime.now(timezone.utc).isoformat()
        new_content = (
            "---\n"
            + yaml.dump(task_fm, default_flow_style=False, allow_unicode=True)
            + "---\n\n"
            + task_body
            + "\n"
        )
    else:
        # Update frontmatter review_status before move.
        if fm:
            fm["review_status"] = "promoted"
            fm["promoted_at"] = datetime.now(timezone.utc).isoformat()
            new_content = (
                "---\n"
                + yaml.dump(fm, default_flow_style=False, allow_unicode=True)
                + "---\n"
                + body
            )
        else:
            new_content = content

    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        dest_path.write_text(new_content, encoding="utf-8")
        src.unlink()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"promote failed: {e}")

    return JSONResponse({
        "promoted": True,
        "from": str(src),
        "to": str(dest_path),
    })


@router.post("/api/workers/pending/reject")
async def workers_pending_reject(request: Request):
    """Move a pending artifact to pending-research/_rejected/ (recoverable)."""
    data = await request.json()
    src = _safe_pending_path(data.get("path", ""))
    if not src.exists():
        raise HTTPException(status_code=404, detail="artifact not found")

    rel = src.relative_to(PENDING_ROOT)
    dest = REJECTED_ROOT / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}-{int(datetime.now().timestamp())}{dest.suffix}")
    shutil.move(str(src), str(dest))
    return JSONResponse({"rejected": True, "from": str(src), "to": str(dest)})


# ── Startup hook — registered in server.py ───────────────────────────────


async def start_worker_pool() -> None:
    """Initialize the queue, register sources (via import), and start the pool."""
    cfg = CONFIG.get("workers", {}) or {}
    if not cfg.get("enabled", False):
        logger.info("Worker pool disabled in config — not starting")
        return

    from workers.queue import configured_db_path, get_queue

    db_path = configured_db_path()
    # Same default as `WorkerPool.__init__`. They disagreed (8 here, 4 there),
    # so "what happens with no `workers.slots` in config" had two answers
    # depending on which one you read.
    slots = int(cfg.get("slots", 4))
    max_attempts = int(cfg.get("max_attempts", 3))

    q = get_queue(db_path)

    # Importing sources registers them into SOURCE_REGISTRY.
    import workers.sources  # noqa: F401

    from workers.pool import start_pool
    await start_pool(q, slots=slots, max_attempts=max_attempts)
    logger.info("Worker pool startup complete (slots=%d, db=%s)", slots, db_path)
