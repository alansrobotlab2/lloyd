"""Did the proposer know which number it was going to move? (#5107, report-only).

SearchEvo (KlingAI, arXiv 2612.15230, "Rethinking Search Agents Beyond Weights")
restricts its evolver twice per iteration and calls both restrictions anti-noise
devices rather than search optimisations. One of them is pre-registration: before the
edit runs, the expected score gain goes into an evolution ledger, and the paper states
the purpose in one line — "eliminating the post-hoc rationalization of random score
noise". Its single-layer rule ("preventing a confounded multi-component edit") Lloyd
already enforces: `hypothesis_generator._validate_edits` refuses a variant whose edits
span more than one surface. This module is the other half.

**What was missing.** A variant record was `{variant_id, description, hypothesis}`
plus its edits: free prose, no metric, no direction, no threshold. After a round there
was no artifact separating "this was predicted" from "this happened", so a variant
whose winner moved an unplanned task read identically to one that caused the gain it
set out to cause — standing problem 5 of `eval/lloyd_profile.md`, autoresearch signal
noise. `hypothesis` prose cannot fix that because prose names no number and so cannot
be scored after the fact. The proposal contract now REQUIRES one
`{metric, direction, threshold}` prediction (`hypothesis_generator._validate_prediction`)
and `run_round.decision_ledger_row` writes it onto the `decision` row beside
`hypothesis` and `target_surface`, so the row that carries a score states what was
predicted before the run. This module joins the two halves and publishes the result.

**Not the first proposer-quality instrument.** `placebo.py` (#4890, landed 2026-12-05)
asks "does the proposer's choice of WHAT to change and WHERE beat chance at the same
cost?" against a matched random edit. This asks a different question of the same
proposer — "did it know which number it would move?" — and the two read nothing of
each other. A proposer could be accurate here and no better than chance there, which
is a variant that predicts its own noise.

**The chance arm is printed, not left to the reader (#5232).** A hit rate is on its own
no evidence of foresight: a proposer that names a task at random still files a hit
whenever the task it named is the one that moved hardest by at least its own threshold.
So `chance_baseline` sweeps the SAME `classify_row` over every scored task × {up, down}
at each judged variant's own threshold, the artifact and the JSONL series row both
carry both arms with their n, and the "cannot be separated from chance" line fires on
an observed rate at or below that arm instead of only under the 20-row floor. That
narrow gate is what this closes: the artifact published 2026-12-15 printed
`Prediction hit rate: 1.41% (n=71, CI95 [0.0025, 0.0756])` and the word chance appears
in it zero times, because 71 rows are over the floor — a fraction stated, and the
question the item asked of it left unanswerable by the artifact that asked it.

**The denominator is scored variants, not promotions.** The live ledger holds 5
`promoted: true` rows out of ~1,254 decisions, so a hit rate over promoted variants
would be a rate over 0 or 1 rows per four weeks. Every decision row already carries
per-task `composite_score` trial rows beside it, so the join is per SCORED variant and
`unpredicted-move` is counted over those. That substitution is stated in the artifact
and is owed a ruling (item #5107 owed checks).

**Report-only, and built so it stays that way.** `promote.evaluate_promotion` takes no
prediction and no hit-rate argument, and a row classified `predicted-miss` reaches the
same verdict it would with no prediction field at all — `tests/test_autoresearch_promotion.py`
holds that shut. Nothing here is read by anything that gates, for the same reason
#4890 shipped mute: with n in the hundreds per four weeks but a 0.4 % promotion rate,
the claim is not yet supportable, and an instrument that gates before its n supports it
converts noise into policy.

**Every rate in the artifact carries its n and a Wilson interval**, from
`app.tool_quality.wilson_interval`, because the pre-registration risk is not noise but
gaming: a proposer that predicts small deltas in whatever metric is cheapest to move
will look ACCURATE. That is why the hit rate is printed beside the median predicted
magnitude overall and per verdict — accuracy climbing while predicted magnitude
shrinks is the drift, and it is a person's call to change the proposer, not a
threshold in this file.

Run it over the live store (read-only) with::

    cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.autoresearch.prediction_ledger --days 28
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.tool_quality import wilson_interval  # noqa: E402

from .common import (  # noqa: E402
    COMPOSITE_METRIC,
    PREDICTION_DIRECTIONS,
    PREDICTION_FIELD,
    normalize_prediction,
)
from .promotion_fp_rate import (  # noqa: E402
    DEFAULT_LEDGER,
    decision_rows,
    in_window,
    per_task_rows,
    score_table,
)

#: A round's own control variant id, same prefix `promotion_fp_rate` matches on.
BASELINE_PREFIX = "BASELINE"

# ── the six states one scored variant can land in ────────────────────────────
#
# Exactly one per row, always: a verdict that could be two things would make the
# shares below overlap and the percentages stop summing to anything. The three
# `unscored-*` states are named as explicitly as the verdicts because each is a
# different reason the join could not be made, and collapsing them into one "n/a" is
# how an instrument hides that it measured nothing.
HIT = "predicted-hit"
MISS = "predicted-miss"
UNPREDICTED_MOVE = "unpredicted-move"
UNSCORED_NO_PREDICTION = "unscored-no-prediction"
UNSCORED_NO_BASELINE = "unscored-no-baseline"
UNSCORED_NO_METRIC = "unscored-no-score-for-metric"

#: The three verdicts: rows the join could judge. Hit rate and unpredicted-move share
#: take these as their denominator, never the unscored states.
VERDICTS = (HIT, MISS, UNPREDICTED_MOVE)
#: The three named unscored states. `unscored-no-prediction` IS the coverage shortfall.
UNSCORED_STATES = (UNSCORED_NO_PREDICTION, UNSCORED_NO_BASELINE, UNSCORED_NO_METRIC)
ALL_STATES = VERDICTS + UNSCORED_STATES

#: Below this many judged rows the artifact is descriptive and says so on its face.
#: The item's own risk section named 20; the live store runs ~430-514 decision rows per
#: month, so the floor exists to catch a fresh or narrowed window, not the normal one.
LOW_N_FLOOR = 20

#: How many shortfall / unpredicted-move rows the artifact names individually. The
#: acceptance asks for at least one concrete `unpredicted-move` case: a share without
#: a named row is a number a reader cannot check.
NAMED_ROWS = 5

#: Artifact names. Dated markdown, plus ONE JSONL row per window in a growing series —
#: the shape the other eval series here use. The stem is dashed like every other dated
#: artifact in the tree (`autoresearch-judge-compare-<date>.json`,
#: `autoresearch-fp-rate-<date>.md`), never python-import-shaped.
ARTIFACT_STEM = "autoresearch-prediction-ledger"
ROWS_FILENAME = "autoresearch-prediction-ledger-rows.jsonl"

#: Printed on every artifact and every published row. This instrument was built to be
#: read, and the clause that keeps it honest is the one that says so where a reader
#: would otherwise infer a gate from its existence.
REPORT_ONLY = ("report-only: NO promotion decision is gated on prediction coverage or "
               "hit rate — nothing in `promote.evaluate_promotion` reads a prediction")

#: What a `composite` prediction is judged on: the mean of the per-task deltas the run
#: actually measured, over the tasks both the variant and its round baseline scored.
#: Not the round report's PROMOTE-line delta, because that one is the gate's number over
#: the tasks the gate chose to target; this instrument must not inherit a denominator
#: chosen by the predicate it is reporting beside.


def _now() -> datetime:
    return datetime.now(timezone.utc)


def rate_block(k: int, n: int) -> dict[str, Any]:
    """`{k, n, rate, ci95}` — a rate that cannot be read without its denominator.

    `ci95` is the Wilson interval from `app.tool_quality.wilson_interval`; nan (which
    only a degenerate call produces) is mapped to null so the artifact stays valid
    JSON. `n == 0` yields `rate: null`, not `0.0`: "nothing was judged" and "it was
    zero" are different findings and a `0.0` erases the difference.
    """
    if n <= 0:
        return {"k": k, "n": n, "rate": None, "ci95": None}
    lo, hi = wilson_interval(k, n)
    return {
        "k": k,
        "n": n,
        "rate": round(k / n, 4),
        "ci95": [None if (math.isnan(lo) or math.isnan(hi)) else round(x, 4)
                 for x in (lo, hi)],
    }


def _fmt_rate(block: dict[str, Any] | None) -> str:
    """`33.33% (n=3, CI95 [0.0500, 0.8531])` — the prose form of `rate_block`.

    `n` sits inside the parentheses on purpose: a reader who takes this figure out of
    the artifact takes its denominator with it, which is why the count and the interval
    are computed together above rather than assembled at print time.
    """
    if not block or block.get("rate") is None:
        n = 0 if not block else block.get("n", 0)
        return f"none (n={n}, CI95 none)"
    return (f"{100 * block['rate']:.2f}% (n={block['n']}, "
            f"CI95 [{block['ci95'][0]:.4f}, {block['ci95'][1]:.4f}])")


def _fmt_ci(block: dict[str, Any] | None) -> str:
    """`[0.0500, 0.8531]` or `none` — the interval alone, for a table cell."""
    if not block or not block.get("ci95"):
        return "none"
    return f"[{block['ci95'][0]:.4f}, {block['ci95'][1]:.4f}]"


def artifact_path(parent: Path, now: datetime) -> Path:
    """This window's dated artifact path: `<stem>-<YYYY-MM-DD>.md` beside the store."""
    return parent / f"{ARTIFACT_STEM}-{now.strftime('%Y-%m-%d')}.md"


def median_magnitude(predictions: list[dict[str, Any]]) -> float | None:
    """Median predicted threshold, or None for no predictions.

    Printed beside the hit rate because it is the only thing in the artifact that can
    tell an accurate proposer from a cautious one: thresholds are the proposer's own
    numbers, so the median is the size of movement it has been betting was achievable.
    """
    values = [float(p["threshold"]) for p in predictions
              if isinstance(p, dict) and p.get("threshold")]
    if not values:
        return None
    return round(statistics.median(values), 4)


def window_bounds(days: int, now: datetime) -> tuple[str, str]:
    """`(lower, upper)` round-id bounds of a `days`-wide window ending at `now`.

    Round ids sort lexicographically by their embedded timestamp, so a window is a string
    range. Both ends are needed: `promotion_fp_rate.in_window` implements only the upper
    cut — its own use freezes a measurement AT a newest round — so handing it an
    id 28 days back as the cutoff selects everything OLDER than that date and returns
    zero rows from the window anyone here actually wants. `in_window` still supplies the
    upper cut here, because that half is the half it pins (#1193: a count that drifts as
    the store grows is a fact about when it ran, not about the window it claims).
    """
    stamp = lambda moment: "R_" + moment.strftime("%Y%m%d") + "_zzzzzz"  # noqa: E731
    return stamp(now - timedelta(days=days)), stamp(now)


def in_recent_window(round_id: object, lower: str, upper: str) -> bool:
    """True when ``round_id`` is inside ``[lower, upper]``; a missing id is in nothing."""
    text = str(round_id or "")
    if not text:
        return False
    return in_window(text, upper) and text >= lower


def paths_for(ledger_path: Path, now: datetime,
              artifact_path: Path | None = None,
              rows_path: Path | None = None) -> tuple[Path, Path]:
    """Where this window's artifact and its JSONL row go — derived, never nowhere.

    Beside the ledger being measured, following `promotion_fp_rate.report_path_for`: a
    run over the live store publishes into the live research dir, a run over a copy
    publishes beside the copy, so a test can exercise the real defaults without
    writing into the store it is reading.
    """
    parent = ledger_path.parent
    stamp = now.strftime("%Y-%m-%d")
    return (artifact_path or parent / f"{ARTIFACT_STEM}-{stamp}.md",
            rows_path or parent / ROWS_FILENAME)


def baseline_task_scores(table: dict[tuple[str, str], dict[str, float]],
                         round_id: str) -> dict[str, float] | None:
    """That round's own control: per-task scores of its `BASELINE*` variant.

    The same prefix `promotion_fp_rate.baseline_means_from_ledger` matches, and for the
    same reason — the noise floor and the denominator have to come from one store.
    Keys are iterated sorted so a round that logged two baseline variant ids resolves
    the same one on every run instead of depending on dict order.
    """
    for rid, vid in sorted(table):
        if rid == round_id and vid.startswith(BASELINE_PREFIX) and table[(rid, vid)]:
            return table[(rid, vid)]
    return None


def task_deltas(table: dict[tuple[str, str], dict[str, float]],
                round_id: str, variant_id: str) -> dict[str, float]:
    """`{task_id: variant_score - baseline_score}` over the tasks BOTH scored.

    Paired, same tasks, exactly as `promotion_fp_rate.paired_deltas` does it: a variant
    scored on a subset of the bench must not be compared to a baseline mean over the
    whole bench, or the subset selection becomes the effect. Empty when the round has
    no baseline row-set — which the caller books as `unscored-no-baseline` rather than
    reading as a zero delta.
    """
    scores = table.get((round_id, variant_id)) or {}
    base = baseline_task_scores(table, round_id)
    if not scores or base is None:
        return {}
    return {t: scores[t] - base[t] for t in sorted(set(scores) & set(base))}


def classify_row(row: dict[str, Any],
                 table: dict[tuple[str, str], dict[str, float]]) -> dict[str, Any]:
    """Join one decision row's pre-registered prediction to its measured deltas.

    Returns a record whose `verdict` is exactly one of `ALL_STATES`. Assumes the row IS
    a scored variant — the caller has already established the score table holds trial
    rows for it; a decision row with no trial rows is not an unscored variant, it is not
    a scored variant at all, and is counted by `measure` separately.

    The rule, in order, with each decision's reason:

    1. No readable prediction -> `unscored-no-prediction`. This row IS the coverage
       shortfall; it is never counted as a miss, which would punish a variant for a
       field this loop only started requiring now.
    2. No paired deltas (no `BASELINE*` row-set for its round) -> `unscored-no-baseline`.
       A delta against no control is not a measurement; 0.0 would be a fabricated
       "nothing moved".
    3. The predicted task has no score in this run -> `unscored-no-score-for-metric`.
       Clause 3 of #5107 states this case outright: a variant with no score for its
       predicted task is UNSCORED, not a hit — and not a miss either, since the bench
       never tested the claim.
    4. The unnamed-move guard, checked FIRST and unconditionally: the largest-magnitude
       task delta belongs to a task the prediction did not name and is at least as large
       as the threshold -> `unpredicted-move`. Checked before the hit test and
       regardless of whether the named bet also came true, because the state is defined
       by WHAT MOVED, not by whether the bet landed. A variant that bet on A, got A, and
       moved B twice as hard is precisely the post-hoc-rationalization volume this
       instrument exists to count, and scoring the bet TRUE first would book it accurate
       and drop it out of that count — the one shape of self-congratulation the ledger
       used to absorb. `bet_met` on the record keeps the shadowed hit recoverable.
    5. Signed delta >= threshold -> `predicted-hit`. Signed means `delta` for `up` and
       `-delta` for `down`, so a prediction that a task would FALL is judged on the
       same scale as one that predicts a rise. A hit therefore means "the named metric
       moved as claimed AND no unclaimed task moved harder", which is why the hit rate
       and a plain "was the bet true" rate are different numbers: the second is
       `shadowed_hits` + hits.
    6. Otherwise -> `predicted-miss`. The named metric did not move as claimed and
       nothing else moved worth calling a move.

    Two things a reader will ask. (a) A `composite` prediction is EXCLUDED from the
    guard: it names the aggregate, and every per-task delta is a part of the aggregate it
    named, so its parts moving is that prediction being about the mean, not an unclaimed
    move. A composite row is judged on the mean alone and can only be a hit or a miss —
    which is also why a variant aimed at one task that hedges by predicting `composite`
    cannot collect an unpredicted-move credit for the task it ignored. (b) The magnitude
    floor in the guard is the row's own threshold, not a constant: a 0.01 shuffle is
    noise at any metric, and the proposer itself said movement of `threshold` was what it
    was predicting, so the bar is the one this row bet on.
    """
    round_id = str(row.get("round_id") or "")
    variant_id = str(row.get("variant_id") or "")
    prediction = normalize_prediction(row.get(PREDICTION_FIELD))
    record: dict[str, Any] = {
        "round_id": round_id,
        "variant_id": variant_id,
        # Carried so a named shortfall or move row can be found in the store by more than
        # its ids: `measure` prints these rows as the coverage shortfall, and a reader
        # who goes looking needs a date to look from.
        "created_at": row.get("created_at"),
        "target_surface": row.get("target_surface"),
        "prediction": prediction,
    }
    if prediction is None:
        record["verdict"] = UNSCORED_NO_PREDICTION
        return record

    deltas = task_deltas(table, round_id, variant_id)
    if not deltas:
        record["verdict"] = UNSCORED_NO_BASELINE
        return record

    metric = str(prediction["metric"])
    if metric != COMPOSITE_METRIC and metric not in deltas:
        record["verdict"] = UNSCORED_NO_METRIC
        record["predicted_delta"] = None
        return record

    predicted_delta = (statistics.fmean(deltas.values()) if metric == COMPOSITE_METRIC
                       else deltas[metric])
    signed = predicted_delta if prediction["direction"] == "up" else -predicted_delta
    threshold = float(prediction["threshold"])
    largest_task = max(deltas, key=lambda t: abs(deltas[t]))
    largest_delta = deltas[largest_task]

    record.update({
        "predicted_delta": round(predicted_delta, 4),
        "signed_delta": round(signed, 4),
        "threshold": threshold,
        "largest_task": largest_task,
        "largest_delta": round(largest_delta, 4),
    })

    # The unnamed-move guard is checked FIRST, deliberately. Clause 3 defines
    # `unpredicted-move` as "the largest-magnitude task delta is a task the prediction
    # did not name" — unconditionally — and the item names this count as the deliverable:
    # the volume of post-hoc rationalization the ledger would otherwise absorb. A variant
    # that bet on A, got A, and moved B twice as hard is exactly that case, and scoring
    # the bet TRUE first would book it accurate and drop it out of the count — the one
    # shape of self-congratulation this instrument exists to make visible.
    # A `composite` bet IS an aggregate over these tasks: naming the aggregate and
    # watching its parts move is the prediction coming true, not an unnamed move. The
    # guard is for a bet on one task that another task answered.
    unnamed = (metric != COMPOSITE_METRIC
               and largest_task != metric and abs(largest_delta) >= threshold)
    bet_met = signed >= threshold
    record["bet_met"] = bet_met
    if unnamed:
        # Unconditional: whatever the bet did, an unclaimed task moved harder.
        record["verdict"] = UNPREDICTED_MOVE
    else:
        record["verdict"] = HIT if bet_met else MISS
    return record


def classify_rows(rows: list[dict[str, Any]],
                  table: dict[tuple[str, str], dict[str, float]]) -> list[dict[str, Any]]:
    """Classify every decision row that has trial scores; report the rest by count."""
    out: list[dict[str, Any]] = []
    for row in rows:
        key = (str(row.get("round_id") or ""), str(row.get("variant_id") or ""))
        if table.get(key):
            out.append(classify_row(row, table))
    return out


def chance_baseline(table: dict[tuple[str, str], dict[str, float]],
                    judged: list[dict[str, Any]]) -> dict[str, Any]:
    """The arm a bare hit rate has to be read against (#5232, report-only).

    A hit rate proves foresight only if a proposer that named a task AT RANDOM would
    have scored lower, and it cannot say that on its own: a random name still files a
    `predicted-hit` whenever the task it happened to name is the one that moved hardest
    by at least the bet's threshold. So this is that arm, and it is SWEPT rather than
    guessed. For every JUDGED variant it builds one synthetic `{metric, direction,
    threshold}` prediction per scored task in each direction — at that variant's OWN
    threshold, so the sweep carries the same threshold distribution the real bets did —
    and scores every one through `classify_row`, the very function that scored the real
    ones. Calling it instead of re-deriving it is the whole point: the unnamed-move
    guard and the `>= threshold` contract bind the arm exactly as they bind the
    proposer, so a chance arm cannot come out cheaper than the thing it is compared to.

    Two arms over the same synthetic population (n = judged variants x scored tasks x 2
    directions, and each arm carries that n on its face):
      * `predicted_hit` - the fraction the sweep files `predicted-hit`, the quantity
        `hit_rate` measures and the figure the separation line is drawn against.
      * `bet_met`       - the fraction whose named bet came true, the quantity the
        unnamed-move guard shadows out of the hit rate, so the two readings of the real
        rows have a matched reading here too.

    Task ids only, never the `composite` aggregate. `classify_row` excludes `composite`
    from the unnamed-move guard, so a synthetic composite bet escapes a penalty every
    task bet pays and would lift the baseline for a reason that has nothing to do with
    guessing; whether to model it beside this arm is a ruling owed on #5232.
    """
    tasks = sorted({task for scores in table.values() for task in scores})
    hit_k = hit_n = bet_k = bet_n = 0
    for rec in judged:
        threshold = (rec.get("prediction") or {}).get("threshold")
        if threshold is None or not tasks:
            continue
        for task in tasks:
            for direction in PREDICTION_DIRECTIONS:
                out = classify_row(
                    {"event": "chance-arm", "round_id": rec.get("round_id"),
                     "variant_id": rec.get("variant_id"),
                     "hypothesis": f"chance arm: `{direction}` on `{task}`",
                     "prediction": {"metric": task, "direction": direction,
                                    "threshold": threshold}},
                    table)
                hit_n += 1
                bet_n += 1
                if out["verdict"] == HIT:
                    hit_k += 1
                if out.get("bet_met"):
                    bet_k += 1
    return {
        "predicted_hit": rate_block(hit_k, hit_n),
        "bet_met": rate_block(bet_k, bet_n),
        "n_variants": len(judged),
        "tasks_modelled": len(tasks),
        "scope": ("task ids only, never `composite`: `classify_row` excludes the aggregate "
                  "from the unnamed-move guard, so a synthetic composite bet would dodge a "
                  "penalty every real task bet pays. Modelling it beside this arm is a "
                  "ruling owed on #5232."),
    }


def _at_or_below_chance(observed: float | None, chance_rate: float | None) -> bool:
    """Whether a printed hit rate is separable from its matched-chance arm (#5232).

    Equality counts as inseparable: a proposer that lands exactly ON the arm has
    reported nothing, which is what the no-information fixture pins. Either side `None`
    is not a comparison - an unmeasured population is already called descriptive by
    `low_n`, and an arm with no scored task to sweep has no figure to be at or below.
    """
    return (observed is not None and chance_rate is not None
            and observed <= chance_rate)


def measure(ledger_path: Path = DEFAULT_LEDGER, days: int = 28,
            now: datetime | None = None) -> dict[str, Any]:
    """One window's reading. Read-only over `ledger_path`; writes nothing.

    `days` counts back from `now` (UTC), and the window is expressed as a round-id
    ceiling because the store grows while the worker runs — a count over the whole file
    is a fact about when the measurement ran, not about the window it claims
    (`promotion_fp_rate.in_window` carries the whole argument, and #1193 pins it).
    """
    now = now or _now()
    lower, upper = window_bounds(days, now)
    cutoff = upper
    rows = [r for r in decision_rows(ledger_path, data_cutoff=upper)
            if in_recent_window(r.get("round_id"), lower, upper)]
    scored_trial_rows = [r for r in per_task_rows(ledger_path)
                         if in_recent_window(r.get("round_id"), lower, upper)]
    table = score_table(scored_trial_rows)

    scored = [r for r in rows if table.get((str(r.get("round_id") or ""),
                                           str(r.get("variant_id") or "")))]
    records = classify_rows(rows, table)
    verdicts = {state: sum(1 for r in records if r["verdict"] == state)
                for state in ALL_STATES}
    judged = [r for r in records if r["verdict"] in VERDICTS]
    hits = [r for r in judged if r["verdict"] == HIT]
    moves = [r for r in judged if r["verdict"] == UNPREDICTED_MOVE]
    with_prediction = [r for r in records if r.get("prediction")]
    # The matched-chance arm of the SAME population `hit_rate` divides by, swept through
    # the same classifier. Computed here rather than at render time so the JSONL series
    # row carries it too: that row is what a later window gets read against, and a
    # markdown-only baseline would leave the machine-readable artifact still unable to
    # answer the question printed above it (#5232).
    chance = chance_baseline(table, judged)

    magnitude_by_verdict: dict[str, float | None] = {}
    for state in VERDICTS:
        magnitude_by_verdict[state] = median_magnitude(
            [r["prediction"] for r in judged if r["verdict"] == state])

    n_judged = len(judged)
    # THE SAME POPULATION `coverage` divides by: `records`, the rows this window could
    # classify. Reading the shortfall off every window decision row instead made the two
    # sides of one sentence disagree — a constructed window printed `coverage: 100.00 %
    # (n=3)` beside `Coverage shortfall: 4 row(s)`, because 4 was the store's row count
    # and 3 was the classified count. A row with no trial scores is not a coverage
    # shortfall (it was never classifiable) and is reported by
    # `decision_rows_without_trial_scores` instead.
    shortfall = [
        {"round_id": r.get("round_id"), "variant_id": r.get("variant_id"),
         "created_at": r.get("created_at")}
        for r in records if not r.get("prediction")
    ]
    # Recoverable shadow: an UNPREDICTED_MOVE whose named bet also came true. The state
    # file refuses to call it a hit — an unclaimed task moved harder — so without this
    # line the "was the bet true" count would look like a hole in the arithmetic, and the
    # hole would be exactly the rows the unnamed-move guard pulled out of `hit_rate`.
    shadowed = sum(1 for r in moves if r.get("bet_met"))
    return {
        "schema": 1,
        # Z-suffix UTC: a naive later reader parses this as UTC only if it is spelled
        # UTC, and `publish` has to read the stamp back to name the artifact (#4940).
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window": {
            "days": days,
            "cutoff_round_id": cutoff,
            "lower_round_id": lower,
            "ledger": str(ledger_path),
            # Read-only by construction: this instrument never opens the ledger
            # for writing and never appends to it. Its own series goes to the two
            # paths in `published` below.
            "ledger_written": False,
        },
        "denominator": {
            "decision_rows": len(rows),
            "scored_rows": len(scored),
            "judged_rows": n_judged,
            # A decision row with no per-task trial rows is not an unscored variant,
            # it is a row this instrument cannot join at all. Counted, never judged.
            "decision_rows_without_trial_scores": len(rows) - len(scored),
        },
        "coverage": rate_block(len(with_prediction), len(records)),
        "coverage_scored": rate_block(
            sum(1 for r in records if r.get("prediction")), len(scored)),
        "coverage_shortfall": {
            "n": len(rows) - len(with_prediction),
            "named": shortfall[:NAMED_ROWS],
            "named_truncated": len(shortfall) > NAMED_ROWS,
        },
        "verdicts": verdicts,
        "hit_rate": rate_block(len(hits), n_judged),
        "unpredicted_move": rate_block(len(moves), n_judged),
        # Both arms with their own n, beside the rate they are the baseline FOR.
        "chance": chance,
        # Not a rate: a count of judged rows filed UNPREDICTED_MOVE whose bet still came
        # true. `hit_rate + shadowed_hits` is the plain "was the bet true" count, so the
        # two readings of the same rows stay reconcilable without either number moving.
        "shadowed_hits": shadowed,
        # The gaming control: accuracy beside the size of what was bet on.
        "median_predicted_magnitude": median_magnitude(
            [r["prediction"] for r in records]),
        "median_predicted_magnitude_by_verdict": magnitude_by_verdict,
        "low_n": n_judged < LOW_N_FLOOR,
        "low_n_floor": LOW_N_FLOOR,
        "unpredicted_move_examples": moves[:NAMED_ROWS],
        "unpredicted_move_examples_truncated": len(moves) > NAMED_ROWS,
        "report_only": REPORT_ONLY,
        "verdict_rows": records,
        # Stated on the artifact's face, because the item's acceptance asked for the
        # denominator ruling rather than for a number that quietly changed subject.
        "denominator_note": (
            "judged over SCORED variants, not promotions: the live ledger holds 5 "
            "promoted rows in its whole life, so a promoted-only hit rate would be a "
            "rate over 0-1 rows per four weeks. Substitution owed a ruling (#5107)."
        ),
    }


def artifact_text(m: dict[str, Any]) -> str:
    """Render one measurement as dated markdown. No hidden reads: `m` is all it sees.

    Keys come from `measure` verbatim and every figure is quoted with its denominator by
    `_fmt_rate`. The honesty lines are load-bearing: the acceptance asked for unpredicted
    moves among PROMOTED variants, and at 5 promoted rows in the store's whole life that
    is a stranger's sample, so the artifact states the substitution instead of letting a
    reader assume the headline denominator matches the question asked.
    """
    win, den = m["window"], m["denominator"]
    lines = [
        f"# Autoresearch prediction ledger — {m['generated_at'][:10]}",
        "",
        f"Window: `{win['lower_round_id']}` .. `{win['cutoff_round_id']}` — the last "
        f"{win['days']} days of "
        f"`{win['ledger']}`. Read-only: scores come from the ledger's own per-task "
        "`composite_score` rows and each round's baseline is its own `BASELINE*` variant, "
        "so every row named here is re-derivable from the ledger.",
        "",
        f"**Report-only.** {REPORT_ONLY}",
        "",
    ]
    if not den["scored_rows"]:
        lines += [
            "**no scored variant in this window** — the join has nothing to read, so every",
            "figure below is this instrument's vocabulary and not a result. The window still",
            "publishes, so the gap is dated rather than silent.",
            "",
        ]
    lines += [
        "## The four numbers",
        f"- Prediction coverage (scored variants carrying a prediction): "
        f"{_fmt_rate(m['coverage'])}",
        f"- Coverage shortfall: {m['coverage_shortfall']['n']} row(s) carried no "
        f"prediction at all (`{UNSCORED_NO_PREDICTION}`)",
        f"- Prediction hit rate: {_fmt_rate(m['hit_rate'])}",
        # The rate's own baseline, on the next line in the same block: a hit rate printed
        # alone is exactly the bare fraction that invites someone to gate on it (#5232).
        # Both arms, each with its n, whatever the window happens to hold.
        f"- Matched-chance baseline (`classify_row` over every scored task x "
        f"{{up,down}} at each judged variant's own threshold; "
        f"{(m.get('chance') or {}).get('n_variants', 0)} variant(s) x "
        f"{(m.get('chance') or {}).get('tasks_modelled', 0)} task(s), task ids only): "
        f"predicted-hit {_fmt_rate((m.get('chance') or {}).get('predicted_hit'))}, bet_met "
        f"{_fmt_rate((m.get('chance') or {}).get('bet_met'))}",
        f"- `unpredicted-move` share: {_fmt_rate(m['unpredicted_move'])}",
        # Printed with the two rates it reconciles, so the unnamed-move guard's cost is
        # visible instead of inferred: hit_rate.k + this = "the bet was true", and the
        # gap would otherwise read as a hole in the arithmetic over judged_rows.
        f"- Named bets that came true but filed `unpredicted-move` "
        f"(a harder move elsewhere): {m.get('shadowed_hits', 0)}",
        f"- Median predicted magnitude: `{m['median_predicted_magnitude']}` — by verdict: "
        + ", ".join(f"`{k}`={v}" for k, v in
                    m["median_predicted_magnitude_by_verdict"].items()),
        "",
        "## Verdict counts",
        "",
        "| state | rows |",
        "|---|---|",
    ]
    lines += [f"| `{state}` | {m['verdicts'][state]} |" for state in ALL_STATES]
    lines += ["", "## What this cannot tell you", ""]
    # Two independent grounds for the same admission, and the line names whichever
    # fired. The old wording hardcoded `(< 20)`, so it could only ever speak under the
    # floor - which left a window like the published one (71 judged rows, 1 hit) stating
    # a fraction, tested against no baseline of its own, and printing no caveat at all
    # (#5232).
    chance_arm = (m.get("chance") or {}).get("predicted_hit") or {}
    reasons: list[str] = []
    if m["low_n"]:
        reasons.append(f"judged rows = {den['judged_rows']} are under the "
                       f"{m['low_n_floor']}-row floor")
    if _at_or_below_chance(m["hit_rate"]["rate"], chance_arm.get("rate")):
        reasons.append("the observed rate is at or below the matched-chance predicted-hit "
                       f"arm ({_fmt_rate(m['hit_rate'])} vs {_fmt_rate(chance_arm)})")
    if reasons:
        lines.append(
            "- **Descriptive, not a verdict**: this hit rate cannot be separated from "
            f"chance ({'; '.join(reasons)}).")
    lines += [
        "- " + m["denominator_note"],
        "- A variant that IS judged here can still have never promoted: only 5 of the "
        "store's decision rows were ever promoted, so the acceptance clause asking for an "
        "unpredicted move among PROMOTED variants is not answerable from this table. "
        "Substitution owed a ruling (#5107).",
        "- `BASELINE*` rows are each round's control and carry no prediction; the placebo "
        "arm's rows are written to its own file and are not in this store. Neither is in "
        "any figure above.",
        "- `unpredicted-move` is reported even when the named bet also came true: a "
        "variant that predicted A, saw A move, and moved B twice as hard is booked as an "
        "unpredicted move, because that is the case a prose hypothesis used to absorb.",
    ]
    shortfall = [f"{r['round_id']} / {r['variant_id']}"
                 for r in m["verdict_rows"] if r["verdict"] == UNSCORED_NO_PREDICTION]
    shortfall = shortfall[:NAMED_ROWS]
    if shortfall:
        missing = m["coverage"]["n"] - m["coverage"]["k"]
        lines += ["", f"## Coverage shortfall ({missing} row(s) carried no prediction)", ""]
        lines += [f"- `{s}`" for s in shortfall]
        if m["coverage"]["n"] - m["coverage"]["k"] > NAMED_ROWS:
            lines.append(f"- ...and more; `NAMED_ROWS` = {NAMED_ROWS} caps the list")
    examples = m["unpredicted_move_examples"]
    if examples:
        lines += ["", "## unpredicted-move cases", ""]
        for ex in examples:
            p = ex["prediction"]
            lines.append(
                f"- `{ex['round_id']}` / `{ex['variant_id']}` — predicted "
                f"`{p['direction']}` `{p['metric']}` by at least `{p['threshold']}`; the "
                f"largest measured move was `{ex['largest_delta']:+.4f}` on "
                f"`{ex['largest_task']}`"
                + (" — the named bet came true as well" if ex.get("bet_met") else ""))
        if m["unpredicted_move_examples_truncated"]:
            lines.append(f"- ...and more; `NAMED_ROWS` = {NAMED_ROWS} caps the list")
    lines += [
        "",
        "## Provenance",
        f"- tool: `scripts/autoresearch/prediction_ledger.py` — schema {m['schema']}",
        "- source of record: `ledger.jsonl` per-task `composite_score` rows and the "
        "`prediction` field on each variant's `decision` row. Read-only: this instrument "
        "never appends to the ledger, and `window.ledger_written` is false by "
        "construction.",
    ]
    return "\n".join(lines)


def _now_from(stamp: str) -> datetime:
    """Parse back the `generated_at` that `measure` wrote — one clock, one format."""
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def publish(m: dict[str, Any], ledger_path: Path = DEFAULT_LEDGER,
            artifact_path: Path | None = None,
            rows_path: Path | None = None) -> dict[str, str]:
    """Write the dated artifact and append ONE row for this window. Both, always.

    The JSONL row is the summary only — `verdict_rows` stays in the markdown's named
    examples and the ledger-side records, so the growing series holds one small row per
    window rather than one growing file per run. `promote.py`-style gates read neither.
    """
    art, rows = paths_for(ledger_path,
                          _now_from(m["generated_at"]),
                          artifact_path, rows_path)
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text(artifact_text(m), encoding="utf-8")
    row = {k: v for k, v in m.items() if k != "verdict_rows"}
    row["artifact"] = str(art)
    with rows.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return {"artifact": str(art), "rows": str(rows)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Score autoresearch pre-registered predictions (#5107). "
                    "Reads the ledger; writes only its own artifact and series. "
                    "Report-only: always exits 0.")
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--days", type=int, default=28,
                    help="window width, default 28 (the four-week hold)")
    ap.add_argument("--artifact", type=Path, default=None,
                    help="override the dated markdown path")
    ap.add_argument("--rows", type=Path, default=None,
                    help=f"override the JSONL series path (default {ROWS_FILENAME} "
                         f"beside the ledger)")
    ap.add_argument("--no-write", action="store_true",
                    help="print the artifact without publishing either file")
    args = ap.parse_args(argv)

    m = measure(ledger_path=args.ledger, days=args.days)
    print(artifact_text(m))
    if not args.no_write:
        paths = publish(m, ledger_path=args.ledger,
                        artifact_path=args.artifact, rows_path=args.rows)
        print(f"published: {paths['artifact']}\n"
              f"series row: {paths['rows']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
