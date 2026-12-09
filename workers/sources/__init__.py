"""Work sources — each registers into SOURCE_REGISTRY.

A source is a module exposing:
  - NAME: str                   — unique source identifier
  - DEFAULT_PRIORITY: int       — 0..100 (lower = sooner)
  - async enqueue_if_due(queue, src_cfg) -> None | str
      None (or ENQUEUED) advances the source's watermark a full
      `interval_seconds`. DECLINED means "I looked and could not act yet";
      with `retry_seconds` set in the source's config the pool looks again
      that much sooner (`WorkerPool._scheduler_pass`).
  - async execute(item: QueueItem) -> dict
      dict may contain: summary, artifact_path, response, task_id
"""

from __future__ import annotations

import logging
from typing import Any

from app.config import CONFIG

logger = logging.getLogger("lloyd-workers.sources")

# What `enqueue_if_due` may return. Only DECLINED changes anything.
ENQUEUED = "enqueued"
DECLINED = "declined"


SOURCE_REGISTRY: dict[str, Any] = {}


def register(source) -> None:
    name = getattr(source, "NAME", None)
    if not name:
        raise ValueError("Source must define NAME")
    SOURCE_REGISTRY[name] = source
    logger.info("Registered work source: %s", name)


def get_sources_config() -> dict[str, dict]:
    """Re-read per-source config from CONFIG on each call.

    CONFIG is mutated in place by the endpoints that toggle runtime state
    (`/api/workers/enable`, the Tools page), so reading it per call rather
    than caching a snapshot is what makes those toggles take effect without a
    restart. There has never been a `/api/config/save`, which is what the
    previous version of this docstring cited.
    """
    return CONFIG.get("workers", {}).get("sources", {}) or {}


# Import and register all sources. Each module calls register() at import-time.
# KG pipeline steps (data-pipeline, conversation-relation-linking,
# entity-resolution-sweep) run as regular scheduled-task entries in
# ~/obsidian/autonomy/, chained via depends_on — no dedicated source.
from workers.sources import scheduled_task as _scheduled_task  # noqa: E402,F401
from workers.sources import autoresearch as _autoresearch  # noqa: E402,F401
from workers.sources import automod_regression as _automod_regression  # noqa: E402,F401
from workers.sources import autotriage as _autotriage  # noqa: E402,F401
from workers.sources import autocode as _autocode  # noqa: E402,F401
from workers.sources import session_distill as _session_distill  # noqa: E402,F401
from workers.sources import bench_mine as _bench_mine  # noqa: E402,F401
from workers.sources import deep_research as _deep_research  # noqa: E402,F401
from workers.sources import youtube_digest as _youtube_digest  # noqa: E402,F401
from workers.sources import backlog_cluster as _backlog_cluster  # noqa: E402,F401
from workers.sources import arch_review as _arch_review  # noqa: E402,F401
from workers.sources import board_steward as _board_steward  # noqa: E402,F401
from workers.sources import owed_check as _owed_check  # noqa: E402,F401
from workers.sources import frontend_probe_canary as _frontend_probe_canary  # noqa: E402,F401
from workers.sources import failure_ledger as _failure_ledger  # noqa: E402,F401
from workers.sources import cost_investigate as _cost_investigate  # noqa: E402,F401

register(_scheduled_task)
register(_autoresearch)
register(_automod_regression)
register(_autotriage)
register(_autocode)
register(_session_distill)
register(_bench_mine)
register(_deep_research)
register(_youtube_digest)
register(_backlog_cluster)
register(_arch_review)
register(_board_steward)
register(_owed_check)
register(_frontend_probe_canary)
# Last, and only because the pool considers sources by priority rather than by
# registration order: `app/failure_ledger.py` writes queue rows under this name,
# and a row whose source is not registered here is poisoned as `unknown source`.
register(_failure_ledger)
# Also last, and for the same reason `failure_ledger` is: this source's queue rows
# are created by `workers/pool.py` at run completion, not by its own tick, and a
# row whose source is absent from this registry is poisoned as `unknown source`
# before anything can read it (#2079 is the precedent for that failure mode).
# Its own runs are excluded from the distribution that arms it — see
# `app.cost_outlier.EXCLUDED_SOURCES`.
register(_cost_investigate)
# The nightly behaviour-fitness run (`scripts/automod/fitness.py`). Appended here,
# import and registration together, so nothing above moves. Whether it dispatches
# is `workers.sources.fitness`'s `enabled` leaf in config.yaml, and it is
# registered whatever that leaf says, because a queue row whose source is not in
# this registry is poisoned as `unknown source`.
from workers.sources import fitness as _fitness  # noqa: E402,F401

register(_fitness)
# Durable errands (`app/errands.py`): the multi-step jobs Alan hands Lloyd in chat,
# each worked in its own visible session. Appended, import and registration
# together, for the same reason as `fitness` above.
from workers.sources import errand as _errand  # noqa: E402,F401

register(_errand)

# Topic watches (`app/watches.py`): Alan's short-lived recurring watches, one job
# per due watch. Appended, import and registration together, for the same reason.
from workers.sources import watch as _watch  # noqa: E402,F401

register(_watch)
