"""The scored half of the pre-registered prediction (#5107): classifier and publisher.

Clauses 3 and 4. The proposer writes one `{metric, direction, threshold}` bet per variant
(pinned in `tests/test_autoresearch_hypothesis.py`) and the round runner carries it onto
the variant's `decision` ledger row (pinned in `tests/test_autoresearch_deadline.py`).
This file pins the two halves that read it back AFTER the fact:

  * `classify_row` — one join between the stored prediction and the per-task delta the
    round already measured, returning exactly one state per scored variant.
  * `measure` / `publish` — one dated artifact plus one JSONL row per window, every rate
    with its n and a Wilson interval, and the median predicted magnitude the gaming check
    needs beside the hit rate.

The delta comes from `promotion_fp_rate.score_table` by construction: per-task evaluation
rows carry no baseline field, so a round's baseline is its own `BASELINE*` variant on the
same task. Nothing here gates anything; the last nodes pin the sentences that say so.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.autoresearch import prediction_ledger as pl  # noqa: E402
from scripts.autoresearch.promotion_fp_rate import score_table  # noqa: E402
from app.tool_quality import wilson_interval  # noqa: E402

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
ROUND = "R_20261210_120000"
A = "bench_002_write"
B = "bench_005_lookup"
BASE = "BASELINE_1700000000"


def decision(vid, prediction, *, round_id=ROUND):
    row = {"event": "decision", "round_id": round_id, "variant_id": vid,
           "hypothesis": "h"}
    if prediction is not None:
        row["prediction"] = prediction
    return row


def score_table_of(**by_variant):
    """A one-round score table, built from the rows the real join feeds `score_table`."""
    rows = [{"round_id": ROUND, "variant_id": vid, "task_id": task,
             "composite_score": score}
            for vid, per_task in by_variant.items()
            for task, score in per_task.items()]
    return score_table(rows)


def base(**scores):
    return {BASE: scores}


def trials_for(*, baseline, variants, round_id=ROUND):
    rows = [{"round_id": round_id, "variant_id": BASE, "task_id": t,
             "composite_score": s} for t, s in baseline.items()]
    for vid, per in variants.items():
        rows += [{"round_id": round_id, "variant_id": vid, "task_id": t,
                  "composite_score": s} for t, s in per.items()]
    return rows


def ledger_with(tmp_path, decisions, trials):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n"
                              for r in list(decisions) + list(trials)), encoding="utf-8")
    return ledger


# The one window most nodes read: a hit, a miss, an unpredicted move, a bet on a task
# that was never scored, and a variant that registered no prediction at all.
WINDOW_DECISIONS = [
    decision("V_hit", {"metric": A, "direction": "up", "threshold": 0.10}),
    decision("V_miss", {"metric": A, "direction": "up", "threshold": 0.20}),
    decision("V_unpred", {"metric": A, "direction": "up", "threshold": 0.10}),
    decision("V_noscore", {"metric": B, "direction": "up", "threshold": 0.10}),
    decision("V_none", None),
]
WINDOW_VARIANTS = {
    "V_hit": {A: 0.85},              # +0.15 on the named task
    "V_miss": {A: 0.74},             # +0.04, under the 0.20 bet
    "V_unpred": {A: 0.85, B: 0.99},  # named A, moved B hardest
    "V_noscore": {A: 0.99},          # bet on B; B was never scored
    "V_none": {A: 0.90},
}
WINDOW_BASELINE = {A: 0.70, B: 0.70}


@pytest.fixture
def window_ledger(tmp_path):
    return ledger_with(tmp_path, WINDOW_DECISIONS,
                       trials_for(baseline=WINDOW_BASELINE, variants=WINDOW_VARIANTS))


# ── clause 3: one state per scored variant ────────────────────────────────────


def test_the_state_vocabulary_is_three_verdicts_and_three_named_unscored_states():
    assert pl.VERDICTS == ("predicted-hit", "predicted-miss", "unpredicted-move")
    assert pl.UNSCORED_STATES == ("unscored-no-prediction", "unscored-no-baseline",
                                  "unscored-no-score-for-metric")
    assert len(pl.ALL_STATES) == 6 == len(set(pl.ALL_STATES))


def test_a_prediction_the_measurement_confirms_is_a_hit():
    tbl = score_table_of(**base(**{A: 0.70}), V_hit={A: 0.85})
    out = pl.classify_row(WINDOW_DECISIONS[0], tbl)
    assert out["verdict"] == pl.HIT
    assert out["prediction"]["metric"] == A
    assert out["predicted_delta"] == pytest.approx(0.15)
    assert out["signed_delta"] == pytest.approx(0.15)


def test_a_prediction_of_the_wrong_direction_is_a_miss_not_an_absence():
    """The proposer named the task and the size and got the sign wrong: a miss."""
    tbl = score_table_of(**base(**{A: 0.70}), V_a={A: 0.55})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.10}), tbl)
    assert out["verdict"] == pl.MISS
    assert out["signed_delta"] == pytest.approx(-0.15), "signed against the direction"


def test_a_prediction_of_down_is_a_hit_when_the_metric_falls():
    tbl = score_table_of(**base(**{A: 0.70}), V_a={A: 0.50})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "down",
                                           "threshold": 0.15}), tbl)
    assert out["verdict"] == pl.HIT


def test_a_move_smaller_than_the_threshold_is_a_miss():
    tbl = score_table_of(**base(**{A: 0.70}), V_a={A: 0.749})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.05}), tbl)
    assert out["verdict"] == pl.MISS
    assert out["signed_delta"] == pytest.approx(0.049)


def test_a_prediction_met_exactly_at_its_threshold_is_a_hit_not_a_miss():
    """>= is the contract: the threshold is the SMALLEST delta believed possible."""
    tbl = score_table_of(**base(**{A: 0.70}), V_a={A: 0.80})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.10}), tbl)
    assert out["verdict"] == pl.HIT


def test_the_largest_unnamed_move_is_an_unpredicted_move_even_when_the_bet_came_true():
    """The clause's whole point: a winner the proposer never foresaw, which a prose
    hypothesis alone would have absorbed as "see, it worked"."""
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.85, B: 0.99})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.10}), tbl)
    assert out["verdict"] == pl.UNPREDICTED_MOVE
    assert out["prediction"]["metric"] == A
    assert out["largest_task"] == B
    assert out["largest_delta"] == pytest.approx(0.29)
    assert out["signed_delta"] == pytest.approx(0.15), "the bet itself came true"


def test_a_small_named_move_beside_a_bigger_unnamed_one_is_still_an_unpredicted_move():
    """A hit on a metric the proposal also moved is not what it predicted."""
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.76, B: 0.90})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.05}), tbl)
    assert out["verdict"] == pl.UNPREDICTED_MOVE
    assert out["signed_delta"] == pytest.approx(0.06), "the named metric did come true"


def test_a_failed_bet_with_a_large_unnamed_move_is_an_unpredicted_move_not_a_miss():
    """The review's own row: predict A `up` 0.10, measure A -0.05 and B +0.30.

    The named bet is false, so on a score-the-bet-first classifier this row comes back
    `predicted-miss` and leaves the ledger's headline count — the volume of
    post-hoc-rationalization it exists to hold. Clause 3 defines the state by WHAT moved
    ("the largest-magnitude task delta is a task the prediction did not name"), not by
    whether the bet landed, so an unclaimed task moving 0.30 on a 0.10 bet is booked as
    the move it was whatever the named task did.
    """
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.65, B: 1.00})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.10}), tbl)
    assert out["verdict"] == pl.UNPREDICTED_MOVE
    assert out["signed_delta"] == pytest.approx(-0.05), "the named bet is false"
    assert out["bet_met"] is False, "and the record says so, rather than losing it"
    assert out["largest_task"] == B
    assert out["largest_delta"] == pytest.approx(0.30)


def test_an_unpredicted_move_where_the_bet_was_met_is_counted_outside_the_hit_rate(
        tmp_path):
    """The guard's cost, published: the shadowed hit is a separate count, never the rate.

    Without `shadowed_hits` the arithmetic over `judged_rows` would have a hole exactly
    as wide as the rows the guard pulled out of `hit_rate`, and the hole would read as
    missing scores rather than as reclassified bets.
    """
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.85, B: 0.99})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.10}), tbl)
    assert out["verdict"] == pl.UNPREDICTED_MOVE
    assert out["bet_met"] is True, "the shadow is recorded, so it stays recoverable"

    ledger = ledger_with(tmp_path, [decision("V_shadow", {"metric": A, "direction": "up",
                                                          "threshold": 0.10})],
                         trials_for(baseline=WINDOW_BASELINE,
                                    variants={"V_shadow": {A: 0.85, B: 0.99}}))
    m = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert m["hit_rate"] == {"k": 0, "n": 1, "rate": 0.0, "ci95": m["hit_rate"]["ci95"]}
    assert m["shadowed_hits"] == 1, "bet true, filed as a move: the reconciling count"
    assert "filed `unpredicted-move`" in pl.artifact_text(m)


def test_a_composite_prediction_never_fires_the_unnamed_move_guard():
    """`composite` names the aggregate, and every task delta is part of what it named.

    The guard is for a bet on ONE task that another task answered. Without the
    exclusion, every aggregate prediction would read as an unpredicted move the moment
    any single task moved hardest — which would make predicting `composite` strictly
    worse than naming a task, and the closed list offers it as a legitimate bet. This
    row is built so the largest task delta (+0.20 on A) exceeds the 0.25 aggregate bet's
    per-task leader while the aggregate itself (+0.15) falls short: a MISS on the mean,
    and not the guard's `unpredicted-move`.
    """
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.90, B: 0.80})
    out = pl.classify_row(decision("V_a", {"metric": pl.COMPOSITE_METRIC,
                                           "direction": "up", "threshold": 0.25}), tbl)
    assert out["verdict"] == pl.MISS
    assert out["predicted_delta"] == pytest.approx(0.15), "the mean of the task deltas"
    assert out["largest_task"] == A, "a task moved hardest, and it is not the guard"


def test_a_composite_prediction_is_compared_against_the_same_aggregate_it_named():
    """`composite` is the mean of the per-task deltas; the per-task guard cannot fire on
    it, or every aggregate prediction would read as an unpredicted move."""
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_a={A: 0.90, B: 0.80})
    out = pl.classify_row(decision("V_a", {"metric": pl.COMPOSITE_METRIC,
                                           "direction": "up", "threshold": 0.14}), tbl)
    assert out["verdict"] == pl.HIT
    assert out["predicted_delta"] == pytest.approx(0.15)


def test_a_variant_with_no_score_for_its_predicted_task_is_unscored_not_a_hit():
    """The load-bearing asymmetry: an absent measurement is not evidence of anything."""
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}), V_noscore={A: 0.99})
    out = pl.classify_row(WINDOW_DECISIONS[3], tbl)
    assert out["verdict"] == pl.UNSCORED_NO_METRIC
    assert out["predicted_delta"] is None
    assert out.get("signed_delta") is None


def test_a_variant_with_no_prediction_at_all_is_a_separate_state_from_no_score():
    """Two different shortfalls: the proposer bet nothing, versus a bet left unmeasured."""
    tbl = score_table_of(**base(**{A: 0.70}), V_x={A: 0.95})
    assert pl.classify_row(decision("V_x", None), tbl)["verdict"] \
        == pl.UNSCORED_NO_PREDICTION
    assert pl.classify_row(WINDOW_DECISIONS[3],
                           score_table_of(**base(**{A: 0.7, B: 0.7}),
                                          V_noscore={A: 0.99}))["verdict"] \
        == pl.UNSCORED_NO_METRIC


def test_a_variant_with_no_baseline_row_is_unscored_because_nothing_is_a_delta():
    """A lone 0.95 is not a rise, and it must not be filed as a WRONG prediction."""
    tbl = score_table_of(V_a={A: 0.95})
    out = pl.classify_row(decision("V_a", {"metric": A, "direction": "up",
                                           "threshold": 0.05}), tbl)
    assert out["verdict"] == pl.UNSCORED_NO_BASELINE


def test_an_unreadable_stored_prediction_is_unscored_rather_than_repaired():
    """The proposal contract already refused these; a stray one is booked, not fixed."""
    tbl = score_table_of(**base(**{A: 0.70}), V_a={A: 0.95})
    for bad in ({"metric": A, "direction": "sideways", "threshold": 0.05},
                {"metric": A, "direction": "up", "threshold": 0},
                {"metric": "", "direction": "up", "threshold": 0.05}):
        assert pl.classify_row(decision("V_a", bad), tbl)["verdict"] \
            == pl.UNSCORED_NO_PREDICTION, bad


def test_every_classified_row_carries_exactly_one_state_from_the_closed_set():
    tbl = score_table_of(**base(**{A: 0.70, B: 0.70}),
                         V_hit={A: 0.85}, V_miss={A: 0.74}, V_unpred={A: 0.85, B: 0.99},
                         V_noscore={A: 0.99}, V_none={A: 0.90})
    outs = pl.classify_rows(WINDOW_DECISIONS, tbl)
    assert [o["verdict"] for o in outs] == [
        pl.HIT, pl.MISS, pl.UNPREDICTED_MOVE, pl.UNSCORED_NO_METRIC,
        pl.UNSCORED_NO_PREDICTION]
    for o in outs:
        assert o["verdict"] in pl.ALL_STATES


def test_classify_rows_skips_a_decision_that_has_no_trial_rows_at_all():
    """A decision row with no scores is reported by count, not classified blind."""
    tbl = score_table_of(**base(**{A: 0.70}), V_hit={A: 0.85})
    assert [o["variant_id"] for o in pl.classify_rows(WINDOW_DECISIONS, tbl)] == ["V_hit"]


# ── clause 4: coverage, hit rate with n and Wilson, magnitude ─────────────────


def test_the_hit_rate_is_published_with_its_n_and_a_wilson_interval_never_bare(
        window_ledger):
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    hit = m["hit_rate"]
    assert hit["k"] == 1 and hit["n"] == 3, "only judgeable bets enter the denominator"
    assert hit["rate"] == pytest.approx(1 / 3, abs=1e-4)
    lo, hi = wilson_interval(1, 3)
    assert hit["ci95"] == [round(max(0.0, lo), 4), round(min(1.0, hi), 4)]
    assert hit["ci95"][0] < hit["rate"] < hit["ci95"][1]
    text = pl.artifact_text(m)
    assert f"n={hit['n']}" in text
    assert "CI95" in text


def test_an_empty_window_publishes_its_vocabulary_as_no_measurement(tmp_path):
    ledger = ledger_with(tmp_path, [], [])
    m = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert m["denominator"]["scored_rows"] == 0
    assert m["hit_rate"] == {"k": 0, "n": 0, "rate": None, "ci95": None}
    assert m["unpredicted_move"]["n"] == 0
    text = pl.artifact_text(m)
    assert "no scored variant" in text
    # An unmeasured population publishes `none`, never a NaN a reader could parse as a
    # number; word-bounded, because "provenance" contains the letters by accident.
    assert not re.search(r"\bnan\b", text, re.IGNORECASE)


def test_coverage_states_the_shortfall_in_rows_not_only_a_percentage(tmp_path):
    extra = decision("V_no_pred_scored", None)
    ledger = ledger_with(tmp_path, [extra] + WINDOW_DECISIONS,
                         trials_for(baseline=WINDOW_BASELINE,
                                    variants={**WINDOW_VARIANTS,
                                              "V_no_pred_scored": {A: 0.90}}))
    m = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert m["coverage"]["n"] == 6
    # 4 of the 6 scored rows carry a prediction: V_none and the added
    # V_no_pred_scored both registered nothing, so coverage is 4/6 and the shortfall
    # is stated as 2 rows, not as a percentage a reader has to multiply back.
    assert m["coverage"]["k"] == 4 and m["coverage"]["n"] == 6
    assert m["coverage"]["rate"] == pytest.approx(4 / 6, abs=1e-4)
    assert m["coverage"]["ci95"][0] > 0.0, "a Wilson interval, not a bare fraction"
    short = m["coverage_shortfall"]
    assert short["n"] == 2
    assert {r["variant_id"] for r in short["named"]} == {"V_none", "V_no_pred_scored"}, (
        "the shortfall is named row by row, so a reader can go and look")
    assert "2 row(s) carried no prediction" in pl.artifact_text(m)


def test_the_median_predicted_magnitude_rides_beside_the_hit_rate(window_ledger):
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    assert m["median_predicted_magnitude"] == pytest.approx(0.10)
    assert m["median_predicted_magnitude_by_verdict"][pl.HIT] == pytest.approx(0.10)
    assert m["median_predicted_magnitude_by_verdict"][pl.MISS] == pytest.approx(0.20)
    # The gaming control sits beside the rate on purpose: accuracy alone would reward a
    # proposer that bets only on what is cheapest to move.
    assert "Median predicted magnitude" in pl.artifact_text(m)


def test_the_unpredicted_move_share_names_the_variant_it_is_talking_about(window_ledger):
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    block = m["unpredicted_move"]
    # Each field checked against a value the node computes, never against the block's own
    # key: comparing `ci95` to `m["unpredicted_move"]["ci95"]` is true whatever the
    # interval becomes, so an interval regression could not fail this node.
    assert block["k"] == 1 and block["n"] == 3
    assert block["rate"] == pytest.approx(1 / 3, abs=1e-4)
    lo, hi = wilson_interval(1, 3)
    assert block["ci95"] == [round(max(0.0, lo), 4), round(min(1.0, hi), 4)]
    assert block["ci95"][0] < block["rate"] < block["ci95"][1]
    named = m["unpredicted_move_examples"]
    assert len(named) == 1
    assert named[0]["variant_id"] == "V_unpred"
    assert named[0]["prediction"]["metric"] == A
    assert named[0]["largest_task"] == B
    text = pl.artifact_text(m)
    assert "## unpredicted-move cases" in text
    assert "bench_005_lookup" in text.split("## unpredicted-move cases")[1]


def test_a_population_under_the_floor_says_so_on_its_face(window_ledger):
    """n=3 cannot separate a hit rate from chance; the artifact has to admit that."""
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    assert m["low_n"] is True
    assert m["low_n_floor"] == pl.LOW_N_FLOOR == 20
    assert "Descriptive, not a verdict" in pl.artifact_text(m)


def test_publish_writes_one_dated_artifact_and_appends_exactly_one_row(
        window_ledger, tmp_path):
    """One call is one window: one dated markdown file, one appended JSONL row."""
    out = tmp_path / "out"
    out.mkdir()
    artifact = out / f"{pl.ARTIFACT_STEM}-2026-12-11.md"
    rows_file = out / pl.ROWS_FILENAME
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    written = pl.publish(m, ledger_path=window_ledger,
                         artifact_path=artifact, rows_path=rows_file)
    assert Path(written["artifact"]) == artifact and artifact.exists()
    published = [json.loads(line) for line in rows_file.read_text().splitlines()]
    assert len(published) == 1
    row = published[0]
    for key in ("schema", "window", "coverage", "coverage_shortfall", "hit_rate",
                "unpredicted_move", "median_predicted_magnitude", "low_n"):
        assert key in row
    assert row["hit_rate"]["n"] == 3
    assert "NaN" not in json.dumps(row)
    assert artifact.read_text().startswith("# Autoresearch prediction ledger")
    assert pl.ARTIFACT_STEM == "autoresearch-prediction-ledger"


def test_publishing_leaves_the_measured_store_single_schema_and_re_readable(tmp_path):
    """The refused round's first finding, pinned: the publisher must not write into the
    store it reads.

    `publish` once took `--ledger` as its output path, so a published window row landed in
    `ledger.jsonl` — the file the round runner appends to and every other autoresearch
    reader reads. Its `schema`-tagged rows are a shape no existing reader was taught, so
    the same `measure` call re-run over a store that had been published to read back rows
    it could not classify, and the coverage figure moved because of a report, not a run.
    The two files now go beside the ledger under their own names, and the ledger's bytes
    do not move at all.
    """
    ledger = ledger_with(tmp_path, WINDOW_DECISIONS,
                         trials_for(baseline=WINDOW_BASELINE, variants=WINDOW_VARIANTS))
    before = ledger.read_bytes()
    m = pl.measure(ledger_path=ledger, days=28, now=NOW)
    pl.publish(m, ledger_path=ledger)
    assert ledger.read_bytes() == before, "the measured store was written to"
    assert ledger.name == "ledger.jsonl"
    rows_file = ledger.parent / pl.ROWS_FILENAME
    assert rows_file.exists() and rows_file != ledger
    # And a re-read over the untouched store gives the identical figure: the report is not
    # an input to the next report.
    again = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert again["hit_rate"] == m["hit_rate"]
    assert again["coverage"] == m["coverage"]


def test_publish_appends_a_second_window_rather_than_rewriting_the_first(
        window_ledger, tmp_path):
    """The series is what makes a hit rate readable as a trend, so a re-run may not
    overwrite the row an earlier window published."""
    out = tmp_path / "out"
    out.mkdir()
    rows_file = out / pl.ROWS_FILENAME
    m1 = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    pl.publish(m1, ledger_path=window_ledger,
               artifact_path=out / f"{pl.ARTIFACT_STEM}-2026-12-11.md",
               rows_path=rows_file)
    earlier = datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc)
    m2 = pl.measure(ledger_path=window_ledger, days=28, now=earlier)
    pl.publish(m2, ledger_path=window_ledger,
               artifact_path=out / f"{pl.ARTIFACT_STEM}-2026-11-11.md",
               rows_path=rows_file)
    published = [json.loads(line) for line in rows_file.read_text().splitlines()]
    assert len(published) == 2
    assert {p["generated_at"][:10] for p in published} == {"2026-12-11", "2026-11-11"}
    assert len(list(out.glob(f"{pl.ARTIFACT_STEM}-*.md"))) == 2


def test_the_window_is_cut_on_the_round_id_so_a_growing_ledger_cannot_move_it(tmp_path):
    """A count over the whole store is a fact about WHEN it ran (#1193's lesson)."""
    old = "R_20260101_120000"
    decisions = list(WINDOW_DECISIONS) + [
        decision("V_old", {"metric": A, "direction": "up", "threshold": 0.05},
                 round_id=old)]
    trials = trials_for(baseline=WINDOW_BASELINE, variants=WINDOW_VARIANTS) + [
        {"round_id": old, "variant_id": BASE, "task_id": A, "composite_score": 0.70},
        {"round_id": old, "variant_id": "V_old", "task_id": A, "composite_score": 0.95}]
    ledger = ledger_with(tmp_path, decisions, trials)
    m = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert m["window"]["cutoff_round_id"] == "R_20261211_zzzzzz"
    assert m["window"]["lower_round_id"] == "R_20261113_zzzzzz"
    assert m["denominator"]["decision_rows"] == 5, "the January round is outside 28 days"
    again = pl.measure(ledger_path=ledger, days=28, now=NOW)
    assert again["hit_rate"]["n"] == m["hit_rate"]["n"]


def test_the_dated_artifact_name_and_the_row_stamp_are_one_clock_utc_iso(window_ledger,
                                                                          tmp_path):
    """One UTC stamp feeds three readers: the ISO row, the artifact name, and the parse
    `publish` uses to get from one to the other (#4940's one-clock rule).

    Asserting the literal twice would pass with the artifact named from a different
    clock, which is the failure this node is for: a row stamped `2026-12-11` whose
    artifact is `…-2026-12-10.md` is two dates in one publication, and a reader who
    follows the row's `artifact` field lands on the wrong day.
    """
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    assert m["generated_at"] == "2026-12-11T12:00:00Z"
    assert pl._now_from(m["generated_at"]) == NOW, "the stamp round-trips to the same clock"
    art, _rows = pl.paths_for(window_ledger, NOW)
    assert art.name == f"{pl.ARTIFACT_STEM}-2026-12-11.md"

    out = tmp_path / "pub"
    written = pl.publish(m, ledger_path=window_ledger,
                         artifact_path=out / art.name,
                         rows_path=out / pl.ROWS_FILENAME)
    published = json.loads((out / pl.ROWS_FILENAME).read_text())
    date_stem = Path(written["artifact"]).stem
    assert date_stem == f"{pl.ARTIFACT_STEM}-{published['generated_at'][:10]}", (
        "the artifact's date and the row's stamp are the same day, read once")
    assert Path(written["artifact"]).exists()


def test_the_artifact_states_the_denominator_it_cannot_reach(window_ledger):
    """The acceptance asked for unpredicted moves among PROMOTED variants; at 5 promoted
    rows in the store's whole life the artifact names the substitution instead of
    silently changing subject."""
    text = pl.artifact_text(pl.measure(ledger_path=window_ledger, days=28, now=NOW))
    assert "never promoted" in text
    assert "BASELINE" in text and "placebo" in text
    assert "Substitution owed a ruling" in text


def test_the_artifact_states_that_nothing_is_gated_on_it(window_ledger):
    m = pl.measure(ledger_path=window_ledger, days=28, now=NOW)
    text = pl.artifact_text(m)
    assert "NO promotion decision is gated on prediction coverage or hit rate" in text
    assert "nothing in `promote.evaluate_promotion` reads a prediction" in text


def test_the_wilson_interval_the_publisher_quotes_is_the_shared_helper():
    """Delegated to eval.stats.wilson_ci, so one arithmetic cannot drift from the other."""
    lo0, hi0 = wilson_interval(0, 0)
    assert lo0 != lo0 and hi0 != hi0, "n=0 is undefined, not a zero-width interval"
    lo, hi = wilson_interval(0, 10)
    assert lo == 0.0 and hi > 0.27, "k=0 must not publish a zero-width interval"
    lo2, hi2 = wilson_interval(10, 10)
    assert hi2 == 1.0 and lo2 < 0.73
    for k, n in ((1, 3), (1, 4), (7, 20)):
        lo3, hi3 = wilson_interval(k, n)
        assert 0.0 <= lo3 <= k / n <= hi3 <= 1.0
