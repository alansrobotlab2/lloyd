"""Worker pool — N asyncio tasks draining the WorkQueue.

Sources register into SOURCE_REGISTRY (see workers/sources/__init__.py).
Each source provides:
  - NAME: str
  - async enqueue_if_due(queue, config) -> None | str  (see `_scheduler_pass`)
  - async execute(item) -> dict  (see `normalize_result` for the contract)

**Everything here runs on the backend's one event loop.** That loop also
serves every HTTP request and streams every chat turn, so a source that
blocks it stops the whole machine, and the queue's own SQLite writes are
hopped onto a thread for the same reason. `architecture/workers.md` has the
long version.
"""

from __future__ import annotations

import asyncio
import json
import contextvars
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Optional

from app import cost_outlier, engine_pressure
from app.harness.policy import current_effect_scope, current_scope
from app.sessions_io import current_run_sessions, current_run_turns
from workers.dispatch_watch import OK_WM_KEY
from workers.evidence import gaps_key, verify_bundle
from workers.queue import (WorkQueue, QueueItem, get_queue, new_run_id, queue_age_meta,
                           shorten_summary)

logger = logging.getLogger("lloyd-workers.pool")

# Fallback when a source has no readable max_duration_seconds in config. Read it
# through `source_max_duration_seconds`, never by spelling this number at a call
# site — that is what #4103 is about.
_DEFAULT_MAX_DURATION_SECONDS = 900

#: The run-record key saying THIS run's cap was that fallback and not a number in
#: config (#4103). Written only when the fallback fired: the instrument over the
#: field is `meta_json LIKE '%duration_cap_fallback%'`, and a key on every run
#: would make "config was fine" and "config was broken" one query result again —
#: the rule `_bind_step_count` and `normalize_result`'s `round_id` lift both hold
#: to.
CAP_FALLBACK_META_KEY = "duration_cap_fallback"
#: Every token `source_max_duration_seconds` can return as its reason. A config
#: state not on this list is a state nobody has considered.
CAP_FALLBACK_REASONS = ("config_unreadable", "block_absent", "key_absent",
                        "value_invalid")


def source_max_duration_seconds(source: str) -> tuple[int, Optional[str]]:
    """THE reader of `workers.sources.<source>.max_duration_seconds`: `(cap, reason)`.

    #4103. Before this function the cap was read twice, with two different
    fallbacks: the pool's own read here, and a second literal of 1800 in
    `workers/sources/scheduled_task.py` while config.yaml shipped 3600 for that
    source. So ONE missing key gave a task-side deadline of `min(declared, 1800 -
    30)` = 1770 s under a pool timer that killed at 900 — the pool winning the
    race, which `architecture/autonomy.md` ("Two timeouts, and the thirty seconds
    between them") records as 309 cancelled runs and 96.9 GPU-hours. Asking the
    source to pass a cap it guessed is what made two numbers possible; a source
    now asks THIS function what the pool is about to enforce, so no config state
    can hand the two timers different values.

    `(cap_seconds, None)` when the number came from config;
    `(_DEFAULT_MAX_DURATION_SECONDS, <token>)` when it did not, with the token out
    of `CAP_FALLBACK_REASONS` naming which way the key failed — no source block, no
    key, a value that is not a positive integer, or a config store that raised on
    read. A caller carries that token into its WARNING and into the run row
    (`CAP_FALLBACK_META_KEY`), so a fleet-wide halving is visible on the row rather
    than reading as a run that timed out on its own.

    900 is the fallback for the whole fleet, including `scheduled-task`, whose
    configured cap is 3600. The 1800 in `workers/fleet_watchdog.py`
    (`DEFAULT_MAX_DURATION_SECONDS`) is not a cap and stays there deliberately:
    that reader weighs the oldest claimable item against it to decide whether
    dispatch is starving, and a 900-or-zero reading there would call ordinary
    queued work starving.
    """
    try:
        from workers.sources import get_sources_config
        cfg = get_sources_config()
    except Exception as e:  # noqa: BLE001 — a cap must be returned either way
        logger.warning("max_duration_seconds for source %s unreadable from config (%s: "
                       "%s) — applying the pool fallback %ds", source,
                       type(e).__name__, e, _DEFAULT_MAX_DURATION_SECONDS)
        return _DEFAULT_MAX_DURATION_SECONDS, "config_unreadable"

    block = cfg.get(source) if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return _DEFAULT_MAX_DURATION_SECONDS, "block_absent"
    raw = block.get("max_duration_seconds")
    if raw is None:
        return _DEFAULT_MAX_DURATION_SECONDS, "key_absent"
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_DURATION_SECONDS, "value_invalid"
    if cap <= 0:
        # A zero or negative cap would hand `asyncio.wait_for` a timeout that
        # kills every item of the source instantly — a config typo taking the
        # source down. The fallback is the safer wrong number, and it says so.
        return _DEFAULT_MAX_DURATION_SECONDS, "value_invalid"
    return cap, None

# The statuses a run record may carry. `skipped` is not a failure and not a
# success: it means the source looked and there was nothing to do.
# What a source is allowed to declare. `interrupted` is deliberately absent: it
# is the one status the recovery sweep writes (#1137), and a status that names
# "the process holding this died" cannot be self-declared by the code whose run
# died — the whitelist exists so the terminal verdict of a run stays forgeable
# only by the side that actually observed the death.
RUN_STATUSES = ("success", "failed", "skipped")

# ── KV budget gate ────────────────────────────────────────────────────
#
# The 09-09 stall was long-lived agent loops evicting each other's prefixes.
# Every iteration re-submits a 100-200k context, and between iterations a
# turn's prefix sits only in the engine's free pool, where the next
# allocation can take it. Three or four of those resident at once on a 398k
# pool and one of them came back cold on almost every iteration
# (architecture/vllm.md). Short-lived jobs never came
# back to miss, which is why seven youtube digests at 81.5% KV ran clean the
# night before.
#
# So the gate decides *who* starts, not how many: a source that declares
# `LONG_LIVED = True` is not claimed while the primary's KV usage is above
# `workers.kv_gate.max_kv_usage`, and every other source claims as before. A
# hold is not a failure — the item stays queued with its attempt intact — and
# it reads the background sampler, never the engine, so a claim does not wait
# on an HTTP call. No reading (sampler off, engine down, stale sample) means
# the gate is open: a pressure signal that failed closed would turn an
# unreachable /metrics into a stopped pool.
#
# It judges the MEDIAN over the last minute, not the last sample. Measured on
# the FP8 build on 2026-09-10 (bench-admission-stall.py): a cold 200k prefill
# drives `kv_cache_usage_perc` from 0.20 to 0.96 over its 21 s and it falls
# to 0.50 the moment the prompt is in — while a prompt is being built this
# hybrid model references ~2.5x its resident footprint. On the last sample
# the gate would engage on every cold prefill and hold for its duration; on
# a one-minute median it sees what it is for, the residents.

DEFAULT_KV_GATE_MAX = 0.60
DEFAULT_KV_GATE_WINDOW_S = 60.0


def kv_gate_config() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict((CONFIG.get("workers") or {}).get("kv_gate") or {})
    except Exception:
        return {}


# Round hold — see `WorkerPool._round_hold_held`.
#
# The source whose in-flight job holds the rest of the pool back, and the
# sources exempt from it. `scheduled-task` is exempt because those jobs are
# time-sensitive and short, and a user-visible schedule slipping by an hour
# is its own failure.
ROUND_SOURCE = "autocode"
# How stale the pool's answer to "is a landing running" may be. Claims come
# every second or two from every idle slot; a landing lasts minutes.
_LANDING_PROBE_SECONDS = 5.0
DEFAULT_ROUND_HOLD_EXEMPT: tuple[str, ...] = ("scheduled-task",)

# The bound on that exemption, armed by default (#2152).
#
# #1101 shipped the mechanism in 52417d16 but read its value only from
# `workers.round_hold.exempt_bound`, and no such key was ever added —
# config.yaml is a path the loop may never write, and the owed entry left the
# number to a human who has not ruled. Since 52417d16 shipped, on 2026-09-24,
# every round has therefore run with the exemption as a bare membership test —
# the exact state #1101 was written about: exempt co-tenants measured at 32% of
# a round's cold re-prefill, because a round re-submits its whole
# 100-200k-token context every iteration and anything else claiming a slot
# evicts it.
#
# 0.60 is not a new number: `DEFAULT_KV_GATE_MAX` above is 0.60, and
# `scripts/vllm_prefix_miss_window.py`'s own `--gate` defaults to 0.60. The
# bound covers only `scheduled-task` — the single source #1101 named — so
# `autotriage`, `autoresearch` and `automod-regression`, exempted later and for
# their own reasons (config.yaml's 09-15/09-16/09-18 comments), stay unbound.
#
# A person disarms it with no code change: `exempt_bound: {}` or
# `exempt_bound: {sources: []}` under `workers.round_hold` restores the bare
# membership test, and any non-empty bound there replaces this one outright.
DEFAULT_ROUND_HOLD_EXEMPT_BOUND: dict[str, Any] = {
    "sources": ("scheduled-task",),
    "kv_median_above": 0.60,
}


def round_hold_config() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict((CONFIG.get("workers") or {}).get("round_hold") or {})
    except Exception:
        return {}


def round_hold_exempt_bound(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The `exempt_bound` in force: config's when it names one, else the default.

    Three readings, and the empty one is the disarming one:

    - no `exempt_bound` key at all → `DEFAULT_ROUND_HOLD_EXEMPT_BOUND`. Absence
      used to mean "off", and that is what made #1101's bound inert; it cannot
      mean that any more.
    - `exempt_bound: {}`, or any non-dict/falsey value → None. The key is there
      and names no bound: an operator disarmed it, and that has to survive the
      default existing.
    - a non-empty dict → that dict, used as written. `{sources: []}` is legal
      and covers nobody, which is the same disarmed end by another route.
    """
    if "exempt_bound" not in cfg:
        return dict(DEFAULT_ROUND_HOLD_EXEMPT_BOUND)
    bound = cfg.get("exempt_bound")
    if isinstance(bound, dict) and bound:
        return bound
    return None


# Primary reachability hold — see `WorkerPool._primary_hold_held`.
#
# The two gates above ask how the engine is DOING. This one asks whether it is
# answering at all, and it exists because of 2026-09-23 19:35: the stack
# restarted, the backend came back first, and the pool spent the following
# minutes claiming autocode rounds against a primary that was still loading its
# 95.37 GiB host-RAM n-gram table. Every claim died with `All connection attempts
# failed` and each one was booked as an attempt against the item it claimed
# (#1220 and #654 went to draft inside two minutes; #1151 the same way on 09-18
# with no round ever opened). vLLM does not open its port until the model is
# resident, so "the engine is not answering /health" is not "the engine is slow"
# — it is "a turn started now cannot run", and the pool can learn that for one
# request, the same request a round is comfortably worth paying for.
#
# Claims come every second or two from every idle slot and a landing's restart
# lasts minutes, so the answer is cached and refreshed off the event loop: a
# claim must not wait on an HTTP call, which is also why the KV gate reads the
# background sampler instead of the engine.
#
# The three values below are what production runs on. `workers.primary_hold` in
# config.yaml (`enabled`, `sources`, `probe_seconds`, `probe_timeout_s`) is read
# over them when a person puts it there, and it is deliberately absent from the
# checked-in file: the gate that protects an item's attempt budget from this
# loop's own claims should not be a thing this loop can edit to disarm it. So
# `enabled: false` is an operator's kill switch, and adding the block is a human
# path (#1430's landing reports it).
_PRIMARY_PROBE_SECONDS = 10.0
# A local /health answers in milliseconds when the engine is up. The timeout
# bounds what a wedged listener can cost a claim — and a timeout counts as NOT
# answering, which holds the round rather than spending anything, so the cost of
# a low number here is a round that starts late, never an item that loses an
# attempt.
_PRIMARY_PROBE_TIMEOUT_S = 2.0
DEFAULT_PRIMARY_HOLD_SOURCES: tuple[str, ...] = (ROUND_SOURCE,)
# The infra refund ceiling (#5096) — the queue-side twin of `app.autonomy._INFRA_CEILING`.
#
# `claim_next` raises `attempts` as part of CLAIMING, so on 2026-12-10 three rows spent
# all three of their attempts on `ConnectError: All connection attempts failed` between
# 01:29:06Z and 01:33:42Z, inside the `primary_hold` window the pool itself had
# journalled (`hold_journal` id 1809 engage at 01:29:06Z, "no answer (connection refused
# or timed out)", id 1812 release at 01:34:00Z, "HTTP 200"). All three poisoned; their
# eventual `success` runs at 03:04:39Z / 03:04:54Z / 03:51:47Z came off the dead-letter
# pile through `Queue.revive`, not from a surviving attempt. Work that never reached the
# engine was never given a chance to fail, so it should not have spent an attempt — the
# ruling `app.autonomy._failure_kind_of` records for the autonomy lane ("an infra failure
# must not spend the retry budget so an outage can't disable the whole fleet"), applied
# to the queue.
#
# WHY TWO, AND WHY A CEILING AT ALL: the same ruling without a bound re-admits a broken
# dependency forever, which is the failure mode that made `_INFRA_CEILING` (5) necessary
# on the autonomy side. Two is the largest bound that leaves the row's cap of 3 charges
# untouched — the third eligible death charges, and the row then poisons at the cap
# exactly as it does today, so the ceiling keeps binding the population #5038 pinned it
# on. Refunds + charges = 2 + 3 = 5 lives for one row. The count comes from
# `runs.meta_json`, not from a counter in this process, so an outage that outlives a
# backend restart cannot hand a row a fresh allowance.
#
# WHY THE HOLD IS NOT WIDENED INSTEAD: `_primary_hold_held` covers
# `set(long_lived_sources(registry)) & set(cfg["sources"] or DEFAULT_PRIMARY_HOLD_SOURCES)`,
# which production answers `("autocode",)` because `config.yaml` has no
# `workers.primary_hold` block. `session-distill` — the source that died on 2026-12-10 —
# is in NEITHER half of that coverage: it self-enqueues (`enqueue_if_due` in
# `workers/sources/session_distill.py`) outside `scheduled_task.py`'s `_vllm_healthy`
# enqueue gate, and it is not LONG_LIVED, so no claim gate looks at it. Widening the
# default is deliberately not this change: the intersection would also drop sources under
# the KV gate, `workers/sources/board_steward.py` documents itself as deliberately NOT
# LONG_LIVED so the reporter keeps running during an outage, and `tests/test_round_hold.py`
# pins the default list with `_primary_hold_held(REGISTRY) == ["autocode"]`. The refund is
# keyed on the outage
# standing and on the death's own classification, never on the dead row's source, which
# is how it reaches the source nothing else covers without widening anything.
_INFRA_REFUND_CEILING = 2


def primary_hold_config() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict((CONFIG.get("workers") or {}).get("primary_hold") or {})
    except Exception:
        return {}


# Data-trip hold — see `WorkerPool._data_trip_hold_held`. The fourth claim gate, and
# the only one that is not about the engine.
#
# 2026-11-19: `pause_journal` id 71 (the guardian's data trip, 01:01:22Z, "top-level
# folder 'tmp' (77 files) vanished") was released by id 72 at 01:34:58.141759Z by
# mission-control. `~/lloyd-data/autonomy-runs/79/run_79_20261119_013458.md` has
# `started_at 01:34:58.473575Z` — 331.8 ms later — APPLYing a retention sweep that
# deleted 898 session-spill dirs (71,784 KiB), 68 task logs, 1,126 `runs` rows and
# 1,120 `queue` rows, under the same open trip and while `snapshot-data.sh` was
# refusing to snapshot that very root. A released pause is not a resumption of the
# old rhythm: the 21.8 h hold had starved the sweep, and the release is a burst. Five
# earlier #79 runs all fired near 06:00Z; this one fired at 01:34Z.
#
# So the two halves of one protection disagreed. `scripts/backup/snapshot-data.sh:35`
# reads the marker and refuses to snapshot a root under incident — the RESTORE path
# is switched off — while the DELETE path never asked. This gate is the delete half
# catching up. It deliberately does NOT block the resume: `guardian.py:2787-2804`
# says a trip's hold carries no `holder_kind` on purpose so that it defaults to
# `person`, the kind nothing auto-releases, and a person resuming after restoring the
# root is the intended END of a trip. What waits is the deleter's CLAIM.
DATA_TRIP_MARKER_NAME = "data-tripped.json"
#: The override `snapshot-data.sh:28` honours (`GSTATE="${LLOYD_GUARDIAN_STATE:-
#: $HOME/.local/state/lloyd-guardian}"`) and `agent-services/guardian/policy.py:627-629`
#: binds in Python. Three readers of one marker must mean one path.
GUARDIAN_STATE_ENV = "LLOYD_GUARDIAN_STATE"
DEFAULT_GUARDIAN_STATE_DIR = ".local/state/lloyd-guardian"

#: The class this hold covers with no config: `autonomy/79-retention-sweep.md`, the
#: job that ran 331.8 ms into the incident. Absence from config means THIS set and not
#: "off" — the #1101 lesson in `round_hold_exempt_bound` above, where a mechanism that
#: shipped armed read as inert for a year because no key existed and no key meant
#: nothing. `workers.data_trip_hold.deleter_tasks` in config.yaml replaces the set
#: outright, which is where the ruling on the rest of the groundskeeper's bulk-deleters
#: lands (item #4359 owes it); `deleter_tasks: []` is how a person empties it.
DEFAULT_DATA_TRIP_DELETER_TASKS: tuple[str, ...] = ("79",)


def data_trip_hold_config() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict((CONFIG.get("workers") or {}).get("data_trip_hold") or {})
    except Exception:
        return {}


def guardian_state_dir() -> Path:
    """Where the guardian keeps its markers, resolved per call.

    Per call, not at import: the guardian's own `policy.py` binds a module-level
    `GUARDIAN_STATE`, and a copy of that would freeze whatever the environment said
    when `workers.pool` was first imported — which in a pytest process is the live
    box's directory, and in the backend is unchangeable. The path decides whether an
    incident is in force, so it has to be re-read every time it is asked.
    """
    raw = os.environ.get(GUARDIAN_STATE_ENV)
    return (Path(raw).expanduser() if raw
            else Path.home() / DEFAULT_GUARDIAN_STATE_DIR)


def data_trip_marker_path() -> Path:
    """`<guardian state dir>/data-tripped.json` — the file `datawatch.py:1945` writes."""
    return guardian_state_dir() / DATA_TRIP_MARKER_NAME


def data_trip_open() -> tuple[bool, str]:
    """`(tripped, detail)` for the marker as it stands right now.

    Existence is the verdict and the body is only the detail, because that is what
    the other reader does (`snapshot-data.sh:35`'s `[[ -f ... ]]`) and because the
    process that writes a marker may have died writing it. A hold that required
    parseable JSON would fail OPEN on a half-written trip — marker standing, deleter
    dispatched, root unrestorable — which is the one outcome this gate exists to
    prevent. `detail` is the marker's own `tripped_at` and `reason` when they parse,
    else the first 200 bytes of the file, so the log line always says something.

    A missing marker is `(False, ...)`. An unreadable one — a directory where the
    file should be, a permission refusal — is `(True, ...)`, because a guardian that
    cannot be asked is not a guardian that says the root is fine.
    """
    path = data_trip_marker_path()
    try:
        if not path.exists():
            return False, ""
        body = path.read_text(errors="replace")[:200]
    except OSError as exc:
        return True, f"{path} unreadable ({type(exc).__name__}: {exc})"
    try:
        doc = json.loads(body)
        if isinstance(doc, dict):
            bits = [str(doc[k]) for k in ("tripped_at", "reason") if doc.get(k)]
            return True, " ".join(bits) or f"{path.name} present (no keys)"
    except (ValueError, TypeError):
        pass
    return True, body.strip() or f"{path.name} present (unparseable)"


def data_trip_deleter_tasks(cfg: dict[str, Any] | None = None) -> list[str]:
    """The deleter class this hold covers, as normalised task ids.

    `cfg` is the caller's, already read, so the gate's one config read per claim
    decides both the switch and the set. A key naming a non-list is treated as the
    default, not as an empty class: `deleter_tasks: "79"` is a person's typo for the
    set, and reading a typo as "hold nothing" is how a safety gate dies.
    """
    cfg = data_trip_hold_config() if cfg is None else cfg
    if "deleter_tasks" not in cfg:
        return sorted(DEFAULT_DATA_TRIP_DELETER_TASKS)
    raw = cfg.get("deleter_tasks")
    if not isinstance(raw, (list, tuple)):
        return sorted(DEFAULT_DATA_TRIP_DELETER_TASKS)
    return sorted({str(t).strip() for t in raw if str(t).strip()})


def primary_engine_answering(timeout: float = _PRIMARY_PROBE_TIMEOUT_S) -> tuple[bool, str]:
    """Ask the primary engine's own `/health`, and report what came back.

    `(answering, detail)`. Blocking — call it through `asyncio.to_thread`. Any
    answer that is not HTTP 200 counts as not answering, including no answer:
    `promote._get` yields `(None, None)` for a refused connection or a timeout,
    which is the load-bearing case here, since an engine still loading its
    weights is unreachable rather than merely unhappy.

    The one answer that fails OPEN is not being able to ask the question at all.
    A broken probe must not become a stalled pool — the same rule the KV gate
    states for a missing reading ("a pressure signal that failed closed would
    turn an unreachable /metrics into a stopped worker pool"). An engine that
    answers 200 and then drops every stream is a different failure, and the
    ledger's own per-outage cap (`INFRA_RETRY_CAP`) is what bounds that one.
    """
    try:
        from scripts.automod.promote import PRIMARY_HEALTH, _get
    except Exception as exc:  # a missing probe is not evidence the engine is down
        return True, f"probe unavailable ({type(exc).__name__}: {exc})"
    status, _body = _get(PRIMARY_HEALTH, timeout=timeout)
    if status == 200:
        return True, "HTTP 200"
    if status is None:
        return False, "no answer (connection refused or timed out)"
    return False, f"HTTP {status}"


def long_lived_sources(registry: dict[str, Any]) -> list[str]:
    """Sources that declare themselves long-lived re-admitters.

    Static, by design: a module attribute is a claim a reviewer can read,
    where a runtime measurement of context size would be one more guess.
    """
    return sorted(name for name, src in registry.items()
                  if getattr(src, "LONG_LIVED", False))


def normalize_result(item: QueueItem, result: Any) -> dict[str, Any]:
    """Coerce whatever a source returned into the run-record contract.

    The contract is `{status, summary, artifact_path, response, task_id, meta,
    claims}`, and every field is optional except in the sense that its absence
    has to mean something defensible. Absent `status` means success, because
    most sources finish by returning their artifact and never think about it.

    The interesting case is the one that was silently wrong. `automod-
    regression` reports "I could not measure anything" by returning
    `{"skipped": "<reason>"}` — a key, not a status — so all 22 of its runs
    were recorded as successes with an empty summary. A check that never ran
    is indistinguishable, on the dashboard and in the runs table, from a
    check that ran and found nothing wrong, which is precisely the failure
    that source's own docstring is written to prevent ("a missing noise file
    means cannot evaluate, never no regression"). So a bare `skipped` key is
    honoured as a status, and a result that carries neither a summary nor an
    artifact is logged — an unreadable run record is a bug in the source, and
    it should be visible as one rather than as a blank cell.
    """
    if not isinstance(result, dict):
        if result is not None:
            logger.warning("source %s returned %s, not a dict — recording as success",
                           item.source, type(result).__name__)
        result = {}

    status = result.get("status")
    if status not in RUN_STATUSES:
        if status is not None:
            logger.warning("source %s returned unknown status %r — recording as success",
                           item.source, status)
        # `{"skipped": reason}` — a key where a status belongs.
        status = "skipped" if result.get("skipped") else "success"

    summary = str(result.get("summary") or "")
    if not summary and status == "skipped":
        summary = str(result.get("skipped") or "")
    if not summary and not result.get("artifact_path"):
        logger.warning("source %s produced a run record with no summary and no "
                       "artifact — the run is unreadable after the fact", item.source)

    # `claims` is a list of `{claim, check}` pairs the source wants recorded as
    # this run's evidence (#525). Presence of the key is the pilot's scope
    # mechanism: a source that does not emit claims gets no bundle at all, and
    # the health view counts that as `runs_without_bundle` instead of scoring it
    # as a clean check. An empty list is different and deliberate — the source
    # is in the pilot and its model emitted nothing, which is a gap.
    claims = result.get("claims") if isinstance(result.get("claims"), list) else None

    # `defer_seconds` (#1714) is how a source asks for SPACING rather than a
    # retry: the run is finished and recorded, but its queue row should not be
    # offered again until the seconds pass. It exists because an in-band
    # `{"status": "failed"}` used to have exactly two possible spacings — the
    # queue's backoff (only reachable by *raising*) or the source's own tick —
    # so a source that blamed neither itself nor the work got the tick, and a
    # 300 s tick is not a bound on anything. Only a run that did not succeed may
    # defer: deferring a success would re-run finished work and repeat its
    # effects, which is the one thing the in-band contract promises not to do.
    defer = _defer_seconds_of(item, result, status)

    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}

    # #2573: a source that worked on a self-modification round knows that round's
    # id only at completion, and autocode has reported it at the top level ever
    # since (`workers/sources/autocode.py`, the success return). Nothing read that
    # key: the run row's `meta_json` held `session_ids`, `scratchpad` and
    # `num_turns` and no round, so `scripts/automod/landed_outcomes.py` could only
    # re-derive the round by regexing it out of the free-text summary — the join
    # that reports itself at 95.3 %, and that silently loses every run whose prose
    # does not happen to name the round. Hoisted into `meta` here, at the one place
    # a source's return becomes a run record, rather than in each source:
    # `_bind_step_count`'s note states the precedent — "the handler remembered to
    # pass it back" is not a property worth depending on many times.
    #
    # A run that opened no round OMITS the key rather than storing null, for the
    # identical reason #2087 gives for `num_turns`: the instrument over this field
    # is `meta_json LIKE '%round_id%'`, and a null on every nameless run would make
    # "recorded, and no round was opened" and "never recorded at all" one query
    # result again. A source that already put its own `round_id` in its `meta`
    # keeps it, as a source reporting its own `num_turns` keeps its own.
    #
    # Population the key covers: the completed runs that report it. Autocode's
    # non-success returns (turn never completed, turn timeout, the landing-hold
    # skip) compute a round id and do not return one, so those rows stay without
    # the key until owed-check rules on them.
    reported_round = result.get("round_id")
    if isinstance(reported_round, str) and reported_round.strip() \
            and "round_id" not in meta:
        meta = {**meta, "round_id": reported_round.strip()}

    return {
        "status": status,
        # Word-boundary, not a slice (#1606). This is the value a reader of the
        # dashboard, the fleet alert and the runs table actually sees, and a
        # blind `[:500]` was cutting it in the middle of a word with nothing to
        # say the sentence continued. `queue._insert_run` applies the same
        # function again, which is a no-op on anything already inside the cap —
        # the two are one rule, applied at the two boundaries a summary crosses.
        "summary": shorten_summary(summary),
        "artifact_path": str(result.get("artifact_path") or ""),
        "response": str(result.get("response") or "")[:50000],
        "task_id": _task_id_of(item, result),
        "meta": meta,
        "claims": claims,
        "defer_seconds": defer,
    }


def _defer_seconds_of(item: QueueItem, result: dict[str, Any], status: str) -> Optional[float]:
    """The deferral a source asked for, or None — validated in one place.

    A non-number is dropped with a warning rather than guessed at: a source that
    returns `{"defer_seconds": "900"}` or `None` meant to space something out,
    and silently completing the row would put it back on the every-tick path it
    was asking to leave. A number <= 0 means "next tick", which is what an
    ordinary completion already is.
    """
    raw = result.get("defer_seconds")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        logger.warning("source %s returned defer_seconds=%r, not a number — ignored",
                       item.source, raw)
        return None
    if status == "success":
        logger.warning("source %s asked to defer a SUCCESSFUL run by %s s — ignored, "
                       "the row stays terminal", item.source, seconds)
        return None
    if not math.isfinite(seconds):
        # `inf`/`nan` reach here from a source that divided by zero. `inf` would
        # raise inside the datetime arithmetic that resolves the deferral, and
        # `nan` compares false against every bound, so a guard that only tested
        # `seconds <= 0` would hand both onward instead of rejecting them.
        logger.warning("source %s returned a non-finite defer_seconds=%r — ignored",
                       item.source, raw)
        return None
    if seconds <= 0:
        return None
    return seconds



def grant_scope_for(item: QueueItem) -> str:
    """The authority scope a claimed item runs under (#534).

    An autonomy task gets its own scope rather than sharing `worker:scheduled-task`
    with every other task, because that is the difference between a human
    granting `email_send` to the nightly mail job and granting it to whatever
    runs on that source next. Anything else is its source.
    """
    # The one mapping lives in `app.harness.policy.grant_scope_for_source`, which
    # the aggregator's egress guard also derives from; an errand maps to
    # `worker:errand:<id>` there, so a grant to one errand covers no other.
    from app.harness.policy import grant_scope_for_source
    return grant_scope_for_source(item.source, item.payload)

def effect_scope_for(item: QueueItem) -> str:
    """The effect scope a claimed item runs under (#544).

    The queue item id, because that is the unit a retry re-runs: `run_id` is
    minted per attempt, so keying on it would let attempt 2 fire a fresh effect
    — which is the bug. The source is in the string because item ids are only
    unique within this database file, and a name makes a ledger row readable
    without a join back to `queue`.

    Deliberately NOT the grant scope: `autonomy-task:39` is stable across every
    run that task ever has, which is right for a permission and wrong for
    idempotency — it would suppress a legitimate second effect forever.
    """
    return f"item:{item.source}:{item.id}"


def _scratchpad_meta() -> dict[str, int]:
    """What this run wrote to its scratchpad, read off disk at record time.

    #1554 step 1 asks whether writes-per-active-hour predicts an outcome. That is
    only a question if the number is on the run row: `meta_json.scratchpad.writes`
    joins to `runs.status`, `duration_seconds` is already there, and no new
    instrument is needed. `sessions` counts only the sessions that actually have a
    scratchpad file, so a run whose model never touched the tool reads as
    `{writes: 0, bytes: 0, sessions: 0}` — a real zero, not a missing key a later
    reader has to guess at.

    Totals come from the file rather than a counter in this process because the
    append happens in the MCP server process: the two share a filesystem, not
    memory. Never raises — a run must not fail on the way to its own record
    because a tally could not be taken, and a run that died is exactly the run
    whose tally we most want and least want to lose.
    """
    try:
        from app.scratchpad import summarize
        return summarize(current_run_sessions.get() or [])
    except Exception:
        logger.debug("scratchpad tally failed; recording zeros", exc_info=True)
        return {"writes": 0, "bytes": 0, "sessions": 0}


def _bind_step_count(meta: dict[str, Any]) -> dict[str, Any]:
    """Put the steps this job's harness turns took onto a run row's meta.

    #2087. `runs.meta_json.num_turns` was written for only 6 of the 15 sources,
    and on none of the four highest-volume ones: autotriage (1,702 runs),
    autocode (688), owed-check (591) and board-steward (366) all reported 0 of
    their own turns, because each reads `num_turns` off the terminal event and
    only puts it in `meta` when it happens to build one. Autocode is also the
    source that runs longest (median 98 tool calls, p95 304 per session), so the
    ledger held no step count for the fleet's most expensive work, and #583's
    overrun prediction has no denominator to predict against.

    So the count is collected, not reported: `app.sessions_io.current_run_turns`
    is bound empty around the claimed job, every turn path in
    `workers/sources/_common.py` appends the number it already read, and this is
    where it is read back — the same shape as `session_ids` and `scratchpad`
    beside it, and for the same reason stated at the binding site: "the handler
    remembered to pass it back" is not a property worth depending on eleven
    times. Three consequences the clauses pin, each a different way this could
    have been got wrong:

    * The key is **omitted, not zeroed**, when no turn reported. The item's own
      instrument is `meta_json LIKE '%num_turns%'`, so writing a null on every
      skipped run would make "measured" and "never ran a turn" the same query
      result, which is the ambiguity this replaces.
    * A source that already reports its own `num_turns` **keeps it**. That value
      came from the same event and the code that wrote it may reason about it;
      the collected number exists to fill gaps, and overwriting a report with an
      aggregate would silently change the meaning of six sources' rows.
    * A multi-turn job's value is the **sum**, because the question #583 asks is
      how many steps a job took, and a job that ran two turns of 3 and 5 took
      eight.
    """
    if "num_turns" in meta:
        return meta
    turns = current_run_turns.get()
    if turns:
        meta["num_turns"] = sum(turns)
    return meta


def _task_id_of(item: QueueItem, result: Any = None) -> Optional[str]:
    """Task id for a run record: prefer the handler's result, fall back to the
    queue payload. Timeout/exception branches have no result, and omitting the
    id there is what left 237 runs / 73.6 GPU-hours unattributable in the runs
    table — invisible to every per-task view."""
    tid = result.get("task_id") if isinstance(result, dict) else None
    if tid is None:
        tid = item.payload.get("task_id")
    return None if tid is None else str(tid)


#: Has this attempt written its task-file verdict yet? (#2037)
#:
#: Set by a source whose `run_task` call returned — the budget moved with that
#: verdict — so that a death later in the SAME item (the silent-run check, the
#: artifact probe, anything the adapter does after the run) is classified but not
#: charged a second time. Two charges for one attempt retire a task at half its
#: declared `max_retries`. It is a ContextVar scoped to one claimed item, the same
#: way `current_run_sessions` is, because a worker thread's answer must never be
#: read as another worker's.
current_task_verdict: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "lloyd_current_task_verdict", default=False)


def mark_task_verdict() -> None:
    """Called by a source that has just recorded this attempt's task-file verdict."""
    current_task_verdict.set(True)


#: Publish the claimed row's age to the run record the source's own `run_task`
#: writes (#4035).
#:
#: The pool is the only party holding both ends: it has the `QueueItem` with its
#: `queue_age_seconds`, and it is the caller of the source that ends inside
#: `app.autonomy.run_task`, which is where the run record's front matter is built.
#: A ContextVar is how the other two per-run facts cross that same gap —
#: `current_run_sessions` (#534's transcript attribution) and `current_run_turns`
#: (#2087) — and the reason is the same one those two record: the value belongs to
#: the claimed job, and a contract that depends on every executor passing it back
#: is a contract #1437 already measured at 0 of 43 run records carrying a `trigger`.
#:
#: `None` is a real value here, meaning "this row's age is not knowable", and
#: `run_task` omits the key rather than writing 0 — see `queue_age_meta`.
def _bind_queue_age(item: QueueItem):
    """Bind the claimed item's age; returns what `_unbind_queue_age` takes.

    The import is defensive for the reason `_death_meta` gives: an unimportable
    `app.autonomy` outranks nothing here, but it must not kill the worker loop
    either, because the sources that do not touch autonomy have a run to finish.
    """
    try:
        from app.autonomy import RUN_QUEUE_AGE
    except Exception as e:  # noqa: BLE001 — no run record beats no dispatch
        logger.error("Cannot bind the queue age for %s/%s: app.autonomy is "
                     "unimportable (%s)", item.source, item.kind, e)
        return None
    return (RUN_QUEUE_AGE, RUN_QUEUE_AGE.set(item.queue_age_seconds))


def _unbind_queue_age(bound) -> None:
    """Drop the binding so the next claim on this worker task cannot read it."""
    if bound is not None:
        bound[0].reset(bound[1])


async def _death_meta(item: QueueItem, source: Any, exc: BaseException, *,
                      run_id: str, started_at: str) -> dict:
    """What a death adds to its run row's meta — and whether a budget moved (#2037).

    Two decisions, deliberately separated, because the corpus conflated them:

    * **Classification is total.** `_failure_kind_of` answers for every exception
      from every source, and the failed row carries the answer. The 42 failed
      `scheduled-task` rows this item is about had `meta.failure_kind` NULL, which
      is how one task dying every minute for 27 minutes stayed invisible to every
      reader that groups runs by kind — including the owed check that was going to
      notice it. The pool's own `asyncio.TimeoutError` arm is NOT stamped here: a
      run killed at the pool's cap is a different class (#1546's corpus) and is
      outside this item's declared scope.
    * **The charge is opt-in and conditional.** Only a source whose work IS one of
      our task files may charge, and it says so with `CHARGE_TASK_ON_DEATH`.
      `bench-mine` payloads carry a `task_id` naming an autonomy task it is
      *mining*, not a task this run is, so charging from the payload alone would
      retire someone else's schedule. And a source that already wrote this
      attempt's verdict does not charge again — see `current_task_verdict`.

    Nothing here may raise into the caller: the exception under hand is the run's
    verdict, and an accounting failure must not replace it.
    """
    try:
        from app import autonomy
    except Exception as e:  # noqa: BLE001 — the death outranks the accounting
        logger.error("Cannot classify a %s/%s death (%s: %s): app.autonomy is "
                     "unimportable (%s)", item.source, item.kind,
                     type(exc).__name__, exc, e)
        return {}

    meta: dict = {"failure_kind": autonomy._failure_kind_of(exc)}
    task_id = _task_id_of(item)
    if task_id is None or not getattr(source, "CHARGE_TASK_ON_DEATH", False):
        return meta
    if current_task_verdict.get():
        logger.debug("[%s] %s in task %s died after its verdict was recorded; the "
                     "budget moved with the verdict, so nothing is charged here",
                     item.source, type(exc).__name__, task_id)
        return meta
    try:
        charge = await autonomy.charge_death_without_verdict(
            task_id, exc, run_id=run_id, started_at=started_at)
    except Exception as e:  # noqa: BLE001 — the death outranks the accounting
        logger.error("Charging task #%s for an unrecorded death failed: %s",
                     task_id, e, exc_info=True)
        return meta
    if charge.get("task_budget_charged"):
        meta["task_budget_charged"] = True
    return meta


def _positive_int(value: Any) -> Optional[int]:
    """A config number that must be > 0, or None. A typo in `retry_seconds`
    costs the fast retry, never the scheduler pass."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


# Where an operator pause is kept: the queue's own watermark table, so it lives
# in the same database as the rows it holds back.
PAUSE_WM_SOURCE = "_pool"
PAUSE_WM_KEY = "operator_paused"
#: WHO took that hold. `(_pool, operator_paused)` is two bytes — "1"/"0" — and
#: carries no owner-kind, which is #2498's whole defect: a Mission Control click
#: and an eval's 15-minute window are the same two bytes, so when the eval's
#: process died the halt outlived it and held the fleet 20 h 52 m across a reboot
#: on 2026-10-09, indistinguishable from a person's deliberate pause. While a
#: hold is up this row's `updated_at` doubles as the LEASE STAMP: a machine path
#: re-writes the row to say "still alive", and a hold whose lease went stale
#: cannot have a live setter behind it any more.
PAUSE_WM_HOLDER_KEY = "operator_pause_holder"

#: WHO named that hold, persisted so a lift can inherit it (#4594). The holder row
#: above answers "what KIND held", and the take's `actor` went nowhere durable: it
#: reached the take's own journal row and nowhere else, so a release that named no
#: actor re-derived its journalist from its own argument and wrote
#: `PAUSE_ACTOR_DEFAULT`. `pause_journal` ids 75→76 are the reading that produced
#: this row — a `person` hold taken `2026-11-22T21:17:25.840615+00:00` by
#: `mission-control`, released 27 h 21 m 24 s later by a row that said
#: `unattributed`, which is why four notes attributed the resulting alarm's age to
#: queue capacity before one named the human hold. Like the holder row this is
#: CURRENT state naming the last holder: a lift does not clear it, and the next
#: TAKE overwrites it whether or not that hold names anybody, so a name never
#: reaches backwards into a hold that did not earn it.
PAUSE_WM_ACTOR_KEY = "operator_pause_actor"

#: WHEN a hold declares it ends, as offset-bearing ISO-8601 UTC (#4938). Written only by a
#: take that named one: `POST /api/workers/pause` accepts an optional `release_at` (an
#: absolute instant) or `ttl_minutes` (relative to now, so a browser click cannot miszone
#: it), and `pause()` persists what those resolve to under this key. A missing row means the
#: hold declares no end — the reading of every hold taken before this change and of every
#: hold whose caller named nothing. `agent-services/guardian/windowwatch.py` reads this exact
#: spelling as its own `PAUSE_WM_RELEASE_KEY` to decide whether a live hold still covers a
#: weekly measurement window's next fire, which is why CLEARING the row on every route back
#: to no-hold is not tidiness: that reader consults it only while the pause row reads `1`, so
#: a stamp left behind by a lifted hold becomes a release the NEXT holder never declared, and
#: a release earlier than the truth is the one reading that silences the warning #4695 is
#: about. So a TAKE that names no release blanks the row rather than leaving what it finds.
PAUSE_WM_RELEASE_KEY = "operator_pause_release"

#: A human, through Mission Control or a curl, or anything that names no kind
#: (a guardian trip names an ACTOR and no kind — `{"paused": true,
#: "actor": "guardian-vault-trip"}` — and waits for a person; #2846).
HOLDER_PERSON = "person"
#: A process: an eval's measurement window, a replay harness's run.
HOLDER_MACHINE = "machine"
#: What a missing or unrecognised holder row means, and the answer a pre-#2498
#: database gives. Deliberately `person`: a hold nobody attributed must be the
#: kind that is never auto-released, so landing this change cannot silently
#: resume a halt some earlier process took on a person's behalf.
HOLDER_DEFAULT = HOLDER_PERSON
#: What the hold journal records when the caller named no actor (#2615). A NAME,
#: not a sentinel: the value that answered "who held the fleet" through the
#: 2026-10-11..12 holds was the string `0`, which `holder_kind` then renders as
#: `person`, so an unattributed hold and a person's hold were indistinguishable in
#: the only place either was recorded. A row that reads `unattributed` says exactly
#: what happened — something paused the fleet and did not say who.
PAUSE_ACTOR_DEFAULT = "unattributed"
#: The actor of the one release no person chose: `_release_dead_machine_pause`
#: reconciling a machine hold whose lease died with its setter.
PAUSE_ACTOR_RECONCILE = "startup-reconcile"

#: How stale a machine hold's lease may be when a pool starts up. Five minutes:
#: long enough that one missed beat (a busy loop, a 60 s refresh that lands 10 s
#: late) never releases a live harness's measurement window, short enough that a
#: killed or OOM'd setter stops being believed within one scheduler gap.
MACHINE_LEASE_STALE_SECONDS = 300

#: How long an AUTOMOD pause holds without being re-taken. The promoter re-posts
#: it every minute while it waits and restarts (`promote.refresh_pool_pause`); a
#: promoter SIGKILLed or OOM-killed mid-wait stops re-posting, and the pool then
#: resumes on its own instead of staying paused until the next backend restart.
#: The operator pause is persisted and has no such expiry.
AUTOMOD_PAUSE_TTL_SECONDS = 900.0

#: Watermark (#2773) naming the last boot that ANNOUNCED an inherited hold, written
#: on the same `_pool` source as the hold rows because it describes the same hold.
#: It exists because the announcement has to survive the thing that makes it
#: necessary: a backend that crash-loops over a halt boots N processes, and
#: `_announce_inherited_pause` already runs exactly once per process — so a floor
#: keyed on anything in this process's memory would be a no-op on precisely the
#: restart storm it is meant to flatten.
PAUSE_ANNOUNCE_WM_KEY = "operator_pause_announced"

#: Minimum spacing between fan-out announcements of one standing hold (#2773).
#: One hour: a crash loop turns on the corner of a minute (the 2026-10-09 gap
#: logged three bare boots and would have logged three toasts), while a halt that
#: stands for hours is not silence-able forever — the row ages, and the next boot
#: past the window says it again.
PAUSE_ANNOUNCE_FLOOR_SECONDS = 3600.0


def _lease_age_seconds(updated_at: Optional[str]) -> Optional[float]:
    """Seconds between `updated_at` (the row's ISO stamp) and now, or None.

    An unparseable stamp returns None, which callers treat as "no evidence of
    life": a machine hold with no readable lease has nothing to reconcile
    against. A naive stamp is read as UTC — the queue stamps rows with
    `datetime.now(timezone.utc)`, and a machine-facing timestamp that a later
    reader takes as local time is the #2021 class of bug.
    """
    if not updated_at:
        return None
    try:
        stamp = datetime.fromisoformat(updated_at)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def lease_is_stale(lease_age_s: Optional[float]) -> bool:
    """Whether a machine hold's lease proves its setter is gone.

    `None` (no stamp at all, or one that cannot be parsed) counts as stale: the
    claim "a machine holds this, and it is alive" needs positive evidence, and
    the expensive failure on both sides of #2498 is the halt, not the claim.
    """
    return lease_age_s is None or lease_age_s > MACHINE_LEASE_STALE_SECONDS


def pause_release_stamp(release_at: Any, ttl_minutes: Any) -> Optional[str]:
    """What the caller declared about a hold's END, as a persistable stamp or None.

    The ONE reader of the two request fields (#4938), living beside the row it produces so
    the route, the pool and any later caller cannot each parse them differently. `release_at`
    is an absolute instant and wins over `ttl_minutes` when both are named: an ISO-8601 stamp
    or a numeric epoch (seconds, or milliseconds by the same 1e11 magnitude seam
    `windowwatch._epoch_of` uses). `ttl_minutes` is a positive number of minutes from now,
    and is the field a Mission Control click can send without a zone hazard at all.

    The persisted form is always UTC with an explicit `+00:00` offset, because a NAIVE stamp
    is refused rather than guessed at. That is the whole of the one-clock rule on the write
    side: `windowwatch._epoch_of` places a naive ISO string through `datetime.fromisoformat`,
    which yields a naive datetime whose `.timestamp()` reads it as THIS box's local time,
    while `parse_next_elapse` reads systemd's stamp as local too — so a caller who meant
    02:10 UTC and wrote `"2026-12-07T02:10:00"` on a UTC-8 box would be believed as 10:10
    UTC, which is a later end (safe) — and one who meant local and wrote it bare is read as
    UTC, which is an EARLIER end. An end earlier than the truth makes
    `windowwatch.prefire_notice` answer "the hold lifts before that fire" and stay silent
    over a week that is actually being consumed: the exact failure #4695 is about, and the
    one direction this field may not point in. Refusing costs the declaration and never the
    hold.

    Nothing raises. A declaration this cannot place is the same as no declaration — the halt
    is still taken, the row stays absent, and the guardian falls back to the bounded
    no-release reading. Dropping a fleet-wide halt because an operator's TTL string had a
    typo would put the failure on the wrong side.
    """
    text = "" if release_at is None else str(release_at).strip()
    if text:
        try:
            num = float(text)
        except ValueError:
            try:
                stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                logger.warning("Worker pool: pause `release_at=%r` is neither an ISO-8601 "
                               "instant nor an epoch; the hold is taken with no declared end",
                               release_at)
                return None
        else:
            stamp = datetime.fromtimestamp(
                num / 1000.0 if abs(num) > 1e11 else num, tz=timezone.utc)
        if stamp.tzinfo is None:
            logger.warning("Worker pool: pause `release_at=%r` carries no UTC offset; the "
                           "hold is taken with no declared end rather than a guessed zone "
                           "(windowwatch reads a naive stamp as local time)", release_at)
            return None
        return stamp.astimezone(timezone.utc).isoformat()
    if ttl_minutes is None or (isinstance(ttl_minutes, str)
                               and not ttl_minutes.strip()):
        return None
    try:
        minutes = float(ttl_minutes)
    except (TypeError, ValueError):
        minutes = 0.0
    if minutes <= 0:
        logger.warning("Worker pool: pause `ttl_minutes=%r` is not a positive number; the "
                       "hold is taken with no declared end", ttl_minutes)
        return None
    return (datetime.now(timezone.utc)
            + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat()


def _holder_kind(raw: Optional[str]) -> str:
    """Normalise a holder row's value to one of the two kinds."""
    return HOLDER_MACHINE if raw == HOLDER_MACHINE else HOLDER_DEFAULT


def _actor_or_default(raw: Optional[str]) -> str:
    """Normalise a name to a NAME: one rule for both sides of a hold (#2615, #4594).

    Applied to the `actor` a caller sends and to the actor the take left in
    `PAUSE_WM_ACTOR_KEY`, because the two failure shapes are the same one: `None`,
    `""` and `"   "` all mean "nobody said", and each must land on
    `PAUSE_ACTOR_DEFAULT` rather than on the `0` sentinel the 2026-10-11..12 holds
    were left with. A blank is never journaled, and an absent row — a lift over a
    hold taken before this row existed, or one whose watermark was deleted — reads
    as unnamed rather than as a claim about who held.
    """
    name = (raw or "").strip()
    return name or PAUSE_ACTOR_DEFAULT


def operator_pause_state(queue: WorkQueue) -> dict[str, Any]:
    """The OPERATOR pause as the DATABASE sees it: ``{"paused", "since", "holder", "lease_age_s", "release"}``.

    ONE read for both surfaces that have to agree (#1550). The pool's own flag is
    in-process and dies with it; the watermark row is what survives a restart, and
    it is the only thing an alert raised in the scheduler can consult — the
    scheduler's tick and the pool that started it are not guaranteed to be the same
    process's state, and on 2026-09-24/25 the alert that consulted neither
    produced eight `autonomy scheduler may be stalled` lines about a pause.

    `since` is the row's `updated_at`: the instant `pause()` last wrote it, which is
    the instant the hold was taken while the value is "1". It is None whenever the
    pool is not operator-held — including a hold taken by `automod`, which is
    deliberately not persisted at all (see `WorkerPool.pause`), so there is no
    durable instant to report and inventing one would assert a pause that a
    landing's restart does not survive.

    `holder` (#2498) is `person` or `machine` — WHAT took the durable hold, which
    `paused_by` cannot say because the route's `operator` bucket holds both a
    person's click and an eval's window. `lease_age_s` is the holder row's age,
    reported only for a machine hold, and it is the thing that lets a pool decide
    at startup whether the setter can still be alive. A hold with no holder row —
    every database written before #2498 — reads as `person`, the kind that is
    never auto-released.

    `release` (#4938) is the hold's DECLARED end, verbatim from
    `PAUSE_WM_RELEASE_KEY`: None whenever nothing was declared, the pool is not
    operator-held, or the caller named an instant this side could not place. It is
    the value `windowwatch.prefire_notice` reasons about, reported here so the
    panel, the POST response and the guardian quote one string rather than three
    readings of it.

    Never raises: an unreadable watermark is reported as "no pause held" with a loud
    line, because every caller of this is a read surface (boot, status, an alert),
    and a database hiccup must not claim a hold that is not there.
    """
    try:
        paused = queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "1"
        since = queue.wm_updated_at(PAUSE_WM_SOURCE, PAUSE_WM_KEY) if paused else None
        holder = _holder_kind(queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY)) if paused else None
        lease_age_s = (
            _lease_age_seconds(queue.wm_updated_at(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
            if holder == HOLDER_MACHINE else None)
        declared = ((queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY) or "").strip()
                    if paused else "")
    except Exception:
        logger.exception("Worker pool: could not read the persisted operator "
                         "pause; reporting it as not held")
        return {"paused": False, "since": None, "holder": None, "lease_age_s": None,
                "release": None}
    return {"paused": paused, "since": since, "holder": holder,
            "lease_age_s": lease_age_s, "release": declared or None}


class WorkerPool:
    def __init__(
        self,
        queue: WorkQueue,
        slots: int = 4,
        max_attempts: int = 3,
        poll_idle_seconds: float = 2.0,
        announce: Optional[Any] = None,
    ):
        self.queue = queue
        self.slots = slots
        self.max_attempts = max_attempts
        # Hand the ceiling to the queue, which is what enforces it. `claim_next`
        # and `recover_claimed` are where a row actually gets stopped, and both
        # live on the queue — which `get_queue()` builds before this pool exists,
        # and which the aggregator process builds without ever building a pool.
        # Without this line the configured `workers.max_attempts` would reach
        # `mark_failed` only and the crash-recovery path would enforce a default
        # rather than the number in the config.
        queue.set_max_attempts(max_attempts)
        self.poll_idle_seconds = poll_idle_seconds

        self._running = False
        # Two pauses, because they end differently. An OPERATOR pause (a person,
        # Mission Control, the guardian's vault trip) is persisted in the queue's
        # own database and survives a backend restart: it lived only in this
        # process until 2026-09-22, and three times a restart brought the pool
        # back running and it claimed 3-6 jobs, 4 of them autocode rounds, before
        # anyone could re-pause it. An AUTOMOD pause (the promoter's idle wait,
        # `round restart`) stays in memory, because the promoter relies on a
        # landing's own restart to clear it (`promote._POOL_PAUSED_BY_US`); made
        # durable, every landing would leave the pool paused for good.
        # What the pause row said when this pool was built — kind, instant, lease
        # age, and whether this boot reconciled it — so `start()` can say so out
        # loud instead of reporting only a slot count over a halted fleet (#2498).
        self._inherited_pause: Optional[dict[str, Any]] = None
        # The guardian fan-out this pool announces an inherited hold through (#2773),
        # and the reason it is a constructor argument rather than a call: the boot path
        # is the one path a test must be able to COUNT, and the callable that publishes
        # a toast to Alan's desktop cannot be asserted on from a pytest process. Same
        # shape as the pool's two other announce seams — `ServiceProbe.announce`
        # (`workers/service_probe.py`), defaulted by `service_probe.shared()` and read
        # by `_probe_services`, and the `DispatchWatch(announce=
        # dispatch_watch.guardian_announce)` that `_watch_dispatch` builds — so no line
        # number is quoted here to go stale under the next edit. `None` means that same
        # real route, resolved per call so a caller that swaps
        # `dispatch_watch.guardian_announce` is heard.
        self._announce_override = announce
        self._paused_operator = self._load_operator_pause()
        self._paused_automod = False
        self._automod_pause_until = 0.0   # time.monotonic(); see AUTOMOD_PAUSE_TTL_SECONDS
        self._workers: list[asyncio.Task] = []
        self._scheduler_task: Optional[asyncio.Task] = None
        self._in_flight: dict[int, dict[str, Any]] = {}
        self._landing_probe: tuple[float, bool] = (0.0, False)
        self._service_probe = None  # workers.service_probe.ServiceProbe, lazily
        # workers.dispatch_watch.DispatchWatch, lazily, on the first scheduler pass.
        # Lazy because a pool built in a process that never starts its scheduler (a
        # test, an embed) must not have read config or judged anybody's dispatch.
        self._dispatch_watch = None
        # KV gate state, reported by `status()`. See `_kv_gate_held`.
        self._kv_gate: dict[str, Any] = {
            "engaged": False,
            "engaged_since": None,
            "engagements": 0,
            "kv_usage": None,
            "held_sources": [],
        }
        # Round hold. See `_round_hold_held`.
        self._round_hold: dict[str, Any] = {
            "engaged": False,
            "engaged_since": None,
            "engagements": 0,
            "held_sources": [],
            # Per exempt source: how many times `exempt_bound` turned it from
            # claimable to held while a round was in flight (#1101).
            "exempt_refused": {},
            "bound_held": [],
        }
        # Primary reachability hold. See `_primary_hold_held`. `answering` is the
        # last probe's verdict (None until the first claim asks), and `last_probe`
        # is wall-clock so the cache age reads the same in a status dump as
        # `engaged_since` does.
        self._primary_hold: dict[str, Any] = {
            "engaged": False,
            "engaged_since": None,
            "engagements": 0,
            "held_sources": [],
            "answering": None,
            "last_detail": None,
            "last_probe": 0.0,
            "probing": False,
        }
        # Data-trip hold. See `_data_trip_hold_held`. `held_tasks` is task ids, not
        # source names, which is why this dict is not unioned into
        # `held_source_names()` and why it reaches `claim_next` as its own argument.
        self._data_trip_hold: dict[str, Any] = {
            "engaged": False,
            "engaged_since": None,
            "engagements": 0,
            "held_tasks": [],
            "marker": None,
            "last_detail": None,
        }

    @property
    def worker_ids(self) -> list[str]:
        return [f"worker-{i}" for i in range(self.slots)]

    async def start(self) -> None:
        if self._running:
            return
        self._running = True

        # Recover every item stuck in claimed|running from a prior crash —
        # not just the ones belonging to the slot names this pool is about to
        # use. Nothing is in flight when a pool starts, and filtering by the
        # current `worker_ids` strands rows claimed by a slot that no longer
        # exists as soon as `workers.slots` is lowered. See
        # `WorkQueue.recover_claimed`.
        await asyncio.to_thread(self.queue.recover_claimed)
        # A crash also leaves poisoned rows nobody will ever look at again.
        # Triage them now rather than waiting out the first sweep interval —
        # boot is when the pile is most likely to be non-empty.
        await self._maybe_sweep_poisoned(force=True)

        for i in range(self.slots):
            self._workers.append(asyncio.create_task(
                self._worker_loop(f"worker-{i}"),
                name=f"lloyd-worker-{i}",
            ))
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(), name="lloyd-worker-scheduler"
        )
        logger.info("Worker pool started with %d slots", self.slots)
        # #2498: a boot that inherited a halt must not report only the slot
        # count. This is the one line that makes a boot-while-halted legible in
        # the log instead of by the absence of runs.
        self._announce_inherited_pause()

    async def stop(self) -> None:
        self._running = False
        for task in self._workers:
            task.cancel()
        if self._scheduler_task:
            self._scheduler_task.cancel()
        # Drain cancellations
        for task in [*self._workers, self._scheduler_task]:
            if task is None:
                continue
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._workers = []
        self._scheduler_task = None
        logger.info("Worker pool stopped")

    def _load_operator_pause(self) -> bool:
        """Reload a hold a previous process took, and reconcile a dead machine's.

        Both halves of #1550 had to come from one accessor: the verdict that keeps
        a restarted pool from claiming work is the SAME read that puts the pause in
        the stall alert, so an alert can never accuse a pool this process considers
        free, nor clear one it is holding. `operator_pause_state` swallows and logs
        its own failures, which is why no try/except lives here any more.

        #2498 adds the one branch the row could not express until it carried a
        holder kind: a hold taken by a PROCESS. Durability is the point of
        `29d88695` for a person — a backend restart must not resurrect a fleet
        someone stopped — but a process that has not refreshed its lease in
        `MACHINE_LEASE_STALE_SECONDS` cannot have survived the reboot that is
        reloading it, and a halt it left behind has nobody left to lift it. That
        is the 20 h 52 m fleet-wide halt of 2026-10-09: durable hold, dead halter,
        and the only surface that said so was a line in a daily note.
        """
        state = operator_pause_state(self.queue)
        self._inherited_pause = None
        if not state["paused"]:
            return False
        self._inherited_pause = {**state, "reconciled": False}
        if state["holder"] == HOLDER_MACHINE and lease_is_stale(state["lease_age_s"]):
            self._release_dead_machine_pause(self._inherited_pause)
            return False
        return True

    def _release_dead_machine_pause(self, inherited: dict[str, Any]) -> None:
        """Drop a machine hold whose lease says its setter is gone.

        Releases by writing the pause row `pause(False)` writes, so the release is
        durable and the next pool — or the alert, which reads the row and not this
        process — agrees that claims are free again. It no longer writes `0` over
        the holder row (#2615 clause 2): that row is the only trace of what KIND
        held, and this is the release nobody chose, so overwriting it destroyed the
        attribution of a hold nobody was present to explain. The holder row keeps
        naming `machine`, and the journal records this lift with
        `actor=startup-reconcile` — which is how a later reader tells a release that
        was reconciled from one a person clicked.
        """
        last_refresh = ("never (no lease stamp on the holder row)"
                        if inherited.get("lease_age_s") is None
                        else f"{inherited['lease_age_s']:.0f} s before this boot")
        try:
            self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_KEY, "0")
        except Exception:
            # Fail toward the halt. A hold this process cannot release stays a
            # hold, the boot line says it was not reconciled, and a person is
            # told the truth rather than a resume that did not happen.
            logger.exception("Worker pool: could not release the %s pause held since %s "
                             "(lease last refreshed %s); the fleet stays halted until a "
                             "person resumes it", inherited.get("holder"),
                             inherited.get("since"), last_refresh)
            return
        inherited["reconciled"] = True
        # The number this judgement was made on, kept under its own name. The
        # announcement (#2773 clause 2) has to quote the age THE RELEASE judged stale,
        # and `lease_age_s` in this dict is the reading `_load_operator_pause` took
        # before the write below — the same figure, but naming it here is what keeps a
        # later reader from wondering whether the announcement re-derived it after the
        # row was already rewritten to `0`.
        inherited["lease_age_judged_s"] = inherited.get("lease_age_s")
        # #4938, and the reason it is its own `try` rather than the one above: this path
        # writes the pause row directly and never enters `pause()`, so it is the one route
        # back to no-hold that would otherwise leave a declared end behind. The fleet is
        # already released by the write above, so a failure here must NOT re-claim that the
        # halt stands — it leaves a stale stamp, which is a different and smaller bug, and
        # the next TAKE blanks it either way.
        try:
            self.queue.wm_delete(PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY)
        except Exception:
            logger.exception("Worker pool: released the %s pause but could NOT clear its "
                             "declared release; `%s|%s` is a stale stamp until the next hold "
                             "overwrites it", inherited.get("holder"),
                             PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY)
        self._journal_pause(value="0",
                            holder_kind=inherited.get("holder") or HOLDER_DEFAULT,
                            actor=PAUSE_ACTOR_RECONCILE)
        logger.warning("Worker pool: releasing the %s pause taken at %s whose lease was "
                       "last refreshed %s — its setter cannot have survived the restart; "
                       "dispatch resumes", inherited.get("holder"),
                       inherited.get("since"), last_refresh)

    def _pause_announce_seam(self):
        """The callable this boot publishes its inherited hold through.

        Read as a module attribute on every call, exactly as `_watch_dispatch` reads
        `dispatch_watch.guardian_announce` when it builds the dispatch watch, so the
        route is swappable without reconstructing the pool. It is `workers`' own
        fan-out — `workers/dispatch_watch.py:360`, which delegates to
        `workers/service_probe.py:235`, which builds the guardian `Notifier` with
        `voice=False` — and not `app/prefix_miss.py`'s `_announce`, whose voice channel
        is decided by a `harness.prefix_miss.announce_voice` key that this package has
        no business reading. Voice is therefore off by construction: no key added, and
        none consulted (#2773).
        """
        if self._announce_override is not None:
            return self._announce_override
        from workers import dispatch_watch
        return dispatch_watch.guardian_announce

    def _announce_inherited_pause(self) -> None:
        """Say at boot what the previous process left holding the fleet — in the log
        AND through the guardian's fan-out.

        A boot that re-engages a halt and logs nothing but `Worker pool started
        with 6 slots` is how 2026-10-09 stayed unread: inside the 20 h gap the log
        carries three bare "started with 6 slots" lines and the halt is visible
        only as the absence of runs (`server.err.4:8149,8357,8489`). One line per
        boot, naming the kind, the instant and whether this boot reconciled it.

        #2773 adds the second channel, because a log line is read by whoever already
        knows to open `server.err`. Nothing else in the system covered this seam:
        `poolwatch` rules a pause OUT of the pool-silence alert by ruling
        (`agent-services/guardian/poolwatch.py`, the "Alert on a pause" bullet), and `vaultwatch` fires only
        when a hold is TAKEN — so a hold inherited across a restart, which is exactly
        the 2026-10-09 shape, reached nobody. One fan-out call per boot, journal and
        toast, carrying the SAME verdict string the log line carries so the two cannot
        disagree.

        Two rails, both because this is the boot path. It is throttled by durable state
        (`PAUSE_ANNOUNCE_WM_KEY`), because the crash-loop that makes the announcement
        worth having is a loop: once per process is once per restart. And the whole
        block is wrapped, because the failure mode of an unguarded call here is worse
        than silence — a raise out of `start()` takes the pool down with it, and a halt
        that could not be announced would also have stopped the fleet from starting.
        """
        inherited = getattr(self, "_inherited_pause", None)
        if not inherited:
            return
        age = inherited.get("lease_age_s")
        if inherited.get("reconciled"):
            verdict = "yes (released at startup; dispatch resumes)"
        elif inherited.get("holder") == HOLDER_MACHINE:
            verdict = "no (lease still fresh; the hold stands across this restart)"
        else:
            verdict = "no (a person's hold is durable by design)"
        logger.warning("Worker pool inherited a %s pause from the previous process: "
                       "since=%s lease_age=%s reconciled=%s",
                       inherited.get("holder"), inherited.get("since"),
                       "n/a" if age is None else f"{age:.0f} s", verdict)

        kind = inherited.get("holder") or HOLDER_DEFAULT
        since = inherited.get("since")
        # On the reconcile path the figure the announcement quotes is the one THIS
        # release judged, read out of the field `_release_dead_machine_pause` wrote
        # rather than the pre-release `lease_age_s` it happens to equal — a coincidence
        # while the two live in one dict, and a lie as soon as anything re-reads the
        # watermark between the release and the announcement, which by then says `0`.
        judged = inherited.get("lease_age_judged_s") if inherited.get("reconciled") \
            else age
        lease = "n/a" if judged is None else f"{judged:.0f} s"
        if inherited.get("reconciled"):
            level = "info"
            title = f"Worker pool released a stale {kind} pause at boot"
            body = (
                f"The {kind} hold taken at {since} was released by this boot: its "
                f"lease was last refreshed {lease} before it started, past the "
                f"{MACHINE_LEASE_STALE_SECONDS} s a machine's setter is believed alive "
                f"for, so it cannot have survived the restart. "
                f"reconciled={verdict}  lease_age={lease}  since={since}\n"
                "Dispatch resumes; nobody resumed it.")
        else:
            level = "warning"
            title = f"Worker pool is still halted by a {kind} pause"
            body = (
                f"This boot did not reconcile it ({verdict}). "
                f"kind={kind}  since={since}  lease_age={lease}\n"
                "Nothing is being dispatched until someone resumes it.")
        try:
            judged = _lease_age_seconds(self.queue.wm_updated_at(
                PAUSE_WM_SOURCE, PAUSE_ANNOUNCE_WM_KEY))
            if judged is not None and judged < PAUSE_ANNOUNCE_FLOOR_SECONDS:
                logger.info("Worker pool: not announcing the inherited %s pause — one "
                            "went out %.0f s ago and the floor is %d s (log line above "
                            "is still the record)", kind, judged,
                            int(PAUSE_ANNOUNCE_FLOOR_SECONDS))
                return
            self._pause_announce_seam()(title, body, level)
            # Stamped only after the call returned. A fan-out that RAISED announced no
            # one, and let it buy itself an hour of silence on the strength of having
            # tried would hide the hold precisely while its alert path is broken; the
            # next boot tries again, and the log line never stopped being written.
            self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_ANNOUNCE_WM_KEY, "announced")
        except Exception:
            logger.warning("Worker pool: could not announce the inherited %s pause "
                           "(since=%s) through the guardian fan-out; the log line above "
                           "is the only record of this hold", kind, since, exc_info=True)

    def pause(self, paused: bool = True, owner: str = "operator",
              holder_kind: str = HOLDER_PERSON,
              actor: Optional[str] = None,
              release_at: Any = None, ttl_minutes: Any = None) -> None:
        """Pause or resume. `owner` is `operator` (persisted) or `automod` (not).

        An automod resume lifts only its own pause, so a person's pause taken
        during a landing outlives the landing. An operator resume lifts both, as
        a resume always has: a person resuming the pool means it.

        `holder_kind` (#2498) says what KIND of thing took the durable hold —
        `person` (default) or `machine` — which `owner` cannot: the persisted
        `operator` bucket is both a Mission Control click and an eval's
        measurement window, and only the machine's half may be reconciled away at
        startup by `_load_operator_pause`. Anything that names no kind is a
        person's hold, which is what the guardian's vault trip and every database
        written before this change are.

        `release_at` and `ttl_minutes` (#4938) are the hold's DECLARED END — an
        absolute instant or a number of minutes from now — persisted on
        `PAUSE_WM_RELEASE_KEY` so the guardian's pre-fire notice can answer whether a
        live hold still covers a measurement window's next fire instead of assuming it
        covers every one. Resolved by `pause_release_stamp`, which refuses a naive
        stamp; the resolution is the same for a first take and a lease BEAT. Two arms,
        and the split is #4594's actor rule one more time: an end this call states is
        written, and when it states none the row is BLANKED whenever the call is a
        STATEMENT — a resume, a new hold, or a take that names who it is — so a stamp
        can never reach into a hold whose caller never named one. It survives only
        across a silent BEAT (a refresh that says nothing but its own kind), so a
        harness refreshing its lease without repeating its TTL cannot erase the end it
        did state. A RESUME clears it unconditionally, because a release the fleet is
        not holding must not be readable as a release the next holder chose, and the
        startup reconcile of a dead machine hold clears it too (#4938) — that path
        writes the pause row `0` itself and never enters this method. An automod hold is
        in-memory by design, so a declared end on one is ignored — there is no durable
        row for it to live in.

        `actor` (#2615) is who or what named it — a free string a caller sends
        (a Mission Control user, a harness name, a pid), not a new enum, and the
        question `holder_kind` was never able to answer. A take journals it AND
        persists it on `PAUSE_WM_ACTOR_KEY` (#4594), so a LIFT that names nobody
        inherits the holder's name instead of journalling `unattributed` over a hold
        somebody did name: `pause_journal` id 76 lifted id 75, taken by
        `mission-control` 27 h 21 m 24 s earlier, and said only `unattributed`. An
        actor on the lift still wins — inheritance fills a blank and never edits a
        statement — as does `PAUSE_ACTOR_RECONCILE` on the startup release. A caller
        that names nothing is still recorded as `unattributed`, never as the `0`
        sentinel that tonight's holds left behind, whenever the hold it is lifting
        (or taking) named nobody either.

        Re-pausing a hold this process already holds refreshes the holder row and
        leaves the pause row's stamp alone on purpose: that stamp IS the hold's
        duration (#1550's `paused_since`), and a harness keeping its lease alive
        must not make a 3-hour halt read as 5 seconds old. For the same reason it
        appends NO journal row: a lease refresh is not a new hold, and 16 identical
        INFO lines for the single 09:14:21Z hold on 2026-10-12 is exactly the
        over-count a grep of stderr would have made.
        """
        kind = HOLDER_MACHINE if holder_kind == HOLDER_MACHINE else HOLDER_PERSON
        named = bool((actor or "").strip())
        journal_actor = _actor_or_default(actor)
        # Resolved BEFORE any early return, so the one parser is the only place the two
        # spellings of a declared end are read, and a lease refresh that states a new end can
        # still write it. An automod pause persists nothing, so its declaration is dropped
        # with the rest of it — this row belongs to the durable operator bucket.
        release = pause_release_stamp(release_at, ttl_minutes)
        if owner == "automod":
            refresh = paused and self._automod_paused()
            self._paused_automod = paused
            self._automod_pause_until = (time.monotonic() + AUTOMOD_PAUSE_TTL_SECONDS
                                         if paused else 0.0)
            if refresh:
                # A lease refresh, not a new hold: one line per minute of a
                # landing's wait is noise at INFO.
                logger.debug("Worker pool automod pause refreshed (ttl=%.0fs)",
                             AUTOMOD_PAUSE_TTL_SECONDS)
                return
        else:
            already_held = self._paused_operator
            self._paused_operator = paused
            transitioned = paused != already_held
            held_kind = HOLDER_DEFAULT
            # The name the TAKE left behind, which a lift that names nobody
            # inherits (#4594). Defaults to the unnamed reading so a lift whose take
            # predates this row, or whose read below failed, journals exactly what
            # it journaled before rather than inventing a holder.
            held_actor = PAUSE_ACTOR_DEFAULT
            if not paused:
                self._paused_automod = False
            try:
                # Read on the lift, before anything is written: the journal records
                # the kind that WAS holding, and the resume call's own
                # `holder_kind` is not that (the same error the stderr line makes
                # with `holder=`). The actor is read in the same breath for the same
                # reason — it is the fact the lift row never had a way to state.
                if transitioned:
                    held_kind = _holder_kind(
                        self.queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
                    if not paused:
                        held_actor = _actor_or_default(
                            self.queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_ACTOR_KEY))
                    self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_KEY,
                                      "1" if paused else "0")
                # Written on every TAKE: for a machine hold this write IS the lease
                # refresh, and its `updated_at` is what a later pool start measures.
                # A resume no longer writes `0` over it (#2615 clause 2): that
                # sentinel made `_holder_kind` answer "a person held this" for a
                # fleet nobody was holding, and it erased the one attribution the
                # row had. Leaving the kind that held is safe because every reader
                # consults the holder row only while the pause row reads `1`.
                if paused:
                    self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY, kind)
                    # The name goes down with the kind, because it is the lift's only
                    # way to learn who held (#4594). Two arms, and the split is the
                    # whole rule: a NEW hold writes whatever this call says, the
                    # default included, so an earlier holder's name can never reach
                    # into a hold that named nobody; a lease BEAT overwrites the name
                    # only when it names someone, so the promoter's per-minute
                    # re-take of a hold it named once cannot blank that name.
                    if transitioned or named:
                        self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_ACTOR_KEY,
                                          journal_actor)
                # The declared END (#4938). An end this call states is always written. When it
                # states none, the row goes away whenever this call is a STATEMENT — a resume,
                # a new hold, or a take that names who it is — and survives only across a
                # silent lease BEAT, which says nothing but its own kind. That is #4594's
                # actor rule one more time, and it is the direction that matters: a caller who
                # identifies itself and names no end has taken an UNTIMED hold, so any stamp
                # still on the row is somebody else's, and
                # `windowwatch.live_hold` consults it the moment the pause row reads `1`. A
                # release EARLIER than the truth is the one reading that silences a pre-fire
                # warning that should have paged — the #4695 direction — whereas the row's
                # absence only ever widens the notice to the horizon. A machine refreshing its
                # lease minute after minute therefore keeps the deadline it stated once, and a
                # RESUME always clears it, transition or not. `wm_delete` rather than an empty
                # value, so `select * from watermarks where source='_pool'` says what a reader
                # of `live_hold` concludes.
                if release:
                    self.queue.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY, release)
                elif not paused or transitioned or named:
                    self.queue.wm_delete(PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY)
            except Exception:
                # The pause still holds for this process; only its survival of
                # a restart is lost, and that is worth a loud line, not a refusal.
                logger.exception("Worker pool: pause not persisted; a restart will clear it")
            if transitioned and not paused and not named:
                # Inheritance is the fallback, never the override: a lift that names
                # itself keeps its own name, and only a blank takes the holder's. The
                # assignment is above the journal call and above the log line below so
                # the two can never disagree about who resumed the fleet.
                journal_actor = held_actor
            if transitioned:
                self._journal_pause(value="1" if paused else "0",
                                    holder_kind=kind if paused else held_kind,
                                    actor=journal_actor)
        logger.info("Worker pool %s by %s (operator=%s automod=%s) holder=%s actor=%s",
                    "paused" if paused else "resumed", owner,
                    self._paused_operator, self._paused_automod, kind,
                    journal_actor)

    def _journal_pause(self, *, value: str, holder_kind: str, actor: str) -> None:
        """Append one durable-hold transition to the journal, loudly failing.

        Separate from the watermark write's `except` on purpose: a failed journal
        row is not a failed halt, and reporting it with "pause not persisted; a
        restart will clear it" would tell a reader the fleet is unsafe when the
        only thing lost is history. Losing the row is still worth shouting about —
        #2615 exists because nobody could reconstruct who held the fleet and for
        how long — so this logs at exception level with its own words.

        The watermark rows are written first and the journal after, which chooses
        the direction of a crash between the two: the history UNDER-counts a hold
        rather than recording a hold whose state rows say never happened.
        """
        try:
            self.queue.pause_journal_append(value=value, holder_kind=holder_kind,
                                            actor=actor)
        except Exception:
            logger.exception(
                "Worker pool: hold journal write FAILED (value=%s holder_kind=%s "
                "actor=%s); this hold is unpersisted history — the fleet state is "
                "correct, but nobody will be able to count it later",
                value, holder_kind, actor)

    def _automod_paused(self) -> bool:
        """The automod pause, lapsed once its TTL passes without a refresh."""
        if self._paused_automod and time.monotonic() >= self._automod_pause_until:
            self._paused_automod = False
            logger.warning("Worker pool: the automod pause lapsed after %.0fs without a "
                           "refresh (its promoter died?); resuming",
                           AUTOMOD_PAUSE_TTL_SECONDS)
        return self._paused_automod

    @property
    def _paused(self) -> bool:
        return self._paused_operator or self._automod_paused()

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def paused_by(self) -> list[str]:
        return [o for o, on in (("operator", self._paused_operator),
                                ("automod", self._automod_paused())) if on]

    @property
    def paused_since(self) -> Optional[str]:
        """When the OPERATOR pause was taken (ISO), or None if none is held.

        #1550. `paused_by` said WHO held the pool and never FOR HOW LONG, which is
        the gap that let a 16.5 h hold on 2026-09-24/25 be reported only as
        `autonomy scheduler may be stalled: oldest claimable queue item is 637 min
        old`: nothing on any surface could state the duration, so the hold was
        reconstructable only by reading `watermarks.updated_at` against the
        `claimed_at` of the rows that finally drained.

        Read per call rather than cached in `__init__`, because the answer belongs
        to the row and not to this process: a pool built against a database left
        paused reports the instant the PREVIOUS process wrote, which is the whole
        point of persisting the pause — and an alert raised minutes or days later
        must see a hold that began after this pool started, not the clock at boot.
        """
        if not self._paused_operator:
            return None
        return operator_pause_state(self.queue)["since"]

    @property
    def paused_release(self) -> Optional[str]:
        """When the OPERATOR pause DECLARES it ends (ISO), or None if it names no end.

        #4938. The read that makes a hold's remaining span statable at all, on the same
        per-call basis as `paused_since`: the answer belongs to the row, not to this
        process, so the POST that took the hold, a later GET, and
        `windowwatch.prefire_notice` all quote one string. None means the caller named
        no end — which is not the same as "no end exists", and is precisely the reading
        the guardian bounds to its 24 h horizon rather than assuming the hold covers
        every window fire still ahead.
        """
        if not self._paused_operator:
            return None
        return operator_pause_state(self.queue)["release"]

    @property
    def holder_kind(self) -> Optional[str]:
        """`person` or `machine` (#2498), or None while no durable hold is held.

        The kind of thing that took the PERSISTED hold, read off the row like
        `paused_since` so a restarted pool and a status poll cannot disagree. An
        automod-only hold reports None: it is in-memory, dies with this process,
        and has no lease to reconcile.
        """
        if not self._paused_operator:
            return None
        return operator_pause_state(self.queue)["holder"]

    @property
    def machine_lease_age_s(self) -> Optional[float]:
        """Age of a machine hold's lease in seconds; None unless one is held.

        `None` for a person's hold is not "0 seconds": it is "this hold is never
        judged by age", which is the guarantee `29d88695` made and #2498 keeps.
        """
        if not self._paused_operator:
            return None
        return operator_pause_state(self.queue)["lease_age_s"]

    def status(self) -> dict:
        """Pool state, as served by `GET /api/workers/status`.

        `in_flight` is keyed by the `queue` rowid rendered as a string — it is NOT a
        process id, which is the misread that got a healthy slot written up as a
        leaked pid (#2788): `ps -p <key>` is empty for every live slot, because the
        key is a database row. Each value therefore re-states its own key as
        `queue_id` and names the `worker-N` loop that claimed the row, so the payload
        answers "which loop owns this turn" on its own instead of making an operator
        join `/api/workers/queue` and `ps` under incident pressure. The bare key and
        the three original fields are unchanged: the dashboard's live panel and
        `scripts/automod/promote.py` read them.
        """
        return {
            "running": self._running,
            "paused": self._paused,
            "paused_by": self.paused_by,
            "paused_since": self.paused_since,
            "holder_kind": self.holder_kind,
            "machine_lease_age_s": self.machine_lease_age_s,
            "slots": self.slots,
            "in_flight": {
                str(k): {
                    "queue_id": str(k),
                    "source": v.get("source"),
                    "kind": v.get("kind"),
                    "started_at": v.get("started_at"),
                    "worker": v.get("worker"),
                }
                for k, v in self._in_flight.items()
            },
            "in_flight_count": len(self._in_flight),
            "kv_gate": self.kv_gate_status(),
            "round_hold": self.round_hold_status(),
            "primary_hold": self.primary_hold_status(),
            "data_trip_hold": self.data_trip_hold_status(),
        }

    def kv_gate_status(self) -> dict[str, Any]:
        cfg = kv_gate_config()
        window = float(cfg.get("window_seconds", DEFAULT_KV_GATE_WINDOW_S))
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "max_kv_usage": float(cfg.get("max_kv_usage", DEFAULT_KV_GATE_MAX)),
            "window_seconds": window,
            **self._kv_gate,
            # The reading now, not the one the last claim saw. The gate only
            # evaluates when a slot tries to claim, so with every slot busy
            # that value is as old as the longest job — on the first boot
            # after this landed it read the idle engine's 0% beside a card
            # showing 26%. `engaged` is still the last decision, which is
            # what the next claim will act on.
            "kv_usage": self._gate_reading(window),
            "held_sources": list(self._kv_gate["held_sources"]),
        }

    @staticmethod
    def _gate_reading(window: float) -> float | None:
        """The gate's input: the median over `window`, given a fresh sample."""
        if engine_pressure.latest() is None:
            return None
        return engine_pressure.kv_percentile(0.5, window=window)

    def round_hold_status(self) -> dict[str, Any]:
        cfg = round_hold_config()
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "exempt": list(cfg.get("exempt", DEFAULT_ROUND_HOLD_EXEMPT)),
            # The bound in force, not the key: with no key in config.yaml this
            # now reports #2152's default rather than `None`, which is what
            # makes the armed-by-default state readable from
            # `/api/workers/status` without editing the file that arms it.
            "exempt_bound": round_hold_exempt_bound(cfg),
            **self._round_hold,
            "held_sources": list(self._round_hold["held_sources"]),
            "exempt_refused": dict(self._round_hold.get("exempt_refused") or {}),
            "bound_held": list(self._round_hold.get("bound_held") or []),
        }

    def _landing_in_flight(self) -> bool:
        """Whether a landing (`S.rounds_landing`) or a land-train flush
        (`S.flush_in_progress`) is running, asked at most every
        `_LANDING_PROBE_SECONDS`.

        The hold used to end with the last round's turn — which is exactly
        when a waiting landing proceeds. On 2026-09-19 #608's landing waited
        430 s for a sibling turn; when it ended, `youtube-digest`,
        `board-steward` and `bench-mine` were released at 17:00:23-25, the
        landing paused the pool at 17:00:48, and then spent fourteen minutes
        waiting out jobs that had started seconds before it. What was held for
        the round stays held for the landing the round is waiting behind.
        Fails open: an unreadable state dir is not a landing.
        """
        now = time.monotonic()
        checked, value = getattr(self, "_landing_probe", (0.0, False))
        if now - checked < _LANDING_PROBE_SECONDS or getattr(self, "_landing_probe_running", False):
            return value
        # The claim path never gets here with a stale answer: `_claim_holds`
        # refreshes it on a thread first (`_refresh_landing_probe`), because
        # the walk over every round dir, on the event loop, competed for the
        # GIL with the dashboard's threads and held `/health` up to 13 s
        # (2026-11-05). This sync fallback is for other callers and tests,
        # and still answers within the same freshness bound.
        value = _probe_landing()
        self._landing_probe = (now, value)
        return value

    def _round_hold_held(self, registry: dict[str, Any]) -> list[str]:
        """Sources this claim must skip because an autocode round is running.

        A round is the rarest and most expensive thing this pool does: one
        worktree, a nine-rung gate, a landing that restarts the backend. It
        is also the job most damaged by sharing the primary, because it runs
        a 100k-200k-token context for an hour and re-submits all of it every
        iteration — so anything else claiming a slot evicts its prefix. On
        2026-09-11 every autocode session showed cold re-prefills (0.14-0.85M
        tokens per session), and in one 21-hour window 14 scheduled-task and
        15 autotriage runs shared the engine with the rounds.

        The KV gate beside this asks "is the engine full *now*"; this asks
        "is the one job worth protecting running at all". They are different
        questions and both are cheap.

        **No lease and no TTL**, deliberately. `_in_flight` is exact — it is
        written when a slot claims and popped on every exit path, including
        the timeout and exception branches — and it is bounded by the pool's
        own `wait_for`. A lease would add a second source of truth about the
        same fact, which is how a hold outlives the thing it was holding for.
        `autocode._loop_is_free` already guarantees at most one round.

        `scheduled-task` is exempt by default: those are time-sensitive, short,
        and a user-visible schedule slipping by an hour is its own failure. The
        exemption is bounded, not absolute — see `_exempt_bound_held` — so above
        a 0.60 KV median the round still gets the slot first (#2152).
        """
        cfg = round_hold_config()
        if not bool(cfg.get("enabled", True)):
            self._release_round_hold()
            return []
        running = {
            str(v.get("source") or "") for v in self._in_flight.values()
        }
        if ROUND_SOURCE not in running and not self._landing_in_flight():
            self._release_round_hold()
            return []
        exempt = set(cfg.get("exempt", DEFAULT_ROUND_HOLD_EXEMPT)) | {ROUND_SOURCE}
        bound_held = self._exempt_bound_held(cfg, exempt, registry)
        held = sorted({name for name in registry if name not in exempt}
                      | set(bound_held))
        hold = self._round_hold
        if not hold["engaged"]:
            hold.update(
                engaged=True, engagements=hold["engagements"] + 1,
                engaged_since=datetime.now(timezone.utc).isoformat(),
                held_sources=held,
            )
            logger.info(
                "Round hold engaged: an %s round is in flight — holding %s",
                ROUND_SOURCE, ", ".join(held) or "nothing",
            )
            self._journal_gate(gate="round_hold", value="engage",
                               held_sources=held, detail=ROUND_SOURCE)
        else:
            hold["held_sources"] = held
        return held

    def _exempt_bound_held(self, cfg: dict[str, Any], exempt: set[str],
                           registry: dict[str, Any]) -> list[str]:
        """Exempt sources the `exempt_bound` takes back while a round runs.

        The exemption is a set-membership test, so an exempt source claims
        beside a round however long it runs or however full the engine is
        (#1101: exempt co-tenants were 32% of a round's cold re-prefill). The
        pool has no duration knowledge at claim time, so the bound is computed
        only from what the claim already sees:

        - `max_exempt_inflight: N` — held while N or more exempt-source jobs
          are already in flight beside the round (from `_in_flight`);
        - `kv_median_above: F` — held while the KV gate's own reading
          (`_gate_reading`, the median over its window) is above F. A missing
          reading does not trip it: fail open, like the KV gate.

        Either condition holds the covered sources: every exempt source when
        `sources` is absent, exactly the named ones when it is a list, and
        nobody when it is `[]`. Admission only — nothing already running is
        touched. **The bound is armed by default** (#2152): with no
        `exempt_bound` key the value in force is
        `DEFAULT_ROUND_HOLD_EXEMPT_BOUND`, and `round_hold_exempt_bound` is the
        single place that decides. `{}` or `{sources: []}` in config is how a
        person disarms it without touching code.
        """
        hold = self._round_hold
        bound = round_hold_exempt_bound(cfg)
        tripped: list[str] = []
        if bound:
            sources = bound.get("sources")
            covered = (set(exempt) if sources is None
                       else set(sources) & exempt)
            covered.discard(ROUND_SOURCE)
            over = False
            cap = bound.get("max_exempt_inflight")
            if covered and cap is not None:
                n = sum(1 for v in self._in_flight.values()
                        if (s := str(v.get("source") or "")) in exempt
                        and s != ROUND_SOURCE)
                over = n >= int(cap)
            limit = bound.get("kv_median_above")
            if covered and not over and limit is not None:
                window = float(kv_gate_config().get(
                    "window_seconds", DEFAULT_KV_GATE_WINDOW_S))
                kv = self._gate_reading(window)
                over = kv is not None and kv > float(limit)
            if over:
                tripped = sorted(name for name in registry if name in covered)
        before = set(hold.get("bound_held") or [])
        refused = hold.setdefault("exempt_refused", {})
        for name in tripped:
            if name not in before:
                refused[name] = refused.get(name, 0) + 1
                logger.info("Round hold: %s refused beside the round (exempt_bound)",
                            name)
        hold["bound_held"] = tripped
        return tripped

    def _release_round_hold(self) -> None:
        hold = self._round_hold
        hold["bound_held"] = []
        if hold["engaged"]:
            logger.info("Round hold released")
            self._journal_gate(gate="round_hold", value="release",
                               held_sources=hold["held_sources"],
                               detail="round no longer in flight")
            hold.update(engaged=False, engaged_since=None, held_sources=[])

    def _journal_gate(self, *, gate: str, value: str, held_sources: Any = None,
                      detail: str = "") -> None:
        """Append one gate transition to `workers.db`'s hold journal, loudly failing.

        The log line beside this call is not the record. `server.err` rotates at
        10 MB — 41 minutes of history on 2026-11-02, the day a round hold had
        `owed-check` waiting 8 h 53 m — so after the fact nobody could say when a
        gate engaged, which lanes it covered, or whether the age they were being
        alarmed about was the gate's doing. This table is that record, and it is
        deliberately NOT `pause_journal`: a gate holds named sources while the pool
        keeps claiming the rest, and `pause_journal_holds` counts every take row
        whatever its kind, so writing a gate there would inflate the one number
        that answers "how many times was the fleet held".

        A failed write costs history, never the hold, so it gets its own `except`
        and its own words — the same split `_journal_pause` makes. A pool built
        without a queue (a unit-test fixture assembled with `__new__`, which is how
        half of tests/test_round_hold.py builds one) has nowhere to write; that is
        a warning, not an exception, because `WorkerPool.__init__` always supplies
        the queue and the only thing missing is the fixture's history.
        """
        queue = getattr(self, "queue", None)
        if queue is None:
            logger.warning("Hold journal: no queue on this pool; %s %s is log-only",
                           gate, value)
            return
        try:
            # No id is threaded through from the engage: `hold_journal_append` pairs a
            # release to its own gate's open engage inside the same transaction, so the
            # pairing cannot be broken by a caller, and nothing extra has to be carried
            # in the gate's state dict — which `status()` SPREADS into the published
            # payload that tests/test_api_contracts.py pins by set-equality.
            queue.hold_journal_append(
                gate=gate, value=value,
                held_sources=(sorted(held_sources) if held_sources is not None
                              else None),
                detail=detail)
        except Exception:
            logger.exception(
                "Hold journal: write FAILED (gate=%s value=%s); this transition is "
                "log-only — the gate itself behaved correctly, but after "
                "`server.err` rotates nobody will be able to say it happened",
                gate, value)

    def held_source_names(self) -> list[str]:
        """Every source a claim gate is holding back right now, unioned.

        The read the health route and the fleet watchdog share, so the figure a
        person reads in Mission Control and the figure the stall alarm weighs
        cannot come from different conventions — #3713's whole defect is that one
        number had three readers and none of them knew a gate was holding it.

        A pure read of the last decision each gate made, like `status()`, and the
        same three lists `_claim_holds` unions before it hands them to
        `claim_next(exclude_sources=...)`: what this returns is by construction the
        set the claim query is skipping. It never probes the engine and never
        recomputes a verdict, because the route that answers a dashboard must not
        become the reason a claim waited.

        Freshness is a claim poll's, which is honest and bounded: while the pool is
        not paused the idle slots poll every couple of seconds, so a gate that let
        go is off this list within a poll; while the pool IS paused nothing is
        claimed at all and `_operator_pause_clause` is the clause that speaks.
        """
        return sorted(set(self._round_hold["held_sources"])
                      | set(self._kv_gate["held_sources"])
                      | set(self._primary_hold["held_sources"]))

    def primary_hold_status(self) -> dict[str, Any]:
        """What the primary reachability hold reports, and what a claim costs.

        A pure read of the last decision, like `kv_gate_status` and
        `round_hold_status`: the pool polls claims every second or two, so this
        runs far more often than the question changes meaning, and a status call
        that probed the engine itself would make the dashboard the reason a claim
        waited on HTTP. `last_detail` is the probe's own words — the answer that
        decided the hold, not a restatement of it.
        """
        cfg = primary_hold_config()
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "sources": sorted(cfg.get("sources", DEFAULT_PRIMARY_HOLD_SOURCES)),
            "probe_seconds": float(cfg.get("probe_seconds", _PRIMARY_PROBE_SECONDS)),
            "probe_timeout_s": float(cfg.get("probe_timeout_s", _PRIMARY_PROBE_TIMEOUT_S)),
            **self._primary_hold,
            "held_sources": list(self._primary_hold["held_sources"]),
        }

    async def _primary_hold_held(self, registry: dict[str, Any]) -> list[str]:
        """Sources this claim must skip because the primary engine is not answering.

        The third gate. The KV gate needs a /metrics reading to exist and the
        round hold needs a round already in flight, so while the engine is still
        loading both are silent and every claim goes out and dies: on
        2026-09-23 19:35 that was three autocode claims inside 65 seconds against
        a primary that was not listening, and the ledger booked each one as an
        attempt on the item it claimed. `LONG_LIVED` is what decides, because a
        re-admitting loop is the job an outage cannot repair by retrying — and a
        source that is never claimed keeps its attempt intact, which is the point:
        this gate protects the attempt ledger, not the engine.

        The probe is cached for `probe_seconds` and refreshed off the event loop,
        so a claim never waits on HTTP. A probe already in flight is not joined:
        the previous answer stands while it runs, which keeps one slow health
        endpoint from parking every idle slot at once.

        Fails open on a broken probe — see `primary_engine_answering` — and logs
        only on a transition, so an engine down for an hour is two lines.
        """
        cfg = primary_hold_config()
        st = self._primary_hold
        if bool(cfg.get("enabled", True)) and not st["probing"] and \
                time.time() - float(st["last_probe"] or 0.0) >= \
                float(cfg.get("probe_seconds", _PRIMARY_PROBE_SECONDS)):
            st["probing"] = True
            try:
                answering, detail = await asyncio.to_thread(
                    primary_engine_answering,
                    float(cfg.get("probe_timeout_s", _PRIMARY_PROBE_TIMEOUT_S)))
            except Exception as exc:  # noqa: BLE001 — a crashed probe is not engine-down
                answering, detail = True, f"probe raised {type(exc).__name__}: {exc}"
            finally:
                st["probing"] = False
                # Stamped after the wait, so the next probe is `probe_seconds`
                # from the ANSWER and not from the request that started it: a
                # health endpoint that takes its full timeout would otherwise be
                # re-asked by every idle slot on every poll.
                st["last_probe"] = time.time()
                st["answering"], st["last_detail"] = answering, detail

        engaged = bool(cfg.get("enabled", True)) and st["answering"] is False
        held = sorted(set(long_lived_sources(registry))
                      & set(cfg.get("sources", DEFAULT_PRIMARY_HOLD_SOURCES))) \
            if engaged else []
        if engaged:
            st["held_sources"] = held
            if not st["engaged"]:
                st.update(engaged=True, engagements=int(st["engagements"]) + 1,
                          engaged_since=datetime.now(timezone.utc).isoformat())
                logger.warning("Primary hold engaged: the engine is not answering (%s) — holding %s",
                               st["last_detail"], ", ".join(held) or "nothing")
                self._journal_gate(gate="primary_hold", value="engage",
                                   held_sources=held, detail=str(st["last_detail"]))
        elif st["engaged"]:
            logger.info("Primary hold released: the engine answers again (%s)", st["last_detail"])
            self._journal_gate(gate="primary_hold", value="release",
                               held_sources=st["held_sources"],
                               detail=str(st["last_detail"]))
            st.update(engaged=False, engaged_since=None, held_sources=[])
        return held
    def _primary_hold_engaged(self) -> bool:
        """Is the primary reachability hold standing right now — measured without probing.

        Reads the pool's own hold state, which `_claim_holds` refreshed through
        `_primary_hold_held` moments before this worker claimed anything, so the answer
        is the same answer that gated the claim rather than a second measurement that
        could disagree with it. Two properties matter for the refund below:

        * It never probes. The death arm runs on the event loop between a failure and
          its own record; another `to_thread` probe there would put network latency in
          front of the run row, and a probe that timed out would be indistinguishable
          from the outage it is meant to confirm.
        * The state starts `engaged: False`, so a pool that has never probed charges
          every attempt exactly as it did before #5096. A refund that defaulted to true
          would spend a budget nothing had measured.

        Deliberately not a call to `_primary_hold_held`: that one is rate-limited by
        `_PRIMARY_PROBE_SECONDS`, returns the sources it would hold, and JOURNALS an
        engage or release, so calling it from a death arm would write hold history for
        what only means to read it.
        """
        return bool(self._primary_hold.get("engaged"))

    async def _infra_refund_decided(self, item: QueueItem, death: dict) -> bool:
        """Should this death requeue the row WITHOUT spending its attempt? (#5096)

        Both conditions, in this order:

        1. the death's own `failure_kind` is `infra` — the classification `_death_meta`
           took from the source's metadata or from `app.autonomy._failure_kind_of`. A
           `task` death charges even during an outage: an outage is not an excuse for the
           work's own bug, and if it were, every broken round would loop to the ceiling.
        2. the primary hold is standing right now (`_primary_hold_engaged`). An
           infra-shaped exception while the engine answers is an ordinary failure of a
           dependency the pool cannot see being down, and it must still reach its cap.

        Then the bound: the row has had fewer than `_INFRA_REFUND_CEILING` refunds,
        counted from its own run rows (`WorkQueue.uncharged_requeues`) rather than from
        memory, so a restart inside a long outage does not reset the count. The third
        eligible death charges, and the row poisons at the cap as it does today.
        """
        if str((death or {}).get("failure_kind") or "") != "infra":
            return False
        if not self._primary_hold_engaged():
            return False
        refunds = await asyncio.to_thread(self.queue.uncharged_requeues, item.id)
        return refunds < _INFRA_REFUND_CEILING

    def data_trip_hold_status(self) -> dict[str, Any]:
        """What the data-trip hold reports: the class, and the last decision.

        A pure read like the other three, so `/api/workers/status` never becomes the
        reason a claim waited — the one syscall this gate makes belongs on the claim
        path, where the pool already decided to pay for a poll.
        """
        cfg = data_trip_hold_config()
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "deleter_tasks": data_trip_deleter_tasks(cfg),
            **self._data_trip_hold,
            "held_tasks": list(self._data_trip_hold["held_tasks"]),
        }

    def _data_trip_hold_held(self) -> list[str]:
        """Task ids this claim must skip because a data-damage trip stands.

        The fourth gate, and the only one that is not about the engine: it asks
        whether the root these jobs write to is currently under an unresolved damage
        trip. Its reason for existing is 2026-11-19, when a pause release at
        01:34:58.141759Z started the retention sweep 331.8 ms later and it deleted
        898 session-spill dirs (71,784 KiB), 68 task logs, 1,126 `runs` rows and 1,120
        `queue` rows from the same root the guardian had refused to snapshot since
        01:01:22Z — while that
        incident's own 77 vanished files were still unexplained.

        Two deliberate narrownesses:

        - **Task level, not source level.** The sweep dispatches under
          `scheduled-task`, which is the name of every autonomy task, so a source
          hold here would freeze the fleet's whole scheduled lane to stop one
          deleter. Hence `held_tasks` and `claim_next`'s `exclude_tasks`, and hence
          this list is NOT unioned into `held_source_names()`.
        - **It holds the claim, never the release.** The trip's `pause_journal` row
          deliberately carries no `holder_kind` so it defaults to `person` — the kind
          nothing auto-releases — precisely so a stale machine lease cannot resume
          dispatch mid-incident (`guardian.py:2787-2804`). A person resuming after
          restoring the root is how a trip is meant to END. So the resume proceeds,
          everything that is not a deleter dispatches on the next tick, and the
          sweep waits for the marker to go away.

        One INFO/WARNING line per transition, never per poll, and deliberately NO
        `_journal_gate` row: `hold_journal` is the three source gates' ledger and
        `pause_journal` counts the times the fleet was held, and clause 4 of #4359
        keeps both meaning what they already mean. `workers.data_trip_hold.enabled:
        false` is the operator's kill switch and releases an engaged hold, not just a
        future one.
        """
        cfg = data_trip_hold_config()
        st = self._data_trip_hold
        if not bool(cfg.get("enabled", True)):
            if st["engaged"]:
                logger.info("Data-trip hold released: the gate is disabled in config "
                            "(marker was %s)", st["marker"])
                st.update(engaged=False, engaged_since=None, held_tasks=[])
            return []

        tripped, detail = data_trip_open()
        st["marker"] = str(data_trip_marker_path())
        if not tripped:
            if st["engaged"]:
                logger.info("Data-trip hold released: %s is gone — %s claimable again",
                            st["marker"], ", ".join(st["held_tasks"]) or "nothing")
                st.update(engaged=False, engaged_since=None, held_tasks=[])
            st["last_detail"] = None
            return []

        held = data_trip_deleter_tasks(cfg)
        st["last_detail"] = detail
        st["held_tasks"] = held
        if not st["engaged"]:
            st.update(engaged=True, engagements=int(st["engagements"]) + 1,
                      engaged_since=datetime.now(timezone.utc).isoformat())
            logger.warning(
                "Data-trip hold engaged: %s (%s) — holding deleter task %s until the "
                "marker clears; every other job still dispatches",
                st["marker"], detail, ", ".join(held) or "nobody")
        return held

    async def _claim_holds(self, registry: dict[str, Any]) -> list[str]:
        """Every reason this claim must skip a source, unioned.

        Three independent gates, and the union is what the claim query takes.
        Kept as one call site so a third gate has an obvious home — which is the
        home the primary reachability hold just took.

        Async because the third gate asks the engine a question. The other two
        read a background sampler and a cached marker (both refreshed off the
        loop) so a claim never waits on the network or a directory walk.

        The fourth gate, `_data_trip_hold_held`, is EVALUATED here and contributes
        nothing to this list: it holds named TASKS rather than whole sources, so it
        travels to `claim_next` as `exclude_tasks` (see its docstring for why a
        source-level hold there would be wrong). It is called from this one place so
        that "did every gate get asked this poll" stays a question with one answer —
        `_worker_loop` reads the decision it recorded, the way `held_source_names()`
        reads the other three.
        """
        held = set(await self._primary_hold_held(registry))
        held |= set(self._kv_gate_held(registry))
        await _refresh_landing_probe(self)
        held |= set(self._round_hold_held(registry))
        held |= set(engine_reservation_held(registry))
        self._data_trip_hold_held()
        return sorted(held)

    def _kv_gate_held(self, registry: dict[str, Any]) -> list[str]:
        """Sources this claim must skip because the primary's KV is over budget.

        Called before every claim. Logs only on a transition, so a gate that
        stays engaged for an hour is two lines, not 1,800.
        """
        cfg = kv_gate_config()
        enabled = bool(cfg.get("enabled", True))
        limit = float(cfg.get("max_kv_usage", DEFAULT_KV_GATE_MAX))
        window = float(cfg.get("window_seconds", DEFAULT_KV_GATE_WINDOW_S))
        # A fresh sample is the precondition; the median is the reading.
        kv = self._gate_reading(window) if enabled else None
        engaged = enabled and kv is not None and kv > limit
        held = long_lived_sources(registry) if engaged else []
        gate = self._kv_gate
        gate["kv_usage"] = kv
        if engaged and not gate["engaged"]:
            gate.update(engaged=True, engagements=gate["engagements"] + 1,
                        engaged_since=datetime.now(timezone.utc).isoformat(),
                        held_sources=held)
            logger.info("KV gate engaged: primary KV %.0f%% > %.0f%% — holding %s",
                        100 * kv, 100 * limit, ", ".join(held) or "nothing")
            self._journal_gate(
                gate="kv_gate", value="engage", held_sources=held,
                detail=f"kv {100 * kv:.0f}% > {100 * limit:.0f}%")
        elif not engaged and gate["engaged"]:
            logger.info("KV gate released: primary KV %s",
                        "unknown" if kv is None else f"{100 * kv:.0f}%")
            self._journal_gate(
                gate="kv_gate", value="release", held_sources=gate["held_sources"],
                detail="kv unknown" if kv is None else f"kv {100 * kv:.0f}%")
            gate.update(engaged=False, engaged_since=None, held_sources=[])
        return held

    def _carry_gaps(self, item: QueueItem, task_id: Optional[str],
                    bundle: dict) -> None:
        """Store one task's unverified claims for its next run's prompt (#525).

        The run record is where a refutation is *recorded*; this is where it
        becomes load-bearing. HOH's E-state keeps the gap set as a first-class
        part of the next iteration, because a gap that lives only in the prose
        of the last run is a gap nobody reads.

        Writing an empty list on a clean run is deliberate: a resolved gap must
        stop being re-litigated, or the carry-forward turns into permanent
        fine-print and gets skimmed like every other standing warning.
        """
        if not task_id:
            return
        try:
            self.queue.wm_set(item.source, gaps_key(task_id),
                              json.dumps(bundle.get("gap") or [])[:4000])
        except Exception as e:
            logger.warning("could not carry the evidence gap list for %s/%s: %s",
                           item.source, task_id, e)

    # ── Scheduler loop — drives source.enqueue_if_due() ───────────────────

    async def _scheduler_loop(self) -> None:
        # Defined outside the try, because the `sleep` at the bottom is
        # outside it too: if the first `get_sources_config()` raised, the
        # except branch fell through to `sleep(interval)` and died on a
        # NameError, taking the only thing that enqueues work with it.
        interval = 60
        while self._running:
            await self._maybe_sweep_poisoned()
            # Its own interval inside the seat's 60 s tick, so a drill spawn is
            # hourly no matter how often this loop turns (#2333).
            await self._maybe_mitigation_drill()
            await self._probe_services()
            # Before the pass, and outside its try. This is the reader that has to
            # survive every source raising at once, so it cannot sit on the far
            # side of the call it measures — nor inside `_scheduler_pass`, whose
            # per-source `except` is the swallow that makes the blindness.
            await self._watch_dispatch()
            # The fleet's own alarms, for the same reason and from the same seat:
            # they used to ride inside `scheduled_task.enqueue_if_due`, which the
            # loop below skips outright for a source config says is disabled — so
            # switching a source off used to switch off the watching of the fleet
            # that source dispatches, silently (#1682). Never raises either.
            await self._watch_fleet()

            try:
                await self._scheduler_pass()
            except Exception as e:
                logger.error("Scheduler loop error: %s", e, exc_info=True)
            await asyncio.sleep(interval)

    async def _scheduler_pass(self) -> None:
        """One pass over the sources: call each one that is due, stamp it.

        **A declined check is not a spent interval.** The watermark used to
        be stamped after every call, so a source that looked and could not
        act yet — autocode with a round still under observation — waited its
        whole `interval_seconds` (900 s) before looking again. The loop's
        median gap from a round ending to the next one starting was 9.6–14.5
        min, ~12 h of a free loop over fifty rounds. A source that returns
        `DECLINED` and has `retry_seconds` configured is stamped back-dated
        so it is due again in `retry_seconds`; everything else is stamped
        now, as before.
        """
        from workers.sources import DECLINED, SOURCE_REGISTRY, get_sources_config

        cfg = get_sources_config()
        for name, source in SOURCE_REGISTRY.items():
            src_cfg = cfg.get(name, {})
            if not src_cfg.get("enabled", False):
                continue
            wait = int(src_cfg.get("interval_seconds", 3600))
            last_at = await asyncio.to_thread(
                self.queue.wm_get, name, "last_enqueue_check")
            if last_at:
                last_dt = datetime.fromisoformat(last_at)
                elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                if elapsed < wait:
                    continue
            outcome = None
            raised = False
            try:
                outcome = await source.enqueue_if_due(self.queue, src_cfg)
            except Exception as e:
                logger.error("Source %s enqueue_if_due failed: %s", name, e, exc_info=True)
                raised = True
            stamp = datetime.now(timezone.utc)
            retry = _positive_int(src_cfg.get("retry_seconds"))
            if outcome == DECLINED and retry and retry < wait:
                stamp -= timedelta(seconds=wait - retry)
            await asyncio.to_thread(
                self.queue.wm_set, name, "last_enqueue_check", stamp.isoformat())
            # A second stamp for the same call, written only when it returned. The
            # stamp above has to advance either way — the interval arithmetic and
            # the DECLINED back-dating read it, so a source that raises every tick
            # must not be retried every second — which leaves it unable to say
            # whether dispatch WORKS. `last_enqueue_ok` can, and only it may be
            # read for that: every fleet alarm lives inside the call above, so a
            # source raising here has taken its own alarms down with it, and
            # workers/dispatch_watch.py is the reader that survives that.
            if not raised:
                await asyncio.to_thread(
                    self.queue.wm_set, name, OK_WM_KEY,
                    datetime.now(timezone.utc).isoformat())

    # ── Queue maintenance — poison sweep ─────────────────────────────────

    async def _maybe_sweep_poisoned(self, force: bool = False) -> None:
        """Triage poisoned items on the maintenance interval.

        Deliberately driven from the scheduler loop rather than registered as a
        work source: a source that repairs the queue must be claimed by a free
        worker slot, so it would be starved exactly when the queue is backed
        up. See workers/maintenance.py for what a sweep decides.

        Never raises — a failed sweep must not take the scheduler loop (and
        with it every source's enqueue tick) down with it.
        """
        try:
            from app.config import CONFIG
            from workers import maintenance

            cfg = (CONFIG.get("workers") or {}).get("maintenance") or {}
            if not cfg.get("enabled", maintenance.DEFAULTS["enabled"]):
                return

            if not force:
                interval = int(cfg.get("interval_seconds",
                                       maintenance.DEFAULTS["interval_seconds"]))
                last = self.queue.wm_get(maintenance.SOURCE, "last_sweep_at")
                if last:
                    try:
                        elapsed = (datetime.now(timezone.utc)
                                   - datetime.fromisoformat(last)).total_seconds()
                    except ValueError:
                        elapsed = interval  # unparseable watermark: sweep and rewrite it
                    if elapsed < interval:
                        return

            await asyncio.to_thread(
                maintenance.run_sweep, self.queue, cfg, self.max_attempts
            )
        except Exception as e:
            logger.error("Poison sweep failed: %s", e, exc_info=True)

    async def _maybe_mitigation_drill(self) -> None:
        """Fire the mitigation drill from this seat, as a subprocess (#2333).

        Another tenant of the maintenance seat, for the standing reason: it has to
        run whether or not a worker slot is free. It lives here rather than being
        left to autonomy task #95 because the drill refuses while a self-mod round
        holds the pool, that hold is engaged 73–94% of the minutes on a busy day,
        and a scheduled attempt that comes back refused still spent ~52,600 input
        tokens of the primary engine the hold exists to protect. The seat spawns
        `--wait-free-window` instead: the attempt costs an interpreter boot and a
        loopback GET, and it fires at the first released moment inside the hold
        instead of reporting the hold as its result. #95 keeps the reporting.

        Subprocess only, never in-process: `drill_pool_pause` patches
        `workers.sources.SOURCE_REGISTRY` process-globally for its duration, and
        this is the loop that dispatches from that registry.

        Never raises — the same rule the sweep beside it keeps.
        """
        try:
            from app.config import CONFIG
            from workers import maintenance

            cfg = (CONFIG.get("workers") or {}).get("maintenance") or {}
            outcome = await asyncio.to_thread(
                maintenance.maybe_run_mitigation_drill, self.queue, cfg)
            if outcome.get("spawned"):
                logger.info("Mitigation drill spawned: %s",
                            " ".join(outcome["spawned"][1:]))
        except Exception as e:
            logger.warning("Mitigation drill tick failed: %s", e, exc_info=True)

    async def _probe_services(self) -> None:
        """Announce a supervised program whose port never opens (#1359).

        Same seat as the poison sweep and for the same reason: it must run
        whether or not a worker slot is free. Never raises.

        The instance is the process-wide one from `service_probe.shared()`, not a
        pool-private probe: the dispatch gate in
        `workers/sources/scheduled_task.py` reads the primary's outage length off
        these streaks instead of keeping a second timer over :8096, and it can
        only do that if the loop that ticks the probe is the one whose probe it
        reads (#1683).
        """
        try:
            from workers import service_probe

            if self._service_probe is None:
                self._service_probe = service_probe.shared()
            await asyncio.to_thread(service_probe.run_probe, self._service_probe)
        except Exception as e:
            logger.error("Service probe failed: %s", e, exc_info=True)

    async def _watch_dispatch(self) -> None:
        """Announce a source whose dispatch has stopped returning cleanly (#1681).

        Same seat as the poison sweep and the service probe and for the same
        reason: it must run whether or not the pass below survives. Never raises.

        It is called BEFORE `_scheduler_pass`, which is where every stamp this watch
        reads is written, so on a boot the watch is judging the previous process's
        stamps — the case `DispatchWatch.tick` now holds its silence through (#3061).
        The ordering is deliberate and stays: a pass that raises before it can stamp
        must not also disarm the alarm, which is what #1681 was filed about.
        """
        try:
            from workers import dispatch_watch
            from workers.sources import get_sources_config

            if self._dispatch_watch is None:
                self._dispatch_watch = dispatch_watch.DispatchWatch(
                    queue=self.queue, sources=get_sources_config,
                    announce=dispatch_watch.guardian_announce)
            # `tick()` is synchronous and reads one watermark pair per source —
            # seven or eight indexed reads, in the tens of microseconds. Threading
            # it would put a second concurrent reader on the same sqlite
            # connection, which is exactly the lock contention the sweep above
            # goes out of its way to avoid by keeping one thread.
            # Its return value is dropped, and that is not an oversight (#3061):
            # `tick()` already logged every event it produced, at the level it chose
            # for that event, so this used to write the SAME sentence with the SAME
            # prefix twice, 12 ms apart and on two levels — the 2026-10-19 17:54:45,587
            # WARNING and the 17:54:45,772 INFO for one `owed-check` stall. Counting
            # how often a source stalled meant halving what a grep returned, and a
            # warning filter disagreed with an info filter about whether the event
            # happened at all. `tick()` returns the strings for a caller that wants
            # them; this seat wants neither them nor a second copy of each.
            self._dispatch_watch.tick()
        except Exception as e:
            logger.warning("dispatch watch failed: %s", e, exc_info=True)

    async def _watch_fleet(self) -> None:
        """Run the fleet watchdog's steps, whatever the fleet is doing (#1682).

        Third reader on this seat, and the one with the sharpest reason for it:
        every step `workers.fleet_watchdog.tick()` runs reads only task files and
        the queue, but until #1682 they ran only when the `scheduled-task` source
        was enabled AND its `enqueue_if_due` returned — so a dispatch-side switch
        (`enabled: false`, or the raise #1681 is about) disarmed the fleet's own
        alarms and produced no alert about the disarmament.
        `workers/fleet_watchdog.tick` is that surveillance with the dispatch half
        taken out, and this call site cannot reach into it: the seat has to run
        even when the queue is empty and no source is enabled.

        What it runs is that module's roster, and its header is the roster of
        record — the stall alarms `_grossly_overdue` and `_queue_starving`, the
        lost-cycle ledger `_window_losses` (#2552), the `next_run` stall assertion
        `_next_run_stalled`, the failure-throughput census
        `_census_failure_throughput` (#2890), the unparseable-task-file scan
        `_scan_unparseable_task_files`, the engine-build check
        `_check_engine_build` (#4137), the research-artifact watch
        `_check_research_artifacts` (#4273) and the untracked-research-note probe
        `_check_research_untracked` (#4865), which samples the vault on a 4 min beat of
        its own rather than on the 6 h one the registry watch runs on. The names are
        repeated here so a reader of
        this file sees what the seat is running, and
        `tests/test_fleet_watchdog.py` derives them from `tick()`'s own source and
        fails if either list is missing one (#3516): the first time this
        enumeration stood alone, two steps had already arrived without a word here,
        and a closed list at a call site is precisely what that read as complete.

        Never raises, for the same reason as the two calls above it: the alarms
        that survive a broken dispatch are worthless if a fault in one of them
        takes the loop, and so every enqueue in the fleet, down with it.
        """
        try:
            from workers import fleet_watchdog

            await fleet_watchdog.tick(self.queue)
        except Exception as e:
            logger.error("fleet watchdog failed: %s", e, exc_info=True)

    # ── Worker loop — claims items and runs them ──────────────────────────

    async def _worker_loop(self, worker_id: str) -> None:
        from workers.sources import SOURCE_REGISTRY, get_sources_config

        while self._running:
            if self._paused:
                await asyncio.sleep(self.poll_idle_seconds)
                continue

            cfg = get_sources_config()
            max_inflight = {
                name: int(src.get("max_inflight", 999))
                for name, src in cfg.items()
                if src.get("max_inflight") is not None
            }

            # Every gate that decides what may start, unioned — including the
            # one that asks the engine whether it is answering at all, which is
            # what stops an autocode round being claimed against a primary that
            # is still loading and then booked as an attempt it never used.
            held = await self._claim_holds(SOURCE_REGISTRY)
            # The fourth gate is evaluated by that call and holds TASKS, not sources
            # (#4359), so it rides to the claim query on its own argument: the
            # retention sweep shares the source name `scheduled-task` with every other
            # autonomy task, and holding the source would starve them all.
            item = await asyncio.to_thread(
                self.queue.claim_next, worker_id, max_inflight, held,
                list(self._data_trip_hold["held_tasks"]))
            if not item:
                await asyncio.sleep(self.poll_idle_seconds)
                continue

            source = SOURCE_REGISTRY.get(item.source)
            if not source:
                logger.error("Unknown source %s for item %d — marking poisoned", item.source, item.id)
                await asyncio.to_thread(self.queue.mark_failed, item.id,
                                        f"unknown source {item.source}", 0)
                continue

            # The id is minted BEFORE the claim is stamped running, and stamped
            # onto the row with it, so it outlives this attempt: when a cancel
            # or a SIGKILL leaves no `runs` row, the recovery sweep writes the row
            # under THIS id (#1137) — the same one the `[worker-N] running …
            # run_id=…` line below already put in the log, so the run the log
            # names is a run the table can be queried for.
            run_id = new_run_id(item.source)
            await asyncio.to_thread(self.queue.mark_running, item.id, run_id)
            started_at_iso = datetime.now(timezone.utc).isoformat()
            started_perf = time.monotonic()
            self._in_flight[item.id] = {
                "source": item.source,
                "kind": item.kind,
                "started_at": started_at_iso,
                "worker": worker_id,
            }

            # The one read of this item's wall-clock cap (#4103) — the same call
            # `scheduled_task.execute` makes to size `run_task`'s own deadline, so
            # the two timers cannot be built from different numbers.
            max_duration, cap_fallback = source_max_duration_seconds(item.source)
            if cap_fallback:
                logger.warning(
                    "[%s] no readable max_duration_seconds for source %s (%s) — capping "
                    "this run at the pool fallback %ds. Every source whose block lost the "
                    "key gets this same number, which is why it is also written to the run "
                    "row as %r: a halved fleet budget must not read as a week of tasks that "
                    "all timed out early (#4103).",
                    worker_id, item.source, cap_fallback, max_duration,
                    CAP_FALLBACK_META_KEY)
            logger.info("[%s] running %s/%s (id=%d) run_id=%s timeout=%ds",
                        worker_id, item.source, item.kind, item.id, run_id, max_duration)

            # #534: whose authority is this turn borrowing. The grant gate
            # reads `current_scope` when it fires, because by then it is three
            # frames away inside a source's own call and only the pool knows
            # what it claimed. An autonomy task is its own scope — that is what
            # lets a human grant `email_send` to task #39 and nobody else.
            scope_token = current_scope.set(grant_scope_for(item))
            # #544: the same job, from the other side. `current_scope` bounds
            # whose authority this turn borrows; `current_effect_scope` bounds
            # which run's effects must not happen twice. The item id — not the
            # run id, which changes per attempt — is what survives a retry.
            effect_token = current_effect_scope.set(effect_scope_for(item))
            # Every background run is recorded now, so every run row can name
            # its transcript. Collected here rather than returned by each
            # source: a source that forgets is a run nobody can review, and
            # "the handler remembered to pass it back" is not a property worth
            # depending on eleven times.
            sessions_token = current_run_sessions.set([])
            # #2087, the same argument one field further on. The step count each
            # turn reports is collected here so the run row can carry it whether
            # or not the handler put it in its `meta` — which four of the
            # fifteen sources, holding 3,348 of the window's runs between them,
            # never did. A list shared through a ContextVar rather than a
            # counter set by the turn, because the note often fires inside the
            # `wait_for` below, whose task holds a copy of this context: only a
            # mutation of the shared object survives that hop.
            turns_token = current_run_turns.set([])
            # #2037: has THIS attempt written its task-file verdict yet? The
            # flag is what stops a death after `run_task` returned from charging
            # the budget a second time, and the token is what stops one item's
            # verdict being read as the next item's — the pool reuses this task
            # for every claim it makes.
            verdict_token = current_task_verdict.set(False)
            # #4035: how old this row was when this claim took it, bound for the
            # record the job writes three frames away. A held pool leaves a row
            # `queued` for hours — task #38's row was claimed 24 h 22 m after it was
            # enqueued, past its own daily period — and the run that replayed that
            # dead cycle looked identical to a same-cycle one. The pool never acts on
            # the number: the row is dispatched either way, and dropping or
            # re-stamping a late row is exactly what `queue.py` explains must not
            # happen at claim.
            age_bound = _bind_queue_age(item)
            try:
                result = await asyncio.wait_for(source.execute(item), timeout=max_duration)
                duration = time.monotonic() - started_perf
                completed_at = datetime.now(timezone.utc).isoformat()
                # A handler may report a task-level failure in-band rather than
                # raising. Raising would send the item back through the queue's
                # retry path, and for autonomy tasks that means re-running a
                # whole timed-out run up to max_attempts times before the
                # scheduler's own cooldown is ever consulted.
                norm = normalize_result(item, result)
                # `queue_age_meta` (#4035) puts how long the row waited on the run
                # row, where the watchdog and the chain's report read it; the spread
                # sits after the source's own meta because the pool measured the
                # number and a source could only ever guess it. It spreads to nothing
                # when the age is not knowable, so absence stays absence.
                norm["meta"] = {**norm["meta"],
                                "session_ids": list(current_run_sessions.get() or []),
                                "scratchpad": _scratchpad_meta(),
                                **queue_age_meta(item)}
                # #4103, and it goes LAST for the same reason `queue_age_meta` does:
                # the pool is the side that enforced the cap, so what it enforced
                # outranks what a source believed. A source that already named the
                # fallback keeps the same token either way — both read the same
                # `source_max_duration_seconds` — so this never contradicts it.
                if cap_fallback:
                    norm["meta"][CAP_FALLBACK_META_KEY] = cap_fallback
                # After the merge, and it is the order that carries clause 5:
                # `norm["meta"]` may already hold a `num_turns` the source
                # reported for itself, and that one stays.
                _bind_step_count(norm["meta"])
                run_status = norm["status"]
                # #525 — verify the run's claims at the moment its record is
                # written, and only for a source that emitted any (`claims`
                # present is the pilot's scope switch). Off the event loop,
                # because a check reads files. The verifier is stdlib-only by
                # design: an LLM grading a model's own claims would be the
                # narration this replaces, one layer up.
                bundle = None
                if norm["claims"] is not None:
                    bundle = await asyncio.to_thread(verify_bundle, norm["claims"])
                    await asyncio.to_thread(
                        self._carry_gaps, item, norm["task_id"], bundle)
                await asyncio.to_thread(
                    partial(
                        self.queue.record_run,
                        run_id=run_id,
                        queue_id=item.id,
                        source=item.source,
                        # #3526: the CLAIMED ITEM's own kind, not the source's.
                        # The pool is the only writer of `runs` holding a
                        # `QueueItem`, so this is where `runs.kind` gets its value,
                        # and where a source that runs two functions —
                        # `youtube-digest` its videos and its `paper` children —
                        # stops reporting both as one health row.
                        kind=item.kind,
                        status=run_status,
                        started_at=started_at_iso,
                        completed_at=completed_at,
                        duration_seconds=duration,
                        summary=norm["summary"],
                        artifact_path=norm["artifact_path"],
                        response_json=norm["response"],
                        task_id=norm["task_id"],
                        meta_json=json.dumps(norm["meta"], default=str),
                        claims_json=(json.dumps(bundle, default=str)
                                     if bundle is not None else ""),
                    )
                )
                # The run is recorded either way; the deferral only decides when
                # the ROW may be offered again (#1714). Resolved here at the
                # release rather than stamped by the source, because a source
                # that computes its own timestamp is a source whose clock skew
                # silently becomes a row deferred for a year or for nothing.
                defer_to = None
                if norm["defer_seconds"] is not None:
                    defer_to = (datetime.now(timezone.utc)
                                + timedelta(seconds=norm["defer_seconds"])).isoformat()
                    logger.info("[%s] deferring %s/%s row %s by %.0fs", worker_id,
                                item.source, item.kind, item.id, norm["defer_seconds"])
                await asyncio.to_thread(
                    partial(self.queue.mark_completed, item.id, not_before=defer_to))
                # #2510: the cost-outlier trigger, fired on the run that just
                # finished. AFTER the record and the completion, because what it
                # judges is a finished run and it must not be able to delay one;
                # off the event loop, because deciding costs two store reads. The
                # whole call is wrapped: a trigger that can fail a job is worse
                # than no trigger, and this one is allowed to be wrong out loud.
                try:
                    await asyncio.to_thread(
                        partial(
                            cost_outlier.arm_after_run, self.queue,
                            run={"run_id": run_id, "source": item.source,
                                 "status": run_status,
                                 "completed_at": completed_at,
                                 "meta_json": json.dumps(norm["meta"],
                                                         default=str)},
                            cfg=cost_outlier.load_config()))
                except Exception:
                    logger.exception("[%s] cost-outlier trigger raised for %s/%s",
                                     worker_id, item.source, item.kind)
                logger.log(
                    logging.WARNING if run_status == "failed" else logging.INFO,
                    "[%s] %s %s/%s in %.1fs%s", worker_id,
                    {"failed": "FAILED", "skipped": "skipped"}.get(run_status, "completed"),
                    item.source, item.kind, duration,
                    f" — {norm['summary'][:120]}" if norm["summary"] else "")
                if bundle is not None:
                    unverified = (bundle["counts"]["refuted"]
                                  + bundle["counts"]["insufficient"])
                    if unverified:
                        logger.warning(
                            "[%s] %s/%s task %s: %d of %d evidence claims did NOT "
                            "verify against disk — %s; gap carried to the next run",
                            worker_id, item.source, item.kind, norm["task_id"],
                            unverified, bundle["counts"]["total"],
                            bundle["gap"][0][:160])
            except asyncio.TimeoutError:
                duration = time.monotonic() - started_perf
                completed_at = datetime.now(timezone.utc).isoformat()
                error_msg = f"TimeoutError: exceeded max_duration_seconds={max_duration}"
                await asyncio.to_thread(
                    partial(
                        self.queue.record_run,
                        run_id=run_id,
                        queue_id=item.id,
                        source=item.source,
                        # #3526, and the arm that matters most for it: a run that
                        # died is the run an alarm fires on, so a killed `paper`
                        # attempt has to land in the paper tally. Dropping the key
                        # here would leave the failures — the population the
                        # per-kind rate exists to separate — unkinded.
                        kind=item.kind,
                        status="failed",
                        started_at=started_at_iso,
                        completed_at=completed_at,
                        duration_seconds=duration,
                        # No `[:500]` here: `record_run` → `_insert_run` shortens
                        # it on a word boundary with the marker, and a blind cut
                        # at this call site would hand that insert an
                        # already-truncated string it cannot tell from a whole
                        # one. An exception message can run past 500 characters
                        # (a chained `repr`, a long path), and this is the run
                        # record a person reads after a timeout.
                        summary=error_msg,
                        task_id=_task_id_of(item),
                        # A timed-out run is the one most worth reading, so
                        # its transcript is named here too — not only on the
                        # success path.
                        # #2087: the same key as a successful run, on the arm
                        # that has no handler return to read it from. A run
                        # killed at its cap is the population #583 and #1554
                        # both want a denominator for — a turn that finished
                        # before the kill already reported its count, and the
                        # one in flight when the cap fired did not, so the sum
                        # is exactly "the steps it got through". Omitted, not
                        # zeroed, if it never finished a turn: a killed run that
                        # never got a count must not read as one that took no
                        # steps.
                        meta_json=json.dumps(_bind_step_count({
                            "pool_timeout": True,
                            "max_duration_seconds": max_duration,
                            # #4103, and this is the arm that matters for it: the
                            # row a person reads after a kill. `max_duration_seconds`
                            # alone cannot say whether that cap came from config or
                            # from the pool's fallback — the difference between "this
                            # task wants a longer budget" and "the fleet lost its cap
                            # and every source is being cut at 900". Absent, as ever,
                            # when the number came from config.
                            **({CAP_FALLBACK_META_KEY: cap_fallback}
                               if cap_fallback else {}),
                            "session_ids": list(current_run_sessions.get() or []),
                            # A run killed at its cap is the population #1554 is
                            # about: how much it had externalised by the moment it
                            # died is the comparison the item's whole hypothesis
                            # rests on, and this branch is where that run's row is
                            # written.
                            "scratchpad": _scratchpad_meta(),
                            # #4035. A stale row that then overran is the pair a
                            # reader has to tell apart from a same-cycle run that
                            # hung, and `pool_timeout` alone cannot: both say the run
                            # died at the cap. The age is the only other number on
                            # the row that separates them.
                            **queue_age_meta(item)})),
                    )
                )
                new_state = await asyncio.to_thread(
                    self.queue.mark_failed, item.id, error_msg, self.max_attempts)
                logger.error("[%s] timed out %s/%s after %.1fs → %s",
                             worker_id, item.source, item.kind, duration, new_state)
            except Exception as e:
                duration = time.monotonic() - started_perf
                completed_at = datetime.now(timezone.utc).isoformat()
                error_msg = f"{type(e).__name__}: {e}"
                # Everything this death is allowed to leave behind, on the row.
                # Before #2037 this arm recorded the exception and nothing else,
                # so a run that died before its task file saw anything spent no
                # retry budget, moved no due-gate, and alerted no one — 41 runs of
                # task #74 in 27 minutes, `failure_count: 0` throughout.
                death = await _death_meta(item, source, e, run_id=run_id,
                                          started_at=started_at_iso)
                # The infra refund (#5096), decided BEFORE the run row is written so the
                # flag can ride on it: `failure_kind` is in `death`, and the hold state
                # is the one that gated this very claim. Both must hold — see
                # `_infra_refund_decided`.
                refunded = await self._infra_refund_decided(item, death)
                await asyncio.to_thread(
                    partial(
                        self.queue.record_run,
                        run_id=run_id,
                        queue_id=item.id,
                        source=item.source,
                        # #3526, and the arm that matters most for it: a run that
                        # died is the run an alarm fires on, so a killed `paper`
                        # attempt has to land in the paper tally. Dropping the key
                        # here would leave the failures — the population the
                        # per-kind rate exists to separate — unkinded.
                        kind=item.kind,
                        status="failed",
                        started_at=started_at_iso,
                        completed_at=completed_at,
                        duration_seconds=duration,
                        # No `[:500]` here: `record_run` → `_insert_run` shortens
                        # it on a word boundary with the marker, and a blind cut
                        # at this call site would hand that insert an
                        # already-truncated string it cannot tell from a whole
                        # one. An exception message can run past 500 characters
                        # (a chained `repr`, a long path), and this is the run
                        # record a person reads after a timeout.
                        summary=error_msg,
                        task_id=_task_id_of(item),
                        # #2087, and wrapped around the whole dict rather than
                        # the pieces: `death` is spread last so a source's own
                        # death metadata still wins, and the step count goes on
                        # whatever survives that. The exception arm is where a
                        # turn that died mid-flight leaves no return value
                        # behind, so the collected count is the only record of
                        # how far the run got.
                        meta_json=json.dumps(_bind_step_count({
                            # `attempt_charged` rides on EVERY death from this arm, both
                            # ways (#5096 clause 4): the refund count is a read over this
                            # key (`WorkQueue.uncharged_requeues`), and a key written only
                            # on the refund could not be counted on to be ABSENT for the
                            # charge. It is a bool, so the `if v is not None` filter on
                            # this dict passes it — a False here is the record, not a gap.
                            "attempt_charged": (not refunded),
                            "exception": type(e).__name__,
                            "session_ids": list(current_run_sessions.get() or []),
                            "scratchpad": _scratchpad_meta(),
                            # `failure_kind` and, when a budget moved,
                            # `task_budget_charged`. The NULL this replaces is the
                            # artifact the item is about: a week of a task dying
                            # every minute was a NULL in `meta_json` that no
                            # reader grouped on.
                            #
                            # #4035's age goes BEFORE `death`, unlike the other two
                            # arms: `death` is deliberately last here, so a source
                            # that names its own failure metadata keeps it, and the
                            # age rides in underneath that. Task #42's death in this
                            # item's incident was exactly a `StreamStalledError` at
                            # 1260.4 s on a row 12 h stale — the two numbers together
                            # are what make that run readable.
                            **queue_age_meta(item),
                            **death})),
                    )
                )
                # The refund, when it was granted, is the whole point of the call:
                # `charge_attempt=False` puts the count back where the claim found it
                # (#5096). `partial` because `mark_failed`'s positional order is
                # (item, error, max_attempts) and only the keyword is new.
                new_state = await asyncio.to_thread(
                    partial(self.queue.mark_failed, charge_attempt=not refunded),
                    item.id, error_msg, self.max_attempts)
                logger.error("[%s] failed %s/%s: %s → %s%s",
                             worker_id, item.source, item.kind, error_msg, new_state,
                             "" if not refunded else
                             " (attempt refunded: infra death during a primary hold)")
            finally:
                current_scope.reset(scope_token)
                current_effect_scope.reset(effect_token)
                current_run_sessions.reset(sessions_token)
                current_run_turns.reset(turns_token)
                current_task_verdict.reset(verdict_token)
                # The pool reuses this task for every claim it makes, so an age left
                # bound would be read as the NEXT item's — and a retry of a stale row
                # would then publish the previous row's wait.
                _unbind_queue_age(age_bound)
                self._in_flight.pop(item.id, None)
                await self._repoll_on_complete(source)

    async def _repoll_on_complete(self, source) -> None:
        """Make a source due at the next scheduler pass once its run ends.

        Nothing woke a source when its own job finished: the next look was
        whenever its watermark said, up to `interval_seconds` later. For
        autocode that is the gap between one round ending and the next being
        queued — a `skipped` run that took milliseconds, or a round shorter
        than the interval, left a free loop idle for most of 15 minutes. A
        source opts in with `REPOLL_ON_COMPLETE = True`; the watermark is
        back-dated to the epoch, so the scheduler (a 60 s pass) asks it again.
        Failing to write it costs the early look, never the run's record.
        """
        if not getattr(source, "REPOLL_ON_COMPLETE", False):
            return
        name = getattr(source, "NAME", None)
        if not name:
            return
        try:
            await asyncio.to_thread(self.queue.wm_set, name, "last_enqueue_check",
                                    datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat())
        except Exception as e:  # noqa: BLE001
            logger.warning("could not re-arm %s after its run: %s", name, e)


# ── Module-level singleton ────────────────────────────────────────────────

_pool_instance: Optional[WorkerPool] = None


def get_pool() -> Optional[WorkerPool]:
    return _pool_instance


def current_held_source_names() -> list[str]:
    """The sources the running pool's gates hold back now; empty if no pool.

    The one way a reader outside the pool asks the question #3713 is about. It
    returns `[]` — nothing held, every waiting row counts as starvation — when no
    pool exists in this process or the read raises, and that is the side it fails
    toward on purpose: a health payload that over-reports starvation gets argued
    with, while one that under-reports is how #1526's four-day outage stayed
    invisible. The aggregator process has no pool at all, so `[]` is also simply
    the right answer there.
    """
    pool = get_pool()
    if pool is None:
        return []
    try:
        return pool.held_source_names()
    except Exception:  # noqa: BLE001 — an unreadable gate is not "nothing is held"
        logger.exception("hold attribution: held_source_names failed; "
                         "reporting every waiting row as unheld")
        return []


async def start_pool(queue: WorkQueue, slots: int, max_attempts: int = 3) -> WorkerPool:
    """Create the singleton pool (if missing) and start it."""
    global _pool_instance
    if _pool_instance is None:
        _pool_instance = WorkerPool(queue, slots=slots, max_attempts=max_attempts)
    await _pool_instance.start()
    return _pool_instance


def _probe_landing() -> bool:
    """Whether a landing or a land-train flush is running. Fails open: an
    unreadable state dir is not a landing. Blocking — it reads the automod
    state dir — so the claim path calls it on a thread
    (`WorkerPool._refresh_landing_probe`)."""
    try:
        from scripts.automod import state as S
        # A land-train flush is the restart a landing used to be: what
        # was held for it stays held until it is done.
        return bool(S.rounds_landing()) or bool(S.flush_in_progress())
    except Exception:  # noqa: BLE001
        return False


async def _refresh_landing_probe(pool: "WorkerPool") -> None:
    """Refresh `pool._landing_probe` on a thread when it has aged out, so the
    claim path's `_landing_in_flight` reads a cached answer.

    The probe walks every round directory (2,477 on 2026-11-05). That is
    ~30 ms of CPU, but on the event loop it competes for the GIL with the
    dashboard's scan threads, and py-spy put the loop inside it in 33 of 40
    samples of a backend whose `/health` took up to 13 s. One probe at a time:
    a claim racing a running one reads the last answer.
    """
    checked, _ = getattr(pool, "_landing_probe", (0.0, False))
    if time.monotonic() - checked < _LANDING_PROBE_SECONDS:
        return
    if getattr(pool, "_landing_probe_running", False):
        return
    pool._landing_probe_running = True
    try:
        value = await asyncio.to_thread(_probe_landing)
        pool._landing_probe = (time.monotonic(), value)
    finally:
        pool._landing_probe_running = False



# ── Engine reservations (2026-12-24) ─────────────────────────────────────────
#
# At the foot so no line above moves. A source that measures the engine takes the
# pool's claims for itself for a bounded time: while a reservation is live, every
# OTHER source is held from claiming (the round-hold exempt list still claims, so an
# Alan-facing source never waits on an instrument). In-flight jobs drain on their
# own; nothing is cancelled. In memory by design: a backend restart kills the
# reserving job too, and a reservation that outlived its job would be a hold with no
# holder. Every reservation has a deadline (at most ENGINE_RESERVATION_MAX_SECONDS)
# and the reserving source releases it on every exit path.
#
# Why (architecture/automod.md §12.5, 2026-12-24): the nightly fitness run waited
# for a quiet pool that rarely came — `tool_choice`, `stale_fact` and
# `memory_history` were skipped 23 of 29 nights, `injection_canary` 21, `errand` 12
# of 15 — so the instrument that is meant to decide "deployed only on a measured
# gain" had six readings a month.

ENGINE_RESERVATION_MAX_SECONDS = 2 * 3600
_engine_reservations: dict[str, float] = {}


def reserve_engine(holder: str, seconds: float) -> float:
    """Hold every other source's claims for `seconds` (clamped). Returns the
    monotonic deadline. Re-reserving moves the deadline."""
    span = max(1.0, min(float(seconds), float(ENGINE_RESERVATION_MAX_SECONDS)))
    until = time.monotonic() + span
    _engine_reservations[str(holder)] = until
    logger.info("Engine reserved by %s for %.0fs: other sources hold their claims", holder, span)
    return until


def release_engine(holder: str) -> bool:
    """Lift `holder`'s reservation; True when one was lifted."""
    lifted = _engine_reservations.pop(str(holder), None) is not None
    if lifted:
        logger.info("Engine reservation by %s released", holder)
    return lifted


def engine_reservations() -> dict[str, float]:
    """Live reservations as `{holder: seconds left}`; expired ones are dropped."""
    now = time.monotonic()
    for holder, until in list(_engine_reservations.items()):
        if until <= now:
            _engine_reservations.pop(holder, None)
            logger.warning("Engine reservation by %s lapsed at its deadline", holder)
    return {h: round(u - now, 1) for h, u in _engine_reservations.items()}


def engine_reservation_held(registry: dict[str, Any]) -> list[str]:
    """The sources a live reservation holds: all but the holders and the round
    hold's exempt list."""
    live = engine_reservations()
    if not live:
        return []
    try:
        exempt = set(round_hold_config().get("exempt", DEFAULT_ROUND_HOLD_EXEMPT))
    except Exception:  # noqa: BLE001
        exempt = set(DEFAULT_ROUND_HOLD_EXEMPT)
    return sorted(name for name in registry if name not in live and name not in exempt)
