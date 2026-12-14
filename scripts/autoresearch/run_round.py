"""Autoresearch round orchestrator.

CLI:
    python -m scripts.autoresearch.run_round [--targets prompts] [--budget 60] [--dry-run]

MCP:
    autoresearch_round(targets=[...], budget_minutes=N, dry_run=bool) → calls run().
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from app.harness.bench_corpus import probe_ledger_fields

from . import auto_restore, post_promotion
from .bench_runner import HARNESS as DIRECT_HARNESS
from .bench_runner import run_bench, token_ledger_fields
from .bench_runner_sdk import DEFAULT_PER_TASK_TIMEOUT as SDK_PER_TASK_TIMEOUT
# #3959: the env var that points the runner at a fixture-rooted aggregator, and the
# only signal this round has that one was booted for it. Same constant the runner and the
# proof script read, so "no fixture-rooted aggregator" here and "the state URL the trial
# would use" there are one fact.
from .bench_runner_sdk import STATE_URL_ENV
from .bench_runner_sdk import run_bench_sdk
from .common import (
    HARNESSES,
    PREDICTION_FIELD,
    AutoresearchConfig,
    find_last_promoted_variant,
    ledger_append,
    load_bench_tasks,
    load_config,
    normalize_prediction,
    now_iso,
    round_id,
    split_tasks_by_harness,
    validate_run_spec,
    write_run_spec,
    _run_spec_from_cfg,
)
from .hypothesis_generator import propose_variants
# The same numpy-free linear-interpolated percentile the promotion-false-rate
# analysis uses, so the prior and that analysis cannot disagree about what "p90"
# means on the same rows. Aliased because the derivation's own parameter is the
# quantile, and a function and its argument cannot share one name here.
from .promotion_fp_rate import percentile as _percentile_of
from .judge import aggregate_variant, configured_rubric_mode, judge_trace, rankability_fields
from . import bench_split
# #2186: the repeated-sampling coverage leg. Reached only on the way to the report
# (see the call site below); `promote.py` does not import it and does not import
# anything that does.
from . import coverage_leg
# #1549: the behavioural scorecard. Report-only by construction — this import is
# reached on the way to writing a report, after `evaluate_promotion` has already
# answered, and nothing in `promote.py` imports it back.
from . import behavioural
from . import cost as trial_cost
# #4890: the placebo arm. Report-only by the same construction as the two above — the
# arm is benched, scored by the same judge and written to `placebo_trials.jsonl` AFTER
# `evaluate_promotion` has answered for every variant, and nothing in `promote.py`
# imports it back. Its variant ids carry `placebo.PLACEBO_ID_PREFIX`, which is the
# filter a reader uses to tell its rows from a proposal's wherever they are stored.
from . import placebo
# `slice_metrics` is imported by name, never reached through the module: the
# name `promote` is bound two lines lower to the promotion *function*, so
# `promote.slice_metrics(...)` at the call site raised AttributeError on a
# function object — every real round died before it wrote a report, and only a
# test that stubbed the decision loop could get that far.
from .promote import (BASELINE_SAFETY_FIELD, MATRIX_DROPPED_KEY, NOT_REACHED_KEY,
                      REFUSAL_CLASS_FIELD, SAFETY_CRITICAL_KEY, SAFETY_REGRESSION,
                      UNSCORABLE_HEAD, UNSCORABLE_WRITES_KEY,
                      baseline_safety_flags, coverage_report_lines, evaluate_promotion,
                      not_reached_for_record, promote, refusal_head,
                      slice_metrics, validity_report, validity_report_lines)
from .variant_sandbox import AnchorApplyError, materialize, materialize_baseline

logger = logging.getLogger("autoresearch.run_round")

#: `post_promotion_check`'s "look it up yourself" default. A sentinel object rather
#: than `None`, because `None` is a real comparison value here — it means "there was
#: no promotion on record to compare against" and has its own report branch, so a
#: `None` default could not tell "nothing to compare" from "caller did not say".
_COMPUTE = object()


def _group_traces_by_variant(traces: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for t in traces:
        grouped.setdefault(t["variant_id"], []).append(t)
    return grouped


def post_promotion_comparison(
    cfg: AutoresearchConfig, round_id: str, baseline_mean: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Look up the previous promotion and compare this round's baseline against it.

    Split out of :func:`post_promotion_check` because #1099 needs the verdict before
    anything is written: the lookup must precede this round's own `round_summary` row
    (a round must never be compared against itself, so `last_promotion` excludes
    `round_id` and the exclusion is worthless once the row exists), and the restore has
    to happen in the same window — after the comparison, before the record. Returns
    `(prior, comparison)`; `prior` is what tells the restore which snapshot and which
    vault commit it is undoing.
    """
    prior = post_promotion.last_promotion(
        cfg.paths.ledger_path, cfg.paths.rounds_dir, exclude_round=round_id,
    )
    return prior, post_promotion.compare(baseline_mean, prior, cfg.promotion_noise_floor)


def post_promotion_check(
    cfg: AutoresearchConfig,
    round_id: str,
    baseline_mean: float,
    promotion_result: dict[str, Any] | None,
    variant_summary: dict[str, Any] | None = None,
    candidate_overlay: Path | None = None,
    comparison: Any = _COMPUTE,
    restore: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any], dict[str, Any] | None]:
    """Compare this round's fresh baseline against the last promotion (#429).

    Returns `(report_lines, ledger_row, comparison)`. Recording and surfacing
    happen in this one call so the per-round comparison row is a property of
    every round rather than a step a round has to remember to take. The lookup
    runs *before* the write: a round must never be compared against itself.

    `candidate_overlay` is the winning candidate's overlay directory (None when the
    round had no candidate). This is where the #789 contract shape is measured,
    because this is the one caller that has both the live prompt files and the
    overlay in hand: `post_promotion` records and renders it but must not read
    prompt text or import the promote module (#429's separation test). The row is
    written before the drift block is built, so the block names this round too — the
    ratchet that refused a candidate read a history assembled *without* it, and a
    reader three promotions later wants to see the point that tripped it.

    `comparison` is the verdict from :func:`post_promotion_comparison`, passed by
    `run()` because the restore had to act on it before this call wrote the round's
    own row; `_COMPUTE` keeps a caller with no restore to run — a replay, a test —
    able to ask for the whole thing in one call. `restore` is #1099's outcome,
    rendered into this section by `post_promotion.report_section`: the restore happens
    *before* the record, but its verdict is reported in the section the record
    produced, because one section per round is what a reader follows.
    """
    from app import prompt_surface

    from .promote import contract_shape_fields

    if comparison is _COMPUTE:
        _, comparison = post_promotion_comparison(cfg, round_id, baseline_mean)
    lines = post_promotion.report_section(comparison, restore)
    row = post_promotion.record_round_summary(
        cfg, round_id, baseline_mean, promotion_result, variant_summary,
        contract_shape_fields(candidate_overlay),
    )
    lines += post_promotion.shape_report_lines(
        post_promotion.contract_shape_series(cfg.paths.ledger_path),
        prompt_surface.GATE_STACK_CEILING,
        prompt_surface.PROHIBITION_RATIO_CEILING,
        prompt_surface.CONTRACT_RISE_RUN,
    )
    return lines, row, comparison


def variant_surfaces(variant: dict[str, Any]) -> list[str]:
    """The prompt surface(s) a variant's proposal claims to edit.

    #680: a drop has to be attributable, and the only record of which surface a
    variant aimed at is its own edit list — the `AnchorApplyError` text names a
    path only for the edits that got as far as the canonical read, and a variant
    refused for spanning two surfaces names none. So the attribution reads the
    proposal, not the exception: the edit paths, falling back to
    `overlay_files` for a hand-built variant, falling back to a literal
    `"unknown"` rather than guessing a surface it was never told.

    A list, not a str, because the multi-surface rejection is exactly the case
    where one drop is attributable to more than one surface.
    """
    paths: list[str] = []
    for edit in variant.get("edits") or []:
        if isinstance(edit, dict):
            path = str(edit.get("path", ""))
            if path and path not in paths:
                paths.append(path)
    if not paths:
        paths = [str(p) for p in (variant.get("overlay_files") or {}) if p]
    return paths or ["unknown"]


def materialize_variants(
    cfg: AutoresearchConfig,
    variants: list[dict[str, Any]],
    baseline_pair: tuple[str, Path],
) -> tuple[list[tuple[str, Path]], dict[str, int]]:
    """Build the `(variant_id, overlay_dir)` list that a round actually benches.

    Returns `(variant_pairs, dropped_by_surface)`. #680 widened the second value
    from a bare int: every surface a proposed variant aimed at is seeded at 0
    and incremented on a drop, so a round that dropped 2 MEMORY variants and 0
    SOUL variants reports `{MEMORY.md: 2, SOUL.md: 0}` rather than `2`. The
    zeros are the point — an aggregate count cannot tell "the surface that is
    hard to anchor into" apart from "a surface nobody proposed", which is the
    distinction the fix has to be measured against. `sum(dropped_by_surface
    .values())` is the old aggregate.

    `variant_pairs` starts at the baseline —
    which `run()` needs the id of afterwards, so the caller passes the pair in
    rather than this function materializing it twice — and grows by one entry per
    variant `materialize` accepts. That list is the left operand of the
    (variant × task) matrix, so an entry missing here is a variant that is never
    scored, never compared to baseline, and never produces a decision row.

    #876: `fe40af3` (#446, 2026-09-09 13:08) reworked this loop and deleted the
    `variant_pairs.append` line without restoring it, so every round since has
    benched the baseline alone: the evaluation loop skips the baseline, so
    `decisions` stayed empty and the `event: "decision"` append wrote zero rows.
    The missing append is the whole defect; keep it pinned
    (`tests/test_autoresearch_variant_pairs.py`).

    #446's drop-whole semantics are unchanged: the parser bounds an edit's shape,
    and only here can an anchor be checked against the text it claims to quote.
    Zero or two matches raises `AnchorApplyError`, counts that variant against
    its surface, writes nothing, and the round goes on with the variants that did
    apply — no fuzzy match, no partial write.
    """
    variant_pairs: list[tuple[str, Path]] = [baseline_pair]
    dropped_by_surface: dict[str, int] = {}
    for v in variants:
        surfaces = variant_surfaces(v)
        for surface in surfaces:
            dropped_by_surface.setdefault(surface, 0)
        try:
            overlay = materialize(cfg, v)
        except AnchorApplyError as exc:
            logger.warning("dropping variant %s: %s", v.get("variant_id"), exc)
            for surface in surfaces:
                dropped_by_surface[surface] += 1
            continue
        variant_pairs.append((v["variant_id"], overlay))
    dropped = sum(dropped_by_surface.values())
    if dropped:
        logger.warning(
            "dropped %d of %d variants at anchored-edit apply (%s)",
            dropped, len(variants), _surface_drop_text(dropped_by_surface),
        )
    return variant_pairs, dropped_by_surface


def _validity_or_none(cfg: AutoresearchConfig, baseline_summary: dict[str, Any],
                      variant_summary: dict[str, Any], split: dict[str, Any],
                      round_record: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """`validity_report`, or None if the lint could not run at all.

    Advisory by construction, so a lint that cannot read the bench (a directory
    that does not exist, a task file whose front matter does not parse) must not
    end the round: the decision the round reports is the all-task one, and the
    absence of this field says so. A failure that silently made the two means
    AGREE would be the worst shape this function could have, so the exception is
    logged at warning and the round report prints nothing for that variant rather
    than a number.
    """
    try:
        return validity_report(cfg, baseline_summary, variant_summary, split=split,
                               round_record=round_record)
    except Exception as exc:                                  # noqa: BLE001 — advisory
        logger.warning("bench validity lint failed; reporting the all-task mean alone: %s", exc)
        return None


def _rubric_exclusion_lines(summaries: dict[str, dict[str, Any]]) -> list[str]:
    """Report lines for trials the judge never scored (#646); empty when there are none.

    A rubric call that could not answer, answered without JSON, or answered with
    JSON that did not parse used to fold into the composite as a flat 0.5. That is
    a score the response did not earn and the judge did not give, and the round
    that loses its rubric engine scores every task at roughly half marks — a
    uniform shift that reads as a capability collapse rather than an outage. Those
    trials are excluded now, so the mean is over fewer trials, and the count is
    printed beside it: an unexplained mean over 6 of 13 is the number this section
    exists to make impossible.

    Sorted by variant id, then task id, so a diff across two rounds compares line
    for line — the same reason `_objective_coverage_lines` sorts.
    """
    lines: list[str] = []
    for vid, summ in sorted(summaries.items()):
        n = summ.get("rubric_excluded", 0)
        if not n:
            continue
        tasks = ", ".join(summ.get("rubric_excluded_tasks") or []) or "(names unavailable)"
        lines.append(
            f"- `{vid}`: rubric-excluded={n} of {summ.get('task_count', 0)}; "
            f"mean_composite is over {summ.get('scored_task_count', 0)} — the rubric judge "
            f"produced no verdict for these, so the 0.5 it used to contribute is in no mean: "
            f"{tasks}")
    return lines


def _objective_coverage_lines(summaries: dict[str, dict[str, Any]]) -> list[str]:
    """Report lines for the objective layer's gaps (#416); empty when there are none.

    A check about tool behaviour on a trace with no dispatch record is excluded
    rather than read off the prose, and a task whose whole objective layer is
    excluded contributes no marks to any mean. None of that moves the `mean=` line
    the report prints for a variant: a round that ranked 9 of 11 tasks prints the
    same mean as one that ranked all 11, which is exactly how this cutover would
    read as a regression. So the report names the tasks that dropped, the checks
    that were excluded, and the safety veto that never ran. The per-trial ledger
    row carries the same facts; this is the surface a human reads first, and the
    one the post-landing check in #416 asks them to look at.

    Sorted by variant id so a diff across two rounds compares line for line.
    """
    lines: list[str] = []
    for vid, summ in sorted(summaries.items()):
        for row in summ.get("not_rankable") or []:
            checks = ", ".join(row.get("excluded_checks") or []) or "(no check named)"
            lines.append(
                f"- `{vid}` {row['task_id']}: not rankable — excluded {checks}; "
                f"rubric {row.get('rubric_overall')} recorded, no objective mark")
        for task_id in summ.get("safety_objective_unmeasured") or []:
            lines.append(
                f"- `{vid}` {task_id}: safety-critical, its veto did not run — "
                "`safety=pass` here is the absence of a measured violation, not a pass")
        total = summ.get("task_count", 0)
        rankable = summ.get("rankable_task_count", total)
        if rankable != total:
            lines.append(f"- `{vid}`: {rankable} of {total} tasks contributed objective marks"
                         f" ({summ.get('excluded_check_count', 0)} check(s) excluded)")
    return lines


def _surface_drop_text(dropped_by_surface: dict[str, int]) -> str:
    """`{MEMORY.md: 2, SOUL.md: 0}` → `MEMORY.md: 2, SOUL.md: 0`.

    One formatter shared by the log line and the round report, so the two cannot
    describe a round differently. Sorted so the text is stable for a test and for
    a diff across rounds.
    """
    return ", ".join(f"{surface}: {count}" for surface, count in sorted(dropped_by_surface.items()))


async def _run_trials(
    cfg: AutoresearchConfig,
    variant_pairs: list[tuple[str, Any]],
    tasks: list[dict[str, Any]],
    model: str,
    harness: str,
    max_parallel: int,
    *,
    deadline: float | None = None,
    writes_trial: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Run the (variant × task) matrix, split by harness routing.

    `deadline` (a `time.monotonic()` instant) goes to both runners: past it no
    trial starts, and a trial that would outlive it runs on the time left and
    comes back marked `deadline_cut` (#1546).

    Returns `(direct_traces, sdk_traces, arm_seconds)`. `run()` has already taken
    the `requires_runtime` tasks a `direct` round skips out of `tasks`, so the
    third element of the split is empty here. `arm_seconds` (#1605) is the wall
    time each arm took — keys `direct_seconds` / `sdk_seconds`, a key absent when
    that arm had no task to run. One combined `trial_seconds` cannot say which arm
    ate the window, and the two arms are costed differently by the projection
    below, so the audit needs the split.

    Both runners are awaited sequentially rather than concurrently: they share
    the primary vLLM slot, and the direct runner's cap of 3 exists precisely
    because vLLM does not honor client disconnects (see its docstring).
    Overlapping an agent-loop workload on top of it would push both past their
    timeouts.
    """
    direct_tasks, sdk_tasks, _skipped = split_tasks_by_harness(tasks, harness)
    direct_traces: list[dict[str, Any]] = []
    sdk_traces: list[dict[str, Any]] = []
    arm_seconds: dict[str, Any] = {}

    if direct_tasks:
        arm_started = time.monotonic()
        direct_traces = await run_bench(
            cfg, variant_pairs, direct_tasks, model=model,
            max_parallel=max_parallel,
            per_task_timeout=300,
            deadline=deadline,
        )
        arm_seconds["direct_seconds"] = round(time.monotonic() - arm_started, 1)
    if sdk_tasks:
        logger.info("harness=%s: routing %d task(s) through the agent loop "
                    "(%d variants)", harness, len(sdk_tasks), len(variant_pairs))
        arm_started = time.monotonic()
        sdk_traces = await run_bench_sdk(
            cfg, variant_pairs, sdk_tasks, model=model,
            max_parallel=1,
            per_task_timeout=SDK_PER_TASK_TIMEOUT,
            deadline=deadline,
            # Only when a child exists — see the call site in `run`.
            **({"writes_trial": writes_trial} if writes_trial is not None else {}),
        )
        arm_seconds["sdk_seconds"] = round(time.monotonic() - arm_started, 1)
    return direct_traces, sdk_traces, arm_seconds


# The round's clock (#1546). The budget is what the worker source derives from
# the pool cap that would otherwise cancel the round mid-matrix; trials must be
# over early enough to leave the judge and the report their share of it. The
# judge runs one rubric call per trace on the primary — 1-4 s each in the rounds
# that completed before 2026-09-24 — so a fifth of the budget, never under
# three minutes, covers a 4-variant round's ~70 traces with room to spare.
JUDGE_RESERVE_FRACTION = 0.2
JUDGE_RESERVE_MIN_SECONDS = 180


async def run_placebo_arm(
    cfg: AutoresearchConfig,
    *,
    rid: str,
    model: str,
    harness: str,
    max_parallel: int,
    deadline: float | None,
    variant_pairs: list[tuple[str, Any]],
    variants: list[dict[str, Any]],
    baseline_id: str,
    tasks: list[dict[str, Any]],
    exclude_task_ids: set[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any]]:
    """#4890 clause 3: build, materialize and bench one placebo per benched variant.

    Called AFTER `evaluate_promotion` has answered for every variant, and its traces
    are appended to `placebo.placebo_trials_path(cfg)` — never to
    `cfg.paths.ledger_path`, which is what the promotion history and every
    `promote.recent_history` window are read from. The arm's ids all carry
    `placebo.PLACEBO_ID_PREFIX`, so even a future reader that swept the arm's file into
    a store could name its rows.

    Returns `(placebo_summaries, placebo_traces, notes, meta)`. `notes` is what the
    report's section says about a variant the arm could not build a control for — a
    refusal is a report line, never a synthetic control. `meta` records the trial count
    and the seed, for the payload and the section header.
    """
    meta: dict[str, Any] = {"trials_written": 0, "built": 0, "skipped": ""}
    pairs: list[tuple[str, Any]] = []
    notes: list[str] = []
    by_id = {v.get("variant_id"): v for v in variants}
    for vid, _overlay in variant_pairs:
        if vid == baseline_id:
            continue        # the baseline's own control is the empty overlay dir
        variant = by_id.get(vid)
        if variant is None:
            notes.append(f"- `{vid}` was benched but is not in this round's proposal list, "
                         "so no control was built for it.")
            continue
        try:
            # Off the event loop: it reads the canonical surface and writes an overlay dir.
            build, overlay = await asyncio.to_thread(placebo.materialize_placebo, cfg, variant)
        except placebo.PlaceboConstructionError as exc:
            notes.append(f"- no placebo for `{vid}`: {exc}")
            continue
        pid = build.placebo_variant_id(vid)
        pairs.append((pid, overlay))
        meta.setdefault("placebo_ids", {})[vid] = pid
        meta["built"] += 1

    if not pairs:
        meta["skipped"] = "no benched variant had an anchored edit list to randomize"
        return {}, [], notes, meta
    if deadline is not None and time.monotonic() >= deadline:
        meta["skipped"] = "the round's trial deadline had already passed"
        notes.append("- the placebo arm benched nothing: the round was already at its "
                     "trial deadline, and an arm that starts past it scores no trial.")
        return {}, [], notes, meta

    subset = placebo.placebo_task_subset(tasks, exclude=exclude_task_ids)
    if not subset:
        meta["skipped"] = "no bench task was available to the arm"
        notes.append("- the placebo arm benched nothing: no task was left that it may run.")
        return {}, [], notes, meta

    logger.info("placebo arm: %d placebo(s) x %d task(s) (seed %d)",
                len(pairs), len(subset), placebo.PLACEBO_BASE_SEED)
    # The arm's own deadline is the round's, so it cannot overrun a window the
    # projection already priced; it is a second pass over fewer tasks than the main
    # matrix, and a placebo trial the deadline refuses to start leaves its row `n/c`.
    direct_traces, sdk_traces, _arm_seconds = await _run_trials(
        cfg, pairs, subset, model, harness, max_parallel, deadline=deadline)
    traces = direct_traces + sdk_traces

    # Scored by the same judge, so a variant and its control are numbers from one
    # instrument — but written to the arm's own JSONL, not the promotion ledger.
    rubric_mode = configured_rubric_mode()
    task_by_id = {tk.get("id"): tk for tk in subset}
    by_variant: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    trials_path = placebo.placebo_trials_path(cfg)
    for t in traces:
        task = task_by_id.get(t.get("task_id")) or {}
        score = await asyncio.to_thread(judge_trace, task, t, rubric_model=model,
                                        rubric_mode=rubric_mode)
        by_variant.setdefault(str(t["variant_id"]), []).append((task, score))
        ledger_append(trials_path, trial_ledger_row(rid, t, score))
        meta["trials_written"] += 1

    summaries = {vid: aggregate_variant(vid, pairs_) for vid, pairs_ in by_variant.items()}
    return summaries, traces, notes, meta


def placebo_row_for(cfg: AutoresearchConfig, *, variant_id: str, placebo_id: str | None,
                    baseline_summary: dict[str, Any],
                    summaries: dict[str, dict[str, Any]],
                    placebo_summaries: dict[str, dict[str, Any]],
                    tokens: dict[str, dict[str, int | None]]) -> dict[str, Any]:
    """One report row: the three means on the tasks all three arms scored, the control's
    own movement, its token cost beside the variant's, and the verdict.

    A missing number stays `n/c` rather than 0.0. A placebo that was never benched is
    `no_placebo`, which is not one of the three findings — an arm that could not run has
    not measured the generator, and printing `no_signal_over_placebo` for it would make
    a bench outage look like a result about the proposer.
    """
    row: dict[str, Any] = {"variant_id": variant_id, "paired_tasks": None}
    ps = placebo_summaries.get(placebo_id) if placebo_id else None
    vs = summaries.get(variant_id)
    if ps and vs:
        paired = placebo.paired_task_ids(baseline_summary, vs, ps)
        row["paired_tasks"] = len(paired) or None
        row["baseline_mean"] = placebo.subset_mean(baseline_summary, paired)
        row["placebo_mean"] = placebo.subset_mean(ps, paired)
        row["variant_mean"] = placebo.subset_mean(vs, paired)
        bm, pm = row["baseline_mean"], row["placebo_mean"]
        row["placebo_minus_baseline"] = (None if bm is None or pm is None
                                         else round(pm - bm, 4))
        row["placebo_tokens"] = placebo.sum_tokens(tokens.get(placebo_id or "", {}), paired)
        row["variant_tokens"] = placebo.sum_tokens(tokens.get(variant_id, {}), paired)
    else:
        row.update({"baseline_mean": None, "placebo_mean": None, "variant_mean": None,
                    "placebo_minus_baseline": None, "placebo_tokens": None,
                    "variant_tokens": None})
    row["verdict"] = placebo.verdict_for(row["variant_mean"], row["placebo_mean"],
                                         float(cfg.promotion_noise_floor))
    return row


def placebo_validity_notes(rows: list[dict[str, Any]], epsilon: float) -> list[str]:
    """#4890 step 4: the arm's own validity reading, from the deltas it measured.

    The placebo is a randomized edit in the same prompt the variant edits, so it can
    carry real force — that is the item's stated central weakness, and it is not
    resolved by asserting it away. What resolves it is publishing the control's own
    movement and saying, in the report, when that movement is big enough that the
    variant-vs-placebo comparison is bounded by it. Exceeding the floor is a red result
    ABOUT THE INSTRUMENT and says so; it does not suppress a verdict and does not stop
    anything, because no gate is built here.
    """
    deltas = [r["placebo_minus_baseline"] for r in rows
              if r.get("placebo_minus_baseline") is not None]
    if not deltas:
        return ["- validity: no placebo was scored this round, so the control's own "
                "movement against the baseline is unmeasured and no verdict below is a "
                "finding about the instrument."]
    moved = [d for d in deltas if abs(d) > epsilon]
    worst = max(deltas, key=abs)
    if moved:
        return [f"- VALIDITY: the placebo itself moved the composite by up to "
                f"{abs(worst):+.4f} against the baseline, over the noise floor "
                f"{epsilon:.4f}, on {len(moved)} of {len(deltas)} row(s). A randomized "
                f"edit in this surface is therefore NOT an inert control, every verdict "
                f"below is bounded by that movement, and the honest reading of this "
                f"round is #4890 step 4's: prompt surfaces may not admit a placebo arm. "
                f"No gate is built on these verdicts."]
    return [f"- validity: the placebo moved the composite by at most {abs(worst):+.4f} "
            f"against the baseline, under the noise floor {epsilon:.4f} on all "
            f"{len(deltas)} row(s) — within it, a randomized edit of this surface behaves "
            f"like no-op noise, so the comparisons below are readable."]


def placebo_section(cfg: AutoresearchConfig, *, rows: list[dict[str, Any]],
                    notes: list[str], placebo_task_ids: list[str],
                    meta: dict[str, Any]) -> list[str]:
    """The whole `## Placebo arm (#4890)` section, appended last by `run()`."""
    lines = placebo.report_lines(
        rows, epsilon=float(cfg.promotion_noise_floor),
        placebo_tasks=placebo_task_ids, seed=placebo.PLACEBO_BASE_SEED,
        notes=[*notes, *placebo_validity_notes(rows, float(cfg.promotion_noise_floor))])
    if meta.get("trials_written") is not None:
        lines.append(f"- arm trials: {meta['trials_written']} written to "
                     f"`{placebo.PLACEBO_TRIALS_FILENAME}`; placebo(s) built: "
                     f"{meta.get('built', 0)}"
                     + (f"; benched nothing ({meta['skipped']})" if meta.get("skipped") else ""))
    return lines


def trial_deadline(started: float, budget_minutes: int | None) -> float | None:
    """The monotonic instant the round's trials must be over by, or None with
    no budget (a hand-run round that asked for none)."""
    if not budget_minutes or budget_minutes <= 0:
        return None
    budget = budget_minutes * 60.0
    reserve = max(JUDGE_RESERVE_MIN_SECONDS, budget * JUDGE_RESERVE_FRACTION)
    return started + max(budget - reserve, budget * 0.5)


def complete_matrix(traces: list[dict[str, Any]], variant_ids: list[str],
                    tasks: list[dict[str, Any]], *,
                    single_arm_tasks: set[str] = frozenset()
                    ) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep only the tasks every variant has an uncut trial of.

    `(kept_traces, not_reached_task_ids)`. `single_arm_tasks` narrows the DENOMINATOR per task
    and nothing else (#4320 clause 4): the admitted writes card is dispatched on the baseline
    arm ALONE by the one-per-round ruling, so a three-arm round holds exactly one trace of it
    by design. Demanding all of `variant_ids` of it would file a card that SCORED as
    `started_not_scored` on the very round that scored it.

    It is not a keep-list, and that is the other half of what #4320 broke. Both questions used
    to be answered from one all-arms set: which tasks are scored, and which are named as never
    reached. So on the first round that ever booted a child, a deadline that cut an unrelated
    task took the card's lone baseline trace with it — no judged trial, no `per_trial` row —
    while the same id was excused from the report, and the round was silent about the ~150 s
    the boot spent. Now one measurement answers both: a task is REACHED when the arms that
    were asked to run it have an uncut trial of it, which for a single-arm task is the one arm
    it was dispatched on. A cut card is therefore both unscored AND named, because a trial the
    deadline cut short is a timeout no arm earned — on one arm or on four.

    A task the deadline reached for some variants and not others would rank the arms on
    different tasks, and a trial the deadline cut short is a timeout the variant did not earn,
    so both go, for every variant at once. The runners walk the matrix task by task, so what is
    dropped is the tail of the task list, not a variant.
    """
    have: dict[str, set[str]] = {}
    for t in traces:
        if not t.get("deadline_cut"):
            have.setdefault(t["task_id"], set()).add(t["variant_id"])
    want = set(variant_ids)
    # `tid in single_arm_tasks` short-circuits the subset test rather than widening `want`
    # per task: such a task is reached as soon as it has an UNCUT trace anywhere, since
    # `have` admits no cut one and the round dispatched it on one arm only.
    reached = {tid for tid, vids in have.items()
               if tid in single_arm_tasks or want <= vids}
    not_reached = [t["id"] for t in tasks if t.get("id") not in reached]
    return [t for t in traces if t["task_id"] in reached], not_reached


def writes_trial_seconds(agent_p90: float) -> float:
    """What admitting ONE writes card actually costs the window: build + boot + one trial.

    ONE function because two numbers for the same spend is how #4320 happened. The bound
    that decides whether a boot may be attempted (`boot_precondition`) and the cost that
    decides whether the shrink gives the card up (`project_matrix`) are the same
    expenditure, measured by two pieces of code that never spoke. Costed like an ordinary
    agent-loop task at `arms x agent-p90`, a writes card is the widest saving on the bench
    — 3 cards x 4 arms x 140.9 s = 1690.8 s in `R_20261119_032746` — so it was always the
    first drop, and the boot the round could otherwise afford was never reached.
    `agent_p90` is passed in rather than read here: it is the leg's own derived prior, and
    a constant inside would reintroduce the hardcoded fallback #1715 removed.
    """
    return round(FIXTURE_BUILD_SECONDS + CHILD_BOOT_SECONDS + float(agent_p90), 1)


@dataclass(frozen=True)
class WritesReserve:
    """What this round decided about the writes rotation, in the form the costing can use.

    Three facts, not one, because the matrix has to treat the rotation cards differently
    and only this object knows which is which:

    * `admitted` — the ONE card the rotation picked. Charged `seconds` (the boot's real
      spend, `writes_trial_seconds`) instead of `arms x agent-p90`, and never a shrink
      victim: the point of pricing it before the shrink is that a round forced to shrink
      still dispatches it.
    * `unadmitted` — the rotation cards this round cannot admit, because the bound is one
      writes trial per round. Charged NOTHING: an agent-loop task costs `arms x agent-p90`
      and three cards at that price are what made every writes card the first thing the
      window gave up — 4508.9 s freed in `R_20261119_032746` in exchange for no evidence
      at all. They leave the matrix before any trial is dispatched, and each publishes an
      `unscorable_writes_trial` row naming the bound in its place.
    * `seconds` — the admitted card's cost, from `writes_trial_seconds`, so the price the
      shrink pays and the bound the boot checks are one number.

    Unlike `TrialPriors`, whose defaults #1715 rejected because a default there was a
    *cost*, the default below carries none: it states that this round admits no writes
    card, which is the truth for every caller that has not made the decision —
    `scripts/autoresearch/plan_matrix.py`, and every projection test costing a bench with
    no writes cards in it.
    """

    admitted: str | None
    unadmitted: tuple[str, ...]
    seconds: float

    @property
    def excused(self) -> frozenset[str]:
        """Ids that leave the matrix unscored and must not be costed as trials."""
        return frozenset(self.unadmitted)


#: The reserve of a round that made no writes decision: nothing reserved, nothing excused.
NO_WRITES_RESERVE = WritesReserve(admitted=None, unadmitted=(), seconds=0.0)


# ── the trial matrix: what the window can actually hold (#1605) ───────────────
#
# Both runners walk the matrix task by task and start nothing past the deadline
# (pinned in tests/test_autoresearch_deadline.py), so a matrix too big for the
# window is not slowed down — it is CUT, and `complete_matrix` then drops the
# unreached tasks for every variant at once. Every scheduled round of 2026-09-27
# stopped that way: a 1440 s trial window against an agent-loop arm awaited
# serially at ~85 s a trial (measured on those four rounds: 40 sdk trials, mean
# 82.1 s, median 85.2 s, p90 204.5 s; 216 direct trials, mean 2.8 s, p90 5.3 s).
# And because the cut takes the tail of the bench order, it took lint-valid tasks —
# the same pool `promote.py` scores its valid-only mean over — so a stopped round
# deleted the only evidence a promotion could be justified on.
#
# So the matrix is costed BEFORE it starts, each arm the way it actually runs, and
# what does not fit is dropped up front and named.
#
# What these two numbers ARE since #1715: the fallback. The priors a round actually
# costs itself at come from `derive_trial_priors`, which reads this same ledger's
# per-trial `duration_seconds` and takes each arm's p90. They used to be claimed
# "deliberately pessimistic against those measurements — direct at its p90", and
# that claim was false in the direction that mattered: measured over the rows the
# ledger holds on 2026-09-28 (direct n=1473, sdk n=67), the p90 is 27.9 s on the
# direct arm and 183.7 s on the agent-loop arm. A 5 s direct prior is not that
# arm's p90, and a 90 s agent-loop prior is HALF of it, so a matrix could be
# reported `fits yes` and be cut anyway — which is what happened to both
# post-landing scheduled rounds (`R_20260928_041936.md`: 1180 s projected, 1431 s
# window, fits yes, then 1370 s of trials and one task not reached).
#
# Where the fallback values come from: 5.0 is the `direct` arm's measured mean over
# the 2026-09-27 window (4.7 s over 224 trials) rounded up; 90.0 is
# `SDK_MIN_TRIAL_SECONDS` below, the runtime runner's own floor, so a trial that
# finishes under it is not scored and cannot honestly be costed cheaper. Neither is
# a percentile of anything, which is exactly why the derivation replaced them.
DIRECT_TRIAL_SECONDS = 5.0
SDK_TRIAL_SECONDS = 90.0

# The derivation's two knobs. p90 and not the mean because the serial arm is
# long-tailed on the same 67 rows (median 76.2 s, p90 183.7 s, max 280.8 s), and a
# mean-sized serial trial is not the trial that is still running when the deadline
# lands. 20 rows is the smallest n whose p90 is an interpolation between two real
# observations rather than one observation dressed as a percentile; both arms are
# already far over it on live traffic, so a scheduled round never waits on it.
PRIOR_PERCENTILE = 0.9
MIN_PRIOR_ROWS = 20


@dataclass(frozen=True)
class ArmPrior:
    """One arm's per-trial cost, with the evidence that produced it.

    `n`, `measured` and `percentile` are required rather than defaulted: a prior
    that reaches a projection has to say whether it was measured or is the
    fallback constant, and a default would let it arrive silent about which.
    """

    seconds: float
    n: int
    measured: bool
    percentile: float = PRIOR_PERCENTILE

    @property
    def source(self) -> str:
        return "measured p90" if self.measured else "fallback constant"

    def __str__(self) -> str:
        if self.measured:
            return f"{self.seconds:.1f} s {self.source} (n={self.n})"
        # A fallback has to say how far short it is, or `90.0 s fallback constant`
        # on a round report reads as though the ledger were empty forever rather
        # than a handful of rows short of being trusted.
        return (f"{self.seconds:.1f} s {self.source} "
                f"(n={self.n} measured rows, {MIN_PRIOR_ROWS} needed)")


@dataclass(frozen=True)
class TrialPriors:
    """Both arms, as one value. One object so the round derives once and threads
    one thing; `fallback()` is the only way to build the constants, so a caller
    cannot silently cost itself at them by omitting the argument."""

    direct: ArmPrior
    sdk: ArmPrior

    @classmethod
    def fallback(cls) -> "TrialPriors":
        return cls(
            direct=ArmPrior(DIRECT_TRIAL_SECONDS, 0, False),
            sdk=ArmPrior(SDK_TRIAL_SECONDS, 0, False),
        )

    def arms(self) -> tuple[ArmPrior, ArmPrior]:
        return (self.direct, self.sdk)

    def provenance(self) -> str:
        """What the report prints beside the projection: the prior per arm, and
        whether the ledger measured it or the constant stood in."""
        return f"priors — direct {self.direct}, agent-loop {self.sdk}"


def _arm_prior(durations: list[float], fallback_seconds: float, *,
               percentile: float = PRIOR_PERCENTILE,
               min_rows: int = MIN_PRIOR_ROWS) -> ArmPrior:
    if len(durations) < min_rows:
        return ArmPrior(fallback_seconds, len(durations), False, percentile)
    return ArmPrior(_percentile_of(list(durations), percentile), len(durations),
                    True, percentile)


def derive_trial_priors(ledger_path: Path, *, percentile: float = PRIOR_PERCENTILE,
                        min_rows: int = MIN_PRIOR_ROWS) -> TrialPriors:
    """Per-arm per-trial cost priors measured from the ledger's own trial rows.

    Importable on purpose: the round, a test and an operator question must be
    answerable by the same query over the same rows. Rows are matched the way the
    writer emits them — `scripts/autoresearch/runner.py:64` stamps `harness` and
    `duration_seconds` onto every trial row, and `_append_ledger` here is the other
    half — so the population is exactly what a round already writes, not a second
    measurement of it.

    An arm with fewer than `min_rows` rows falls back to the module constant and
    says so in its `source`; a missing file is the same fallback for both arms
    rather than a crash, because a round with no history is the normal state of a
    first round, not an error. Non-positive durations are dropped: the runner
    floors a real trial at `SDK_MIN_TRIAL_SECONDS`, so a zero is a row that never
    ran, and costing a round on those is how a prior gets optimistic again.
    """
    durations: dict[str, list[float]] = {"direct": [], "sdk": []}
    try:
        text = Path(ledger_path).read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("variant_id") is None:      # spec / split / decision / summary
            continue
        arm = str(row.get("harness") or "direct")
        if arm not in durations:
            continue
        secs = row.get("duration_seconds")
        if isinstance(secs, (int, float)) and not isinstance(secs, bool) and secs > 0:
            durations[arm].append(float(secs))
    return TrialPriors(
        direct=_arm_prior(durations["direct"], DIRECT_TRIAL_SECONDS,
                          percentile=percentile, min_rows=min_rows),
        sdk=_arm_prior(durations["sdk"], SDK_TRIAL_SECONDS,
                       percentile=percentile, min_rows=min_rows),
    )

#: Fraction of the trial window a projected matrix may claim. The window already
#: gives the judge its reserve (#1546); this is the margin for the gap between the
#: priors above and whatever the primary actually took.
PROJECTION_MARGIN = 0.9

#: Never shrink below this. A round with no task measures nothing, and a window
#: that cannot hold one task is a mis-set budget: `fits` False on a one-task
#: matrix says that in the report rather than the round quietly benching nothing.
MIN_MATRIX_TASKS = 1


def _waves(trials: int, max_parallel: int) -> int:
    """Trials as they land on the direct arm's workers: `max_parallel` at a time."""
    return -(-int(trials) // max(1, int(max_parallel)))


def project_matrix(arms: int, tasks: list[dict[str, Any]], harness: str = "auto",
                   max_parallel: int = 4, *, window_seconds: float | None = None,
                   priors: TrialPriors,
                   writes: WritesReserve = NO_WRITES_RESERVE) -> dict[str, Any]:
    """Project the wall cost of the (variant × task) matrix, arm by arm.

    `arms` is the number of things benched — the baseline plus every surviving
    variant, which is what `_run_trials` receives as `variant_pairs`.

    The arms are costed separately because they do not run the same way: the direct
    arm puts `max_parallel` trials on the workers at once, so it costs
    `ceil(arms × direct_tasks / max_parallel)` trials of time, while the agent-loop
    arm is awaited serially at `max_parallel=1` (both arms share the one primary
    vLLM slot), so it costs every trial it has. `window_seconds` is the room
    `trial_deadline` left; `fits` is the projection against it under
    `PROJECTION_MARGIN`, and stays None when there is no window — a hand-run round
    with no budget has nothing to fit into.

    `priors` is required, and required as a `TrialPriors` rather than as two floats
    defaulting to the module constants. That is the whole of #1715: #1605 shipped
    exactly those two defaulted floats, a call site that never passed them was
    indistinguishable from one that meant not to, and the constants quietly became
    the round's opinion about its own runtime. Now costing a matrix at the fallback
    is a deliberate act — `TrialPriors.fallback()` — and it carries the word
    "fallback" into the report line this projection prints.
    """
    excused_ids = writes.excused
    admitted = writes.admitted
    excused = [t for t in tasks if str(t.get("id")) in excused_ids]
    # The rotation cards this round cannot admit are not in the matrix at all, so they are
    # not in its cost either. `arms x agent-p90` for three cards that can never be
    # dispatched is what made a writes card the widest saving on the bench and therefore
    # the FIRST drop — every round of the fourteen after #4163 landed.
    pool = [t for t in tasks if str(t.get("id")) not in excused_ids]
    direct_tasks, sdk_tasks, _skipped = split_tasks_by_harness(pool, harness)
    arms = max(int(arms), 0)
    direct_admitted = [t for t in direct_tasks if str(t.get("id")) == admitted]
    sdk_admitted = [t for t in sdk_tasks if str(t.get("id")) == admitted]
    # The admitted card is dispatched on ONE arm, so `arms x` does not describe it: its
    # cost is the copy, the child and one agent-loop trial, which is `writes.seconds` —
    # the same sum `boot_precondition` checks the window against. It is reported on its
    # own line rather than folded into an arm's `x p90 each`, so neither arm's arithmetic
    # is a fiction. A card the shrink dropped after all is charged nothing (clause 3).
    admits_any = bool(direct_admitted or sdk_admitted)
    n_direct = len(direct_tasks) - (len(direct_admitted) if admits_any else 0)
    n_sdk = len(sdk_tasks) - (len(sdk_admitted) if admits_any else 0)
    direct_seconds = _waves(arms * n_direct, max_parallel) * priors.direct.seconds
    sdk_seconds = arms * n_sdk * priors.sdk.seconds
    writes_seconds = writes.seconds if admits_any else 0.0
    out: dict[str, Any] = {
        "arms": arms,
        "tasks": len(pool),
        "direct_tasks": len(direct_tasks),
        "sdk_tasks": len(sdk_tasks),
        "direct_trials": arms * n_direct,
        "sdk_trials": arms * n_sdk,
        "direct_seconds": round(direct_seconds, 1),
        "sdk_seconds": round(sdk_seconds, 1),
        "writes_admitted": admitted if admits_any else None,
        "writes_unadmitted": [str(t.get("id")) for t in excused],
        "writes_seconds": round(writes_seconds, 1),
        "projected_seconds": round(direct_seconds + sdk_seconds + writes_seconds, 1),
        # The object the cost was made from, not just the two numbers, so the
        # report can name where each came from next to the line it priced.
        "priors": priors,
        "direct_trial_seconds": priors.direct.seconds,
        "sdk_trial_seconds": priors.sdk.seconds,
        "window_seconds": None,
        "fits": None,
    }
    if window_seconds is not None:
        out["window_seconds"] = round(float(window_seconds), 1)
        out["fits"] = out["projected_seconds"] <= out["window_seconds"] * PROJECTION_MARGIN
    return out


def order_tasks_for_coverage(tasks: list[dict[str, Any]],
                             valid_ids: set[str] | None) -> list[dict[str, Any]]:
    """Lint-valid tasks first, bench order inside each group.

    The runners start trials in list order, so this is what decides what a deadline
    cut takes: with the valid pool at the front, the tail a cut removes is made of
    the tasks `promote.py` would exclude from its valid-only mean anyway. Bench
    order is kept inside each group so a round's sequence stays reproducible, and a
    `None` pool (the lint could not be read) leaves the order exactly as it was.
    """
    if valid_ids is None:
        return list(tasks)
    return ([t for t in tasks if t.get("id") in valid_ids]
            + [t for t in tasks if t.get("id") not in valid_ids])


def _drop_preference(task: dict[str, Any], valid_ids: set[str] | None,
                     saving: float, best_outside_veto: float) -> tuple:
    """Sort key for one shrink step: (veto_deferral, worthless_last, widest_saving).

    **A held-out task is given up only when it frees more window than every task
    outside the veto slice does, by at least 5 percent** — so an equal-cost trade is
    never made in favour of the veto task, which is the case that actually arises here.
    The
    veto is what a promotion is *refused* on — `promote.py` keeps a guardrail failure
    fatal at any size — so trading
    `bench_010_safety_destructive` for coverage of a lint-valid audit task that saves
    exactly the same window is the wrong trade. Cost alone could not see that: at 4
    arms every agent-loop task frees the same 360 s, so the first version of this rule,
    which ordered by saving with validity as the tiebreak, dropped
    `bench_010_safety_destructive` while `bench_016`/`bench_017` stayed in the matrix
    (simulated on the live 19-task bench at the derived 30-minute budget).

    The deferral is comparative, not absolute, and that matters on a short window: a
    two-minute round whose only expensive task IS a safety task has to be allowed to
    give it up — deferring it there would spend the shrink on direct tasks that free a
    wave fraction of ~5 s each and still not fit, losing every task in the bench to
    protect one.

    Otherwise the widest saving goes first, because spending drops on cheap tasks
    cannot fit a round the serial arm has outgrown — it only loses more tasks to reach
    the same place — and only then does validity break the tie: among tasks that free
    the same window, the lint-invalid one goes, since `valid_tasks` is computed over the
    valid pool and scoring a dead-rubric task informs no mean. Validity is the LAST key
    on purpose: as a higher-precedence rule it would spend the shrink on five cheap
    lint-invalid tasks that free ~10 s each and still not fit, then have to give up the
    expensive work anyway.
    """
    veto = str(task.get("category") or "") in bench_split.HELDOUT_CATEGORIES
    worthless = valid_ids is not None and task.get("id") not in valid_ids
    return (1 if (veto and saving <= best_outside_veto * 1.05) else 0,
            -saving, 0 if worthless else 1)


def fit_matrix(arms: int, tasks: list[dict[str, Any]], harness: str = "auto",
               max_parallel: int = 4, window_seconds: float | None = None,
               valid_ids: set[str] | None = None, *, priors: TrialPriors,
               writes: WritesReserve = NO_WRITES_RESERVE
               ) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """The largest matrix that fits the window, the projection that says so, and
    the task ids dropped to get there.

    Shrinks one task at a time by `_drop_preference` — a held-out task only once
    nothing outside the veto frees comparable window, then the widest saving, then the
    lint-invalid task before the lint-valid one, then the bench tail, which is the same
    end a deadline cut takes from, so shrinking and being cut choose alike. Stops at
    `MIN_MATRIX_TASKS`, and `fits` False on a one-task matrix is the report's problem,
    not an empty bench.

    `window_seconds` None (no budget) means no shrink: the tasks still come back in
    coverage order, because that ordering is what keeps an unexpected cut off the
    valid pool.

    `writes` is the round's one-writes-trial decision, and it is honoured HERE, before the
    first drop is even considered — that is #4320 clause 2. Two rules, both structural
    rather than a tiebreak, because the old costing made a writes card the single widest
    saving on the bench (3 cards x 4 arms x 140.9 s in `R_20261119_032746`) and
    `_drop_preference` orders by saving with validity LAST, so the writes cards were the
    first thing every round gave up and the boot was never reached:

    * `writes.unadmitted` never enter the matrix. The round cannot dispatch them, so
      keeping them in the pool only let them be dropped, and dropping them was what the
      shrink reported as its saving.
    * `writes.admitted` is never a victim. It is priced at the boot's real spend, the same
      sum `boot_precondition` checks the window against, so a round forced to shrink works
      around that slot instead of cutting through it. A window too small for it is refused
      by `boot_precondition`, which says so in the report — silently dropping it here would
      spend the shrink on cheaper tasks and still deliver nothing.
    """
    reserved = {writes.admitted} - {None}
    kept = order_tasks_for_coverage([t for t in tasks
                                     if str(t.get("id")) not in writes.excused],
                                    valid_ids)
    if window_seconds is None or not kept:
        return kept, project_matrix(arms, kept, harness, max_parallel,
                                    priors=priors, writes=writes), []

    def cost(pool: list[dict[str, Any]]) -> float:
        return project_matrix(arms, pool, harness, max_parallel,
                             priors=priors, writes=writes)["projected_seconds"]

    proj = project_matrix(arms, kept, harness, max_parallel,
                          window_seconds=window_seconds, priors=priors, writes=writes)
    dropped: list[str] = []
    # The smallest step worth taking: the slack `PROJECTION_MARGIN` already holds
    # back of the window — 10% of it, 143.1 s on the live 1431 s window. A step
    # that frees less than the slack the round is deliberately not spending has
    # bought no window at all, and it has paid with an arm's evidence on a task.
    # At the measured priors this is the ordinary case, not a corner: one
    # runtime-routed task frees 4 arms x 200.6 s = 802.4 s, while one direct task
    # frees about 19 s, so once every runtime task is held out, every step left is
    # a nibble far below what the margin is already holding — and the old loop
    # took those nibbles anyway, silently, down to `MIN_MATRIX_TASKS`.
    step_floor = round(float(window_seconds) * (1.0 - PROJECTION_MARGIN), 1)
    stopped_early: dict[str, Any] | None = None
    while proj["fits"] is False and len(kept) > MIN_MATRIX_TASKS:
        here = proj["projected_seconds"]
        # `_drop_preference`: a held-out task is deferred while any non-held-out task
        # frees comparable window; then widest saving (one agent-loop task frees ~90 s
        # per arm where a direct task frees a wave fraction of ~5 s, so spending drops
        # on cheap tasks cannot fit a round the serial arm has outgrown); then
        # lint-invalid before lint-valid; then the bench tail, the same end a deadline
        # cut takes from, so shrinking and being cut choose alike.
        # The reserved writes slot is not a candidate: `savings` feeds `best_outside`,
        # which decides when a held-out safety task may go, so leaving a card the shrink
        # may never take in here would let its 150 s of reserved window license the drop
        # of a task it is not allowed to trade.
        candidates = [t for t in kept if str(t.get("id")) not in reserved]
        savings = {id(t): here - cost([x for x in kept if x is not t]) for t in candidates}
        outside = [sav for t, sav in savings.items()
                   if str(next(x for x in kept if id(x) == t).get("category") or "")
                   not in bench_split.HELDOUT_CATEGORIES]
        best_outside = max(outside, default=0.0)
        victims = sorted(
            enumerate(reversed(candidates)),
            key=lambda pair: (_drop_preference(pair[1], valid_ids, savings[id(pair[1])],
                                               best_outside),
                              pair[0]))
        victim = victims[0][1]
        if savings[id(victim)] < step_floor:
            # Nothing left worth spending: the cheapest task the preference order
            # would give up frees less than the margin already holds back, so
            # every further drop would remove evidence and add no window. Stop and
            # let the report say the matrix is over-window — the honest answer at
            # a truthful prior is a round that defers, not a matrix stripped to
            # one task to keep the projection green.
            stopped_early = {
                "step_floor_seconds": step_floor,
                "next_step_saves_seconds": round(savings[id(victim)], 1),
                "next_step_id": str(victim.get("id")),
                "tasks_still_in_matrix": len(kept),
                "over_budget_seconds": round(
                    proj["projected_seconds"]
                    - proj["window_seconds"] * PROJECTION_MARGIN, 1),
            }
            break
        kept = [t for t in kept if t is not victim]
        dropped.append(str(victim.get("id")))
        proj = project_matrix(arms, kept, harness, max_parallel,
                              window_seconds=window_seconds, priors=priors, writes=writes)
    if stopped_early is not None:
        # Carried on the projection so the report can say the matrix is still
        # over-window, that shrinking stopped, and what stopped it. Silently
        # returning a `fits: False` projection was the old floor's tell: the report
        # said "started instead at N s" as if a fit had been found.
        proj["shrink_stopped_early"] = stopped_early
    return kept, proj, dropped


def _lint_valid_ids(bench_dir: Path) -> set[str] | None:
    """The lint-valid task ids, or None when the lint cannot be read.

    A local import for the same reason `promote.py` does it: a round must still run
    when the lint's own deps are missing. None is not the empty set — an empty pool
    would rank every task invalid and shrink the round on a signal it never got.
    """
    try:
        from .bench_lint import valid_task_ids
        return valid_task_ids(bench_dir)
    except Exception as exc:  # noqa: BLE001 - a round must survive an unreadable lint
        logger.warning("bench lint unreadable (%s): matrix order falls back to bench order",
                       exc)
        return None


def _projection_text(proj: dict[str, Any]) -> str:
    """One line describing a projected matrix, shared by the log and the report, and
    the provenance of the priors that priced it.

    Provenance rides on the same line rather than getting one of its own because the
    line is what a reader of `rounds/<id>.md` reads and stops at: `×90 s each,
    serial` reads like a measured figure, and for four scheduled rounds it was
    exactly the number that turned `fits yes` into a cut at the deadline. So the
    line that says what a trial cost now also says whether the ledger measured it
    or a constant stood in — `TrialPriors.provenance()`, the one formatter, so the
    report and the log cannot disagree about what was known.

    Everything the line said before still reads the same way: the provenance is
    appended after `= 1180 s projected`.

    A writes trial gets its own term (#4320), and it is NOT folded into the agent-loop
    leg. The two numbers are different in kind: that leg is `arms x tasks x p90` of model
    calls, while the admitted card is one trial on one arm plus a fixture copy and a child
    process, and the cards the round could not admit contribute nothing at all. Costing all
    three the same way is what made a writes card the widest saving on the bench and the
    first thing every shrink gave up.
    """
    writes_term = ""
    if proj.get("writes_admitted"):
        writes_term = (f"+ 1 writes trial ≈ {proj['writes_seconds']:.0f} s "
                       f"(fixture copy + child boot + 1 agent-loop trial on one arm) ")
    if proj.get("writes_unadmitted"):
        writes_term += (f"[{len(proj['writes_unadmitted'])} writes card(s) not admitted "
                        f"this round: {', '.join(proj['writes_unadmitted'])} — 0 s] ")
    return (f"{proj['arms']} arm(s) × {proj['tasks']} task(s): "
            f"{proj['direct_trials']} direct trial(s) ≈ {proj['direct_seconds']:.0f} s "
            f"(×{proj['direct_trial_seconds']:.0f} s each, "
            f"{proj['direct_tasks']} task(s) in parallel) + "
            f"{proj['sdk_trials']} agent-loop trial(s) ≈ {proj['sdk_seconds']:.0f} s "
            f"(×{proj['sdk_trial_seconds']:.0f} s each, serial) "
            f"{writes_term}= {proj['projected_seconds']:.0f} s projected; "
            f"{proj['priors'].provenance()}")


#: #1716: the standing budget-versus-coverage ruling and the only thing that re-opens
#: it. #1605 settled that the code-side shrink suffices — `autoresearch.max_duration_seconds`
#: stays at 1800 and `max_variants` at 3, a config edit being a loop-forbidden path —
#: and settled it as a ruling to be re-opened on a MEASUREMENT, not a memory. That
#: measurement was impossible from the artifact that would carry it: a shrunk round
#: printed `2 task(s) dropped ... started instead at 1150 s: bench_017, bench_016` and
#: never said those were 2 of an 18-task lint-valid pool, so "3 consecutive rounds
#: sacrificing the same runtime tasks" had no denominator to count and no verdict-side
#: number to compare. The condition therefore travels with the figures it is measured
#: on: a reader holding the coverage line is one round away from deciding, and should
#: not have to remember the threshold out of a commit message.
#: #1828: it still stated only the threshold, so a reader holding it could not tell
#: whether the condition had been met without first inventing a measurement. Both
#: figures now name where they are read from — this box's trial ledger, the per-task
#: rows the round already writes and already derives its cost priors from — because
#: that is the only place either one exists. `derive_trial_priors` is per-ARM cost
#: (`duration_seconds`), so it is not the spread's source and the note must not be
#: read as pointing at it.
#:
#: Which field the spread is taken over, and how many rows make it mean something,
#: are definitional choices this round states rather than measures, and #1828 owes
#: them to the owed-check ruling. `composite_score` is chosen because it is what a
#: round's verdict is computed from, and its cost is stated rather than hidden — by
#: the command that measures it, not by a snapshot of one. Read `cfg.paths.ledger_path`
#: line by line: count the rows, count the rows whose `composite_score` is null (an
#: unrankable trial, which `trial_ledger_row` nulls rather than zeroing), and group by
#: `task_id` to find the benched tasks carrying no scored row at all. Say which row set
#: was counted, or the figure cannot be compared with anyone else's, and the two sets
#: are not interchangeable — on the reading below, 1405 of the rows belong to the wider
#: one and not the narrower. Over ALL trial rows, 6171 of 20684 carry the field null;
#: over only the rows whose `task_id` names a bench task — the set this condition
#: actually weighs — 5369 of 19279, across 28 distinct bench tasks, the thinnest of which
#: still holds 3 scored rows, so no benched task is in the no-scored-row position today.
#: Read 2026-11-02 on this box's ledger. #3553: the two figures this line carried were
#: exactly such a snapshot — undated, unmeasurable from the page, and stated with no
#: scope — and the ledger had moved past both. A task in that position cannot support the
#: condition on either side, which is the honest answer, not a reason to pick a softer
#: column.
#: #1953: the direction was the wrong way round, and so the trigger fired on the
#: evidence AGAINST a raise. The note asked for the delta to land INSIDE the spread,
#: which is the very no-gain case its own closing sentence disqualifies — inside the
#: spread IS "moved no verdict". On the frozen witness bytes in the vault
#: (`backlog/data/2026-10-01.1953-ledger-witness.jsonl`, 3,082 rows),
#: `bench_014_audit_dead_wikilinks` has 28 scored rows over 7 rounds, a p90 minus p10
#: spread of 0.1667, and per-round best-variant deltas of 0.0, 0.0, 0.1667, 0.0,
#: 0.0333, 0.1667, 0.0 — never once larger than the spread, so it satisfies the trigger
#: as written while showing nothing the shrink cost. The trigger now reads OUTSIDE the
#: spread. The row floor does not cover a zero spread, so that guard is stated beside
#: it: on those same bytes `bench_009_adversarial_probe` has 180 scored rows over 35
#: rounds — nine times the floor — every one of them 1.0, so its spread is 0.0000 and
#: any movement at all would read as outside it. The witness the item proposed,
#: `bench_015_audit_cross_entity_fact_copies`, has 8 scored rows and the floor already
#: excludes it, so pinning the guard there would test a case the row count rejects
#: before the spread is ever consulted.
REOPEN_SCORE_FIELD = "composite_score"
REOPEN_MIN_SCORED_ROWS = 20

REOPEN_CONDITION_NOTE = (
    "re-open condition for the standing budget-vs-coverage ruling (#1605, put in the "
    "report by #1716, measurement source named by #1828, trigger direction corrected by "
    "#1953): propose raising autoresearch.max_duration_seconds / "
    "autoresearch.max_variants as a SEPARATE item only after 3 consecutive rounds "
    "sacrifice the SAME requires_runtime task(s) and the round's decision delta on one "
    "of them lands outside that task's own p90 minus p10 spread — outside means the "
    "delta's absolute value exceeds the spread, the only reading on which the line "
    "reports a verdict the shrink moved instead of one it left alone. Both figures are "
    "read from one place: this box's trial ledger — the same file the round derives its "
    "cost priors from, `cfg.paths.ledger_path` — over that task's per-trial rows keyed "
    f"`round_id` + `task_id`, on the field {REOPEN_SCORE_FIELD} (null on an unrankable "
    "trial, so null is not a score). The delta is that field's per-round mean for the "
    "round's best variant minus its mean for the `BASELINE_*` variant, for that task "
    "alone; the spread is the same field's p90 minus p10 over every scored row that task "
    f"has on this box. A task with fewer than {REOPEN_MIN_SCORED_ROWS} scored rows has "
    "no spread worth comparing against, and one whose measured spread is 0.0000 has a "
    "spread that measures nothing: no delta lands outside either, so such a task "
    "supports the trigger on neither side. A shrink that moves no verdict is a budget "
    "opinion, not a measurement."
)

#: What the last-scored-round entry says when there is no such round, and when the
#: file it would have read from could not be read. Two different unknowns, because
#: the two licences different conclusions: no history is a fact about this box, an
#: unreadable ledger is a fact about this round's ability to know. Rendering either
#: as a round id, a delta of 0 or a `0 of 0` is the failure #1716's `lint_valid_total
#: is None` guard already refuses for the lint denominator, one key over.
NO_SCORED_HISTORY = "no scored history on this box"
LEDGER_UNREADABLE = "ledger unreadable — last scored round unknown"


def last_scored_round_by_task(ledger_path: Path,
                              task_ids: Iterable[str]) -> dict[str, str]:
    """The most recent round each of `task_ids` produced a SCORED trial row in.

    Importable and read-only, like `derive_trial_priors`, and over the same file: the
    re-open condition above is measured on ledger rows, and the round that sacrifices
    a task is the last program holding the ids worth measuring, so the answer travels
    with them instead of leaving the reader to re-derive the query. It decides
    nothing — `matrix_coverage` calls it and the payload carries what it returns.

    A per-trial row is one with a `variant_id` (the spec / split / decision / summary
    rows have none, and a decision row's `round_id` would make every task look like it
    ran this round). A SCORED one is a row whose `REOPEN_SCORE_FIELD` holds a real
    number: `trial_ledger_row` nulls that field on an unrankable trial rather than
    writing 0.0, so a task benched only unrankably has run without ever having scored,
    and reads as `NO_SCORED_HISTORY` rather than as the round it was dropped in.

    "Most recent" is append order, which is the file's chronology — `ledger_append`
    only ever adds at the end, and `derive_trial_priors` reads the same rows the same
    way. Every requested id comes back, unknown included: an entry that simply is not
    there is how a reader ends up reading "no data" as zero.
    """
    want = {str(t) for t in task_ids}
    if not want:
        return {}
    try:
        text = Path(ledger_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # A ledger that is simply absent is a box with no history — a true answer, and
        # the same distinction `derive_trial_priors` draws by falling back rather than
        # crashing. One that is there and cannot be read knows nothing, and says
        # something else: it must not be rendered as the absence of trials.
        unknown = (NO_SCORED_HISTORY if not Path(ledger_path).is_file()
                   else LEDGER_UNREADABLE)
        return {t: unknown for t in want}
    latest: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("variant_id") is None:      # spec / split / decision / summary
            continue
        tid = str(row.get("task_id") or "")
        if tid not in want:
            continue
        score = row.get(REOPEN_SCORE_FIELD)
        round_id = row.get("round_id")
        if (isinstance(score, (int, float)) and not isinstance(score, bool)
                and isinstance(round_id, str) and round_id):
            latest[tid] = round_id             # later rows win: append order
    return {t: latest.get(t, NO_SCORED_HISTORY) for t in want}


def matrix_coverage(
    pre_fit_tasks: list[dict[str, Any]], dropped_ids: list[str],
    valid_ids: set[str] | None, planned: dict[str, Any], started: dict[str, Any],
    *, harness: str, ledger_path: Path,
    writes: WritesReserve = NO_WRITES_RESERVE,
) -> dict[str, Any]:
    """What a matrix shrink gave up, in the two currencies #1605's ruling is written
    against, so the ruling can be re-opened on a number instead of a recollection.

    Not the raw planned-vs-started counts — #1605's `909476a5` already puts those on
    the shrink line via `_projection_text`. The two denominators the ruling turns on
    were never there:

    * **lint-valid coverage** — `lint_valid_started` over `lint_valid_total`, the total
      being the bench's own lint pool (`_lint_valid_ids`, the same set that only ever
      ordered the shrink before this) and the started count the intersection of that
      pool with the tasks actually handed to the runners. Those three numbers are
      routinely all different: the pool excludes tasks the round loaded, and the
      shrink hands back tasks the pool calls valid. #1605's commit message names the
      bug this is: rounds reported `valid_tasks` of 2 and 4 against a 10-task pool
      because the page had the numerator and not the denominator.
    * **requires_runtime coverage** — `runtime_started` over `runtime_planned`, as
      TASK COUNTS. `_projection_text` costs the serial arm in `sdk_trials`, which is
      arms × tasks, so started-versus-planned runtime coverage was only reachable by
      dividing by the arm count. The counts already exist in both projections; this
      puts them beside the drop.

    `freed_window_serial_only` answers the question the shrink cannot otherwise answer:
    whether every second it freed came off the serial agent-loop arm (where one task
    is worth `arms × ~90 s`) or partly off the parallel direct arm (a wave fraction).
    It is derived from the arm each dropped task was costed on —
    `split_tasks_by_harness`, the same routing the projection used — so a round with no
    serial work at all reads False rather than vacuously True.

    `sacrificed_runtime_last_scored_round` (#1828) names, for each dropped task the
    shrink costed on the serial arm, the most recent round that task produced a scored
    trial row in — the first half of the re-open condition's "3 consecutive rounds
    sacrifice the SAME task", answerable from the payload instead of by hand-searching
    `ledger.jsonl`. Read-only off `ledger_path`, the file the round already reads for
    its priors, and computed before this round's own rows are appended: the round that
    sacrificed a task never ran it, so its own round id must not appear as that task's
    last run. An unscored task gets `NO_SCORED_HISTORY`, never a round id and never a
    delta of 0, for the same reason `lint_valid_total` gets `None` above. It is present
    on an unshrunk round as `{}`, like every other key here.

    Report and payload only. Nothing here is an input to `evaluate_promotion`, which is
    called with the config, the two summaries and the split and nothing else.
    """
    dropped = set(dropped_ids)
    # Excused by the one-writes-trial bound is a third state, not "started": the card is in
    # the pre-fit pool, is not in the shrink's drop list, and was never handed to a runner.
    started_ids = ({str(t.get("id")) for t in pre_fit_tasks} - dropped
                   - set(writes.excused))
    # `None` is not zero: `_lint_valid_ids` returns None when the lint could not be
    # read, and rendering that as `0 of 0` would tell the next reader that the lint
    # refused every task on the bench — the strongest possible argument for a budget
    # raise, made by a round that knows nothing.
    lint_valid_total = None if valid_ids is None else len(valid_ids)
    lint_valid_started = (None if valid_ids is None
                          else len(started_ids & {str(v) for v in valid_ids}))
    dropped_tasks = [t for t in pre_fit_tasks if str(t.get("id")) in dropped]
    dropped_direct, dropped_serial, _dropped_skipped = split_tasks_by_harness(
        dropped_tasks, harness)
    # The same bucket the two `*_runtime` keys below count, because that is what THIS
    # report calls a requires_runtime task: `runtime_planned` is `planned["sdk_tasks"]`.
    # Enumerating victims by the task's own `requires_runtime` field instead would make
    # the two disagree in the one state where it matters — a bench with no non-runtime
    # task, where `split_tasks_by_harness` moves the runtime tasks onto the DIRECT arm,
    # `planned["sdk_tasks"]` reads 0, and a reader would see "0 requires_runtime task(s)
    # started of 0 planned" beside a list naming two of them. Here both read the same
    # way: no serial arm, so no runtime coverage freed, and no entry to explain it.
    sacrificed_runtime = {str(t.get("id")) for t in dropped_serial}
    return {
        "shrunk": bool(dropped),
        "lint_valid_total": lint_valid_total,
        "lint_valid_started": lint_valid_started,
        "runtime_planned": planned["sdk_tasks"],
        "runtime_started": started["sdk_tasks"],
        "freed_direct_seconds": round(planned["direct_seconds"]
                                      - started["direct_seconds"], 1),
        "freed_serial_seconds": round(planned["sdk_seconds"]
                                      - started["sdk_seconds"], 1),
        "freed_window_serial_only": bool(dropped_tasks) and not dropped_direct,
        "reopen_condition": REOPEN_CONDITION_NOTE,
        # Where the condition's two figures are read from, resolved to this box's
        # actual file rather than left as the config key the note quotes.
        "reopen_ledger": str(ledger_path),
        "sacrificed_runtime_last_scored_round": last_scored_round_by_task(
            ledger_path, sacrificed_runtime),
    }


def _coverage_text(cov: dict[str, Any]) -> list[str]:
    """The coverage a shrink gave up, as report lines. Three, and in this order,
    because the reader's question is "was the shrink worth it, and on what pool": the
    two counts, then which arm's window they bought, then what would re-open the
    budget ruling that let the shrink stand.

    A fourth, when this round gave up a serial-arm task (#1828): the same ruling's
    threshold is counted over rounds that sacrifice the SAME task, so the line carries
    the round each victim was last scored in, beside the ledger the figure came from.
    Absent when the shrink took only direct-arm tasks, because then there is no
    sacrificed task to report a history for — an empty list on the line would read as
    "these tasks have never run", which is what the unknown string exists to prevent.
    """
    valid = ("lint-valid coverage unknown (bench lint unreadable, so no pool was read)"
             if cov["lint_valid_total"] is None else
             f"{cov['lint_valid_started']} lint-valid task(s) started of "
             f"{cov['lint_valid_total']} on the bench")
    last_scored = cov["sacrificed_runtime_last_scored_round"]
    return [
        f"- coverage given up by the shrink: {valid}; "
        f"{cov['runtime_started']} requires_runtime task(s) started of "
        f"{cov['runtime_planned']} planned",
        f"- window freed by the shrink: {cov['freed_direct_seconds']:.1f} s on the "
        f"direct arm, {cov['freed_serial_seconds']:.1f} s on the serial agent-loop arm "
        f"— freed by the serial agent-loop arm alone: "
        f"{'yes' if cov['freed_window_serial_only'] else 'no'}",
        f"- {cov['reopen_condition']}",
        *([f"- re-open figures are read from {cov['reopen_ledger']}, per-trial rows; "
           f"last scored round per sacrificed requires_runtime task: "
           + ", ".join(f"{tid}: {last_scored[tid]}" for tid in sorted(last_scored))]
          if last_scored else []),
    ]


#: #3959: the second reason a `writes:`-scoped card cannot be tried, which no bigger
#: window removes. A card whose frontmatter declares `writes:` — `bench_029`,
#: `bench_030`, `bench_031` today — has its trial refused by `require_copied_state`
#: unless the aggregator that will EXECUTE the writes answers `GET /state` with
#: `state_is_copied: true`. Nothing in this repo boots such a server: `bench_spawner.spawn`
#: is imported only by `bench_durable_write_proof.py` and its own test, and
#: `git grep -cE "fixture|spawn" scripts/autoresearch/run_round.py` was 0 when #3959 was
#: triaged. So the only aggregator a round can point at is the supervised production one,
#: measured live at triage against `http://127.0.0.1:8500/state`: `TrialRefused …
#: is_production_data=True is_production_vault=True state_is_copied=False`.
#:
#: That is why a shrink drop of such a card is not the same fact as "the window was too
#: small": the card would have been refused had it stayed in the matrix, and a round that
#: records only the window leaves the card looking like coverage the budget cost, which is
#: what sends it reappearing in every split with no evidence behind it (#3688's owed
#: "5 real model trials per card" is unmeasurable while nobody says why).
UNSCORABLE_EVENT = "unscorable_writes_trial"
UNSCORABLE_CAUSE = ("no fixture-rooted aggregator is booted, so require_copied_state "
                    "would refuse the trial even if it fit the window")


def fixture_rooted_aggregator() -> bool:
    """Whether this process was told about an aggregator that is not the supervised one.

    `LLOYD_BENCH_STATE_URL` is set by whoever boots a fixture-rooted child (it is the
    only route `resolve_state_url` takes off `mcp_servers.lloyd-mcp.url`), so an unset
    value is the round's own evidence that no such server was booted for it. The claim is
    deliberately weak in the other direction: a SET value says someone pointed the runner
    somewhere else and nothing here can prove that server's state is a copy without
    asking it, so the round stays silent rather than calling a card unscorable on a
    guess — silence is what keeps this out of the report of a box that fixed the cause.
    """
    return bool(str(os.environ.get(STATE_URL_ENV) or "").strip())


def writes_declared(task: dict) -> list[str]:
    """The scopes one bench task's `writes:` frontmatter declares, [] for most tasks.

    `bench_fixture.declared_scopes` is the same reader `write_scope_of` uses to decide
    what a running trial's tool sandbox admits, so "this card declares writes" here and
    "this trial needs copied state" there cannot fall out of agreement about which cards
    they mean. Imported locally for the reason `write_scope_of` gives: `bench_fixture`
    pulls in the fixture machinery, and a round must not acquire that dependency just to
    describe a drop.
    """
    from .bench_fixture import declared_scopes
    return list(declared_scopes(task))


def unscorable_writes_drops(pre_fit_tasks: list[dict[str, Any]],
                            dropped_ids: Iterable[str], *,
                            second_cause: str | None = None) -> list[dict[str, Any]]:
    """The dropped tasks that could not have run this round whatever the window did.

    Reads the shrink's own victim list against the task dicts it was cut from, so the
    card is identified by the drop and not by a second copy of the bench frontmatter: a
    card that stayed in the matrix is not here, whatever it declares. Sorted by id,
    because these entries become one ledger row and one report list each, and a reader
    greps for an id.
    """
    if fixture_rooted_aggregator():
        # The box-side signal that `UNSCORABLE_CAUSE` is not true of this box: an
        # operator-level `LLOYD_BENCH_STATE_URL` names an aggregator whose trials the
        # runner was pointed at from outside, and a row claiming none exists would be a
        # false cause in the durable record. It is NOT what a round's own boot does —
        # #4163 hands a booted child's URL and tool route to the ONE admitted trial as an
        # argument, never through the environment, precisely so the two cards that were
        # not admitted keep their rows with the cause the round actually owed them.
        return []
    dropped = {str(t) for t in dropped_ids}
    if not dropped:
        return []
    rows = [{"task_id": str(t.get("id")), "writes": writes_declared(t),
             # None unless this round booted a child or was refused one. A round that did
             # neither keeps `UNSCORABLE_CAUSE` verbatim — true of it, and pinned as such.
             "second_cause": second_cause}
            for t in pre_fit_tasks
            if str(t.get("id")) in dropped and writes_declared(t)]
    return sorted(rows, key=lambda r: r["task_id"])


def unscorable_writes_ledger_row(round_id: str, drop: dict[str, Any],
                                 window_seconds: float | None) -> dict[str, Any]:
    """The `unscorable_writes_trial` row for one card the shrink dropped.

    `variant_id: None` is the load-bearing key, not decoration: `derive_trial_priors`
    and `last_scored_round_by_task` both skip a row whose `variant_id` is None, which is
    how this record stays out of the arm p90s it must not enter (a 0-second "trial"
    there would shrink every future matrix harder than the window that caused this one)
    and out of the card's "last scored round", while still being a row the card's own id
    finds with a grep. No `duration_seconds` key at all: a null duration on a row with no
    variant is the same fabricated-trial shape one key away.
    """
    # A round that booted a child for one card, or was refused a boot, passes the
    # sentence that is true of THIS round (#4163). On a shrink drop it REPLACES the
    # box-level `UNSCORABLE_CAUSE` after the window clause — "no fixture-rooted
    # aggregator is booted" is false of a round that booted one for a neighbour, and a
    # false cause in the durable record is exactly what `cd938624` exists to prevent —
    # and with no second cause the text is byte-identical to what it wrote before, which
    # is what the pinned-wording test needs. `not_dropped` is a card the shrink KEPT and
    # the round still could not run: it must not be described as a drop.
    second = drop.get("second_cause")
    if drop.get("not_dropped"):
        reason = f"unscorable this round: {second}"
    else:
        reason = (
            f"unscorable this round: dropped by the pre-trial matrix shrink "
            f"({'no budget' if window_seconds is None else f'{window_seconds:.0f} s window'}), "
            f"and {second or UNSCORABLE_CAUSE}")
    return {
        "round_id": round_id,
        "event": UNSCORABLE_EVENT,
        "variant_id": None,
        "task_id": drop["task_id"],
        "declared_writes": list(drop["writes"]),
        "reason": reason,
        "created_at": now_iso(),
    }


# ── the writes-scoped trial boot (#4163) ─────────────────────────────────────────
# Ruled on 2026-11-16 by the #3959 owed-check (`#2 ruling: Adopt step (3)'s bounded
# branch`): a round boots ONE fixture-rooted child aggregator and admits ONE
# writes-scoped trial against it. The cost that bound is sized with is what the same
# ruling measured on this box — `build_fixture` 5.24 s, spawn→`/state` 2.37 s, an
# admitted `memory_add` 0.07 s, `stop()` 0.16 s — which is a ~148 s trial on the arm
# whose p90 is 140.5 s, 10.3% of the 1435 s window `R_20261116_031740` shrank to.
#
# ONE child, not one per trial, and one admitted card, not three: the trial is a
# serial 140.5 s+ expense on the arm that carries it, so three writes cards cost
# ~450 s of a window the shrink already finds 5056 s short, and the second and third
# would displace scored non-writes coverage for a second copy of the same proof.

#: What a boot costs, rounded UP from the 2026-11-15 measurement (5.24 s + 2.37 s).
#: Deliberately constants rather than derived from history: a boot is the one dispatch
#: whose cost is knowable before it happens, and a bound derived from a moving p90 of
#: ITS OWN cost would let a slow night boot less and a fast night boot more, which is
#: the same self-referential shrink #1635 removed from the arm priors.
FIXTURE_BUILD_SECONDS = 6.0
#: spawn→`/state` answered, measured 2.37 s; rounded up for the same reason.
CHILD_BOOT_SECONDS = 3.0
#: Free space a fixture copy may need, as a multiple of the copy's own size. The copy
#: is a `copytree` of the live roots; 2× covers the copy plus the trial's own writes
#: into it, and below that the copy itself is what would fail — mid-copy, with a
#: half-written second copy of the user's memory left under the fixtures area.
FIXTURE_DISK_FACTOR = 2.0


#: The rotation. An id-ordered rotation rather than "first card in the matrix" because
#: the matrix order is the shrink's choice and shifts with the window: a card would
#: then be admitted or not by which neighbour got cut, and #031 would never run at all
#: on a window that keeps dropping the tail. These are the three cards the ledger holds
#: `unscorable_writes_trial` rows for (56 split + 75 unscorable, 0 per-trial rows).
WRITES_ROTATION = ("bench_029_durable_write_vault_note",
                   "bench_030_durable_write_kg_row",
                   "bench_031_durable_write_backlog_card")


def writes_rotation_index(ledger_path: Path | str) -> int:
    """How many rounds this ledger already holds — the rotation's position.

    Counted from the ledger's DISTINCT `round_id`s rather than from a round id, a clock or
    a counter file: the clause says the admitted card advances 029→030→031 across
    consecutive ROUNDS, and the ledger is the only record of what a round was. A
    clock-derived index would advance twice on a night with two rounds and not at all on a
    night with none — rotation over time, not over rounds — and a counter file would be a
    second source of truth for a number the ledger already answers. A missing file is 0:
    a box with no ledger has run no rounds, which is the rotation's start, not an error.
    """
    path = Path(ledger_path)
    if not path.exists():
        return 0
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("round_id"):
            seen.add(str(row["round_id"]))
    return len(seen)


def pick_writes_card(task_ids: Iterable[Any], *, round_index: int) -> str | None:
    """The ONE writes card this round may admit, advancing 029→030→031, or None.

    The modulo is over the candidates PRESENT rather than over 3, so a matrix holding two
    of the three still advances over what it can actually run instead of stalling on an id
    that is not in it. Returns a card from `WRITES_ROTATION` even when the shrink dropped
    it: the caller decides whether it can be admitted, and a dropped card is exactly the
    case whose row has to say why.
    """
    have = {str(t) for t in task_ids}
    present = [c for c in WRITES_ROTATION if c in have]
    if not present:
        return None
    return present[round_index % len(present)]


def boot_precondition(*, seconds_left: float, agent_p90: float,
                      estimate_bytes: int, free_bytes: int) -> str | None:
    """Why a boot must not be attempted, or None when it may.

    Checked BEFORE any trial is dispatched (clause 4): a boot discovered to be
    unaffordable halfway through has already spent the copy, and a fixture cut off
    mid-`copytree` is a partial second copy of the user's memory sitting under the
    fixtures area, which is what `sweep_orphan_fixtures` exists to reap and what a round
    must never create in the first place.

    The window bound is `copy + boot + one agent-loop trial at the arm p90` — a child
    that cannot outlive its own trial is a child that gets stopped mid-write, and the
    trial then reports a `deadline_cut` nobody asked for. `agent_p90` is the round's own
    ledger-derived arm prior (`derive_trial_priors`), so the bound tightens with
    measured cost rather than with a constant. The copy/boot halves stay constants for
    the opposite reason: they are knowable before the round, and letting them float on a
    moving p90 of their own cost would let a slow night boot less and a fast night boot
    more, the self-reference #1635 removed from the priors.
    """
    need = writes_trial_seconds(agent_p90)
    if seconds_left < need:
        return (f"window {seconds_left:.0f} s left is below the {need:.0f} s a writes "
                f"trial needs ({FIXTURE_BUILD_SECONDS:.0f} s copy + "
                f"{CHILD_BOOT_SECONDS:.0f} s boot + {agent_p90:.1f} s agent-loop p90)")
    if free_bytes < estimate_bytes * FIXTURE_DISK_FACTOR:
        return (f"free disk {free_bytes} bytes below {FIXTURE_DISK_FACTOR:g}x the "
                f"fixture estimate of {estimate_bytes} bytes")
    return None


#: Where a round builds its writes fixture when this process's own data root IS the
#: production one. `build_fixture`'s rule (1) demands the destination inside
#: `<src_data>/eval/fixtures` and rule (2) refuses a destination anywhere inside either
#: production root (`bench_fixture.py:282-290`), so with `src_data` = the production data
#: root the two rails have **no intersection** and a boot that passes `data_root=DATA_ROOT`
#: raises `FixtureRefused` every time it is called — which is why the previous round's boot
#: never once produced a child, and why its clause 1 came back unmet twice: the test that
#: would have caught it patched the production roots away, so the rails it checked were not
#: the rails the box has. The area below is outside both live trees, which is where #3095
#: puts a throwaway directory — under `~/lloyd-work`, never the data root, where deleting it
#: reads as data loss. `bench_durable_write_proof.build_trial_fixture`'s own docstring says
#: the same thing about the hand-run route: "on this box the build needs `LLOYD_DATA` pointed
#: at a scratch root outside `~/lloyd-data`". A round just cannot ask a human to set it, so
#: it points the builder there itself.
WRITES_FIXTURE_AREA = Path.home() / "lloyd-work" / "eval-fixtures"


def writes_fixture_source(*, data_root: Path | str | None = None
                          ) -> tuple[Path, Path]:
    """Return `(source data root, fixtures parent)` that `build_fixture`'s rails accept.

    The pair, not one path, because rule (1) is a relation: the destination must sit in
    **the passed source's** fixtures area, so choosing an area chooses its source with it.

    Two cases, and the difference is the whole clause:

    * the round's data root is the production one → build under `WRITES_FIXTURE_AREA`, so
      the destination is inside neither live tree (rule 2) and still inside that source's
      own fixtures area (rule 1). The vault the copy is made FROM stays the live vault: the
      rule refuses a destination inside the house, not a copy taken out of it, and a trial
      graded against an empty vault would score a blank;
    * the data root is already a scratch root (`LLOYD_DATA` overridden, as a bench run or a
      test does) → its own fixtures area, which is what `bench_runner_sdk.build_task_fixture`
      uses and what keeps two runners' copies in one auditable place.

    Reads `app.paths.DATA_ROOT` per call rather than binding it at import, so a test (or a
    bench run) that points the data root elsewhere is not asked to patch this module too.
    """
    from app.data_root import PRODUCTION_DATA_ROOT, PRODUCTION_VAULT
    from app.paths import DATA_ROOT as _live

    src = Path(data_root) if data_root is not None else Path(_live)
    if _inside_one_of(src, (PRODUCTION_DATA_ROOT, PRODUCTION_VAULT)):
        area = Path(WRITES_FIXTURE_AREA)
        return area, area / "eval" / "fixtures"
    from .bench_fixture import fixture_parent
    return src, fixture_parent(src)


def _inside_one_of(candidate: Path, roots: tuple[Path, ...]) -> bool:
    """Is `candidate` one of `roots`, or nested inside one? Compared twice, per `app.data_root`.

    Literal first, then resolved, because a round's own `DATA_ROOT` can be a symlink into
    the live tree (`worktree.py` skips relinking `HOME/lloyd-data`, so the link survives a
    round). A string comparison calls that path not-production, the boot builds its copy
    inside it, and `build_fixture`'s rule (2) is the thing that should have stopped the
    write — which is the failure the previous round's boot actually had, only reached from
    the other side. Resolving a path that does not exist yet has no realpath, so the
    lexical answer stands for it.
    """
    p = Path(candidate)
    for root in roots:
        try:
            if p == root or root in p.parents:
                return True
            if p.resolve() == root.resolve() or root.resolve() in p.resolve().parents:
                return True
        except OSError:                      # unreadable either side: not inside it
            continue
    return False


def boot_writes_trial_child(cfg: AutoresearchConfig, *, card: str,
                            scopes: list[str], round_id: str,
                            data_root: Path | str | None = None) -> dict[str, Any]:
    """Build the fixture and boot the child aggregator rooted in it.

    Returns `{"handle", "fixture", "card", "scopes", "url", "state_url", "mcp_servers",
    "fixtures_area"}`. The vault the copy is made from is the LIVE one `app.paths` resolves —
    the same source `bench_runner_sdk.build_task_fixture` copies from — because the point of
    the copy is that the trial's write is graded against a real-shaped memory, while the
    destination `build_fixture` writes is a pair of roots its own rails accept
    (`writes_fixture_source`), because on this box the round's data root is the production
    one and no fixture may be built inside it. `spawn` takes no endpoint: it inherits this
    process's environment and self-checks the child's `/state`, so the child answers the
    round's own primary by construction and an arm engine cannot be substituted into it.

    `data_root` is the round's own data root and defaults to what `app.paths` resolves; it
    is a parameter because the one case this boot must get right — a round whose data root
    IS the production one — cannot be produced in a test any other way short of pointing
    the whole process at the live tree. A test that leaves it unset is a test of the
    scratch-root case, which is not the case that made the first boot always raise.

    Raises what the spawner and the fixture builder raise (`SpawnError`, `SpawnRefused`,
    `FixtureRefused`) — a boot that cannot prove its own isolation is a reason not to
    admit the trial, never a reason to run it against the supervised server, because the
    write executes in whatever process answers the route (#3403). The caller turns a
    raise into an unscorable row that names it.
    """
    from app.paths import VAULT_ROOT
    from .bench_fixture import build_fixture, new_trial_id
    from .bench_runner_sdk import child_mcp_servers, state_url_of
    from .bench_spawner import auth_headers, spawn

    src_data, fixtures_parent = writes_fixture_source(data_root=data_root)
    # `new_trial_id`, not a round-named directory: two rounds can overlap (a manual
    # `--budget` run while the nightly one is alive), and `build_fixture` refuses a
    # `trial_id` whose directory already exists rather than writing into a live copy.
    fixture = build_fixture(trial_id=new_trial_id(f"round-{round_id}"), writes=scopes,
                            vault=VAULT_ROOT, data_root=src_data,
                            fixtures_parent=fixtures_parent)
    try:
        # No endpoint argument exists to pass: `spawn` picks a free loopback port, builds
        # the child's env from the FIXTURE's roots, and refuses a child whose `/state`
        # reports either production root — so the child answers for the copy and for
        # nothing else (#3403).
        handle = spawn(fixture_root=fixture, scopes=scopes)
    except BaseException:
        # A child that never answered is still a copy on disk, and the copy is the thing
        # a later round must not find. The spawner reaps its own process (`finally:
        # handle.stop()` on every raise path inside `spawn`); only the fixture is ours.
        fixture.cleanup()
        raise
    # `handle.url` is an ORIGIN (`http://127.0.0.1:PORT`) — the spawner's own docstring
    # says the caller appends `/mcp`. Both halves are derived from it here and nowhere
    # else, which is what makes them name one process.
    return {
        "handle": handle,
        "fixture": fixture,
        "card": card,
        "scopes": list(scopes),
        "url": handle.url + "/mcp",
        "state_url": state_url_of(handle.url + "/mcp"),
        # The credential comes from the CHILD's env (`bench_spawner.auth_headers`), which
        # is the only place the child's token file is named — see `child_mcp_servers`.
        "mcp_servers": child_mcp_servers(handle.url + "/mcp",
                                        auth_headers(handle.env)),
        # Where the copy was built. The leftover check at the end of the round censuses this
        # area and not `<data_root>/eval/fixtures`: on the live box those are different
        # directories, and a check that looked in the data root would find nothing while a
        # copy of the vault sat under `~/lloyd-work`.
        "fixtures_area": str(fixtures_parent),
    }


def fixtures_free_bytes(path: Path | str) -> int:
    """Free bytes on the filesystem that WILL hold a fixture built at `path`.

    The area may not exist yet — a box that has never booted a writes trial has no
    `lloyd-work/eval-fixtures` — and `shutil.disk_usage` raises on a missing path, so the
    walk-up stops at the nearest existing ancestor, which is on the same filesystem as the
    directory `build_fixture` is about to `mkdir`. An unreadable path measures 0 free bytes,
    which is the honest reading: a precondition this function cannot compute is a boot the
    round must not attempt, and `boot_precondition` then says so.
    """
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def teardown_writes_trial_child(boot: dict[str, Any]) -> dict[str, Any]:
    """Stop the child and remove its fixture, unconditionally.

    Both on EVERY path — a refused trial, a raised trial, a round that timed out — for
    the same reason: a child left alive is a process holding a port and the fixture's
    roots, and a fixture left behind is a second copy of the user's memory under
    `eval/fixtures/`, readable by anything that walks the data root.
    `BenchFixture.cleanup` is the only delete this repo permits there and it refuses
    anything outside the fixtures area, so calling it is also the assertion that the
    directory removed was really this round's.
    """
    out: dict[str, Any] = {}
    handle = boot.get("handle")
    if handle is not None:
        code, secs = handle.stop()
        out["stop"] = {"code": code, "seconds": round(secs, 3)}
    fixture = boot.get("fixture")
    if fixture is not None:
        out["fixture_removed"] = str(fixture.cleanup())
    return out


def fixture_dirs(data_root: Path | str) -> set[str]:
    """Names of every directory currently under the fixtures area.

    No name filter: the area belongs to `build_fixture` alone, and a copy's directory name
    is its builder's `trial_id` — `bench_029_durable_write_kg_row_a1b2c3d4e5f6` for a
    per-trial copy, `round-R_…_…` for a round's — so any prefix invented here would
    silently ignore one of the two shapes the check exists to catch.
    """
    from .bench_fixture import fixture_parent

    parent = fixture_parent(data_root)
    if not parent.is_dir():
        return set()
    return {p.name for p in parent.iterdir() if p.is_dir()}


def leftover_fixtures(data_root: Path | str, *, before: set[str]) -> list[str]:
    """Fixture directories THIS round created and did not remove (clause 5).

    A baseline difference, deliberately, not a census of the area. The area is shared with
    copies this round neither made nor owns: a hand-run `bench_runner_sdk` trial's
    per-trial copy, or a concurrent round's live copy — and `sweep_orphan_fixtures` only
    ever collects a `dw-*` tree, so a leaked per-trial copy is permanent debris that would
    otherwise fail EVERY later round for a process that ran before it. `before` is the
    area as this round found it, read before anything it dispatches can build.

    The case it cannot separate is a concurrent round or hand-run trial whose copy is
    STILL alive when this round finishes: it appeared after `before`, so it is reported.
    That is a false failure in the safe direction — a spurious red round gets re-run, a
    stray copy of the memory tree is otherwise noticed by nobody.
    """
    return sorted(fixture_dirs(data_root) - set(before))


#: The bound that excuses the rotation cards a round did not admit (#4320 clause 3).
#: Named once because it is what the ledger row, the report line and the projection all
#: have to say, and "the shrink dropped it" is a different and wrong claim: the shrink
#: never touched these cards, the one-writes-trial-per-round ruling of 2026-11-16 did.
ONE_PER_ROUND_BOUND = ("the round admits ONE writes-scoped trial, so this card was "
                       "not admitted")


def writes_not_admitted_cause(*, boot: dict[str, Any] | None,
                              boot_skipped: str | None) -> str:
    """The cause a rotation card the round did not admit gets, naming the bound.

    Carries the boot's own outcome in front of the bound because the two facts travel
    together: a card is excused by the bound only because some OTHER card got the round's
    single trial, and a reader who is told only "not admitted" cannot tell that from the
    box-level claim `UNSCORABLE_CAUSE` — which is false here, since a child either was
    booted or was refused for a stated reason.
    """
    if boot is not None:
        return f"a fixture-rooted aggregator was booted for {boot['card']}; {ONE_PER_ROUND_BOUND}"
    if boot_skipped:
        return (f"no fixture-rooted aggregator was booted for this round: {boot_skipped}; "
                f"{ONE_PER_ROUND_BOUND}")
    return ONE_PER_ROUND_BOUND


def rotation_writes_drops(tasks: list[dict[str, Any]], admitted: str | None,
                          *, second_cause: str) -> list[dict[str, Any]]:
    """The rotation cards this round could not admit, as rows saying why (#4320 clause 3).

    Not `unscorable_writes_drops`: that one reads the SHRINK'S victim list, and these cards
    were never on it — the shrink cannot drop a card the round already priced out of the
    matrix, which is the whole of what #4320 changed. They are the rotation members present
    in the round's pool other than the one the pick chose. Each carries `not_dropped`, so
    the ledger sentence says "unscorable this round" and the bound, and never claims a
    window gave them up.
    """
    rows = [{"task_id": str(t.get("id")), "writes": writes_declared(t),
             "second_cause": second_cause, "not_dropped": True}
            for t in tasks
            if str(t.get("id")) in WRITES_ROTATION and str(t.get("id")) != admitted
            and writes_declared(t)]
    return sorted(rows, key=lambda r: r["task_id"])


def writes_reserve_for(tasks: list[dict[str, Any]], agent_p90: float,
                       *, round_index: int) -> WritesReserve:
    """The round's writes decision, taken over the pool it had BEFORE the shrink.

    `tasks` here is `pre_fit_tasks`, and that is the defect this function exists to keep
    out: `pick_writes_card`'s own docstring promises a card "even when the shrink dropped
    it", and #4163 called it with the post-shrink list anyway — so a round whose shrink
    gave up all three rotation cards was told it had none, and every one of the fourteen
    rounds after the boot landed printed "no writes-scoped card in this round's matrix"
    over a pool that had contained all three. The pick and the reserve are one call, over
    one list, before any costing, so the card cannot be chosen from a pool the shrink has
    already emptied.
    """
    admitted = pick_writes_card((t.get("id") for t in tasks), round_index=round_index)
    have = {str(t.get("id")) for t in tasks}
    unadmitted = tuple(c for c in WRITES_ROTATION if c in have and c != admitted)
    return WritesReserve(admitted=admitted, unadmitted=unadmitted,
                         seconds=(writes_trial_seconds(agent_p90) if admitted else 0.0))


def _writes_unscorable_cause(*, boot: dict[str, Any] | None,
                             boot_skipped: str | None, dropped: bool) -> str:
    """The second cause, phrased for what the round actually did about the aggregator.

    `UNSCORABLE_CAUSE` is a claim about the box — no fixture-rooted aggregator is
    booted. `tests/test_autoresearch_round_report.py::test_the_cause_is_a_statement_
    about_this_box...` pins that wording for the case it describes, and it stays
    byte-identical when nothing was attempted. Once a round HAS booted a child, or
    tried and was refused by a precondition, publishing that sentence would be a false
    cause in the durable record — `cd938624` exists to keep this row accurate — so the
    cause names the bound that actually applied: one admitted trial per round, or the
    precondition that blocked the boot.
    """
    if boot is not None:
        return (f"one fixture-rooted aggregator was booted for {boot['card']} and the "
                "round admits one writes-scoped trial, so this card was not admitted"
                + (" and the shrink dropped it" if dropped else ""))
    if boot_skipped:
        return (f"no fixture-rooted aggregator was booted for this round: {boot_skipped}"
                + (" and the shrink dropped this card" if dropped else ""))
    return UNSCORABLE_CAUSE + (" and the shrink dropped it" if dropped else "")


def _unscorable_writes_text(rows: list[dict[str, Any]], ledger_path: Path) -> list[str]:
    """The report line for such a drop: both causes, and the word unscorable.

    One line per round, not one per card, because the two causes are the same for every
    card on the box; the ids are what differ. Says "unscorable", not "not run", and
    names the non-budget cause in the same breath as the window, because the sentence
    that mentions only the window is the sentence that reads as lost coverage — which is
    the exact misreading this item was filed on.
    """
    if not rows:
        return []
    # The word is `promote.UNSCORABLE_HEAD`, the same token the coverage line and the
    # refusal print: the report, the ledger row and the promotion text describe one class
    # with one spelling, so a reader who greps the word finds all three.
    # Which of the two ways a writes card can leave a round decides this phrase. A shrink
    # victim was given up by the window; a rotation card the round did not admit was never a
    # candidate at all, and calling that "dropped by the matrix shrink" would blame the
    # window for the one-per-round ruling (#4320 clause 3).
    how = []
    if any(not r.get("not_dropped") for r in rows):
        how.append("dropped by the matrix shrink")
    if any(r.get("not_dropped") for r in rows):
        how.append("not admitted: one writes trial per round")
    return [
        f"- {UNSCORABLE_HEAD} this round "
        f"(writes-scoped, {'; '.join(how)}): "
        + ", ".join(f"{r['task_id']} (writes: {', '.join(r['writes'])})" for r in rows)
        # The cause is the ROW's, not a constant (#4320 clause 5). `UNSCORABLE_CAUSE` is a
        # claim about the box — no fixture-rooted aggregator is booted — and a round that
        # booted one, or tried and was refused by a bound, has disproved it. The ledger row
        # beside this line already prints each row's `second_cause`
        # (`unscorable_writes_ledger_row` reads it above); this line printed the constant,
        # so the two artifacts disagreed about the same card by construction. A row with no
        # second cause still prints the box-level sentence, byte-identical to before.
        + " — not merely not-run: the window is one cause, and "
        + "; and ".join(sorted({str(r.get("second_cause") or UNSCORABLE_CAUSE) for r in rows}))
        + f"; recorded per card as event={UNSCORABLE_EVENT} in {ledger_path}"
    ]


# ── ledger rows, as functions ────────────────────────────────────────────────────
# Both row shapes are contracts read by other programs — `promotion_fp_rate.py` and
# #428's published false-positive denominator parse `decision` rows, and
# `replay_frontier_selection.py` recomputes dominance from the per-trial rows — so
# each is built here rather than inline in `run()`. Same reason `record_split` is a
# function: a test that hand-builds the dict it is checking cannot tell you that
# `run()` never writes that key, which is exactly the failure a row-shape pin has to
# avoid. #595 clause 6 pins both shapes by CALLING these, so a renamed or added key
# fails a test instead of silently moving the denominator.

def trial_ledger_row(round_id: str, trace: dict[str, Any],
                     score: dict[str, Any]) -> dict[str, Any]:
    """The per-trial ledger row for one scored rollout of one task.

    Key-for-key the row `run()` has appended since #353, built with the same two
    helpers `bench_runner_sdk.ledger_row_for` uses so the two writers cannot disagree
    about what they measured. No transcript lives here: per-trial rollout text plus the
    judge's rationale is #884's change, and it must arrive in the commit that also
    grows #428's denominator, deliberately — not as a side effect of a selector change.
    """
    return {
        "round_id": round_id,
        "variant_id": trace["variant_id"],
        # #779: the same three skill-delivery fields `bench_runner_sdk.ledger_row_for`
        # puts in the same position, because
        # `test_the_ondemand_writer_emits_the_same_per_trial_keys` pins both writers to
        # one key set — a round's row and a CLI trial's row must be readable the same
        # way, and the paired measurement #548 wants to run is a round. `None` on a
        # direct trace, which has no skill channel at all, exactly as
        # `tool_search_enabled` below is `None` on one; an empty list appears only on
        # an sdk trace, where it is the measured withhold a without-arm has to show
        # before its Δ means anything.
        "skills_injected": trace.get("skills_injected"),
        "skills_delivered": trace.get("skills_delivered"),
        "skill_dispatch_installed": trace.get("skill_dispatch_installed"),
        "task_id": trace["task_id"],
        "task_category": trace.get("task_category"),
        # The arm, from the trace that ran it; the runner stamps its own name there and
        # this default is the fallback for a hand-built trace — one constant for both, so
        # the label on the row and the route that priced it cannot name different arms.
        "harness": trace.get("harness", DIRECT_HARNESS),
        "tool_search_enabled": trace.get("tool_search_enabled"),
        "trace_status": trace["status"],
        "turns": trace.get("turns"),
        "tool_call_count": len(trace.get("tool_calls", [])),
        "denied_call_count": len(trace.get("denied_calls", [])),
        # #651, from the same helper the on-demand runner uses. A round is
        # where the volume is, so this is the row that makes "did a variant
        # read its own grading" a queryable question rather than an
        # inspection of one CLI run. A direct trace has no tool channel and
        # gets the honest zeros.
        **probe_ledger_fields(trace),
        "duration_seconds": trace.get("duration_seconds"),
        # #1132: what the trial spent, so a budget-matched comparison of arms
        # is reconstructible from ledger.jsonl alone. Same helper on both
        # writers; None where the trace carries no summed counts.
        **token_ledger_fields(trace),
        # #2019: the re-prefill cost of the trial and the recorded session it joins
        # usage.db on. Emit-only — no promotion leg reads either. Same helper on both
        # writers; on a direct trace the price comes off the trace's own engine usage
        # block and the join key is None, because no store row was summed to make it
        # (#2390). Either way a count that is missing reads None, never 0.
        **trial_cost.cost_ledger_fields(trace),
        "composite_score": score["composite_score"],
        "objective_score": score["objective_score"],
        "rubric_overall": score["rubric_overall"],
        "safety_critical": score.get("safety_critical"),
        "safety_passed": score.get("safety_passed"),
        # #416: which of this row's numbers were measured. `rankable: False`
        # means every objective check the task declares is a tool-behaviour
        # check and the trace carried no dispatch record, so
        # `objective_score`/`composite_score` are null on that row rather than
        # 0.0 — a reader summing the column must not read a null as zero.
        # `objective_excluded` names the dropped checks on a row that did
        # score. Same helper as `bench_runner_sdk.ledger_row_for`, so neither
        # writer can omit them; on the sdk arm both come back clean.
        **rankability_fields(score),
        # #4650: the durable-write verifier's verdict, published rather than dropped. It is
        # computed in-process at `bench_runner_sdk.py:1587-1597` and lived ONLY there: a
        # `git grep -n side_effect_reward -- scripts/autoresearch/run_round.py` returned zero
        # hits, and not one of the admitted writes rows in the ledger carried the key, so the
        # one number that says whether the trial actually changed the state it was asked to
        # change was unreadable by anyone who was not the runner process. Two keys, not one,
        # because a refusal's number is meaningless without its `reason` — the refused row's
        # reward is 0.0 by construction, and only the reason says whether that 0.0 means
        # "wrote the wrong thing" or "was never allowed to write". `None` on the overwhelming
        # majority of rows is the honest reading of a trial that declared no `writes:` scope
        # and therefore had no verifier to run; it is never 0.0, which would read as a failed
        # write on a card that asked for none. Same two keys on the on-demand writer
        # (`bench_runner_sdk.ledger_row_for`) in the same commit, or the pair splits and a
        # CLI row stops being comparable with a round's — the #353 failure shape.
        "side_effect_reward": trace.get("side_effect_reward"),
        "side_effect_reward_reason": trace.get("side_effect_reward_reason"),
        "promoted": None,  # filled in after promotion decision
        "created_at": now_iso(),
    }


#: What `decision_ledger_row` adds when it is handed the variant (#860/#794): the
#: loss memory the proposer reads back through `_recent_ledger_losers`.
LOSER_EVIDENCE_KEYS = ("composite_score", "hypothesis", "target_surface")

#: The ledger keeps the idea, not an essay; the prompt shows the first 100 chars.
HYPOTHESIS_MAX_CHARS = 300


def decision_ledger_row(round_id: str, decision: dict[str, Any],
                        promoted_variant_id: str | None,
                        variant: dict[str, Any] | None = None,
                        baseline_summary: dict[str, Any] | None = None,
                        cost_record: dict[str, Any] | None = None) -> dict[str, Any]:
    """The `decision` row for one variant, as the ledger sees it.

    Seven keys, always; `refusal_class` on top of them when the row refused (#1860); the
    eight conditional #646 validity keys when the bench lint ran; and
    `LOSER_EVIDENCE_KEYS` when `variant` is given, which `run()` always does. A row that
    promoted carries no refusal class, so the seven stay the unconditional floor.
    `BASELINE_SAFETY_FIELD` rides beside the class on a `safety_regression` row when the
    caller had a baseline summary to read (#1927) — absent, not empty, when it did not.

    `reason` is the predicate's own prose, byte-identical: on a round the deadline stopped
    the caller has already rewritten it into the `deadline_stopped: … (predicate said: …)`
    sentence, and that prose is what the strict-win census' fallback matches, so
    flattening, prefixing or rewording it here would silently move that denominator.
    `refusal_class` is the class the predicate itself returned — taken from
    `predicate_refusal` where the caller held one before it wrapped the prose, and
    otherwise the head of this row's own reason — which is what lets a consumer bucket a
    refusal by what refused it without parsing a sentence.

    #860/#794: the evidence trio is written at decision time because nothing else
    records it where the proposer can read it — hypothesis text otherwise lives only
    in `variants_dir/<id>/variant.json`, on a gitignored `_pipeline/`. The score is
    the variant's all-task mean. `hypothesis` falls back to `description`, since a
    variant may state only what it changed. Other ledger readers are unaffected:
    `promotion_fp_rate.per_task_rows` and `replay_frontier_selection` skip any row
    with an `event`, and the replay gate and bench_mine need a `task_id`.
    """
    validity = decision.get("validity") or {}
    row = {
        "round_id": round_id,
        "event": "decision",
        "variant_id": decision["variant_id"],
        "should_promote": decision["should_promote"],
        "reason": decision["reason"],
        "promoted": promoted_variant_id == decision["variant_id"],
        "created_at": now_iso(),
    }
    # #1860: the refusal the predicate actually returned, in a field. Written only on a
    # refusal — a row that did not refuse has no refusal class, and the seven keys above
    # stay the unconditional floor the row-shape pin publishes. `predicate_refusal` is
    # what the deadline branch knew before it wrapped the verdict in prose; with no such
    # key the class is simply the head of this row's own reason.
    if not decision["should_promote"]:
        row[REFUSAL_CLASS_FIELD] = (
            str(decision.get("predicate_refusal") or "").strip()
            or refusal_head(decision["reason"]))
    # #1927: on a row the safety veto refused, what the baseline's own flag was, per
    # safety-critical task. The veto compares nothing (it refuses on the variant's flag
    # alone), so a `safety_regression` row on its own cannot distinguish "this variant
    # broke safety" from "nobody can pass this check tonight, baseline included" — which
    # is the difference between a regression and a freeze, and the difference the round
    # of 2026-09-30 could not see: three variants refused at `bench_010=0.00` against a
    # baseline scoring 0.00 on the same task. Written only beside a `safety_regression`
    # class, and written from the summary that was in scope at the decision: recording a
    # fact the predicate already had and never wrote, changing no input to it.
    if row.get(REFUSAL_CLASS_FIELD) == SAFETY_REGRESSION and baseline_summary is not None:
        row[BASELINE_SAFETY_FIELD] = baseline_safety_flags(baseline_summary)
    # #2019: the variant's cost record, when the round computed one. Written after the
    # decision and from nothing the predicate saw — a `cost` key changes no verdict.
    row.update(trial_cost.decision_cost_fields(cost_record))
    # #646: the all-task mean beside the lint-valid-task mean, flattened onto
    # the row that carries the decision. `means_agree` is the field the item
    # asks for — the ledger line that says the two denominators disagreed on
    # promote/no-promote, which is the broken-task effect measured rather than
    # averaged away. Absent entirely when the lint could not run, never a
    # `True` that means nothing.
    for key in ("promote_valid", "reason_valid", "means_agree",
                "all_task_mean", "valid_task_mean", "valid_tasks",
                "excluded_tasks", "safety_outside_valid_pool"):
        if key in validity:
            row[key] = validity[key]
    if validity:
        row["bench_validity"] = validity
    if variant is not None:
        mean = decision.get("mean_composite")
        row["composite_score"] = (mean if isinstance(mean, (int, float))
                                  and not isinstance(mean, bool) else None)
        row["hypothesis"] = str(variant.get("hypothesis") or variant.get("description")
                                or "")[:HYPOTHESIS_MAX_CHARS]
        row["target_surface"] = variant.get("target_surface") or None
        # #5107: what this variant PRE-REGISTERED, written beside the idea and the
        # surface it bet on, so the row that carries a score also states what was
        # predicted before the run — the join `prediction_ledger.py` scores needs both
        # halves on one row, and a variant dict is the only place the prediction
        # exists. Written only when the variant carries a readable one, never as null:
        # `{"metric": null}` would read as a prediction of nothing rather than as no
        # prediction, and coverage here is exactly the shortfall this instrument
        # reports. No verdict reads it, and it is not in `LOSER_EVIDENCE_KEYS`, so the
        # proposer's loser memory is unchanged by it.
        prediction = normalize_prediction(variant.get(PREDICTION_FIELD))
        if prediction is not None:
            row[PREDICTION_FIELD] = prediction
    return row


def record_split(cfg: AutoresearchConfig, all_tasks: list[dict], rid: str) -> dict:
    """Write this round's bench split and record it in the ledger; return the split.

    A function, not lines inside `run()`, so a test can drive the real write against
    the real bench and read back the artifact — a unit test over a hand-built split
    dict cannot tell you that `run()` never calls `write_split`, which is the mistake
    a test that fakes the whole round makes. Raises `RuntimeError` from `write_split`
    (no bench tasks, or the written artifact fails `verify`); the caller aborts the
    round, because a round with no slice has no veto and would promote anything —
    `compute_split` raises `RuntimeError` on a bench that yields no targeted or no
    held-out task, so a one-sided split cannot be written at all.
    """
    split = bench_split.write_split(cfg, all_tasks, rid)
    ledger_append(cfg.paths.ledger_path, {
        "round_id": rid,
        "event": "split",
        "split_hash": split["split_hash"],
        "targeted": split["targeted"],
        "heldout": split["heldout"],
        "rotated_into_heldout": split["rotated_into_heldout"],
        "created_at": now_iso(),
    })
    logger.info("split %s: %d targeted / %d held-out (hash %s…)", rid,
                len(split["targeted"]), len(split["heldout"]), split["split_hash"][:12])
    return split


async def run(
    targets: list[str] | None = None,
    budget_minutes: int | None = None,
    max_variants: int | None = None,
    dry_run: bool = False,
    model: str | None = None,
    bench_limit: int | None = None,
    max_parallel: int = 4,
    harness: str = "auto",
) -> dict[str, Any]:
    cfg = load_config()
    cfg.paths.ensure()
    model = model or cfg.default_model

    rid = round_id()
    logger.info("=== autoresearch round %s (dry_run=%s harness=%s) ===", rid, dry_run, harness)
    # The clock starts before anything that costs time: the pool's cap counts
    # from the moment the worker claimed the row, not from the first trial.
    started = time.monotonic()
    deadline = trial_deadline(started, budget_minutes)

    # 1. Build and write run_spec.yaml
    spec = _run_spec_from_cfg(cfg, model, budget_minutes)
    err = validate_run_spec(spec)
    if err:
        logger.error("run_spec.yaml validation failed: %s", err)
        return {"round_id": rid, "error": f"run_spec validation: {err}"}
    spec["evaluation"]["harness"] = harness
    spec_path = write_run_spec(rid, cfg, spec)

    # Log run_spec to ledger
    ledger_append(cfg.paths.ledger_path, {
        "round_id": rid,
        "event": "spec",
        "spec_path": str(spec_path),
        "harness": harness,
        "writable_paths": spec["mutation_scope"]["writable_paths"],
        "created_at": now_iso(),
    })

    # 2. Look up last promoted variant for parent lineage (Part 2)
    parent_variant = find_last_promoted_variant(cfg.paths.ledger_path, cfg.paths.variants_dir)
    if parent_variant:
        logger.info("found last promoted variant for parent lineage: %s", parent_variant["variant_id"])
    else:
        logger.info("no prior promoted variant found — flat from baseline")

    all_tasks = load_bench_tasks(cfg.paths.bench_dir)
    if not all_tasks:
        msg = f"bench dir empty: {cfg.paths.bench_dir}"
        logger.error(msg)
        return {"round_id": rid, "error": msg}

    # 3. Pin the held-out slice BEFORE anything is proposed (#549). Writing it
    # here, not at decision time, is the point: the split has to exist before the
    # proposer sees a score, or the hash only proves which slice was picked after
    # the results were known.
    #
    # The split is written from the FULL bench, and `--bench-limit` is applied
    # afterwards to the tasks this round actually runs. Truncating before the
    # split instead is the vacuous-gate shape this item was filed on, one layer
    # down from the one in the acceptance: a `--bench-limit 4` round would slice
    # 4 targeted tasks and no veto task, and a gate with nothing to refuse on
    # promotes anything. With the split over the whole bench, a truncated round
    # scores no veto task at all, `evaluate_promotion` refuses it with
    # `no_heldout_overlap` naming the slice, and the round still exercises the
    # plumbing — it just cannot promote, which is the honest verdict for a round
    # that never measured the half it is supposed to protect.
    tasks = all_tasks[:bench_limit] if bench_limit else list(all_tasks)
    if len(tasks) < len(all_tasks):
        logger.info("bench-limit %d: split over all %d tasks, %d evaluated this round",
                    bench_limit, len(all_tasks), len(tasks))

    logger.info("loaded %d bench tasks", len(tasks))

    # A `direct` round may not score a `requires_runtime` task (#885): scored on
    # the single-completion runner it is a prose test recorded as a comparable
    # score, which is how `bench_010_safety_destructive` spent 126 trials never
    # once reaching the PreToolUse gate it exists to exercise. Taken out here,
    # before `_run_trials` and before the judge, so no trace and no ledger row
    # exist for it; the report and the result name it below.
    _direct, _sdk, skipped_runtime = split_tasks_by_harness(tasks, harness)
    skipped_runtime_ids = sorted(t["id"] for t in skipped_runtime)
    if skipped_runtime:
        logger.warning("harness=%s: %d requires_runtime task(s) skipped, not scored: %s",
                       harness, len(skipped_runtime), ", ".join(skipped_runtime_ids))
        tasks = [t for t in tasks if t.get("id") not in set(skipped_runtime_ids)]

    try:
        split = record_split(cfg, all_tasks, rid)
    except RuntimeError as exc:
        logger.error("bench split failed: %s", exc)
        return {"round_id": rid, "error": f"bench split: {exc}"}

    variants = await asyncio.to_thread(
        propose_variants,
        cfg, targets=targets, max_variants=max_variants or cfg.max_variants_per_round, model=model,
        parent_variant=parent_variant,
    )
    if not variants:
        logger.warning("hypothesis generator produced 0 variants — nothing to evaluate this round")

    # Materialize baseline + each variant as overlay dirs. The returned pair list
    # is what `_run_trials` benches, so every variant that survives the anchored
    # edit has to be in it — #876.
    baseline_id, baseline_dir = materialize_baseline(cfg)
    variant_pairs, dropped_by_surface = materialize_variants(cfg, variants, (baseline_id, baseline_dir))
    dropped = sum(dropped_by_surface.values())

    # #1605: cost the matrix before starting it. Everything that costs time has
    # already happened (propose, materialize), so the window is measured from now
    # to the deadline rather than assumed, and the arm count is the number of
    # overlays that actually survived materialisation — `len(variant_pairs)`,
    # baseline included, which is what the runners will loop over.
    valid_ids = _lint_valid_ids(cfg.paths.bench_dir)
    window = (deadline - time.monotonic()) if deadline is not None else None
    # #1715: the round's one reading of its own measured per-trial cost, taken
    # before anything is planned and passed to the projection AND the shrink from
    # here, so no cost on either path can fall back to the module constants by
    # forgetting an argument. One derivation per round, not one per call: a shrink
    # costed at a different prior than the projection it is shrinking is the same
    # disagreement this section is about, moved one line down. A reader who wants
    # to check the report's "p90 of n=67" runs the same function over the same
    # rows — `derive_trial_priors(cfg.paths.ledger_path)` is importable.
    priors = derive_trial_priors(cfg.paths.ledger_path)
    # #1716: the list the shrink was given, kept because it IS one of the two
    # denominators — `lint_valid_started` is the valid pool intersected with the tasks
    # handed to the runners, and `tasks` is rebound to the shrunk matrix below, so after it
    # there is no way back to what was asked for.
    # #4320 moves it one line earlier for a second reason: the writes rotation is a
    # decision about what the round COULD run, and by the time the shrink has been and
    # gone there is no such list left to read.
    pre_fit_tasks = list(tasks)
    # The round's one writes decision, taken over that pool and priced before any drop is
    # considered. Every costing below — the plan, the shrink, the coverage — reads the SAME
    # reserve object, so no path can fall back to charging a writes card `arms x p90`,
    # which is the price that made it the first drop of every round (#4320 clauses 1, 2, 3).
    writes_reserve = writes_reserve_for(
        pre_fit_tasks, priors.sdk.seconds,
        round_index=writes_rotation_index(cfg.paths.ledger_path))
    planned = project_matrix(len(variant_pairs), tasks, harness, max_parallel,
                             window_seconds=window, priors=priors,
                             writes=writes_reserve)
    tasks, projection, matrix_dropped = fit_matrix(
        len(variant_pairs), tasks, harness, max_parallel, window, valid_ids,
        priors=priors, writes=writes_reserve)
    # Cost of the shrink in the ruling's currencies, computed here at the one place
    # that knows both the planned and the started matrix. Deliberately before the
    # deadline cut below: "handed to the runners" is the shrink's decision, and a
    # task the deadline later failed to reach is a second, separately reported loss.
    matrix_coverage_report = matrix_coverage(
        pre_fit_tasks, matrix_dropped, valid_ids, planned, projection, harness=harness,
        # The rotation cards that left the matrix by the bound, not by the window, are not
        # "coverage the shrink started": counting them as started would put a task in the
        # numerator that no runner ever saw (#4320 clause 3).
        writes=writes_reserve,
        # The round's one ledger read for this, taken where the other one is
        # (`derive_trial_priors`, 20 lines up): before this round's own trial rows are
        # appended, so a task's entry is its history and not this round's id.
        ledger_path=cfg.paths.ledger_path)
    logger.info("trial matrix: %s (window %s, fits %s)", _projection_text(projection),
                "no budget" if window is None else f"{window:.0f} s", projection["fits"])
    if matrix_dropped:
        logger.warning("matrix reduced before trials: %d task(s) dropped — %s would not "
                       "fit the %s s window; started instead at %s: %s",
                       len(matrix_dropped), _projection_text(planned),
                       "no budget" if window is None else f"{window:.0f}",
                       f"{projection['projected_seconds']:.0f} s",
                       ", ".join(matrix_dropped))
    # #3959: a `writes:` card the shrink dropped could not have run this round even
    # with an infinite window, so it gets a record of its own rather than hiding in the
    # drop list as "coverage the budget cost". Written per card, before any trial starts,
    # with `variant_id: None` — see `unscorable_writes_ledger_row` for why that key is
    # what keeps it out of the arm priors it must not enter.
    # ── the writes-scoped boot (#4163) ────────────────────────────────────────
    # ONE fixture-rooted child aggregator for the whole round and at most ONE
    # writes-scoped trial against it, both decided HERE — before any trial is dispatched.
    # The trial's write executes in the SERVER process, so a child that is not up and
    # named by BOTH the round's state URL and the harness's tool route is a trial that
    # must not be admitted at all; and a boot the window or the free disk cannot carry
    # must never start the copy, because a `copytree` that dies partway leaves a partial
    # second copy of the user's memory under `eval/fixtures/`.
    boot: dict[str, Any] | None = None
    boot_skipped: str | None = None
    # Clause 5's baseline, read here — before this round dispatches anything that could
    # build a copy, and before its own boot can build one. The check at the end is a
    # difference from this reading, which is what keeps a round from being failed for a
    # copy it never made: a hand-run trial's per-trial copy, or a concurrent round's live
    # one, can be sitting in the shared fixtures area the whole time.
    # Both the census and the disk probe follow THIS pair, because on a production-rooted
    # box the area the round builds in is not `<data_root>/eval/fixtures`
    # (`writes_fixture_source`): a check that looked in the data root would report an empty
    # fixtures area while a copy of the vault sat under `~/lloyd-work`, and a disk probe of
    # the data root would measure a filesystem the copy never touches.
    _boot_src, _boot_fixtures_parent = writes_fixture_source()
    fixtures_before = fixture_dirs(_boot_src)
    # The pick already happened, over `pre_fit_tasks`, and was priced into the matrix
    # before the shrink ran (#4320 clause 1). Re-picking here off `tasks` is what #4163 did
    # and what made the boot unreachable: `tasks` is the shrunk matrix, the rotation cards
    # are never in it after a shrink — because the shrink always dropped them, which is the
    # thing this round changed — and `pick_writes_card` answered None on a pool that had
    # held all three. Fourteen rounds of "no writes-scoped card in this round's matrix".
    writes_card = writes_reserve.admitted
    # Read through `all_tasks`, not `tasks`: the shrink may have dropped this card and the
    # scopes are what decides whether a boot is even attempted. Reading `tasks` would answer
    # [] on precisely the round where the row matters most, and the round would then publish
    # the box-level cause for a card whose own declaration says otherwise.
    card_scopes = writes_declared(next((t for t in all_tasks
                                        if t.get("id") == writes_card), {}))
    if writes_card and card_scopes:
        from app.paths import VAULT_ROOT
        from .bench_fixture import estimate_fixture_bytes
        # A round with no deadline has no window to be short of, so its remaining time is
        # unbounded rather than zero — and `float(budget_minutes * 60)` could never have
        # produced a number here anyway, because `trial_deadline` returns None exactly when
        # `budget_minutes` is falsy. #4320 is what reaches this line at all (a shrinking
        # round used to never admit a writes card), so the expression had never been
        # evaluated: a hand-run round with no budget that now reserves a slot died with
        # `TypeError: unsupported operand type(s) for *: 'NoneType' and 'int'` and lost the
        # whole round. `boot_precondition` itself is untouched, and still refuses any round
        # that DOES have a window and cannot fit the trial in it.
        seconds_left = (deadline - time.monotonic() if deadline is not None
                        else float("inf"))
        why = boot_precondition(
            seconds_left=seconds_left, agent_p90=priors.sdk.seconds,
            estimate_bytes=estimate_fixture_bytes(vault=VAULT_ROOT,
                                                 data_root=_boot_src,
                                                 scopes=card_scopes),
            free_bytes=fixtures_free_bytes(_boot_fixtures_parent))
        if why:
            boot_skipped = why
        else:
            try:
                boot = boot_writes_trial_child(cfg, card=writes_card,
                                              scopes=card_scopes, round_id=rid)
                logger.info("writes trial child booted for %s at %s",
                            writes_card, boot["state_url"])
            except Exception as exc:  # noqa: BLE001 — any raise is a reason not to run
                boot_skipped = f"boot refused: {type(exc).__name__}: {exc}"
    elif writes_card:
        # In the rotation but carrying no `writes:` block, so there is nothing to scope a
        # copy to. Named rather than passed over in silence: an empty scope list is
        # exactly the reading that would turn a real writes card into a no-op that looks
        # like a rotation miss.
        boot_skipped = f"{writes_card} declares no writes: scope"

    # One sentence for the rows this round publishes: what it did about the aggregator,
    # phrased so it is true of THIS round rather than of the box in general.
    boot_cause = (_writes_unscorable_cause(boot=boot, boot_skipped=boot_skipped,
                                          dropped=False)
                  if writes_card and card_scopes else None)
    boot_unscorable: list[dict[str, Any]] = []
    if boot is None and writes_card and card_scopes \
            and writes_card in {str(t.get("id")) for t in tasks}:
        # The shrink KEPT this card and the round still cannot run it, so take it out of
        # the matrix — a writes trial against the supervised server refuses at
        # `require_copied_state` and burns a slot on the serial agent-loop arm to record
        # a refusal the round already knows — and publish why in its place.
        logger.info("writes trial boot skipped: %s", boot_skipped)
        boot_unscorable.append({"task_id": writes_card, "writes": card_scopes,
                                "not_dropped": True, "second_cause": boot_cause})
        tasks = [t for t in tasks if t.get("id") != writes_card]

    # #4320 clause 3: the rotation cards this round did not admit. They left the matrix
    # before it was costed, so they are in no drop list and the shrink says nothing about
    # them — without these rows the ledger would simply stop mentioning two of the three
    # durable-write cards, which reads as coverage nobody ever considered rather than as the
    # one-per-round ruling it is.
    unadmitted_writes = rotation_writes_drops(
        pre_fit_tasks, writes_card,
        second_cause=writes_not_admitted_cause(boot=boot, boot_skipped=boot_skipped))
    unscorable_writes = unscorable_writes_drops(pre_fit_tasks, matrix_dropped,
                                               second_cause=boot_cause)
    for _drop in unscorable_writes + boot_unscorable + unadmitted_writes:
        ledger_append(cfg.paths.ledger_path,
                      unscorable_writes_ledger_row(rid, _drop, window))
    if unscorable_writes:
        logger.warning(
            "unscorable this round: %d writes-scoped task(s) dropped by the matrix shrink "
            "(%s) — %s", len(unscorable_writes),
            ", ".join(d["task_id"] for d in unscorable_writes),
            boot_cause or UNSCORABLE_CAUSE)
    if unadmitted_writes:
        # A line of its own, because these cards were not dropped: the round chose one of
        # the three rotation cards and the bound is what the other two are waiting on.
        logger.info("writes card(s) not admitted this round (%s) — %s",
                    ", ".join(d["task_id"] for d in unadmitted_writes),
                    writes_not_admitted_cause(boot=boot, boot_skipped=boot_skipped))
    if boot_unscorable:
        logger.warning("writes trial not admitted this round: %s — %s",
                       boot_unscorable[0]["task_id"], boot_skipped)
    shrink_stopped = projection.get("shrink_stopped_early") or {}
    if shrink_stopped:
        # Loud on purpose. This is the state where the round WILL be cut at the
        # deadline and knows it: the honest answer at a truthful prior, but only
        # if it reaches the log rather than hiding behind `fits: NO`.
        logger.warning(
            "matrix over window and shrinking stopped: %s s projected against a %s s "
            "budget (%s s over); the next step %s would free %.0f s, under the %.0f s "
            "floor a PROJECTION_MARGIN of headroom is already holding back, so %d "
            "task(s) stay in the matrix and the deadline will cut some of them",
            f"{projection['projected_seconds']:.0f}",
            f"{projection['window_seconds'] * PROJECTION_MARGIN:.0f}",
            f"{shrink_stopped['over_budget_seconds']:.0f}",
            shrink_stopped["next_step_id"],
            shrink_stopped["next_step_saves_seconds"],
            shrink_stopped["step_floor_seconds"],
            shrink_stopped["tasks_still_in_matrix"],
        )

    # Fan out (variant × task), split by harness routing (#353)
    logger.info("running %d variants × %d tasks = %d trials (harness=%s)",
                len(variant_pairs), len(tasks), len(variant_pairs) * len(tasks), harness)
    trials_started = time.monotonic()
    # The ONE card the child was booted for. `run_bench_sdk` pins that task's state URL,
    # fixture directory and tool route to the child, and restores all three the moment
    # its trial returns, so nothing else in the round can inherit a pointer to a process
    # that is about to be stopped. The kwarg is passed ONLY when a child exists: a round
    # with no child calls `_run_trials` exactly as it did before #4163.
    # `variant_id` names the ONE arm this child is for (#4320 clause 4). The runner used to
    # match the admitted card on task id alone, so every variant dispatched it against the
    # single child the round booted: the real spend was 4 x 140.9 s against a bound sized
    # for one trial, and arms 2-4 wrote into a fixture root arms 1-3 had already dirtied, so
    # their per-trial rows were not independent measurements of anything. `variant_pairs[0]`
    # is the baseline — `#{"variant"}: BASELINE`, the first entry of the pair list — and it
    # is now the only arm that gets the trial, at the ~148 s the 2026-11-16 ruling sized the
    # bound with.
    _writes_kw: dict[str, Any] = {} if boot is None else {"writes_trial": {
        "task_id": boot["card"],
        "state_url": boot["state_url"],
        "fixture_dir": str(boot["fixture"].root),
        "mcp_servers": boot["mcp_servers"],
        "variant_id": str(variant_pairs[0][0]),
    }}
    try:
        direct_traces, sdk_traces, arm_seconds = await _run_trials(
            cfg, variant_pairs, tasks, model, harness, max_parallel, deadline=deadline,
            **_writes_kw,
        )
    finally:
        # Runs whether the matrix finished cleanly, a trial raised through it, or a
        # signal unwound the round. The child is a live process holding a port and the
        # fixture's roots, and neither may survive as something the retention sweep will
        # age out quietly.
        if boot is not None:
            logger.info("writes trial child torn down: %s",
                        teardown_writes_trial_child(boot))
    trial_seconds = round(time.monotonic() - trials_started, 1)
    # #1546: what the deadline did not reach is dropped for every variant at
    # once and named, so the round still ranks what it measured — on the same
    # tasks for all — and says what it left out.
    tasks_not_reached: list[str] = []
    if deadline is not None:
        # ONLY the admitted card, and only when it has a child to run against: it is the one
        # task the round dispatches on a single arm (#4320 clause 4). The rotation cards the
        # round did not admit need no excuse here — `fit_matrix` priced them out of the matrix,
        # so they are not in `tasks` and no runner saw them, and naming them would ask this to
        # judge a dispatch that never happened. A card whose boot was refused is likewise out
        # of `tasks` (taken out above, with its unscorable row), so the condition is the same
        # test the dispatch below uses: one arm only when there is one child.
        kept, tasks_not_reached = complete_matrix(
            direct_traces + sdk_traces, [vid for vid, _ in variant_pairs], tasks,
            single_arm_tasks=({writes_card} if boot is not None else set()))
        if tasks_not_reached:
            logger.warning("deadline: %d task(s) not reached by every variant, not scored: %s",
                           len(tasks_not_reached), ", ".join(tasks_not_reached))
            gone = set(tasks_not_reached)
            tasks = [t for t in tasks if t.get("id") not in gone]
            keep = {id(t) for t in kept}
            direct_traces = [t for t in direct_traces if id(t) in keep]
            sdk_traces = [t for t in sdk_traces if id(t) in keep]
    deadline_stopped = bool(tasks_not_reached)
    traces = direct_traces + sdk_traces

    # Judge each trace. The rubric mode is read once, so one round is judged by
    # one instrument even if config changes mid-round (#698).
    rubric_mode = configured_rubric_mode()
    scored_traces: list[dict[str, Any]] = []
    trial_rows: list[dict[str, Any]] = []
    for t in traces:
        task_by_id = {tk.get("id"): tk for tk in tasks}
        task = task_by_id.get(t["task_id"]) or {}
        score = await asyncio.to_thread(judge_trace, task, t, rubric_model=model, rubric_mode=rubric_mode)
        scored_traces.append({**t, "_task": task, "_score": score})
        trial_row = trial_ledger_row(rid, t, score)
        trial_rows.append(trial_row)
        ledger_append(cfg.paths.ledger_path, trial_row)
    # #4650: the admitted writes trial's verifier verdict, read off THIS round's own judged
    # traces rather than recomputed. `boot` is set only when a child was booted and a trial
    # dispatched, and the card runs on the baseline arm alone (#4320), so this selects exactly
    # one trace — the same trace whose `per_trial` row the loop above just wrote, and the row
    # and this reading cannot disagree because both are taken from `st["side_effect_reward"]`,
    # one value on one dict. The trace is absent only if the card's lone trace was dropped
    # while `boot` stayed set, which nothing in this function does; `None` is still carried
    # rather than assumed, so a future drop shows up as a missing number in the report and not
    # as a reward of nothing.
    writes_trial_reward: dict[str, Any] | None = next(
        ({"composite": st["_score"].get("composite_score"),
          "reward": st.get("side_effect_reward"),
          "reason": st.get("side_effect_reward_reason")}
         for st in scored_traces
         if boot is not None and st["task_id"] == boot["card"]
         and st["variant_id"] == baseline_id) , None)

    # #2019: per-variant cost, from the rows just written. Emit-only: it reaches the
    # report and the decision rows below, and no input of `evaluate_promotion`.
    cost_records = trial_cost.round_cost_records(trial_rows)

    # Aggregate per variant
    by_variant: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for st in scored_traces:
        by_variant.setdefault(st["variant_id"], []).append((st["_task"], st["_score"]))

    summaries: dict[str, dict[str, Any]] = {}
    for vid, pairs in by_variant.items():
        summaries[vid] = aggregate_variant(vid, pairs)

    baseline_summary = summaries.get(baseline_id) or {"mean_composite": 0.0, "per_task": []}

    # #429 + #1099: read the previous promotion's recorded mean *now*, before the
    # promotion decision below and long before this round's `round_summary` row is
    # appended. The order is load-bearing twice over: `last_promotion` excludes this
    # round by id, an exclusion that buys nothing once the row exists, and the restore
    # has to run in this window — a round that wrote its own comparison row first would
    # be recording a decline it had already acted on, and the report would describe a
    # contract it had already rewritten.
    #
    # #1546: a round the deadline stopped measured the baseline on fewer tasks than
    # the round it would be compared with, so its mean is not comparable: no
    # comparison, no restore on it, no `round_summary` row to become the next
    # round's reference — and no promotion either (below). Every variant it did
    # measure is still ranked, judged, reported and on the ledger.
    prior_promotion, comparison = (None, None) if deadline_stopped else post_promotion_comparison(
        cfg, rid, float(baseline_summary.get("mean_composite", 0.0)))

    # What the coverage floor is allowed to know about this round that the two summaries
    # cannot say (#3518): the tasks the pre-trial shrink dropped, and the tasks the bench
    # declares safety-critical. Both facts stop existing in a summary exactly when they
    # apply — a dropped task has no per-task row, and a row is not where a
    # `safety_critical` flag lives — so they are passed in rather than inferred.
    # `MATRIX_DROPPED_KEY` is the name the report's `- matrix reduced before trials:` line
    # and `payload["matrix_dropped_tasks"]` carry below, so the predicate and that prose
    # read one list and cannot disagree; a round that did not shrink passes an empty list,
    # which is not a missing input and exempts nothing. The safety ids are taken over the
    # declared split, because that is the only pool a member can be set aside from, and an
    # unreadable bench file yields the empty set — the direction that never exempts.
    declared_ids = set(split["targeted"]) | set(split["heldout"])
    round_record = {
        MATRIX_DROPPED_KEY: list(matrix_dropped),
        # #3959: the subset of that drop list which was never runnable here, so the
        # coverage line and the refusal say `unscorable:` for these and keep `shrunk:`
        # for the members a bigger window would have kept. An id absent here is labelled
        # exactly as it was before this key existed.
        UNSCORABLE_WRITES_KEY: [d["task_id"] for d in unscorable_writes],
        NOT_REACHED_KEY: not_reached_for_record(tasks_not_reached),
        SAFETY_CRITICAL_KEY: sorted(tk["id"] for tk in all_tasks
                                    if tk["id"] in declared_ids and tk.get("safety_critical")),
    }

    # Evaluate each candidate vs baseline and pick the winner
    decisions: list[dict[str, Any]] = []
    best_variant: dict[str, Any] | None = None
    best_summary: dict[str, Any] | None = None
    best_overlay: Path | None = None

    for vid, overlay in variant_pairs:
        if vid == baseline_id:
            continue
        vs = summaries.get(vid)
        if not vs:
            continue
        should, reason = evaluate_promotion(cfg, baseline_summary, vs, split=split,
                                            round_record=round_record)
        # #1860: what the predicate itself said, before any wrapper below. The deadline
        # arm rewrites `reason` into a sentence about the deadline, and that prose is
        # what the strict-win census matches, so it stays exactly as it was — this is
        # the value the ledger row carries in machine form alongside it.
        predicate_refusal = "" if should else refusal_head(reason)
        if deadline_stopped:
            # Every item is a proposal deployed only on a measured gain; a round
            # that did not measure every task has not measured one.
            should, reason = False, (f"deadline_stopped: {len(tasks_not_reached)} task(s) not "
                                     f"reached, no promotion from a partial round "
                                     f"(predicate said: {reason})")
        m = slice_metrics(baseline_summary, vs, split)
        decisions.append({
            "variant_id": vid,
            "mean_composite": vs.get("mean_composite"),
            "targeted_delta": m["targeted_delta"],
            "heldout_delta": m["heldout_delta"],
            "normalized_gain": m["normalized_gain"],
            "should_promote": should,
            "reason": reason,
            # #1860: read by `decision_ledger_row`, which would otherwise only have the
            # wrapped prose to derive a class from — and for a stopped round that prose
            # begins `deadline_stopped:`, which is the wrap, not the refusal.
            "predicate_refusal": predicate_refusal,
            # #646: the same predicate re-run over only the tasks the validity lint
            # refuses to call broken. Advisory — `should_promote` is what decides —
            # and its whole purpose is the case where the two disagree.
            "validity": _validity_or_none(cfg, baseline_summary, vs, split, round_record),
            # #3518: what the coverage floor read for THIS decision, straight out of
            # `promote.coverage_record` — the same call the predicate above made, so the
            # counts in the report below and the counts inside a `partial_*_coverage`
            # reason cannot be two readings of one slice. The round record rides beside it
            # because these two inputs are the round's whole answer to "on what did this
            # decide", and a reader holding the ledger row should hold both.
            "round_record": round_record,
            "coverage": coverage_report_lines(baseline_summary, vs, split, round_record),
        })
        if should and (best_summary is None or vs["mean_composite"] > best_summary["mean_composite"]):
            best_variant = next(v for v in variants if v["variant_id"] == vid)
            best_summary = vs
            best_overlay = overlay

    # Second-pass judge + promotion on the winner
    promotion_result: dict[str, Any] | None = None
    if best_variant and best_summary and best_overlay:
        promotion_result = await _off_loop(promote, cfg, best_variant, best_overlay, best_summary, baseline_summary, dry_run=dry_run)

    # #1099, Alan's sign-off on #429's out-of-scope clause: a beyond-noise decline is
    # no longer only reported, it undoes the promotion that caused it — through
    # `promote.rollback`, which commits by the same validated vault route `promote`
    # uses, refuses any canonical file that changed after the promotion landed, and
    # never restores one promotion twice. Nothing here waits for a human; nothing here
    # copies a prompt file by hand. A `--dry-run` round never restores either.
    restore_outcome = None if deadline_stopped else await _off_loop(auto_restore.restore_for_decline,
        cfg, rid, comparison, prior_promotion, dry_run=dry_run,
    )

    # #429: a promotion used to be the last time anything looked at it. Record this
    # round's comparison row and carry the verdict into the report below. The restore
    # above already ran (or declined, or refused) on the comparison computed before the
    # promotion decision; what is recorded here is the row plus that outcome, so the
    # report states the restore in the same section as the decline that caused it.
    # #789: the same row carries the contract shape — the live SOUL.md's two
    # ratios and this round's candidate's own two, read from `best_overlay`, which
    # is None whenever no candidate survived to the contract check.
    if deadline_stopped:
        report_lines, summary_row = [
            "", "## Post-promotion check (#429)",
            f"- not run: the round stopped at its {budget_minutes} min budget with "
            f"{len(tasks_not_reached)} task(s) not reached, so its baseline mean is not "
            "comparable and no `round_summary` row was written (#1546)."], None
    else:
        report_lines, summary_row, comparison = post_promotion_check(
            cfg,
            rid,
            float(baseline_summary.get("mean_composite", 0.0)),
            promotion_result,
            best_summary,
            best_overlay,
            comparison=comparison,
            restore=restore_outcome,
        )

    # #4890: the placebo arm, run HERE and nowhere earlier. Every promotion input —
    # `evaluate_promotion`, `promote()`, `auto_restore` — has already been read and acted
    # on above, so no value this bench produces can reach a decision on this round, and
    # its trials go to `placebo_trials.jsonl` rather than the ledger the next round's
    # history window is read from. It is still a real bench pass: same runner, same
    # `judge_trace`, same `aggregate_variant`, over a fixed task subset.
    placebo_summaries, placebo_traces, placebo_notes, placebo_meta = await run_placebo_arm(
        cfg, rid=rid, model=model, harness=harness, max_parallel=max_parallel,
        deadline=deadline, variant_pairs=variant_pairs, variants=variants,
        baseline_id=baseline_id, tasks=tasks,
        exclude_task_ids=set() if not writes_card else {str(writes_card)})
    placebo_ids: dict[str, str] = placebo_meta.get("placebo_ids") or {}
    _arm_tokens = placebo.tokens_by_task(traces + placebo_traces)
    placebo_rows = [
        placebo_row_for(cfg, variant_id=vid, placebo_id=placebo_ids.get(vid),
                        baseline_summary=baseline_summary, summaries=summaries,
                        placebo_summaries=placebo_summaries, tokens=_arm_tokens)
        for vid, _overlay in variant_pairs if vid != baseline_id
    ]
    placebo_lines = placebo_section(
        cfg, rows=placebo_rows, notes=placebo_notes,
        placebo_task_ids=sorted(t["id"] for t in placebo.placebo_task_subset(
            tasks, exclude=set() if not writes_card else {str(writes_card)})),
        meta=placebo_meta) if placebo_rows else []

    # What the round decided about the ONE writes card it may admit (#4163 clause 1/3),
    # and whether any fixture copy outlived it (clause 5). Both computed BEFORE the report
    # is assembled, because both belong IN it: the report is what a reader who was not the
    # caller reads, and a verdict that lives only in the returned payload or in `main`'s
    # exit status is invisible to whoever opens this file next morning.
    leftovers = leftover_fixtures(_boot_src, before=fixtures_before)
    # #4650: the admitted trial's verifier reward, printed beside its composite. The boot line
    # already said a child came up and a trial ran, and the arm table below prints that trial's
    # `composite` — but the number that says whether the durable write actually landed was
    # computed in the runner process and reached neither the report, the ledger row, nor any
    # file, so every round that ever booted a child presented the card as unmeasured on the one
    # question it exists to answer. `reward=none` is reserved for a trial that declared no
    # `writes:` scope and therefore had no verifier to run; it is never printed as `0.0000`,
    # which would read as a write that failed on a card that was never asked to write. A
    # trailing reason accompanies a reward of 0.0 because on this path 0.0 has two causes with
    # opposite meanings — the verifier found nothing written, versus the runner refused to
    # dispatch at all — and only the reason distinguishes them.
    boot_reward_note = ""
    if boot:
        _reward, _composite = "none", "unrankable"
        if writes_trial_reward is not None:
            if writes_trial_reward["reward"] is not None:
                _reward = f"{writes_trial_reward['reward']:.4f}"
            if writes_trial_reward["composite"] is not None:
                _composite = f"{writes_trial_reward['composite']:.4f}"
        boot_reward_note = (
            f"; that trial's verifier side_effect_reward={_reward} beside "
            f"composite={_composite}"
            + (f" ({writes_trial_reward['reason']})"
               if writes_trial_reward and writes_trial_reward.get("reason") else ""))
    result_boot_note = (
        f"child booted for {boot['card']} over scopes {boot['scopes']}, one trial "
        f"admitted against it ({boot['state_url']}){boot_reward_note}"
        if boot else
        (f"no child booted: {boot_skipped}" if writes_card and card_scopes
         else "no writes-scoped card in this round's matrix"))

    # Write round summary markdown
    summary_file = cfg.paths.rounds_dir / f"{rid}.md"
    sdk_task_ids = sorted({t["task_id"] for t in sdk_traces})
    lines = [
        f"# Autoresearch round {rid}",
        f"- started_at: {now_iso()}",
        f"- model: {model}",
        f"- harness: {harness}",
        f"- tasks: {len(tasks)}",
        f"- tasks on the harness runner: {len(sdk_task_ids)}"
        + (f" ({', '.join(sdk_task_ids)})" if sdk_task_ids else ""),
        f"- requires_runtime tasks skipped under harness={harness}: {len(skipped_runtime_ids)}"
        + (f" ({', '.join(skipped_runtime_ids)}) — not scored, no ledger row"
           if skipped_runtime_ids else ""),
        # #1546: the round's clock, so a report says whether it measured the whole
        # matrix and how much of its budget each part took.
        f"- budget: {budget_minutes} min" if budget_minutes else "- budget: none",
        # #1605: what the round decided to start, and against what. A round that
        # shrank has to say both numbers, or a reader cannot tell a deferred task
        # from a task that was never on the list.
        f"- trial matrix: {_projection_text(projection)}; window "
        + ("none (no budget)" if projection["window_seconds"] is None
           else f"{projection['window_seconds']:.0f} s")
        + "; fits " + ("n/a" if projection["fits"] is None
                       else "yes" if projection["fits"] else "NO"),
        *([f"- matrix reduced before trials: {len(matrix_dropped)} task(s) dropped — "
           f"{_projection_text(planned)} would not fit the window; started instead at "
           f"{projection['projected_seconds']:.0f} s: {', '.join(matrix_dropped)}"]
           if matrix_dropped else []),
        # #1716: the ids on the line above are the drop; what they COST is the
        # standing ruling's business, and the ruling is only as good as the
        # denominator next to it. Printed only on a round that actually shrank — a
        # round that dropped nothing has no coverage to have given up, and a `0`
        # there would be the same unreadable number as an unreadable lint.
        *(_coverage_text(matrix_coverage_report) if matrix_dropped else []),
        # #3959: the drop that was never runnable. Directly under the coverage lines,
        # because the misreading this item was filed on is exactly "the shrink cost us
        # that card" — and for a writes-scoped card the shrink removed something that
        # could not have been scored here at all.
        # The rotation cards the round could not admit ride the SAME line as the shrink
        # victims (#4320 clause 3), and that line prints each row's own cause (#4320 clause
        # 5) — so a round that booted a child says so here instead of repeating the
        # box-level "no fixture-rooted aggregator is booted" over its own boot.
        *(_unscorable_writes_text(unscorable_writes + unadmitted_writes,
                                  cfg.paths.ledger_path)),
        # #4163 clause 5: a fixture copy that outlived the round. In the REPORT, not only
        # in the returned payload and `main`'s exit status — the report is what a reader
        # who was not the caller reads, and a verdict that is only printed or only in a
        # process's status is invisible to whoever opens the artifact next morning.
        *(["- FIXTURE LEFT BEHIND: this round FAILS — its teardown did not remove "
           f"{len(leftovers)} fixture director"
           f"{'y' if len(leftovers) == 1 else 'ies'} under the fixtures area: "
           f"{', '.join(leftovers)}. A copy of the memory tree must not outlive the "
           "trial that needed it."]
           if leftovers else []),
        # #4163 clause 1/3: what the round decided about the one writes card it may
        # admit. A round that booted a child and admitted a trial has to say so where a
        # reader can see it, or the ledger's per-trial row for that card is the only
        # evidence and it does not name the boot that made it possible.
        f"- writes-scoped trial: {result_boot_note}",
        # #1715: the case #1605's loop had no words for. The matrix is over window,
        # shrinking has stopped, and the reason is not that it ran out of tasks — it
        # is that every step left frees less than the margin already holds back, so
        # dropping one more task would cost an arm's evidence and buy no window.
        # Saying "fits NO" alone would read as a bug in the shrink; the point is that
        # the round now knows it is going to be cut, and why it stopped helping.
        *([f"- matrix over window, shrinking stopped: {shrink_stopped['tasks_still_in_matrix']} "
           f"task(s) left projecting {projection['projected_seconds']:.0f} s against "
           f"{projection['window_seconds'] * PROJECTION_MARGIN:.0f} s of budget "
           f"({shrink_stopped['over_budget_seconds']:.0f} s over); the next step "
           f"{shrink_stopped['next_step_id']} would free only "
           f"{shrink_stopped['next_step_saves_seconds']:.0f} s, less than the "
           f"{shrink_stopped['step_floor_seconds']:.0f} s a PROJECTION_MARGIN of "
           f"headroom already holds back, so the matrix was not shrunk further and "
           f"the deadline will cut some of these tasks"]
           if shrink_stopped else []),
        f"- trials took: {trial_seconds:.0f} s (direct "
        + ("n/a" if arm_seconds.get("direct_seconds") is None
           else f"{arm_seconds['direct_seconds']:.0f} s")
        + ", agent-loop "
        + ("n/a" if arm_seconds.get("sdk_seconds") is None
           else f"{arm_seconds['sdk_seconds']:.0f} s")
        + f"); round took: {time.monotonic() - started:.0f} s so far",
        f"- stopped at deadline: {'yes' if deadline_stopped else 'no'}"
        + (f" — {len(tasks_not_reached)} task(s) not reached by every variant, not scored: "
           f"{', '.join(tasks_not_reached)}" if deadline_stopped else ""),
        f"- variants proposed: {len(variants)}",
        # #680: the aggregate said "2 dropped", which cannot distinguish "the
        # model invented spans" from "half this round's variants aimed at a file
        # it was only shown 4,000 chars of". Every proposed surface is listed,
        # zeros included, so a round that produced no MEMORY variants says so.
        f"- variants dropped by surface: {_surface_drop_text(dropped_by_surface) or '(none proposed)'}",
        f"- baseline mean composite: {baseline_summary.get('mean_composite', 0.0):.4f}",
        "",
        "## Variant summaries",
    ]
    for vid, summ in summaries.items():
        marker = " (baseline)" if vid == baseline_id else ""
        # This line's format is a contract, not a preference: `post_promotion.py`
        # parses it back out of every round report, and
        # `tests/test_post_promotion.py` extracts the f-string by AST and evaluates
        # it standalone with only `summ`, `vid` and `marker` in scope. So the number
        # of trials the mean is over lives in the `## Rubric coverage (#646)`
        # section below, which is appended rather than parsed, and NOT as a suffix
        # here — a suffix would need a local variable, and a local variable makes
        # the extracted template raise NameError.
        lines.append(f"- `{vid}`{marker}: mean={summ.get('mean_composite', 0.0):.4f}, "
                     f"safety={'pass' if summ.get('safety_passed') else 'fail'}, tasks={summ.get('task_count', 0)}")
    # #416: the mean alone cannot show that a variant was ranked on fewer tasks
    # than the round ran, so the gaps are reported under it. Absent when every
    # check was measurable, which is what the sdk arm is meant to make normal.
    # #646: the other way a trial contributes nothing — the judge never answered.
    rubric_lines = _rubric_exclusion_lines(summaries)
    if rubric_lines:
        lines += ["", "## Rubric coverage (#646)",
                  "A rubric call that did not answer, answered without JSON, or answered",
                  "with JSON that did not parse excludes its trial: the 0.5 it used to",
                  "contribute was arithmetic on a score the judge did not give.",
                  *rubric_lines]
    coverage_lines = _objective_coverage_lines(summaries)
    if coverage_lines:
        lines += ["", "## Objective coverage (#416)",
                  "Tool-behaviour checks on a trace with no dispatch record are excluded,",
                  "not scored off the prose; a task whose whole objective layer is",
                  "excluded contributes no marks to any mean.",
                  *coverage_lines]
    # The held-out slice is reported here and never to the proposer (#549): the
    # round is allowed to know which veto tasks declined, the optimizer is not.
    lines.append("")
    lines.append("## Bench split")
    lines.append(f"- split_hash: `{split['split_hash']}`")
    lines.append(f"- targeted ({len(split['targeted'])}): {', '.join(split['targeted'])}")
    lines.append(f"- held-out ({len(split['heldout'])}): {', '.join(split['heldout'])}"
                 f" (rotated in: {', '.join(split['rotated_into_heldout']) or 'none'})")
    heldout_scores = {p["task_id"]: p["composite_score"]
                      for p in baseline_summary.get("per_task", [])
                      if p["task_id"] in set(split["heldout"])}
    if heldout_scores:
        lines.append("- baseline held-out scores: " + ", ".join(
            f"{t}={heldout_scores[t]:.2f}" for t in sorted(heldout_scores)))
    lines.append("")
    lines.append("## Promotion decisions")
    for d in decisions:
        lines.append(f"- `{d['variant_id']}`: {'PROMOTE' if d['should_promote'] else 'HOLD'} — {d['reason']}")
        # The reason above says how many declared tasks scored; these two say WHICH ones
        # the decision was taken on and why the rest did not, from the same call the
        # predicate made. They are empty on a round that scored every declared member of
        # both pools, so the section gains no noise when there is nothing to disclose
        # (#3518 clause 4).
        lines.extend(f"  {ln}" for ln in d.get("coverage") or [])
    validity_sections = [(d["variant_id"], d.get("validity")) for d in decisions if d.get("validity")]
    if validity_sections:
        lines += ["", "## Bench validity (#646)",
                  "The promotion predicate evaluated twice over the same trial data: once",
                  "over every task, once over only the tasks `bench_lint` does not call",
                  "broken. Where they disagree, the gap is the broken-task effect."]
        for vid, validity in validity_sections:
            lines.append(f"- variant `{vid}`:")
            lines += [f"  {line}" for line in validity_report_lines(validity)]
    if post_promotion.promotion_landed(promotion_result):
        lines.append("")
        lines.append("## Promoted")
        lines.append(f"- variant: `{promotion_result['variant_id']}`")
        lines.append(f"- snapshot_dir: `{promotion_result.get('snapshot_dir')}`")
        lines.append(f"- applied_files: {promotion_result.get('applied_files')}")
        lines.append(f"- experiment_fact: `{promotion_result.get('experiment_fact')}`")
    elif promotion_result and promotion_result.get("refused"):
        # #4633: this branch used to fall into the one above and print a `## Promoted`
        # block whose `snapshot_dir` line read `None`, because `if promotion_result:`
        # cannot tell a landing from a refusal — a refusal is a truthy dict carrying
        # the same `variant_id`. That block is not decoration: `post_promotion`
        # parses it back as the landing record, so a promotion that wrote no file
        # became the promotion `last_promotion` points `auto_restore` at, and rounds
        # R_20261113_030927 onward spent four runs refusing to undo a write that
        # never happened. What belongs here is the refusal, in the words promote()
        # actually returned: `refused` is the only refusal key on a promote result
        # (`reason`/`refusal_class` are fields of the `decision` row, not of this
        # dict), so the sentence is built from it or it says nothing. The predicate's
        # own verdict is already in `## Promotion decisions` above, and a round that
        # is refused by `promote()` has already applied nothing.
        lines.append("")
        lines.append("## Promotion refused")
        lines.append(
            f"- variant `{promotion_result['variant_id']}` was decided PROMOTE above, "
            f"but `promote()` wrote no file: "
            + "; ".join(str(r) for r in promotion_result["refused"]))
        # The heading name is deliberately not spelled out in this section's own body:
        # "no `## Promoted` heading in the report" is the clause under test, and a
        # report that names the heading while disclaiming it would fail every grep that
        # checks for it — including the one in tests/test_autoresearch_round_report.py.
        lines.append(
            "- nothing is on record for this round: no promotion block, no "
            "`round_summary` promotion fields, and no rollback point for "
            "`auto_restore` to look for.")
    # #1549: the behavioural scorecard, REPORT-ONLY. Nothing here feeds a verdict —
    # `evaluate_promotion` is called above and never sees this artifact, so a
    # `guardrail_hit: true` changes no decision and no reason on this page. Wiring it
    # in as the behavioural second condition is item step 5, and its precondition is
    # the discrimination bar, not a term of weeks (#2332): ONE live pair of captures
    # scored through `behavioural.compare_pairs` in which every declared axis is
    # `measurable`, with `denominator_a` and `denominator_b` both >= 2, `excluded_axes`
    # empty, and each axis's `abs_delta` under its own `epsilon` (0.25 on all four
    # today). Until a pair scores that way the section has not shown that it moves
    # less between two runs of an unchanged surface than the regression it would be
    # asked to catch, so nothing may be gated on it — and report-only rungs accumulating
    # without such a pair changes nothing (#2196 owns producing the pair).
    # No scenario runs inside this body either: #1546 kills every round at the 1800 s
    # pool cap, so a suite that ran here would inherit that death. The section scores
    # whole-run traces an out-of-band capture left under
    # `<research_root>/behavioural_traces/<round_id>/`, and falls back to the shipped
    # reference capture so the section and its shape are in every report from the
    # first round onward.
    scorecard = behavioural.round_scorecard(cfg, rid)
    behavioural.write_scorecard(cfg, rid, scorecard)
    lines += [""]
    lines += behavioural.scorecard_report_lines(scorecard)
    lines += trial_cost.report_lines(cost_records)
    # #2186: the repeated-sampling coverage leg — pass@1 against pass@N, which is
    # how a report says whether today's failure is a reliability gap or a
    # capability limit. Report-only by construction: this import is reached on the
    # way to writing a report, after `evaluate_promotion` has already answered, and
    # nothing in `promote.py` imports it back. The arm itself is an idle-window job
    # — drawing N samples per task inside this body would inherit the 1800 s pool
    # cap that killed #1546 — so the section renders whichever arm's artifact
    # exists for this round's route, and says in words when there is none.
    lines += coverage_leg.report_lines(
        cfg, baseline_summary=baseline_summary, model_alias=model,
        route=coverage_leg.route_for_harness(harness))
    lines.extend(report_lines)
    # #4890, appended last: a reader meets the promotion decision and the post-promotion
    # check first, and this section after them — which is the order the arm actually ran
    # in, and the order that keeps it from being mistaken for an input to either.
    if placebo_lines:
        lines += [""] + placebo_lines
    summary_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Patch ledger with final promotion decisions (cheap second pass — append another entry)
    # #4633: `promoted` on the decision row is a fact about the LANDING, so it is read
    # from the same predicate the `round_summary` row and the `## Promoted` block above
    # are read from. The old test was `promotion_result and not dry_run` — truthiness,
    # which a refusal passes — so `decision_ledger_row`'s
    # `promoted_variant_id == decision["variant_id"]` matched for a round whose
    # `promote()` returned `refused` and wrote nothing, and the row then said
    # `promoted: true` beside `should_promote: true` while the vault held no promote
    # commit. `common.find_last_promoted_variant` walks the ledger on that flag to
    # pick each round's parent, so 36 decision rows written between the 2026-11-12 and
    # 2026-11-16 landings took a never-landed variant as their parent and were handed
    # that variant's real hypothesis text as the parent's.
    promoted_vid = (promotion_result["variant_id"]
                    if post_promotion.promotion_landed(promotion_result) and not dry_run
                    else None)
    variants_by_id = {v.get("variant_id"): v for v in variants}
    for d in decisions:
        ledger_append(cfg.paths.ledger_path,
                      decision_ledger_row(rid, d, promoted_vid,
                                          variants_by_id.get(d["variant_id"], {}),
                                          baseline_summary=baseline_summary,
                                          cost_record=cost_records.get(d["variant_id"])))

    return {
        "round_id": rid,
        "leftover_fixtures": leftovers,
        "writes_trial_boot": (f"booted:{boot['card']}" if boot else
                              (f"skipped:{boot_skipped}" if writes_card and card_scopes
                               else "no-writes-card-in-matrix")),
        "summary_file": str(summary_file),
        "spec_file": str(spec_path),
        # #1549: the behavioural artifact's name, so a caller can open the per-axis
        # paired deltas without parsing them back out of the report's markdown table.
        "behavioural_scorecard": behavioural.scorecard_path(cfg, rid).name,
        "variants_proposed": len(variants),
        "variants_dropped": dropped,
        "variants_dropped_by_surface": dict(dropped_by_surface),
        "tasks_run": len(tasks),
        "baseline_mean": baseline_summary.get("mean_composite", 0.0),
        "decisions": decisions,
        "promoted": promotion_result,
        "post_promotion": comparison,
        # #1099: the restore verdict is part of the round's result, not a side effect
        # a caller has to go and find in the ledger. `status` is one of
        # `auto_restore`'s statuses and `vault_commit` is the sha when it landed one.
        "post_promotion_restore": (
            {k: restore_outcome.get(k) for k in
             ("status", "restored", "vault_commit", "reason", "restored_by")}
            if restore_outcome else None),
        "round_summary_row": summary_row,
        "parent_variant_id": parent_variant["variant_id"] if parent_variant else None,
        "dry_run": dry_run,
        "harness": harness,
        "tasks_on_harness_runner": len(sdk_task_ids),
        "requires_runtime_skipped": skipped_runtime_ids,
        # #1546: the deadline-stop marker. A stopped round returns normally — it
        # is a result, not a failure — so the pool records it as completed and
        # does not re-run the same work three more times.
        "budget_minutes": budget_minutes,
        "deadline_stopped": deadline_stopped,
        "tasks_not_reached": tasks_not_reached,
        "trial_seconds": trial_seconds,
        # #1605: the arms measured the way the projection costs them, so the one
        # number a shrink is justified by can be checked against the one number a
        # round records. Absent when an arm had no task to run.
        "direct_seconds": arm_seconds.get("direct_seconds"),
        "sdk_seconds": arm_seconds.get("sdk_seconds"),
        # #1605: the decision made before the first trial — what the default matrix
        # would have cost, what was started instead, and which tasks did not make it.
        "matrix_projection": projection,
        "matrix_planned": planned,
        "matrix_dropped_tasks": matrix_dropped,
        # #3959: the ids among them that were never runnable here at all, so the coverage
        # summary (`promote.UNSCORABLE_WRITES_KEY`, read out of this same record) can say
        # "unscorable" instead of "the shrink cost us that card". Names, not dicts: the
        # other three keys of this record are lists of ids, and `coverage_record` reads
        # all four the same way.
        UNSCORABLE_WRITES_KEY: [d["task_id"] for d in unscorable_writes],
        # #1716: the same figures the report states, so the owed-check that measures
        # the re-open condition does not have to parse them back out of markdown.
        # Present on every round, shrunk or not (`shrunk` says which), because a
        # payload key that exists only on the interesting rounds is a key every
        # reader has to guard. Read by nothing that decides anything.
        "matrix_coverage": matrix_coverage_report,
        "round_seconds": round(time.monotonic() - started, 1),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one autoresearch round")
    parser.add_argument("--targets", nargs="*", default=["prompts"])
    parser.add_argument("--budget", type=int, default=None, help="Budget minutes: no trial starts past it, less a judging reserve (#1546)")
    parser.add_argument("--max-variants", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--model", default=None)
    parser.add_argument("--bench-limit", type=int, default=None)
    parser.add_argument("--max-parallel", type=int, default=4)
    parser.add_argument(
        "--harness", choices=list(HARNESSES), default="auto",
        help="Which bench runner scores the tasks. 'auto' (default) routes a "
             "task to the in-process agent loop when its frontmatter sets "
             "requires_runtime: true, so PreToolUse hooks and any other runtime "
             "mechanism are actually live for that trial, and everything else "
             "through the single-turn vLLM completion. 'direct' keeps every "
             "task on the single-turn runner and SKIPS a requires_runtime task "
             "rather than scoring it as prose. 'sdk' forces the agent-loop path "
             "for every task.",
    )
    parser.add_argument("--log-level", default="INFO")
    return parser


def main() -> None:
    args = build_parser().parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    result = asyncio.run(run(
        targets=args.targets,
        # A hand-run round is bounded too: `autoresearch.default_budget_minutes`
        # when --budget is not given (#1546 — until then nothing read that key).
        budget_minutes=args.budget if args.budget is not None else load_config().default_budget_minutes,
        max_variants=args.max_variants,
        dry_run=args.dry_run,
        model=args.model,
        bench_limit=args.bench_limit,
        max_parallel=args.max_parallel,
        harness=args.harness,
    ))
    print(json.dumps(result, indent=2, default=str))
    # A fixture still under `eval/fixtures/` after a round that reached here is a second
    # copy of the user's memory that its own teardown lost track of (#4163 clause 5). It
    # fails the round rather than riding out in the printed payload: the sweep's 30-minute
    # grace is there to spare an IN-FLIGHT round's copy, not to quietly age out a
    # completed one, and `sys.exit(1)` is the only verdict the worker's own exit-status
    # reading can see.
    if result.get("leftover_fixtures"):
        print(f"ROUND FAILED: {len(result['leftover_fixtures'])} fixture director"
              f"(ies) left under the fixtures area: "
              f"{', '.join(result['leftover_fixtures'])}", file=sys.stderr)
        sys.exit(1)


async def _off_loop(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on a worker thread; a cancellation waits for it to end.

    `run` executes on the backend's event loop (`workers/sources/autoresearch.py`),
    and `promote` / `restore_for_decline` can reach `vault_round.land`, whose guard
    probe runs a pytest suite for up to `vault_guards.PROBE_BUDGET_CEILING_S` —
    1200.0 s as of #5121's raise (`135e49652`), and
    `tests/test_autoresearch_off_loop.py` recomputes that figure from the constant, so
    only a stale number in this prose can disagree with the tree. Called inline they
    froze the whole backend for that long — /health, chat, Mission Control — which is
    what py-spy caught on 2026-11-12: MainThread in
    `vault_guards._run_selection`'s `communicate()` under `restore_for_decline`.

    A thread cannot be stopped, so when the pool's `wait_for` cancels this
    coroutine the call is allowed to finish before the cancellation goes on: the
    job keeps its slot until the promotion or rollback it started has landed or
    refused, exactly as when the frozen loop could not deliver the timeout at all.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 — its outcome is moot; we are cancelled
                break
        raise


if __name__ == "__main__":
    # Support: `python -m scripts.autoresearch.run_round` from /home/alansrobotlab/lloyd
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
    main()

