"""#4795 — the offline eval that decides whether an EM-fitted match probability
re-ranks the labelled head better than the hand-weighted entity-merge score, and
what its learned probability is worth.

Every test here runs against a fixture store built in `tmp_path`; none reads or
writes the live `_pipeline/memory-graph` data the weekly resolution pass owns.
The fixture is small and hand-counted so its numbers are checkable by a reader
holding nothing but this file:

- **88 pool pairs** in the newest dated log, **35 at or above the incumbent's 4.0
  floor**, max score 7.0, and the 35th-highest score is exactly 4.6.
- **19 verdict rows over 18 distinct pairs**, of which **16 join**: `same` 6,
  `related` 5, `distinct` 5. One verdict says `maybe` (unusable, and NOT counted
  as unjoined), one pair exists only in the OLDER log (unjoined), and the newest
  row per pair wins, so a pair first judged `related` and later `same` is counted
  once, as `same`.
- The incumbent's AUC on that 6-positive / 10-negative holdout is hand-countable:
  the two `related` hub pairs, scoring 5.4 and 4.8 on the strength of ten shared
  neighbours, outrank five of the six positives. That is **2+2+2+1+2 = 9
  inversions out of 60 ordered pairs → AUC 0.85**, and the incumbent's top-6
  slice holds 4 of the 6 positives. Those are the exact numbers the learned arm
  has to beat, and it can, because the two hubs are high only while the neighbour
  term is a raw count — the degree bias the item's step-4 ablation is about.

Clause map (the item's five separately-checkable clauses):
1. join, `labels` block, unjoinable excluded → `test_join_*`,
   `test_unusable_*`, `test_newest_candidate_log_*`,
   `test_report_scores_only_the_newest_dated_log`,
   `test_unjoinable_pairs_are_excluded_from_both_arms`
2. EM over ordinal bins of the existing features, numpy only, >=3 inits, AUC
   spread → `test_em_*`, `test_feature_bands_*`, `test_auc_score_*`
3. both arms' AUC on one binary target, precision at the cut with a 95 % Wilson
   interval from `eval.stats.wilson_ci` → `test_both_arms_*`,
   `test_incumbent_auc_*`, `test_precision_at_*`
4. calibration table, and the report landing under `PIPELINE_DIR/memory-graph` →
   `test_calibration_*`, `test_report_is_written_under_pipeline_memory_graph`
5. the degree-bias ablation's AUC → `test_degree_ablation_*`, `test_dice_*`

Plus the two scope bars the acceptance check draws: the live selection path is
untouched (`test_eval_leaves_the_live_selection_path_intact`), and the eval
imports no modelling library beyond numpy.
"""
from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MEMORY = ROOT / "scripts" / "memory"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(MEMORY))

import eval_merge_matcher as emm  # noqa: E402
from app.paths import PIPELINE_DIR  # noqa: E402
from eval.stats import wilson_ci  # noqa: E402

SCRIPT = MEMORY / "semantic-entity-resolution.py"
EVAL_SRC = (MEMORY / "eval_merge_matcher.py").read_text(encoding="utf-8")

NEWEST = "semantic-entity-candidates-2026-12-02.jsonl"
OLDER = "semantic-entity-candidates-2026-11-25.jsonl"


def live_score(jaccard: float, stem: bool, shared: int) -> float:
    """The pass's own ordering, restated here independently of the module under
    test, so a fixture row's stored `score` is a claim about the pass and not a
    copy of the eval's arithmetic."""
    return jaccard * 3.0 + (1.0 if stem else 0.0) + min(shared, 10) * 0.3


def _row(a, b, jaccard, stem, shared, deg_a, deg_b, facts_a=1, facts_b=1, score=None):
    row = {"a": a, "b": b, "jaccard": jaccard, "shares_stem": stem,
           "shared_neighbors": shared, "deg_a": deg_a, "deg_b": deg_b,
           "facts_a": facts_a, "facts_b": facts_b}
    row["score"] = round(live_score(jaccard, stem, shared), 3) if score is None else score
    return row


# --- the labelled head: 6 `same`, 5 `related`, 5 `distinct` -------------------
# (name, name, jaccard, stem, shared, deg_a, deg_b, facts_a, facts_b, incumbent)
POS_ROWS = [
    _row("Alpha Model", "Alpha Model V2", 1.0, True, 12, 7, 9, 3, 2),          # 7.0
    _row("Depth Anything 3", "Depth Anything V3", 0.6, True, 6, 5, 6, 2, 2),    # 4.6
    _row("Qwen3 TTS", "Qwen3 Text To Speech", 0.5, True, 4, 4, 5, 2, 1),        # 3.7
    _row("Splink", "Splink Record Linkage", 0.4, True, 3, 3, 4, 1, 1),          # 3.1
    _row("GR00T 2", "GR00T N1.7", 1.0, True, 4, 9, 12, 2, 3),                   # 5.2
    _row("Grader Identity", "Grader Identity Drift", 0.5, True, 1, 3, 3),       # 2.8
]
NEG_ROWS = [
    _row("Intel", "Intel Pipeline", 0.8, False, 10, 200, 180, 40, 3),           # 5.5→5.4 related
    _row("lloyd/SOUL.md", "lloyd/MEMORY.md", 0.6, False, 10, 12, 15, 9, 11),    # 4.8 related
    _row("Idler", "Sleep Mode", 0.0, False, 4, 6, 7, 2, 2),                     # 1.2 related
    _row("Mission Control", "Grafana Dashboard", 0.0, False, 1, 9, 8),          # 0.3 related
    _row("kg.sqlite", "aliases table", 0.2, False, 2, 50, 60, 4, 2),            # 1.2 related
    _row("Beta Pipeline", "Gamma Scheduler", 0.0, False, 0, 3, 4),              # 0.0 distinct
    _row("Knowledge Library", "Morning Briefing", 0.0, False, 0, 55, 60),       # 0.0 distinct
    _row("supply chain", "wake word", 0.0, False, 0, 50, 50),                   # 0.0 distinct
    _row("djev", "vllm", 0.2, False, 1, 50, 60),                                # 0.9 distinct
    _row("tts fidelity", "gpu ram", 0.25, False, 0, 50, 60, score=999.0),       # 0.75 distinct
]
VERDICTS = ([("same", r) for r in POS_ROWS]
            + [("related", r) for r in NEG_ROWS[:5]]
            + [("distinct", r) for r in NEG_ROWS[5:]])

#: Unlabelled pairs that look like duplicates on every feature the matcher reads.
UNLAB_POS = [
    _row(f"unlab pos {i:02d}", f"unlab pos {i:02d} extended", 1.0, True, 6,
         [5, 4, 9, 3][i % 4], [6, 5, 12, 4][i % 4],
         [2, 2, 3, 1][i % 4], [2, 1, 2, 1][i % 4])
    for i in range(30)]
#: Unlabelled tail pairs: weak name signal, and the SAME high-degree, many-fact
#: shapes the two `related` hubs in the head carry. That is what lets the fit
#: learn that a 200-edge end of a pair is not itself evidence of a duplicate,
#: which is the whole reason a learned score can beat a raw neighbour count here.
UNLAB_NEG = [
    _row(f"unlab tail {i:02d}", f"unlab other {i:02d}",
         [0.0, 0.1, 0.2][i % 3], False, i % 3,
         [50, 12, 200, 30][i % 4], [60, 15, 180, 40][i % 4],
         [1, 9, 40, 4][i % 4], [1, 11, 3, 2][i % 4])
    for i in range(40)]
#: A pair with no edges at all — the 0/0 case Dice must not divide by.
ZERO_EDGE = _row("Zero Edges A", "Zero Edges B", 0.5, False, 0, 0, 0, 0, 0)     # 1.5
#: In the pool and judged, with a verdict string this eval cannot place.
MAYBE_ROW = _row("Hyperparam", "Hyper Parameter Sweep", 0.5, True, 2, 4, 4)     # 3.1
#: Judged, but only ever generated in the OLDER log: unjoinable.
GONE_ROW = _row("Zeta Note", "Zeta Notes", 0.8, True, 5, 6, 6)

POOL_ROWS = POS_ROWS + NEG_ROWS + UNLAB_POS + UNLAB_NEG + [ZERO_EDGE, MAYBE_ROW]


def _verdict_row(a, b, verdict, confidence=0.9, judged_at="2026-11-30T10:00:00+00:00",
                 feats=None):
    """One cache row, shaped exactly like the rows on disk today.

    `feats` is the vector #4876 adds: the pass's own eight per-pair numbers,
    written at judge time. Absent by default because every number the rest of
    this file hand-counts (16 joined, 1 unjoined, incumbent AUC 0.85) is the
    pre-#4876 log-join figure, and the fallback path has to keep producing it.
    """
    row = {"a": a, "b": b, "verdict": verdict, "confidence": confidence,
           "def_a": "aaa", "def_b": "bbb", "key": f"{a}|{b}",
           "reason": "fixture", "judged_at": judged_at}
    if feats is not None:
        row["feats"] = feats
    return row


def _feats(row: dict) -> dict:
    """The vector the pass would have stored for this pool row, in its key order."""
    return {k: row[k] for k in emm.PAIR_FEATURE_KEYS}


def _write(store: Path, name: str, rows: list[dict]) -> Path:
    p = store / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


@pytest.fixture
def store(tmp_path):
    """A memory-graph store: two dated logs and a verdict cache."""
    assert len(POOL_ROWS) == 88, "the docstring's arithmetic depends on this count"
    _write(tmp_path, NEWEST, POOL_ROWS)
    _write(tmp_path, OLDER, [GONE_ROW, UNLAB_NEG[0]])
    rows = [_verdict_row(r["a"], r["b"], v) for v, r in VERDICTS]
    # One pair written in the OPPOSITE a/b order, to pin the unordered join.
    rows[VERDICTS.index(("related", NEG_ROWS[3]))] = _verdict_row(
        NEG_ROWS[3]["b"], NEG_ROWS[3]["a"], "related")
    # One pair first judged `related`, later `same`: the LAST row is the verdict.
    qwen = VERDICTS.index(("same", POS_ROWS[2]))
    rows.insert(qwen, _verdict_row(POS_ROWS[2]["a"], POS_ROWS[2]["b"], "related",
                                   judged_at="2026-10-01T10:00:00+00:00"))
    rows.append(_verdict_row(MAYBE_ROW["a"], MAYBE_ROW["b"], "maybe"))
    rows.append(_verdict_row(GONE_ROW["a"], GONE_ROW["b"], "same"))
    _write(tmp_path, emm.VERDICT_CACHE_NAME, rows)
    return tmp_path


@pytest.fixture
def report(store):
    return emm.build_report(pool_dir=store, slice_size=2000, n_inits=4)


# --- clause 1: the join, the label inventory, and what may not be scored -----

def test_join_counts_labels_per_class_and_counts_unjoined(store):
    labels = emm.build_report(pool_dir=store, slice_size=2000,
                              n_inits=3)["labels"]
    assert labels["joined"] == {"same": 6, "related": 5, "distinct": 5}
    assert labels["joined_total"] == 16
    assert labels["positives"] == 6
    assert labels["negatives"] == 10
    assert labels["unjoined"] == 1
    assert labels["unjoined_pairs"] == [{"a": "Zeta Note", "b": "Zeta Notes",
                                         "verdict": "same"}]
    assert labels["verdict_rows"] == 19
    assert labels["distinct_pairs"] == 18


def test_join_is_on_the_unordered_pair_and_the_newest_row_wins(store):
    pool, _ = emm.read_jsonl(store / NEWEST)
    verdicts, _stats = emm.load_verdicts(store / emm.VERDICT_CACHE_NAME)
    joined, labels, _unjoined = emm.join_verdicts_to_pool(pool, verdicts)
    by_pair = {emm.pair_key(r["a"], r["b"]): r for r in joined}
    # The cache row is ("Grafana Dashboard", "Mission Control"); the pool has the
    # other order. A key that respected the order would lose this pair.
    rev = emm.pair_key("Mission Control", "Grafana Dashboard")
    assert rev in by_pair, "the join lost a pair for having its names flipped"
    qwen = emm.pair_key("Qwen3 TTS", "Qwen3 Text To Speech")
    assert by_pair[qwen]["verdict"] == "same", "the cache's LAST row is the verdict"
    assert labels["joined"]["same"] == 6 and labels["joined"]["related"] == 5
    assert all(r["y"] == (1 if r["verdict"] == "same" else 0) for r in joined)


def test_unusable_verdict_string_is_not_counted_as_unjoined(store):
    labels = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)["labels"]
    assert labels["pairs_with_unusable_verdict"] == 1
    assert labels["unjoined"] == 1
    assert "Hyperparam" not in json.dumps(labels["unjoined_pairs"])


def test_newest_candidate_log_is_chosen_by_its_name_and_not_by_mtime(store):
    future = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    os.utime(store / OLDER, (future, future))
    assert emm.newest_candidate_log(store).name == NEWEST
    assert emm.newest_candidate_log(store / "nowhere") is None


def test_report_scores_only_the_newest_dated_log(store):
    report = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)
    assert report["inputs"]["candidate_log"] == str(store / NEWEST)
    assert str(PIPELINE_DIR) not in json.dumps(report["inputs"])
    assert report["pool"]["pairs"] == 88


def test_unjoinable_pairs_are_excluded_from_both_arms(report):
    labels = report["labels"]
    scored = {(p["a"], p["b"]) for p in report["scored_pairs"]}
    for row in labels["unjoined_pairs"]:
        assert (row["a"], row["b"]) not in scored
        assert (row["b"], row["a"]) not in scored
    assert not [p for p in scored if "Hyperparam" in p]
    for arm in ("incumbent", "learned", "degree_ablation"):
        assert report["arms"][arm]["n"] == labels["joined_total"] == len(scored)


# --- #4876: the feature vector travels inside the verdict row ----------------
#
# Why this exists, measured on the live store 2026-12-04: the cache spans
# `judged_at` 2026-09-30 → 2026-12-02 (1,487 rows) while the eval reads exactly
# ONE candidate log — the newest dated one — and the oldest surviving log is
# 2026-11-04. So every Sept/Oct judgment is scored only if the pair happens to
# regenerate in this week's pool, and the report already says `unjoined: 40`.
# Those 40 are the leading edge, not the size of the hole.

def test_with_no_stored_vector_every_join_is_a_log_join(store):
    """The pre-#4876 path, still the live reality for all 1,487 rows on disk."""
    labels = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)["labels"]
    assert labels["from_cache"] == 0
    assert labels["from_log"] == labels["joined_total"] == 16
    assert labels["unjoined"] == 1
    assert labels["pairs_with_stored_features"] == 0


def test_a_stored_vector_is_preferred_and_counted_apart_from_a_log_join(store):
    rows = [_verdict_row(r["a"], r["b"], v, feats=_feats(r)) for v, r in VERDICTS]
    _write(store, emm.VERDICT_CACHE_NAME, rows)
    pool, _ = emm.read_jsonl(store / NEWEST)
    verdicts, _ = emm.load_verdicts(store / emm.VERDICT_CACHE_NAME)
    joined, labels, unjoined = emm.join_verdicts_to_pool(pool, verdicts)
    assert unjoined == []
    assert labels["joined_total"] == 16
    assert labels["from_cache"] == 16 and labels["from_log"] == 0
    assert labels["pairs_with_stored_features"] == 16
    # The two counts are not asserted as constants of this fixture: they are
    # cross-checked against the marker each joined row carries, so a labels block
    # that disagreed with the rows it was counted from fails here.
    assert labels["from_cache"] == sum(1 for r in joined if r["feat_source"] == "cache")
    assert labels["from_log"] == sum(1 for r in joined if r["feat_source"] == "log")
    assert labels["from_cache"] + labels["from_log"] == labels["joined_total"]
    assert labels["joined"] == {"same": 6, "related": 5, "distinct": 5}


def test_the_stored_vector_is_the_one_scored_not_the_newer_pool_row(store):
    """Features are a snapshot OF the judgment, so a stored vector beats the log.

    The pair is judged once; the pool is regenerated weekly from whatever the
    graph looks like then. `min(shared_neighbors, 10) * 0.3` therefore moves the
    incumbent score of a pair nobody re-judged — here from 7.0 to 4.3 on a shared
    count that fell 12 → 1. The vector the judge saw is the one the label means.
    """
    fell = _row("Alpha Model", "Alpha Model V2", 1.0, True, 1, 7, 9, 3, 2)
    assert emm.incumbent_score(fell) == pytest.approx(4.3)
    _write(store, NEWEST, [fell] + [r for r in POOL_ROWS if r is not POS_ROWS[0]])
    _write(store, emm.VERDICT_CACHE_NAME,
           [_verdict_row(POS_ROWS[0]["a"], POS_ROWS[0]["b"], "same",
                         feats=_feats(POS_ROWS[0]))])
    pool, _ = emm.read_jsonl(store / NEWEST)
    verdicts, _ = emm.load_verdicts(store / emm.VERDICT_CACHE_NAME)
    joined, labels, unjoined = emm.join_verdicts_to_pool(pool, verdicts)
    assert len(joined) == 1 and unjoined == []
    assert joined[0]["feat_source"] == "cache"
    assert joined[0]["shared_neighbors"] == 12, "the log's newer count won"
    assert emm.incumbent_score(joined[0]) == pytest.approx(7.0)


def test_the_labelled_head_survives_its_candidate_log_being_gone(store):
    """The whole point of #4876: the matrix must not decay with the 30-day log.

    Every labelled pair is taken out of the newest log — the state the retention
    sweep reaches in January for today's head — and each verdict row carries its
    vector instead. The head is still 6 positives and 10 negatives, and the
    incumbent's AUC is still the 0.85 hand-counted at the top of this file,
    counted now from the rows rather than from the log.
    """
    _write(store, NEWEST, [r for r in POOL_ROWS
                           if r not in POS_ROWS and r not in NEG_ROWS])
    _write(store, emm.VERDICT_CACHE_NAME,
           [_verdict_row(r["a"], r["b"], v, feats=_feats(r)) for v, r in VERDICTS]
           + [_verdict_row(MAYBE_ROW["a"], MAYBE_ROW["b"], "maybe",
                           feats=_feats(MAYBE_ROW))])
    report = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)
    labels = report["labels"]
    assert labels["joined_total"] == 16
    assert labels["unjoined"] == 0 and labels["unjoined_pairs"] == []
    assert labels["from_cache"] == 16 and labels["from_log"] == 0
    assert labels["pairs_with_unusable_verdict"] == 1, \
        "the `maybe` pair is still in the pool and still has no usable label"
    assert labels["positives"] == 6 and labels["negatives"] == 10
    assert report["arms"]["incumbent"]["auc"] == pytest.approx(0.85, abs=1e-6), \
        "a head scored from stored features must not move the log-join AUC"
    # 72 unlabelled pairs remain in the pool and NONE of them is in the head, so
    # the fit sees all of them — the head leaving the pool cannot starve the fit.
    assert report["pool"]["pairs"] == 72 and report["fit"]["fit_pairs"] == 72
    still_in_pool = {emm.pair_key(r["a"], r["b"]) for r in POOL_ROWS
                     if r not in POS_ROWS and r not in NEG_ROWS}
    assert not [p for p in report["scored_pairs"]
                if emm.pair_key(p["a"], p["b"]) in still_in_pool], \
        "a pair scored from its row was also counted as an unlabelled pool pair"


def test_an_incomplete_stored_vector_falls_back_to_the_log_join(store):
    """A row missing one of the eight scores nothing: half a vector is not a
    feature row, and inventing the missing term would be the free AUC point this
    eval already refuses for an unjoinable pair."""
    partial = {k: v for k, v in _feats(POS_ROWS[0]).items() if k != "deg_b"}
    assert len(partial) == 7
    _write(store, emm.VERDICT_CACHE_NAME,
           [_verdict_row(POS_ROWS[0]["a"], POS_ROWS[0]["b"], "same", feats=partial)])
    pool, _ = emm.read_jsonl(store / NEWEST)
    verdicts, stats = emm.load_verdicts(store / emm.VERDICT_CACHE_NAME)
    assert stats["rows_with_stored_features"] == 0
    joined, labels, _unjoined = emm.join_verdicts_to_pool(pool, verdicts)
    assert labels["from_cache"] == 0 and labels["from_log"] == 1
    assert joined[0]["feat_source"] == "log"
    assert joined[0]["deg_b"] == 9, "the pool's value, not a silently invented one"


def test_stored_feats_accepts_only_a_complete_all_numeric_vector():
    good = _feats(POS_ROWS[0])
    parsed = emm.stored_feats({"feats": good})
    assert parsed is not None
    assert parsed["jaccard"] == pytest.approx(1.0)
    assert parsed["shares_stem"] is True
    assert parsed["shared_neighbors"] == 12
    for bad in ({"feats": {k: v for k, v in good.items() if k != "facts_b"}},
                {"feats": {**good, "jaccard": "high"}},
                {"feats": {**good, "deg_a": True}},
                {"feats": "jaccard=1.0"},
                {"feats": None},
                {}):
        assert emm.stored_feats(bad) is None, f"{bad} was accepted as a feature row"


# --- clause 2: the EM arm ----------------------------------------------------

def test_feature_bands_are_the_published_ordinal_bins():
    rows = POS_ROWS + NEG_ROWS
    bands = emm.feature_bands(rows)
    assert set(bands) == set(emm.FEATURE_EDGES)
    counts = emm.band_counts()
    assert counts["jaccard"] == len(emm.FEATURE_EDGES["jaccard"]) == 6
    # The range-over-every-band assert the #4795 review flagged as unfalsifiable is
    # gone (#4876 clause 5): `feature_bands` clips at `counts[name] - 1` by
    # construction, so `idx.max() < counts[name]` could not fail for any input.
    # What CAN fail is the per-index arithmetic below.
    # left-closed bands: jaccard 1.0 is the top band, 0.5 the middle, 0.0 the floor
    assert bands["jaccard"][0] == 5      # Alpha Model, jaccard 1.0
    assert bands["jaccard"][2] == 2      # Qwen3 TTS, jaccard 0.5
    assert bands["jaccard"][8] == 0      # Idler, jaccard 0.0
    assert bands["shares_stem"][0] == 1 and bands["shares_stem"][6] == 0
    dice = emm.feature_bands(rows, use_dice=True)
    assert "neighbor_count" not in dice and "neighbor_dice" in dice
    assert emm.band_counts(use_dice=True)["neighbor_dice"] == len(emm.DICE_EDGES)


def test_em_fit_runs_at_least_three_inits_and_reports_the_auc_spread(report):
    learned = report["arms"]["learned"]
    spread = learned["auc_spread"]
    assert report["fit"]["n_inits"] >= 3
    assert spread["inits"] == report["fit"]["n_inits"] == len(spread["aucs"])
    assert spread["max_minus_min"] == pytest.approx(spread["max"] - spread["min"],
                                                    abs=1e-5)
    # `spread["max"] >= spread["min"]` was the review's second unfalsifiable
    # assert — a min/max tautology — and is dropped (#4876 clause 5). The
    # arithmetic identity above and the two `selected_init` identities below are
    # the parts of this test that can actually fail.
    # The review's third unfalsifiable lived here: `learned["auc"] in
    # spread["aucs"]` cannot fail, because `auc_spread` is built from the per-init
    # AUCs and the headline is one of them by construction (#4876 clause 5 drops it).
    # The identity below is the falsifiable form of the same claim.
    # and it is the init EM picked by likelihood
    assert spread["aucs"][report["fit"]["selected_init"]] == learned["auc"]
    assert report["fit"]["logliks"][report["fit"]["selected_init"]] == max(
        report["fit"]["logliks"])


def test_em_fit_refuses_fewer_than_three_inits(store):
    pool, _ = emm.read_jsonl(store / NEWEST)
    bands = emm.feature_bands(pool)
    with pytest.raises(ValueError):
        emm.em_fit(bands, n_inits=2)


def test_em_learns_agreement_rates_that_separate_the_fixture(store):
    pool, _ = emm.read_jsonl(store / NEWEST)
    fit = emm.em_fit(emm.feature_bands(pool), n_inits=3)
    best = fit["best"]
    assert best["m"]["jaccard"][5] > best["u"]["jaccard"][5], \
        "m is the SAME-entity agreement rate: it must own the full-jaccard band"
    assert best["m"]["jaccard"][0] < best["u"]["jaccard"][0], \
        "u is the chance-agreement rate: it must own the empty band"
    assert best["m"]["shares_stem"][1] > best["u"]["shares_stem"][1]
    assert 0.0 < best["prior"] < 1.0
    assert all(x > 0.0 for v in best["m"].values() for x in v)
    assert all(x > 0.0 for v in best["u"].values() for x in v)
    assert sum(best["m"]["jaccard"]) == pytest.approx(1.0, abs=1e-6)
    assert sum(best["u"]["jaccard"]) == pytest.approx(1.0, abs=1e-6)


def test_em_arm_is_numpy_only():
    assert re.search(r"^import numpy", EVAL_SRC, re.M), "the fit is numpy, by clause"
    banned = re.findall(r"^\s*(?:import|from)\s+(sklearn|torch|tensorflow|scipy|"
                        r"pandas|splink|duckdb)\b", EVAL_SRC, re.M)
    assert banned == []


def test_the_init_list_actually_spreads(store):
    report = emm.build_report(pool_dir=store, slice_size=2000, n_inits=4)
    fit = report["fit"]
    assert len(set(fit["init_priors"])) >= 3, "one prior and four seeds is not a spread"
    assert len(set(fit["init_seeds"])) >= 3
    # the labelled head is NOT in the fit: 88 pool pairs minus the 16 scored. The
    # `maybe` pair stays in the fit — EM reads features only, and that row has no
    # y, so it cannot leak the target into either arm.
    assert fit["fit_pairs"] == 72
    assert report["labels"]["joined_total"] + fit["fit_pairs"] == 88


# --- clause 3: both arms, one target, Wilson on the cut ----------------------

def test_both_arms_share_one_binary_target_with_same_as_the_positive(report):
    target = report["labels"]["binary_target"]
    assert target["positive"] == "same"
    assert target["negative"] == ["related", "distinct"]
    for arm in ("incumbent", "learned", "degree_ablation"):
        assert report["arms"][arm]["n"] == report["labels"]["joined_total"]


def test_incumbent_auc_is_the_hand_counted_nine_inversions(report):
    # The two `related` hubs (5.4 and 4.8) outrank five of the six positives:
    # 2 + 2 + 2 + 1 + 2 = 9 inversions of 60 ordered pairs → 1 - 9/60 = 0.85.
    assert report["arms"]["incumbent"]["auc"] == pytest.approx(0.85, abs=1e-6)


def test_learned_beats_the_incumbent_and_its_probability_is_one_score(report):
    learned = report["arms"]["learned"]
    incumbent = report["arms"]["incumbent"]
    assert learned["auc"] > incumbent["auc"]
    assert learned["auc"] >= 0.9
    assert learned["prob_auc"] == learned["auc"], \
        "the calibrated probability and the ranking must be one score, not two"
    assert report["comparison"]["auc_delta_learned_minus_incumbent"] == pytest.approx(
        learned["auc"] - incumbent["auc"], abs=1e-5)
    assert report["comparison"]["auc_spread_reported_instead_of_single_fit"] is True


def test_auc_score_handles_ties_and_a_one_class_holdout():
    import numpy as np
    y = np.array([1, 1, 0, 0])
    # positives at 2 and 4, negatives at 1 and 3: one inversion out of four.
    assert emm.auc_score(y, np.array([2.0, 4.0, 1.0, 3.0])) == pytest.approx(0.75)
    assert emm.auc_score(y, np.array([4.0, 3.0, 2.0, 1.0])) == 1.0
    assert emm.auc_score(np.array([1, 1]), np.array([0.5, 0.1])) is None


def test_precision_at_cut_carries_the_wilson_interval_from_eval_stats(report):
    for arm in ("incumbent", "learned", "degree_ablation"):
        pac = report["arms"][arm]["precision_at_cut"]
        k, n = pac["n_same_in_cut"], pac["cut"]
        assert n == 16, "the fixture head is 16 pairs and the affordable slice is 2000"
        lo, hi = wilson_ci(k, n)
        assert pac["wilson_95"] == [round(lo, 6), round(hi, 6)]
        assert pac["precision"] == pytest.approx(k / n, abs=1e-6)
    assert report["arms"]["incumbent"]["precision_at_cut"]["precision"] \
        == pytest.approx(6 / 16, abs=1e-6), \
        "at a cut the size of the whole head, precision IS prevalence"


def test_precision_at_the_positive_count_separates_the_two_arms(report):
    for arm in ("incumbent", "learned"):
        cuts = {e["k"] for e in report["arms"][arm]["precision_at"]}
        assert cuts == {4, 6, 16}, "quarter-head, positive-count and head-sized cuts"
    inc = {e["k"]: e for e in report["arms"]["incumbent"]["precision_at"]}[6]
    learned = {e["k"]: e for e in report["arms"]["learned"]["precision_at"]}[6]
    assert inc["n_same_in_cut"] == 4, "the incumbent's top 6 holds both hubs"
    assert inc["precision"] == pytest.approx(4 / 6, abs=1e-6)
    lo, hi = wilson_ci(4, 6)
    assert inc["wilson_95"] == [round(lo, 6), round(hi, 6)]
    assert learned["n_same_in_cut"] > inc["n_same_in_cut"]


# --- clause 4: calibration, and where the report may land --------------------

def test_calibration_table_gives_n_and_observed_same_rate_per_band(report):
    cal = report["arms"]["learned"]["calibration"]
    bands = cal["bands"]
    assert [b["band"] for b in bands] == [
        f"{lo:.1f}-{hi:.1f}"
        for lo, hi in zip(emm.CALIB_EDGES[:-1], emm.CALIB_EDGES[1:])]
    assert sum(b["n"] for b in bands) == report["labels"]["joined_total"]
    for b in bands:
        if b["n"]:
            assert b["observed_same_rate"] == pytest.approx(b["n_same"] / b["n"],
                                                           abs=1e-6)
            lo, hi = wilson_ci(b["n_same"], b["n"])
            assert b["wilson_95"] == [round(lo, 6), round(hi, 6)]
        else:
            assert b["observed_same_rate"] is None and b["wilson_95"] is None
    assert 0.0 <= cal["expected_calibration_error"] <= 1.0
    assert cal["n_scored"] == report["labels"]["joined_total"]


def test_calibration_puts_positives_in_a_higher_band_than_the_negatives(report):
    bands = report["arms"]["learned"]["calibration"]["bands"]

    def rate(rows):
        n = sum(b["n"] for b in rows)
        return sum(b["n_same"] for b in rows) / n if n else 0.0

    high = rate([b for b in bands if float(b["band"].split("-")[0]) >= 0.5])
    low = rate([b for b in bands if float(b["band"].split("-")[0]) < 0.5])
    assert high > low, "a probability that orders the classes backwards is not calibrated"


def _retention_sweep():
    """The sweep module, loaded to READ its dated-globs tuple (#4876 clause 5).

    The assertion this replaces fnmatched the report name against a pattern
    hand-written into this file, and so passed green while `merge-matcher-eval-*`
    was genuinely unaged: `semantic-*-????-??-??.jsonl` cannot match it no matter
    what the sweep begins deleting. Read the tuple instead — and read it only.
    `tests/test_retention_sweep.py::test_the_entity_merges_ruling_bound_no_glob_and_moved_no_horizon`
    owns it and pins it to exactly the three `semantic-*` families; widening it to
    catch this report is the branch #4876 clause 4 does NOT take.
    """
    path = ROOT / "scripts" / "groundskeeper" / "retention-sweep.py"
    spec = importlib.util.spec_from_file_location("retention_sweep_for_merge_eval",
                                                  str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_report_name_is_outside_the_families_the_sweep_deletes():
    rs = _retention_sweep()
    names = [p.name for p in emm.default_report_paths(emm.POOL_DIR).values()]
    assert names == ["merge-matcher-eval-latest.json"], \
        "a second report name appeared; every one it emits owes this test a check"
    # The dated shape is checked too, as the form a future edit could return to:
    # a copy named `merge-matcher-eval-<UTC date>.json` sitting beside the store.
    for name in names + [f"{emm.REPORT_STEM}-2026-12-03.json"]:
        assert not any(fnmatch.fnmatch(name, g) for g in rs.MEMORY_GRAPH_DATED_GLOBS), (
            f"{name} is now inside the memory-graph store's "
            f"{rs.MEMORY_GRAPH_MAX_AGE_DAYS}-day reach, so the baseline this eval is "
            "measured against would be deletable ~30 days after landing. The fix is "
            "to stop emitting the name, not to widen the tuple.")


def test_report_is_written_under_pipeline_memory_graph_never_the_repo(
        store, monkeypatch):
    paths = emm.default_report_paths(emm.POOL_DIR)
    assert emm.POOL_DIR == PIPELINE_DIR / "memory-graph"
    for p in paths.values():
        assert p.is_relative_to(PIPELINE_DIR / "memory-graph")
        assert not str(p).startswith(str(ROOT) + "/"), \
            "the report is an artifact: it may not land inside the repo"
    assert paths["latest"].name == "merge-matcher-eval-latest.json"
    assert "dated" not in paths, \
        "#4876 clause 4: the dated copy is what made this family unaged"

    monkeypatch.setattr(emm, "POOL_DIR", store)
    assert emm.main(["--pool-dir", str(store), "--quiet"]) == 0
    for key, p in paths.items():
        p = store / p.name
        assert p.exists()
        blob = json.loads(p.read_text(encoding="utf-8"))
        assert blob["schema"] == emm.SCHEMA
        assert blob["arms"]["learned"]["auc"] is not None
        assert blob["inputs"]["report_written_to"][key] == str(p)
    # Nothing else in the store got written: the dated copy is gone from the
    # emitted set, not merely renamed. (The one dated report already on the live
    # store is an orphan of the old behaviour and deleting it is out of scope for
    # a code round.)
    assert [q.name for q in store.glob(f"{emm.REPORT_STEM}*")] == \
        ["merge-matcher-eval-latest.json"]


# --- clause 5: the degree-bias claim, measured rather than assumed -----------

def test_dice_neighbors_is_the_degree_normalised_formula():
    hub = _row("Hub A", "Hub B", 0.0, False, 10, 200, 200)
    leaf = _row("Leaf A", "Leaf B", 0.0, False, 3, 4, 4)
    assert emm.dice_neighbors(hub) == pytest.approx(2 * 10 / (200 + 200))
    assert emm.dice_neighbors(leaf) == pytest.approx(2 * 3 / (4 + 4))
    assert emm.dice_neighbors(ZERO_EDGE) == 0.0, "no edges is 0.0, never 0/0"


def test_dice_inverts_the_ordering_the_raw_count_produces():
    hub = _row("Hub A", "Hub B", 0.0, False, 10, 200, 200)
    leaf = _row("Leaf A", "Leaf B", 0.0, False, 3, 4, 4)
    assert emm.incumbent_score(hub) > emm.incumbent_score(leaf), \
        "the capped raw count ranks the 200-edge hub first: the bias under test"
    assert emm.incumbent_dice_score(leaf) > emm.incumbent_dice_score(hub), \
        "Dice must invert that ordering or the item's claim about it is false"


def test_degree_ablation_reports_its_own_auc_on_the_same_holdout(report):
    abl = report["arms"]["degree_ablation"]
    learned = report["arms"]["learned"]
    assert abl["auc"] is not None
    assert abl["n"] == report["labels"]["joined_total"] == learned["n"]
    assert abl["replaced_feature"] == "min(shared_neighbors, 10) * 0.3"
    assert abl["replacement"] == "2 * shared_neighbors / (deg_a + deg_b)"
    assert abl["auc_delta_vs_learned"] == pytest.approx(abl["auc"] - learned["auc"],
                                                        abs=1e-5)
    shape = abl["incumbent_shape"]
    assert shape["n"] == report["labels"]["joined_total"]
    assert 0.0 <= shape["auc"] <= 1.0
    assert shape["auc"] != report["arms"]["incumbent"]["auc"], \
        "an ablation whose AUC equals the incumbent's scored the same arm twice"


# --- scope bars the acceptance check draws ----------------------------------

def test_eval_leaves_the_live_selection_path_intact():
    src = SCRIPT.read_text(encoding="utf-8")
    assert ("score = jacc * 3.0 + (1.0 if stem else 0.0) + min(shared, 10) * 0.3"
            in src)
    assert "DEFAULT_MIN_SCORE = 4.0" in src
    for line in EVAL_SRC.splitlines():
        if "semantic-entity-resolution" in line:
            assert "import" not in line, "the eval must not import the pass it measures"
    for jacc in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        for stem in (True, False):
            for shared in (0, 3, 10, 22):
                row = {"jaccard": jacc, "shares_stem": stem, "shared_neighbors": shared}
                assert emm.incumbent_score(row) == pytest.approx(
                    live_score(jacc, stem, shared))


def test_report_declares_what_it_did_not_change(report):
    """Three of the four asserts here were the #4795 review's unfalsifiables and
    are dropped (#4876 clause 5): the two `*_changed` flags are literals
    `build_report` hard-codes to `False`, and `item` is a literal too, so none of
    the three can fail for any input. The real scope bar on that claim is
    `test_eval_leaves_the_live_selection_path_intact`, which greps the pass
    source. What is left — the artifact's own version stamp — fails the moment
    `SCHEMA` and the report disagree."""
    assert report["schema"] == emm.SCHEMA


def test_pool_block_publishes_the_floor_and_the_tail(store):
    wide = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)
    pool = wide["pool"]
    assert pool["pairs"] == 88
    assert pool["incumbent_floor"] == 4.0
    assert pool["above_floor"] == 35
    assert pool["max_score"] == 7.0
    assert pool["incumbent_score_at_slice_rank"] is None, "88 pairs cannot fill a 2000 slice"
    assert wide["comparison"]["slice_larger_than_labelled_head"] is True
    # This fixture's 35th-highest score is `Depth Anything 3 / … V3` at 4.6: the
    # last pair at or above the hand-drawn floor.
    tight = emm.build_report(pool_dir=store, slice_size=35, n_inits=3)
    assert tight["pool"]["incumbent_score_at_slice_rank"] == pytest.approx(4.6, abs=1e-6)
    # 35 is still more pairs than the 16-pair head, so the slice cannot bind; a
    # slice of 8 can, and that is the only regime where the affordable-slice cut is
    # a real cut rather than the whole labelled set.
    assert tight["comparison"]["slice_larger_than_labelled_head"] is True
    narrow = emm.build_report(pool_dir=store, slice_size=8, n_inits=3)
    assert narrow["comparison"]["slice_larger_than_labelled_head"] is False
    assert narrow["arms"]["incumbent"]["precision_at_cut"]["cut"] == 8


def test_a_stored_score_that_disagrees_with_the_formula_is_counted(store):
    bad_rows = [r for r in POOL_ROWS
                if abs(r["score"] - live_score(r["jaccard"], r["shares_stem"],
                                               r["shared_neighbors"])) > emm.SCORE_TOL]
    assert len(bad_rows) == 1, "exactly one fixture row carries a hand-broken score"
    report = emm.build_report(pool_dir=store, slice_size=2000, n_inits=3)
    assert report["pool"]["stored_score_mismatches"] == 1
    assert emm.stored_score_mismatches(POS_ROWS) == 0


# --- #4876 clause 6: the 2026-12-03 live arms, pinned as numbers --------------

#: The three arm AUCs of the 2026-12-03 live run, read out of the report that run
#: wrote (`merge-matcher-eval-2026-12-03.json`, 1,447 joined pairs over the
#: 106,767-pair 2026-12-02 pool) and pinned here as LITERALS.
#:
#: No test reads them back from disk. The dated file is dated, `-latest.json` is
#: overwritten by every run, and clause 6 is a claim about a FIXED number — a
#: regression clause whose baseline is a mutable artifact in `~/lloyd-data` reads
#: a shipped fix as a regression the first time the artifact moves (the #875 trap,
#: and here it would move ~30 days after landing if the name ever came inside the
#: sweep's reach). Re-measure by running:
#:
#:     LLOYD_DATA=/home/alansrobotlab/lloyd-data \
#:       ~/lloyd/.venvs/lloyd/bin/python scripts/memory/eval_merge_matcher.py \
#:         --pool-dir ~/lloyd-data/_pipeline/memory-graph \
#:         --out-dir ~/lloyd-data/_pipeline/memory-graph --check-baseline
#:
#: which compares the fresh arms against `emm.BASELINE_AUC` and exits non-zero,
#: naming the arm, on any drift past `emm.BASELINE_AUC_TOL`.
BASELINE_2026_12_03 = {"incumbent": 0.566768, "learned": 0.533170,
                       "degree_ablation": 0.514515}


def test_the_pinned_baseline_is_the_number_clause_6_names():
    assert BASELINE_2026_12_03 == {"incumbent": 0.566768, "learned": 0.533170,
                                   "degree_ablation": 0.514515}
    assert emm.BASELINE_AUC == BASELINE_2026_12_03
    assert emm.BASELINE_AUC_TOL == 1e-4


def test_auc_drift_is_empty_at_the_baseline_and_names_a_moved_arm():
    assert emm.auc_drift(BASELINE_2026_12_03) == {}
    assert emm.auc_drift({**BASELINE_2026_12_03,
                          "learned": BASELINE_2026_12_03["learned"] + 9e-5}) == {}
    drift = emm.auc_drift({**BASELINE_2026_12_03,
                           "incumbent": BASELINE_2026_12_03["incumbent"] + 2e-4})
    assert list(drift) == ["incumbent"]
    assert drift["incumbent"]["delta"] == pytest.approx(2e-4, abs=1e-9)
    assert drift["incumbent"]["baseline"] == 0.566768


def test_an_arm_that_cannot_be_scored_is_drift_not_a_match():
    """A one-class holdout gives `auc_score` nothing to rank and returns None. An
    arm that stopped computing is exactly the regression clause 6 exists to catch,
    so it may never compare equal to a number."""
    drift = emm.auc_drift({**BASELINE_2026_12_03, "learned": None})
    assert list(drift) == ["learned"]
    assert drift["learned"]["auc"] is None


def test_check_baseline_fails_a_store_that_is_not_the_live_one(store, tmp_path,
                                                               capsys):
    """The CLI plumbing, crossed on a fixture: the fixture head's AUCs are nothing
    like the live ones, so `--check-baseline` must refuse rather than print."""
    out = tmp_path / "out"
    assert emm.main(["--pool-dir", str(store), "--out-dir", str(out),
                     "--n-inits", "3", "--quiet"]) == 0, "no check, no refusal"
    assert emm.main(["--pool-dir", str(store), "--out-dir", str(out),
                     "--n-inits", "3", "--quiet", "--check-baseline"]) == 1
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert sorted(printed["baseline_drift"]) == ["degree_ablation", "incumbent",
                                                 "learned"]
    assert [q.name for q in out.glob(f"{emm.REPORT_STEM}*")] == \
        ["merge-matcher-eval-latest.json"], "a refused run still publishes"
