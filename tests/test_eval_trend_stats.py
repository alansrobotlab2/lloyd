#!/usr/bin/env python3
"""Tests for ``scripts/eval_trend_stats.py`` (backlog #608).

Two kinds of test live here and they are not interchangeable.

*Synthetic* tests build two baseline files whose McNemar p-values and bootstrap
behaviour are known before the script runs, so an assertion can be exact: one
flipped query gives ``b=1 c=0`` and p = 1.000, six one-sided flips out of eight
give p = 0.03125, and a dataset in which every query moves by exactly the same
amount must give a bootstrap interval of width zero — which is the only proof
that the interval comes from resampling queries rather than from a normal-theory
formula bolted onto the delta.

*Live* tests re-run the audit over the real ``eval/baselines/nightly-*.json``.
Those files exist only under the data root — the repo copy holds the tracked
non-nightly pins and never a nightly — so the audit resolves them through
``default_baselines_dir()``, which falls back to the production data root exactly
like ``app/uptake.py:363 lloyd_root()`` does for the logs it reads. The live tests pin
the two numbers backlog #608's acceptance check is written in: **11 of 12**
transitions withheld over 2026-09-04..2026-09-17, and the 09-09 "third
consecutive night of entity-side decline. Not noise." verdict labelled
**UNSUPPORTED**. Neither assertion skips: a skipped acceptance check is a gate
that reads green because nobody looked.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The document-corpus vocabulary is imported, not restated: a test that typed
# `"doc"` and `"doc_vectors"` as literals would keep passing if the writer and
# the reader came to disagree about either string, and which key MEANS what is
# the substance of backlog #1374.
from app.doc_corpus import DOC_DRIFT_KEY, DOC_KEY  # noqa: E402
from scripts.eval_trend_stats import (  # noqa: E402
    ALPHA,
    CONT_LEGS,
    CORPUS_KEYS,
    UnjoinableQueries,
    audit_transition,
    definition_break,
    corpus_diff,
    default_baselines_dir,
    fmt_drift,
    join_ids,
    load_window,
    main,
    mcmemar_exact,
    paired_bootstrap,
    print_transition,
    REPORTING_CONTRACT,
    required_n,
    wilson_interval,
)
# The skill is read as a FOLDER — `SKILL.md` plus whatever siblings a spill moved sections
# to — and from HEAD, never the worktree. `tests/skill_folder.py` says why both halves
# matter; the two nodes at the end of this file are what pin them.
from tests.skill_folder import git_skill_folder  # noqa: E402

IDS = tuple(f"q{i}" for i in range(1, 9))


def _night(label: str, day: int, entity, doc, ndcg, rr, corpus):
    """One baseline document in the shape ``eval/run_eval.py`` actually writes.

    Per-query results live under ``records[]`` with a ``scoring`` block; the
    aggregate block is ``summary.overall`` and the drift term is ``corpus``. A
    writer that invented ``results`` or ``queries`` would pass a mock-based test
    and find nothing on real data, so the fixture keeps the real key names.
    """
    doc_out = {
        "label": label,
        "ran_at": f"2026-01-{day:02d}T13:00:00+00:00",
        "records": [
            {"id": q, "query": f"query {q}",
             "scoring": {"entity_hit": bool(e), "doc_hit": bool(d),
                         "entity_recall": 1.0 if e else 0.0,
                         "doc_recall": 1.0 if d else 0.0,
                         "ndcg10": n, "rr_doc": r, "first_doc_rank": 1,
                         "fact_entity_recall": 1.0 if e else 0.0}}
            for q, e, d, n, r in zip(IDS, entity, doc, ndcg, rr)
        ],
        "summary": {"overall": {"n_queries": len(IDS)}},
    }
    if corpus is not None:
        doc_out["corpus"] = dict(corpus)
    return doc_out


def _write(tmp_path: Path, name: str, doc: dict) -> Path:
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return d


CORPUS_A = {"facts": 200000, "edges_active": 4000, "entities": 23600}
CORPUS_B = {"facts": 245906, "edges_active": 32340, "entities": 24290}


# ===========================================================================
# Clause 1 — the join, and both binary legs with an exact McNemar p
# ===========================================================================

def test_two_nights_join_on_records_id_and_print_both_hit_legs_with_exact_p(tmp_path, capsys):
    """One flipped query out of eight is reported as one flipped query.

    ``entity_hit`` q2 goes 1 -> 0 and nothing else moves, so ``b=1 c=0`` and the
    exact two-sided McNemar p is 1.000 (P(Bin(1, 0.5) <= 0) = 0.5, doubled).
    ``doc_hit`` does not move at all: ``b=0 c=0``, p = 1.000. Both legs print
    their delta, their discordant counts, their p, and a Wilson interval on the
    later night's own rate.
    """
    a = _night("nightly-20260101", 1,
               [1, 1, 0, 0, 1, 1, 0, 0], [1] * 8,
               [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2],
               [1.0, 0.5, 0.0, 0.0, 1.0, 0.5, 0.0, 0.0], CORPUS_A)
    b = _night("nightly-20260102", 2,
               [1, 0, 0, 0, 1, 1, 0, 0], [1] * 8,
               [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2],
               [1.0, 0.5, 0.0, 0.0, 1.0, 0.5, 0.0, 0.0], CORPUS_A)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    nights = load_window(d)
    t = audit_transition(nights[0], nights[1])
    print_transition(t)
    out = capsys.readouterr().out

    assert "entity_hit" in out and "doc_hit" in out
    leg = t.legs["entity_hit"]
    assert (leg["b"], leg["c"]) == (1, 0)
    assert leg["p"] == pytest.approx(1.0)
    assert leg["exact"] is True, "a binary leg must never be an approximation"
    assert leg["delta"] == pytest.approx(-0.125)
    assert leg["prev_rate"] == pytest.approx(0.5)
    assert leg["cur_rate"] == pytest.approx(0.375)
    assert t.legs["doc_hit"]["m"] == 0 and t.legs["doc_hit"]["p"] == pytest.approx(1.0)
    assert "b=1 c=0" in out
    assert "exact McNemar p=1.000" in out
    assert "delta -0.125" in out
    assert "Wilson 95%" in out


def test_exact_mcnemar_values_are_the_hand_computable_ones():
    """The p-values this file stands behind, checked against arithmetic.

    Under the null the ``m = b + c`` discordant pairs are coin flips, so
    ``p = 2 * P(Bin(m, 0.5) <= min(b, c))`` capped at 1:

    ======  ======  =========  =========================================
      b       c      p          why
    ======  ======  =========  =========================================
      0       0     1.000      no discordance, no evidence of anything
      1       0     1.000      2 * 0.5**1
      2       0     0.500      2 * 0.5**2
      3       0     0.250      2 * 0.5**3
      6       0     0.03125    2 * 0.5**6  -- the only case here that rejects
      3       7     0.2265625  2 * P(Bin(10, 0.5) <= 3)
    ======  ======  =========  =========================================
    """
    cases = [(0, 0, 1.0), (1, 0, 1.0), (2, 0, 0.5), (3, 0, 0.25), (6, 0, 0.03125)]
    for b, c, expected in cases:
        prev = [1] * b + [0] * c + [0] * 2 + [1] * 2
        cur = [0] * b + [1] * c + [0] * 2 + [1] * 2
        got = mcmemar_exact(prev, cur)
        assert (got["b"], got["c"]) == (b, c)
        assert got["p"] == pytest.approx(expected), f"b={b} c={c}"
    # A two-sided case: b=3 (1 -> 0), c=7 (0 -> 1) out of m=10 discordant pairs,
    # so p = 2 * P(Bin(10, 0.5) <= 3) = 2 * 176/1024 = 0.34375.
    prev = [1, 1, 1] + [0] * 7
    cur = [0, 0, 0] + [1] * 7
    got = mcmemar_exact(prev, cur)
    assert (got["b"], got["c"]) == (3, 7)
    assert got["p"] == pytest.approx(0.34375)
    assert got["significant"] is False


def test_six_one_sided_flips_out_of_eight_reject_and_are_not_called_noise():
    """The audit is not a machine that always says "withheld".

    Six of eight queries losing their entity hit is ``b=6 c=0``, exact
    p = 0.03125 < 0.05, so the leg rejects. An instrument that could never
    reject would be theatre; this one rejects at the size the arithmetic supports
    and no smaller.
    """
    prev = [1, 1, 1, 1, 1, 1, 0, 0]
    cur = [0, 0, 0, 0, 0, 0, 0, 0]
    got = mcmemar_exact(prev, cur)
    assert got["p"] == pytest.approx(2 * 0.5 ** 6)
    assert got["significant"] is True
    assert got["p"] < ALPHA


def test_mcmemar_refuses_unpaired_input_rather_than_assuming_alignment():
    with pytest.raises(ValueError, match="paired"):
        mcmemar_exact([1, 1, 0], [1, 0])


def test_a_query_id_present_in_only_one_night_errors_instead_of_printing_a_delta(tmp_path, capsys):
    """Clause 1's error path, and it fires on real data.

    ``qwen35-users`` was replaced by ``qwen38-local-serving`` between the 09-07
    and 09-08 baselines. A paired test over two different question sets is not a
    paired test, so ``join_ids`` raises, ``audit_transition`` records the failure,
    and the report prints **no delta at all** for that transition — naming the
    ids instead. The alternative, quietly dropping the unmatched query, turns a
    changed benchmark into a changed score.
    """
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8,
               [0.5] * 8, [0.5] * 8, CORPUS_A)
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8,
               [0.5] * 8, [0.5] * 8, CORPUS_A)
    b["records"][7]["id"] = "q-new"          # the benchmark changed questions
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    nights = load_window(d)

    with pytest.raises(UnjoinableQueries) as exc:
        join_ids(nights[0], nights[1])
    assert exc.value.only_prev == ["q8"]
    assert exc.value.only_cur == ["q-new"]

    t = audit_transition(nights[0], nights[1])
    assert t.joinable is False and t.withheld is True
    print_transition(t)
    out = capsys.readouterr().out
    assert "ERROR" in out and "q8" in out and "q-new" in out
    after = out.split("ERROR", 1)[1]
    assert not re.search(r"delta [+-]\d", after), \
        "an unjoinable pair must print no number at all, not a delta over a partial join"
    assert "cannot evaluate" in out


def test_a_baseline_that_is_not_a_per_query_record_set_is_refused(tmp_path):
    """No ``records[]`` means there is nothing to pair, which is not a zero."""
    p = tmp_path / "baselines"
    p.mkdir(parents=True)
    (p / "nightly-20260101-20260101-060000.json").write_text(
        json.dumps({"label": "nightly-20260101", "summary": {"overall": {"ndcg10": 0.5}}}),
        encoding="utf-8")
    with pytest.raises(ValueError, match="records"):
        load_window(p)


# ===========================================================================
# Clause 2 — paired bootstrap for ndcg10 / mrr_doc, labelled as resampling
# ===========================================================================

def test_ndcg10_and_mrr_doc_get_a_paired_bootstrap_interval_over_queries(tmp_path, capsys):
    """Both continuous legs print a delta, a 95 % interval and the label.

    ``mrr_doc`` is read from ``scoring.rr_doc`` — that is the key
    ``eval/run_eval.py`` writes; there is no per-query ``mrr_doc`` key, so a
    loader that asked for one would raise on every real file.
    """
    prev_ndcg = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]        # mean 0.550
    cur_ndcg = [0.8, 0.75, 0.6, 0.55, 0.4, 0.35, 0.2, 0.15]     # mean 0.475
    prev_rr = [1.0, 0.5, 0.5, 0.5, 1.0, 0.5, 0.5, 0.5]          # mean 0.625
    cur_rr = [0.8, 0.3, 0.45, 0.4, 0.85, 0.42, 0.3, 0.45]       # mean 0.49625
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8, prev_ndcg, prev_rr, CORPUS_A)
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8, cur_ndcg, cur_rr, CORPUS_A)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    n0, n1 = load_window(d)
    t = audit_transition(n0, n1)
    print_transition(t)
    out = capsys.readouterr().out

    assert [label for label, _ in CONT_LEGS] == ["ndcg10", "mrr_doc"]
    assert t.legs["ndcg10"]["delta"] == pytest.approx(-0.075)
    assert t.legs["mrr_doc"]["delta"] == pytest.approx(-0.12875)
    for label in ("ndcg10", "mrr_doc"):
        leg = t.legs[label]
        assert leg["exact"] is False
        # Every query moved down and the moves differ in size, so the interval
        # must sit entirely below zero and still have real width: the spread can
        # only come from resampling the 8 queries with replacement.
        assert leg["hi"] < 0.0 and leg["significant"] is True
        assert leg["hi"] - leg["lo"] > 0.0
        assert f"{label} " in out
    assert out.count("resampling approximation, not an exact test") == 2
    assert "seed" in out and "4000 replicates" in out
    assert "unit = query" in out


def test_the_bootstrap_interval_comes_from_resampling_not_from_a_formula():
    """Where every query moves by exactly the same amount, the resampling
    distribution is a point mass, so the interval must have width exactly zero.

    Any normal-theory interval (``delta +/- 1.96 * se``) would report a width
    here and call it uncertainty. This is the assertion that separates the two
    constructions, and it is why a *varying* dataset is the one that must be
    non-degenerate (next test).
    """
    prev = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]
    cur = [v - 0.1 for v in prev]           # every single query: -0.100
    leg = paired_bootstrap(prev, cur, reps=500, seed=20260919)
    assert leg["delta"] == pytest.approx(-0.1)
    assert leg["lo"] == pytest.approx(-0.1)
    assert leg["hi"] == pytest.approx(-0.1)
    assert leg["hi"] - leg["lo"] == pytest.approx(0.0, abs=1e-12)
    assert leg["significant"] is True, "a constant shift is a real shift"


def test_a_fixed_seed_gives_a_non_degenerate_and_reproducible_interval():
    prev = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]
    cur = [0.8, 0.75, 0.6, 0.55, 0.4, 0.35, 0.2, 0.15]
    one = paired_bootstrap(prev, cur, reps=2000, seed=20260919)
    two = paired_bootstrap(prev, cur, reps=2000, seed=20260919)
    assert (one["lo"], one["hi"]) == (two["lo"], two["hi"]), \
        "a fixed seed must reproduce the interval, or the report is not re-runnable"
    assert one["hi"] - one["lo"] > 0.02, "resampling with replacement must have spread"
    assert one["lo"] < one["delta"] < one["hi"]
    other = paired_bootstrap(prev, cur, reps=2000, seed=7)
    assert other["delta"] == pytest.approx(one["delta"]), \
        "the delta is the data, only the interval depends on the seed"


def test_the_bootstrap_refuses_unpaired_and_empty_input():
    with pytest.raises(ValueError, match="paired"):
        paired_bootstrap([0.1, 0.2], [0.1])
    with pytest.raises(ValueError, match="no paired queries"):
        paired_bootstrap([], [])


# ===========================================================================
# Clause 3 — the corpus-block diff is the drift term, and absent is not zero
# ===========================================================================

def test_every_transition_carries_the_corpus_diff_with_facts_edges_and_entities(tmp_path, capsys):
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, CORPUS_A)
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, CORPUS_B)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    n0, n1 = load_window(d)
    drift = corpus_diff(n0, n1)
    # Three fact terms and the document term. The document term is None HERE
    # because CORPUS_A/CORPUS_B are written in the pre-#1374 shape — a corpus
    # block with no `doc` key — and "no artifact recorded a vector count" is a
    # different answer from 0. #1374 is the item that split the two halves; the
    # fact terms keep their exact values so a change to the KG diff is still
    # caught by this test, and the fourth key is what stops the split being
    # silently reverted.
    assert drift == {"facts": 45906, "edges_active": 28340, "entities": 690,
                     DOC_DRIFT_KEY: None}
    t = audit_transition(n0, n1)
    print_transition(t)
    out = capsys.readouterr().out
    assert "corpus diff: facts +45906, edges_active +28340, entities +690" in out
    assert "corpus moved" in out
    # A drift term that can move is a drift term that can explain a delta: with
    # every leg concordant, the transition must be withheld on drift alone.
    assert t.rejected == [] and t.admissible is False
    assert "observation, not a verdict" in out


def test_a_missing_corpus_block_prints_drift_unknown_and_never_zero(tmp_path, capsys):
    """Three nights of the real series (09-04, 09-05, 09-06) predate the
    ``corpus`` block entirely. Reading them as zero drift would be the claim
    "the vault did not move" made from the absence of a measurement — the exact
    failure ``automod_regression.py:35-36`` forbids for a missing noise file
    ("cannot evaluate", never "no regression").
    """
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, None)
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, CORPUS_B)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    n0, n1 = load_window(d)
    assert corpus_diff(n0, n1) is None
    assert fmt_drift(None).startswith("drift unknown")
    t = audit_transition(n0, n1)
    assert t.drift_moved is None and t.admissible is False
    print_transition(t)
    drift_line = [ln for ln in capsys.readouterr().out.splitlines()
                  if "corpus diff" in ln][0]
    assert "drift unknown" in drift_line
    for key in ("facts", "edges_active", "entities"):
        assert key not in drift_line, f"{key} must not be reported as 0 when unmeasured"
    assert "+0" not in drift_line


def test_an_identical_corpus_is_reported_as_identical_not_as_a_missing_term():
    assert "corpus identical" in fmt_drift(
        {"facts": 0, "edges_active": 0, "entities": 0, DOC_DRIFT_KEY: 0})


# ===========================================================================
# #1374 — the DOCUMENT half of the corpus diff. `eval/run_eval.py` used to record
# only the fact half, so a pair could print `corpus identical` while the qmd
# daemon had re-embedded between the two runs and every `doc_hit` in the pair was
# scored against a different set of vectors. The four tests below are the four
# things that must now be true, in the order the acceptance clauses list them.
# ===========================================================================

#: Vector counts this section uses, from the item's own measurement: one daemon
#: process, up 54 860 s, no restart, 38 768 vectors at 14:11Z and 39 210 at
#: 14:41Z. The drift term for that pair is therefore +442, and the fact triple
#  behind it did not move at all.
VECTORS_THEN = 38_768
VECTORS_NOW = 39_210
VECTORS_DELTA = VECTORS_NOW - VECTORS_THEN


def _doc_corpus(vectors: int | None) -> dict:
    """A ``corpus`` block in the shape ``run_eval.py`` writes after #1374.

    ``vectors=None`` is the artifact's ``doc: null`` — the probe could not answer
    — which is a different shape from ``vectors=0`` (a daemon that answered and
    counted nothing) and a different shape again from the key being absent (an
    artifact written before the key existed). All three read as *unknown* or not,
    and that distinction is what these tests are for.
    """
    return {**CORPUS_A,
            DOC_KEY: None if vectors is None else {
                "vectors": vectors,
                "health_url": "http://localhost:8181/health",
                "code_root": str(ROOT)}}


def _rejecting_pair_with_vectors(tmp_path: Path, vectors_prev, vectors_cur):
    """Two nights whose ``entity_hit`` leg REJECTS at 95 % (six one-sided flips of
    eight, exact McNemar p = 0.03125) on a fact corpus that never moves.

    The leg has to reject or ``admissible`` is vacuously False and the test proves
    nothing: the clause is "cannot reach the ADMISSIBLE verdict", which is only a
    claim about a pair that would otherwise have reached it. Same scores both
    nights, same ``facts``/``edges_active``/``entities`` — only the recorded
    vector count differs.
    """
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8,
               [0.5] * 8, [0.5] * 8, _doc_corpus(vectors_prev))
    b = _night("nightly-20260102", 2, [1, 1, 0, 0, 0, 0, 0, 0], [1] * 8,
               [0.5] * 8, [0.5] * 8, _doc_corpus(vectors_cur))
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    return load_window(d)


def test_vectors_moving_on_a_still_fact_triple_is_corpus_moved_and_never_admissible(tmp_path, capsys):
    """Clause 4: the pair the old code printed as `corpus identical`.

    Same 200,000 facts, same 4,000 active edges, same 23,600 entities — and 442
    more vectors in the index the document leg searched. Before #1374 that pair
    was `corpus identical`, and a rejecting leg on it was ADMISSIBLE.
    """
    n0, n1 = _rejecting_pair_with_vectors(tmp_path, VECTORS_THEN, VECTORS_NOW)
    drift = corpus_diff(n0, n1)
    assert {k: drift[k] for k in CORPUS_KEYS} == {
        "facts": 0, "edges_active": 0, "entities": 0}, "the fact half must stay still"
    assert drift[DOC_DRIFT_KEY] == VECTORS_DELTA

    t = audit_transition(n0, n1)
    assert t.rejected, "the fixture is only dispositive if a leg actually rejects"
    assert t.drift_moved is False, "the fact half is unchanged; that count is not the finding"
    assert t.doc_drift_moved is True
    assert t.admissible is False

    print_transition(t)
    out = capsys.readouterr().out
    assert f"{DOC_DRIFT_KEY} +{VECTORS_DELTA}" in out, out
    assert "corpus moved" in out and "corpus identical" not in out
    assert "WITHHELD" in out and "ADMISSIBLE" not in out


def test_a_rejection_on_a_pair_whose_both_halves_are_still_is_still_admissible(tmp_path):
    """The gate must tighten without breaking: same fixture, same recorded vector
    count on both nights, so nothing moved and the verdict is allowed.

    Without this the four clauses could be satisfied by a change that made
    `admissible` a constant False, which would be a stricter report and a worse
    instrument.
    """
    n0, n1 = _rejecting_pair_with_vectors(tmp_path, VECTORS_THEN, VECTORS_THEN)
    t = audit_transition(n0, n1)
    assert t.rejected and t.drift_moved is False and t.doc_drift_moved is False
    assert t.admissible is True


def test_an_unanswerable_doc_probe_prints_unknown_and_never_zero(tmp_path, capsys):
    """Clauses 3 and 5 together, at the reader's end.

    ``doc: null`` (a daemon that would not answer) and a key that is absent
    altogether (an artifact from before #1374) are the two ways a pair can have no
    document term. Both print `unknown`. Neither may print `+0`: on the shipped
    series 30 groups of baselines share an identical fact triple across hour-scale
    gaps, and a `doc_vectors +0` on those pairs would be the same fabricated
    "the document corpus did not move" that this item exists to stop.
    """
    # The artifact wrote `doc: null`: the probe ran and could not be answered.
    n0, n1 = _rejecting_pair_with_vectors(tmp_path, VECTORS_THEN, None)
    assert corpus_diff(n0, n1)[DOC_DRIFT_KEY] is None
    t = audit_transition(n0, n1)
    assert t.doc_drift_moved is None
    assert t.admissible is False, "an unrecorded doc half can account for the move"
    print_transition(t)
    out = capsys.readouterr().out
    assert f"{DOC_DRIFT_KEY} unknown" in out, out
    assert f"{DOC_DRIFT_KEY} +0" not in out, out
    assert "doc drift unknown, never read as 0" in out, out

    # A pre-#1374 artifact (no `doc` key at all) behaves the same way, and so does
    # a pair where BOTH nights are pre-#1374 shape — the case every historical
    # transition in `eval/baselines/` is.
    a = _night("nightly-20260101", 1, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, CORPUS_A)
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8, CORPUS_A)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    n0, n1 = load_window(d)
    drift_line = fmt_drift(corpus_diff(n0, n1))
    assert f"{DOC_DRIFT_KEY} unknown" in drift_line, drift_line
    assert f"{DOC_DRIFT_KEY} +0" not in drift_line, drift_line
    assert "doc side unknown" in drift_line, \
        "a still fact half must not be printed as a still corpus"




# ===========================================================================
# Clause 4 — the live series: 11 of 12 withheld, the 09-09 claim UNSUPPORTED,
#            and the required query count measured from observed discordance
# ===========================================================================

#: The window backlog #608's acceptance check is written against. Pinned by date
#: so the nightly run that lands tomorrow cannot move the number under the test.










#: A window in which every night shares the same 20 ``records[].id`` values, so
#: every one of its 4 transitions joins. The query set changed once in this
#: series — between 09-07 and 09-08 — and never again through 09-14.






# ── the process boundary the nightly job actually crosses ────────────────────
#
# Everything above calls ``main()`` in this process. That is the right shape for
# asserting statistics, and it is the wrong shape for the clause the nightly job
# depends on: the runner's Step 4 is a shell line, so what it sees is the
# interpreter's exit status, not main()'s return value. The bridge between them —
# ``if __name__ == "__main__": raise SystemExit(main())``, and argparse turning a
# ``--strict`` on the command line into ``args.strict`` — is a separate artifact,
# and dropping either one leaves the 30 in-process nodes green while the gate
# still cannot see a broken join. These two run the shipped module as the job
# runs it and assert on the process, not the function.













def test_the_sizing_moves_when_the_observed_discordance_moves():
    """A number that cannot respond to the data is decoration."""
    quiet = required_n(observed={"rate": 0.017})
    noisy = required_n(observed={"rate": 0.30})
    assert noisy["p_used"] == pytest.approx(0.30)
    assert quiet["p_used"] == pytest.approx(0.10), "the floor is the shift worth detecting"
    # Under the one-sided shape the script uses (q=1), the discordance rate IS the
    # effect size, so a bigger one needs fewer queries, and a smaller target needs
    # more of them.
    assert noisy["n_exact"] < quiet["n_exact"]
    assert required_n(detect=0.05)["n_exact"] > required_n(detect=0.10)["n_exact"]


# ── #1319 clause 4: the power line is computed from the WINDOW, not from 20 ───
#
# Until #1319 this block evaluated `power_exact(20, ...)` unconditionally and
# printed the literal `at n=20`, while the corpus it describes had been grown to
# 87 queries — so the audit's headline number described a window that no longer
# existed, and the Check "the power line for the current n is at or above 0.80"
# could not be satisfied by growing anything. `joined_paired_n(transitions)` is
# now threaded in, and the window has to be injectable for that to be testable:
# every real baseline on this box holds 20 records, because baselines with 78+
# records can only be written by a nightly that runs after the growth lands. A
# test that waited for live data would be asserting a post-landing observation,
# which is what the human half of this clause is for.

BIG_WINDOW_N = 90          # paired queries per transition in the injected window
BIG_WINDOW_POWER_FLOOR = 0.80


def _night_n(label: str, day: int, ids: tuple[str, ...], entity, doc,
             ndcg, rr, corpus) -> dict:
    """`_night` at an arbitrary query count; the record shape is identical.

    Exists because `IDS` has eight ids and clause 4 needs a window whose paired
    count clears the 78-query power floor.
    """
    doc_out = {
        "label": label,
        "ran_at": f"2026-01-{day:02d}T13:00:00+00:00",
        "records": [
            {"id": q, "query": f"query {q}",
             "scoring": {"entity_hit": bool(e), "doc_hit": bool(d),
                         "entity_recall": 1.0 if e else 0.0,
                         "doc_recall": 1.0 if d else 0.0,
                         "ndcg10": n, "rr_doc": r, "first_doc_rank": 1,
                         "fact_entity_recall": 1.0 if e else 0.0}}
            for q, e, d, n, r in zip(ids, entity, doc, ndcg, rr)
        ],
        "summary": {"overall": {"n_queries": len(ids)}},
    }
    if corpus is not None:
        doc_out["corpus"] = dict(corpus)
    return doc_out


def _write_paired_window(tmp_path: Path, n_ids: int) -> Path:
    """Three nights sharing `n_ids` query ids, with discordance kept rare.

    Three one-sided flips on night 2's entity leg and two on night 3's doc leg,
    so the pooled discordance over 2 transitions x 2 legs x ``n_ids`` records is
    5/360 at n=90 — below the 0.10 shift worth detecting, which is the shape the
    live series actually has and the reason the sizing uses p = max(observed,
    detect) = 0.10. Same ids in every night, because a transition that cannot
    join contributes no paired n and the median would then describe fewer nights
    than were written.
    """
    ids = tuple(f"g{i:03d}" for i in range(1, n_ids + 1))
    entity_1 = [1] * n_ids
    entity_2 = [0, 0, 0] + [1] * (n_ids - 3)
    doc_1 = [1] * n_ids
    doc_2 = [0, 0] + [1] * (n_ids - 2)
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    nights = [("nightly-20260101", 1, entity_1, doc_1),
              ("nightly-20260102", 2, entity_2, doc_1),
              ("nightly-20260103", 3, entity_2, doc_2)]
    for label, day, entity, doc in nights:
        night = _night_n(label, day, ids, entity, doc,
                         [0.5] * n_ids, [0.5] * n_ids, CORPUS_A)
        (d / f"{label}.json").write_text(json.dumps(night), encoding="utf-8")
    return d


def _sizing_power_line(sizing: str) -> tuple[int, float]:
    """The (n, power) the block actually printed — parsed, not recomputed.

    Reading the number off the line is the point: asserting on
    ``power_exact(...)`` again in the test would pass even if the block printed a
    constant, which is the defect being closed.
    """
    m = re.search(r"power to detect a [\d.]+ paired change at n=(\d+): ([\d.]+)",
                  sizing)
    assert m, f"no power line in the sizing block:\n{sizing[:600]}"
    return int(m.group(1)), float(m.group(2))


def test_the_power_line_names_the_window_not_the_literal_20(tmp_path, capsys):
    """An injected 90-paired-query window reports power at 90, and it clears 0.80.

    Both directions are asserted, because the clause is "at the real n", not
    "≥ 0.80": an 8-id window in the same run must report n=8 and a power far
    below the floor. A block that printed a constant power would satisfy the
    ≥ 0.80 half on the big window and fail here.
    """
    big = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(big), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    n_big, power_big = _sizing_power_line(sizing)
    assert n_big == BIG_WINDOW_N, (
        f"the block printed n={n_big} for a window whose transitions each join "
        f"{BIG_WINDOW_N} query ids — the printed n must be the window's own "
        "paired count, not a constant lifted from the pre-#1319 corpus")
    assert power_big >= BIG_WINDOW_POWER_FLOOR, (
        f"power {power_big} at n={n_big}, under the {BIG_WINDOW_POWER_FLOOR} "
        "the sizing block itself says is required for a 0.10 paired change")
    assert "at n=20" not in sizing, "the pre-#1319 literal is back"
    assert "joined paired-query count" in sizing, (
        "the line must say which n it is quoting; an unqualified n is how the "
        "old line read as a corpus claim when it was a window claim")

    small = _write_paired_window(tmp_path / "small", len(IDS))
    assert main(["--baselines", str(small), "--reps", "200", "--no-claims"]) == 0
    sizing_small = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    n_small, power_small = _sizing_power_line(sizing_small)
    assert n_small == len(IDS), (
        f"the 8-id window printed n={n_small}; the block must follow the window "
        "down as well as up, or it is a constant with better arithmetic")
    assert power_small < 0.05, (
        f"power {power_small} at n={n_small} should be near zero — the 20-query "
        "series measured 0.011, which is the whole reason #1319 was filed")
    assert power_small < power_big, "power must respond to the window's size"


def test_a_window_that_pairs_nothing_reports_no_power_rather_than_inventing_n(tmp_path, capsys):
    """No joinable transition means no paired n, and the block must say so.

    ``required_n`` previously fell back to a literal 20 whenever there was no
    window to read; the replacement returns None. Printing `n=0` would be a
    number, and a number gets quoted into a nightly report.
    """
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    for day, ids in ((1, tuple(f"a{i}" for i in range(8))),
                     (2, tuple(f"b{i}" for i in range(8)))):
        night = _night_n(f"nightly-2026010{day}", day, ids, [1] * 8, [1] * 8,
                         [0.5] * 8, [0.5] * 8, CORPUS_A)
        (d / f"nightly-2026010{day}.json").write_text(json.dumps(night),
                                                      encoding="utf-8")
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    assert "no-verdict" in sizing, sizing[:600]
    assert "at n=0" not in sizing and "at n=20" not in sizing, sizing[:600]


def test_the_sizing_block_records_the_approved_re_base_point(tmp_path, capsys):
    """The closing line states the 2026-09-21 re-base, not "is a person's call".

    #608's third `human_clause` — whether to pay the re-basing cost — was approved
    on 2026-09-20 and discharged by the growth itself, so the sentence that told
    every reader the decision was still open became the thing that re-opens a
    closed decision. It is replaced by the boundary a later reader must not
    compare across. The corpus count quoted in that sentence is checked against
    the corpus file, because a number in prose that outlives the growth it
    describes is the same defect this item is about, one file over.
    """
    import yaml

    corpus = yaml.safe_load(
        (ROOT / "eval" / "vault_recall_queries.yaml").read_text())["queries"]
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    assert "person's call" not in sizing, (
        "the pre-#1319 line is back: it tells the next reader the 80 %-power "
        "decision is unmade, which it is not")
    for required in ("#1319", "2026-09-21", "re-base"):
        assert required in sizing, f"{required!r} missing from the sizing block"
    assert f"{len(corpus)} gold queries" in sizing, (
        f"the line quotes a corpus size that is not the corpus on disk "
        f"({len(corpus)} queries)")


def test_the_sizing_block_names_the_semantic_seeding_re_base(tmp_path, capsys):
    """#1547 clause 5: the 2026-09-26 seeding step is a named re-base point, so a
    reader is told not to compare entity-side values across it.

    #1486 (`dbfde750`) landed semantic seeding of entity queries at 2026-09-25
    16:57 PDT — between the 09-25 and 09-26 nights — and moved the entity leg
    alone: entity_hit_rate 0.337 -> 0.500, entity_recall_avg 0.384 -> 0.579 and
    anchorless_query_count 25 -> 16, while doc_hit_rate 0.640 -> 0.628 and
    doc_recall_avg 0.572 -> 0.572 held. Both nights stamped
    `matches_production_defaults: true`, because that conjunction compares six
    parsed args against six `RECALL_*` constants and a config-sourced knob has
    neither side of a term (#1547), so the step was invisible to the one field a
    nightly reader is told to consult. The paragraph is the other place it can be
    said. Asserted on the tokens a reader searches for, and on the measured step,
    not on one long sentence a later edit may re-flow.
    """
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    for required in ("#1486", "dbfde750", "2026-09-26", "semantic seeding",
                     "fourth re-base point"):
        assert required in sizing, f"{required!r} missing from the sizing block"
    assert "entity_hit_rate 0.337 -> 0.500" in sizing, (
        "the re-base must carry the measured entity-side step, or a reader "
        "cannot tell a regime boundary from a corpus change")
    assert "doc_recall_avg 0.572 -> 0.572" in sizing, (
        "the paragraph must say the document leg crosses the boundary, or the "
        "warning is read as covering every metric in the report")
    # BESIDE the other three, not instead of them: dropping a named re-base to
    # fit a new one would un-inform the reader who needed the old one.
    for other in ("#1319", "2026-09-21", "#1354", "2026-09-24",
                  "second re-base point", "third re-base point"):
        assert other in sizing, f"{other!r} re-base lost from the paragraph"




def test_the_audit_reads_the_live_tree_from_a_worktree(tmp_path, monkeypatch):
    """A round worktree's own ``eval/baselines`` holds no ``nightly-*.json``.

    The directory is there — nine tracked pins, `.gitignore:134` ignores its
    contents and :135/:137 allowlist two filename patterns back — but the nightly
    files are not, so an audit that read its own tree would find zero nights and
    report a flawless record. ``LLOYD_ROOT`` wins, else this process's data root
    if it holds nightlies, else the production data root — the resolution
    ``app/uptake.py:363 lloyd_root()`` uses for logs. (#1791: the script's own
    ``--help`` used to describe this default as the checkout copy.)
    """
    monkeypatch.delenv("LLOYD_ROOT", raising=False)
    assert default_baselines_dir().is_dir()
    monkeypatch.setenv("LLOYD_ROOT", str(tmp_path))
    assert default_baselines_dir() == tmp_path / "eval" / "baselines"


# ===========================================================================
# Interval arithmetic that the report's prose quotes directly
# ===========================================================================

def test_wilson_interval_is_the_score_interval_not_the_normal_one():
    """At k=2, n=4 the naive Wald interval is 0.5 +/- 0.245 = [0.255, 0.745];
    Wilson's is [0.1499, 0.8501], and at k=0 the Wald interval is [0, 0] — an
    interval with zero width on a metric that has never been hit, which is the
    overclaim this item is about.
    """
    lo, hi = wilson_interval(2, 4)
    assert lo == pytest.approx(0.1499, abs=1e-3)
    assert hi == pytest.approx(0.8501, abs=1e-3)
    assert lo < 0.255 and hi > 0.745, "Wilson must be wider than Wald at n=4"
    lo0, hi0 = wilson_interval(0, 5)
    assert lo0 == 0.0
    assert 0.2 < hi0 < 0.7, "zero hits is consistent with a rate well above zero"
    nan_lo, nan_hi = wilson_interval(0, 0)
    assert math.isnan(nan_lo) and math.isnan(nan_hi), \
        "zero denominator is no-interval, not a widthless [0, 0]"




# ── the reporting contract the audit exists to enforce (clause 5) ─────────────
#
# The skill is the artifact the nightly runner actually loads, so a contract that
# lives only in the audit's docstring is a contract the runner never sees. That
# makes it the one clause here whose subject is not in this repo — and the two
# ways of getting at it are both wrong on their own:
#
#   * reading the working tree proves what the vault says *today*, which is not
#     what this commit shipped: a concurrent session's uncommitted edit moves the
#     target from under the assertion;
#   * skipping when it is absent is the failure this whole file argues against at
#     `test_the_real_series_...` above — a skipped acceptance check is a gate that
#     reads green because nobody looked.
#
# So: read the vault's committed `HEAD`, via git, and fail loudly when that is
# unreadable. Committed HEAD is the state a person can revert to and the state
# `automod_vault_land` wrote, so a pass means the contract is landed, not merely
# drafted. The residual limit — the vault is its own tree, so HEAD advances
# independently of this commit — is named in each failure message rather than
# implied away.
#
# #4192 widened the *unit* read from one file to the folder, and the same argument
# applies to every file in it: a sibling is enumerated with `git ls-tree HEAD` and read
# with `git show HEAD:<sibling>`, so a spill that was drafted in the working tree and
# then reverted cannot leave this fixture reading green. An uncommitted sibling is
# invisible here on purpose, which is the first of the two nodes at the end of this file.

VAULT = Path.home() / "obsidian"
SKILL_DIR_RELPATH = "skills/retrieval-eval"
SKILL_RELPATH = f"{SKILL_DIR_RELPATH}/SKILL.md"

# The exact instruction #608 retires. It is quoted here so that restoring it is
# caught, while the new text may still *discuss* 0.05 — it must, to explain why
# the threshold went away.
RETIRED_INSTRUCTION = re.compile(
    r"call out any metric that moved more than 0\.05", re.IGNORECASE)


def skill_text_from_head(vault: Path) -> str:
    """The skill folder as committed at `HEAD`: `SKILL.md` plus each committed sibling.

    A function rather than the fixture body, because clause 4's two pins have to point it
    at a throwaway vault; the fixture below is the same call against the live one.
    """
    _main, union, error = git_skill_folder(vault, SKILL_DIR_RELPATH)
    if error:
        pytest.fail(
            f"clause 5 is unverifiable: {error} The nightly reporting contract is this "
            f"item's fifth clause; it must not read green because the artifact it grades "
            f"could not be read.")
    return union


@pytest.fixture(scope="module")
def skill_text() -> str:
    return skill_text_from_head(VAULT)


def test_the_skill_points_the_nightly_runner_at_the_audit(skill_text):
    assert "scripts/eval_trend_stats.py" in skill_text, \
        "the nightly report step must run the paired test, not eyeball deltas"


def test_the_skill_forbids_a_verdict_the_paired_test_does_not_support(skill_text):
    """Clause 5: a decline/regression verdict needs the test to reject at 95 %
    AND the corpus diff not to account for the move; otherwise the interval plus
    the hedge sentence, with the move recorded as an observation.
    """
    for required in ("decline", "regression",
                     "not confident enough to decide",
                     "paired test rejects the null at 95",
                     "corpus diff does not account for the move"):
        assert required in skill_text, f"the contract clause {required!r} is missing"
    assert "observation" in skill_text, \
        "a move that fails the test is recorded as an observation, never a verdict"
    assert "Every cross-night delta in the report carries an interval" in skill_text


def test_the_skill_retires_the_bare_005_threshold_and_says_why(skill_text):
    """Pre-#608 Step 3 said "call out any metric that moved more than 0.05 in
    either direction and name the most likely cause" — an untested threshold one
    flipped query trips at n=20. Gone, with the reason stated where a future
    editor will read it rather than quietly deleted.
    """
    assert not RETIRED_INSTRUCTION.search(skill_text), \
        "the bare 0.05 call-out instruction is back; at n=20 it is the resolution limit"
    assert "resolution limit" in skill_text
    assert "Third night in a row" in skill_text, \
        "the 09-09 failure stacked three withheld observations into a verdict"


def test_the_skill_names_the_variance_source_it_must_not_cite(skill_text):
    """The 09-14 nightly justified a cross-night delta by citing
    ``automod_regression.py``'s repeat-run stdev — the smaller of two variance
    sources, exactly as triage recorded. The contract must name both numbers.
    """
    assert "automod_regression.py" in skill_text
    assert "stdev 0.0000" in skill_text
    assert "0.044" in skill_text, "must cite how much cross-night drift actually is"
    assert "smaller of the two variance sources" in skill_text


def test_the_skill_does_not_send_the_nightly_job_to_the_pinned_corpus_arm(skill_text):
    """``PinnedCorpus`` VACUUM-copies the qmd index and starts a second qmd daemon
    holding an embedding model on GPU 0 beside the primary engine, so the skill must
    say the drift arm is NOT run by this job.

    This line used to end "…whether the 06:00 task may do that is a person's call",
    and so did the page it grades. Both were wrong on the same fact: #608's owed
    check ruled it on 2026-09-20 — clause 2, the pinned-corpus arm at 06:00, **NO**
    — and the free ``corpus``-block drift term shipped in its place, which is the
    term this file's own transition tests read. The decision is closed, so this
    docstring records it rather than re-asking, and the deferring sentence is pinned
    absent by ``test_the_skill_never_re_opens_the_two_closed_608_rulings``.
    """
    assert "evalpin" in skill_text
    assert "GPU 0" in skill_text
    assert "No pinned-corpus drift arm runs in this job" in skill_text


# ── #2095: the two #608 rulings, stated as decided where the nightly reads them ──
#
# #608's third owed clause asked a person to decide two things. Both were decided on
# 2026-09-20 — the pinned-corpus arm at 06:00 NO, the power-driven growth approved and
# executed as #1319 on 2026-09-21 — and the script half of the surface was fixed then
# (`scripts/eval_trend_stats.py` prints "The 80%-power decision that used to sit
# behind this line is no longer open", pinned by the sizing-block node above). The
# skill half was not, so the page the 06:00 run reads was still asking, which is the
# #1319 defect one file over: a printed "a person's call" after a decision is an
# instruction to do nothing.
#
# Every literal below is a WHOLE LINE of the page as vault `684b34c7` wrote it, or a
# span inside one line, and each is matched against the raw text with a plain `in`.
# No whitespace is normalised, so any of these sentences can be grepped straight out
# of `git -C ~/obsidian show HEAD:skills/retrieval-eval/SKILL.md` and the three
# rulings the nightly depends on are the page's single-line statements rather than
# spans that only exist once the wrapping is flattened away. The cost is that
# re-wrapping one of these lines breaks its node, which is the right trade for a
# ruling: a paragraph that tells the 06:00 run what is decided is quoted, and quoting
# is why the page also carries the dated `2026-09-14 -->` callouts two sections up.


def test_the_skill_states_the_pinned_arm_ruling_with_both_of_its_reasons(skill_text):
    """Clause 1: the pinned-arm paragraph must carry the decision *and* why, so an
    editor tempted to switch the arm on reads the reasons instead of re-litigating a
    ruling that closed on 2026-09-20.

    Both reasons are the ones #608's owed check named. (1) The second qmd daemon
    holds 4.4 GB on GPU 0 beside the primary engine — on the pin's own measured cost
    note, against 3.6 GB in its earlier printing — and starting and stopping a
    daemon is service control, which a background turn may not do at all
    (``app/harness/service_control.py``); when that stop did not happen on
    2026-09-18 an orphan held :8182 for 5 h 30 min and burned two CPU-hours, so the
    risk is not theoretical. (2) A pinned arm would pair across a corpus the
    contract two sections earlier declares unpaired, buying a precision the nightly
    series does not have. The escape hatch is written down too, because it is real:
    the gate's ``automod-check-*`` / ``selfmod-check-*`` arms run on a pinned corpus
    by design, and a person triggering an eval script is that person deciding, then.
    """
    for required in (
        "ruled 2026-09-20, permanently",
        "The 06:00 task may not run it, for two reasons that each stand alone.",
        "4.4 GB resident on GPU 0",
        "app/harness/service_control.py",
        "5 h 30 min",
        "It would pair across a corpus this contract treats as unpaired",
        "automod-check-*",
        "selfmod-check-*",
        "The `corpus`-block diff is the drift term this job can afford",
        "doc_vectors",
    ):
        assert required in skill_text, (
            f"the pinned-arm paragraph no longer states {required!r}, so it is back "
            "to being a preference rather than a ruling with its reasons")


def test_the_skill_never_re_opens_the_two_closed_608_rulings(skill_text):
    """Clause 2: each deferring sentence is pinned absent by its exact text.

    Exact text, one sentence at a time, because those are the sentences #608 closed. A
    whole-page absence of ``person's call`` used to be unwritable from here — the docstring
    this one replaces said the remaining instance was "#1547's owner's call, not this
    round's", and #1547 is ``status: done``, so the ask it deferred to had no owner left.
    #2315 retired it and pinned the whole page instead; see the node below. What this one
    keeps pinning is that the two sentences #608 closed cannot come back, and that the
    paragraphs that replaced them still say what was decided — a removal with nothing in
    its place would pass a pure absence check while leaving the next reader no answer.
    """
    for deferring in ("whether the 06:00 task may do that is a person's call",
                      "do not grow it either without a person deciding"):
        assert deferring not in skill_text, (
            "#608 closed this on 2026-09-20 and the skill is asking again: "
            f"{deferring!r}")
    assert "The 06:00 task may not run it, for two reasons that each stand alone." in skill_text, (
        "the pinned-arm sentence went without its replacement: the ruling must be "
        "stated, not merely left unstated")
    assert "approved by Alan on 2026-09-20" in skill_text, (
        "the growth paragraph no longer says who decided and when, so the next "
        "reader has no reason to treat it as closed")


#: The literal #2315 retires from the skill page, in the exact spelling it carried at
#: vault ``ee2e47c2``. Typographic apostrophes are not in this file (`grep -c` for the
#: curly form returns 0), so one spelling is the whole search space.
PERSONS_CALL = "person's call"

#: The whole ruling sentence #2315 put at the end of the seed re-base bullet, joined here
#: into one string because it sits on ONE physical line in the page — which is the point.
#: A plain ``in`` cannot match a sentence an editor re-wraps, and the wrapped form is what
#: SM_20261003_040444 refused to accept as a pin for the 06:00-arm sentence; vault
#: ``e385df67`` is the commit that put #2095's three ruled sentences on single lines for
#: exactly that reason. Re-wrapping this line fails the node below, and that is the trade
#: this file already makes for a ruling a nightly run is told is closed.
PRE_RE_BASE_WINDOW_RULING = (
    "Ruled 2026-09-29 by #1663's owed-check, and not a question a later reader re-opens: "
    "those pre-re-base entity-side nights stay in the published window annotated, none "
    "deleted and none excluded, because excluding them changes the bands and floors "
    "already published to the nightly report.")

#: The first physical line of the rate-side replacement, quoted as it sits in the page.
RATE_SIDE_REFERENCE = ("The rate side carries the same ruling, already decided: "
                       "#1663's owed-check ruled on")

#: Headings of the two bullets that used to ask, for slicing them out of the page.
SEED_RE_BASE_HEADING = ("- **The seed definition moved under the entity leg between the "
                        "2026-09-25 and")
DENOMINATOR_HEADING = "- **The denominator definition moved on 2026-09-28,"


def _skill_page(ref: str) -> str:
    """The skill page as committed at ``ref``, read the same way ``skill_text`` reads
    HEAD. Used only for the historical blobs the discriminator below needs; a missing
    object fails rather than skipping, because a silently-absent control is how an
    always-passing assertion gets written."""
    proc = subprocess.run(["git", "-C", str(VAULT), "show", f"{ref}:{SKILL_RELPATH}"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        pytest.fail(f"`git -C {VAULT} show {ref}:{SKILL_RELPATH}` failed "
                    f"({proc.stderr.strip()[:200]}). The discriminator is half of this "
                    "clause; it cannot pass because the control could not be read.")
    return proc.stdout


#: A bullet has two possible ends and the slice stops at whichever comes first: the next
#: top-level bullet, or the next section heading. The heading arm is the one #4192 made
#: necessary. `tests/skill_folder.py`'s `sections()` cuts a section at its next H2/H3
#: heading, and `skill_text` is `splice_union`'s output — a sibling's body spliced beneath
#: a shared heading, every section whose heading `SKILL.md` lacks appended after it — so the
#: next `- **` line can now sit past the end of the section the bullet lives in. On
#: 2026-12-04 it did: the denominator bullet's slice ran 6,616 characters, past its own
#: section and into the appended `paraphrase-invariance-arm.md`, and the word `whether` at
#: line 53 of that page (a page about the paraphrase arm, not about the denominator) became
#: the red node's failure. The bounded slice is 2,993 characters and holds only the bullet's
#: own prose. `test_a_bullets_slice_stops_at_its_own_section_and_still_holds_its_own_prose`
#: pins both arms, and the prose that must survive the bound.
NEXT_BULLET_OR_HEADING = re.compile(r"\n(?:- \*\*|#{2,3} )")


def _bullet(page: str, heading: str) -> str:
    """One top-level bullet: its heading up to the next bullet, or to the next section
    heading, whichever is earlier.

    The slice has to end at the section boundary because a bullet's prose cannot cross a
    heading: a line beginning `## ` or `### ` is the end of the section the bullet sits in,
    and everything after it belongs to a different claim. `sections()` in
    `tests/skill_folder.py` recognises exactly those two levels, so this bound is the same
    cut that defines a section there and no third definition of "where this text stops".
    """
    start = page.index(heading)
    rest = page[start + len(heading):]
    end = NEXT_BULLET_OR_HEADING.search(rest)
    return heading + (rest if end is None else rest[:end.start()])


def test_the_skill_states_the_pre_re_base_window_ruling_and_asks_no_one(skill_text):
    """Clauses 1-4 (#2315): the page states the ruling and no longer asks who decides it.

    What was wrong: the skill asked the question twice — the literal ``person's call`` at
    the seed re-base bullet ("…carried on #1547") and, in other words and without the
    literal, at the denominator bullet — while #1663's owed-check had already ruled on
    2026-09-29 (``outcome: ruling``, follow-up #1822) that the pre-re-base nights stay in
    the published window annotated, none deleted, none excluded. The ruling lived only in
    ``scripts/eval_trend_stats.py``; the page the 06:00 run reads asked, and the deferral
    named #1547, which is ``status: done`` — a closed item is not an owner, so the ask had
    nobody left to answer it.

    Absence alone is not the clause: the ruled sentence must be present, with its date, its
    attribution and the reason deletion is wrong (excluding those nights moves the bands
    and floors already published to the nightly report — ``backlog/1547`` line 172), so a
    commit that deleted the ask and stated nothing cannot pass this node. The reason is
    why the window stayed where it is: the alternative would silently re-price every
    published figure beside it.

    The loop at the end is the discriminator SM_20261003_040444 asked for: it runs the two
    predicates this node asserts on HEAD against the two pages that predate the edit and
    requires each to come out the other way. ``2da810e5`` carries the literal twice (the
    seed bullet and the 06:00-arm ask #2095 removed); HEAD before this change
    (``ee2e47c2``) carries it once. So a node that only asked for absence, or a fixture
    that silently read the wrong tree, fails here rather than reading green.
    """
    assert PERSONS_CALL not in skill_text, (
        "the skill is deferring a decision to a person again; #1663's owed-check ruled "
        "this on 2026-09-29 and the page must state the ruling, not ask for one")
    assert PRE_RE_BASE_WINDOW_RULING in skill_text, (
        "the seed re-base bullet no longer states the ruling on one physical line — "
        "either the sentence was re-wrapped, which a plain `in` cannot match, or the "
        "date, the attribution or the reason for it went missing")
    assert RATE_SIDE_REFERENCE in skill_text, (
        "the denominator bullet no longer points at the ruling as decided")

    for heading in (SEED_RE_BASE_HEADING, DENOMINATOR_HEADING):
        bullet = _bullet(skill_text, heading)
        assert "whether" not in bullet.lower(), (
            f"the bullet starting {heading!r} is posing the question again — the framing "
            "this item retires is 'whether … or …':\n"
            + "\n".join(ln for ln in bullet.splitlines() if "whether" in ln.lower()))

    for ref, hits in (("2da810e5", 2), ("ee2e47c2", 1)):
        page = _skill_page(ref)
        assert page.count(PERSONS_CALL) == hits, (
            f"the control page at {ref} was expected to carry the ask {hits} times and "
            f"carries it {page.count(PERSONS_CALL)} times, so this node's absence "
            "assertion has stopped discriminating")
        assert PRE_RE_BASE_WINDOW_RULING not in page, (
            f"{ref} already contains the ruling sentence, so presence proves nothing "
            "about this change")


def test_a_bullets_slice_stops_at_its_own_section_and_still_holds_its_own_prose(tmp_path):
    """#4854: the reader the node above leans on, pinned at both of its two boundaries.

    What was wrong: ``_bullet`` ended a bullet at the next ``- **`` line and at nothing
    else. That was sound while ``skill_text`` was ``SKILL.md``'s own prose, where the bullets
    under a heading sit contiguously and the next bullet is always the next thing. Since
    #4192 the graded text is ``splice_union``'s output, which appends every sibling section
    whose heading ``SKILL.md`` does not carry — so a bullet that is the last one before that
    appendage has no ``- **`` line after it at all, and its slice ran to end of text,
    through the appended sections, into a page about the paraphrase arm. An absence asserted
    over that span is an absence over somebody else's prose, which is what turned the node
    above red on a vault commit that had touched neither bullet.

    Two throwaway folders, each read through the route the fixture itself uses:
    ``git_skill_folder`` shells out to ``git ls-tree`` and ``git show``, so what is graded is
    committed HEAD and the sibling really arrives by the append path #4192 added. A unit test
    on a string literal would not have caught this — the defect is a *shape* in the spliced
    folder, and only a folder on disk can show it.

    Folder A holds the two boundaries the reader must honour: the next bullet ends one
    bullet, the next section heading ends the last one. Folder B is the arm a bound drawn too
    tight would lose: the forbidden phrase on the bullet's own wrapped continuation line has
    to survive the cut, or the node above goes green because its predicate can no longer
    fail.
    """
    asking = "whether a person decides"

    a = _tmp_vault(tmp_path / "two-boundaries", {
        "SKILL.md": "# retrieval-eval\n\n"
                    "## Step 3: Test each night-over-night move\n"
                    "- **The ruled bullet** stays annotated, ruled 2026-09-29.\n"
                    f"- **The asking bullet** asks {asking}.\n",
        "later-subject.md": "# spill\n\n"
                            "## Notes: a subject this page is not about\n"
                            f"Appended prose, and it says {asking} too.\n",
    })
    main_a, union_a, error_a = git_skill_folder(a, SKILL_DIR_RELPATH)
    assert error_a is None, error_a
    assert "a subject this page is not about" not in main_a, (
        "the appended prose has to sit in a sibling whose heading `SKILL.md` lacks, or this "
        "folder reproduces none of the shape that broke the slice")
    assert "Appended prose" in union_a, (
        "the sibling never reached the union, so the two slice asserts below grade nothing")

    first = _bullet(union_a, "- **The ruled bullet**")
    assert asking not in first.lower(), (
        "the next top-level bullet no longer ends a bullet's span, so the slice runs past "
        "it and every absence asserted inside a bullet is an absence over its neighbours")

    last = _bullet(union_a, "- **The asking bullet**")
    assert asking in last, (
        "the slice returned only the bullet's heading — an empty span would make every "
        "absence asserted inside it pass on any page")
    assert "Appended prose" not in last, (
        "the slice ran past the end of the section its bullet lives in and swallowed the "
        "appended sibling section. The next `- **` line is not the only thing that can end a "
        "bullet once siblings are spliced in, and 6,616 characters of another page's prose "
        "is what that cost the live denominator bullet on 2026-12-04")

    b = _tmp_vault(tmp_path / "phrase-in-the-bullet", {
        "SKILL.md": "# retrieval-eval\n\n"
                    "## Step 3: Test each night-over-night move\n"
                    "- **The asking bullet** poses the question again, re-wrapped onto\n"
                    f"  a second physical line: {asking}.\n"
                    "- **The next bullet** closes the section.\n",
    })
    _main_b, union_b, error_b = git_skill_folder(b, SKILL_DIR_RELPATH)
    assert error_b is None, error_b
    wrapped = _bullet(union_b, "- **The asking bullet**")
    assert asking in wrapped.lower(), (
        "the bound cut the bullet at its first physical line, so the phrase on a wrapped "
        "continuation line reads as absent and the node above can no longer fail")


def test_the_definition_break_still_annotates_before_the_numbers_with_its_ruling_text(
        tmp_path, capsys):
    """Clause 5 (#2315): the prose moved, the behaviour did not.

    #2315 is a vault-only edit; this node is the evidence that the script it describes is
    untouched, in the three ways the acceptance check names. (a) ``definition_break`` is
    not read by ``auditable`` — the pair below carries an annotation and still comes back
    auditable, which is the property an assertion on the dataclass cannot show better than
    a live pair that has one. (b) The DEFINITION BREAK line prints BEFORE the statistics,
    not instead of them: an annotation printed after the McNemar line would be read as a
    comment on the number above it, and its whole purpose is to arrive first. (c) The two
    places the script carries the 2026-09-29 ruling are byte-for-byte what #1663 wrote —
    the field comment and the reporting contract each hold their own single-line
    fragment, quoted below — because the skill now defers to this script as the code-side
    record, and a drift between the two is the defect class #2315 exists to close.

    The existing #1663/#1822 nodes (`test_a_pair_differing_only_in_which_queries_carry_gold_is_annotated`
    and its neighbours) stay green and are the behaviour's primary owner; this node adds
    the print order and the byte-identity, which nothing here pinned before.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         set(IDS[:5]), set(IDS[:6]))
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    assert "DEFINITION BREAK:" in out, out[:600]
    assert "exact McNemar p=" in out, f"the statistics did not print:\n{out[:600]}"
    assert out.index("DEFINITION BREAK:") < out.index("exact McNemar p="), (
        "the annotation must precede the numbers it qualifies:\n" + out[:900])
    trans = audit_transition(*(load_window(d)[0:2]))
    assert trans.definition_break, "the fixture pair must carry an annotation"
    assert trans.auditable, (
        "`auditable` must not read `definition_break`: an annotation is never a refusal")

    source = (ROOT / "scripts" / "eval_trend_stats.py").read_text()
    for verbatim in (
            "#: statistics print as they always did — #1663's owed-check ruled on "
            "2026-09-29 that",
            '"the pre-re-base nights stay in the published window annotated. The '
            '80%-power "'):
        assert verbatim in source, (
            "the script's own copy of the 2026-09-29 ruling changed, and the skill "
            f"defers to it as the code-side record: {verbatim!r}")


def test_the_skill_attributes_power_to_the_paired_n_and_dates_its_figures(skill_text):
    """Clause 3: the growth paragraph quotes the script's own chronology and the
    script's own denominator, because both were the bugs before they were the facts.

    Evaluating power at the query-file size was #1319's defect — the line kept
    printing ``at n=20: 0.011`` after the corpus had grown, so the check "power at
    the current n is at or above 0.80" could not be satisfied by growing anything —
    and ``required_n`` in `scripts/eval_trend_stats.py` says so in its own comment.
    A skill sentence pairing ``0.832`` with the length of the query file would put
    that bug back into the page that tells the nightly what to write, so what is
    pinned here is the *attribution* plus the dated-quote marker, not the number:
    power moves with the window's joined paired-query count on every run, and a
    literal assertion on ``0.832`` would go red on a Tuesday for a reason that is
    not a defect. The chain, though, is history and is pinned as written: 20 → 87
    under #1319 with the original 20 ids first and byte-identical → 81 by the
    same-day gold audit (38 labels re-pointed, 6 queries dropped) → 86 under #1354 →
    81 again under #1662 (``e64ac4b3``). Today's 81 is #1662's, not the audit's, and
    conflating them would date the first comparable score to the wrong night.
    """
    for required in (
        "n there is the joined paired-query count of the window being audited, not "
        "the size of the query file",
        "alpha 0.05: n = 78",
        "quoted as printed on 2026-10-03",
        "20 → 87 under #1319",
        "the original 20 ids first and byte-identical",
        "86 under #1354",
        "81 again under #1662",
        "e64ac4b3",
        "**coverage-only**",
        "announced re-base point",
    ):
        assert required in skill_text, (
            f"the growth paragraph lost {required!r}: either the denominator moved "
            "back to the file size, or the chronology no longer matches the one "
            "the script prints beside it")
    assert "Growing the query set for POWER was decided and paid for" in skill_text, (
        "the paragraph must say the power question is closed, not just recount "
        "what was done about it")




def test_the_audit_and_the_skill_hedge_in_the_same_words(skill_text):
    """One sentence, two places. If they drift, a report copied from the audit's
    ``verdict:`` line and a report written from the skill produce different hedges
    for the same withheld result, and no diff shows why.
    """
    contract = "\n".join(REPORTING_CONTRACT)
    hedge = "not confident enough to decide"
    assert hedge in contract and hedge in skill_text
    assert "paired test rejecting at {alpha}" in contract, \
        "the contract states its own threshold rather than assuming one"
    assert "record the move as an observation" in contract
    # markdown emphasis is not semantic, so compare on the stripped prose
    plain = skill_text.replace("**", "")
    assert "recorded as an observation, never a verdict" in plain, \
        "the skill's observation-not-verdict rule is the contract's, in other words"


# ===========================================================================
# The --strict contract, on nights this test builds.
#
# It used to be pinned only against the live 2026-09-04..09-17 series, which the
# 2026-09-22 deletion destroyed. The exit codes are a property of the CLI and of
# whether a window's records join, not of that series, so they are pinned here on
# a two-night fixture instead and keep their meaning on any machine.
# ===========================================================================

def _two_night_window(tmp_path: Path, *, joinable: bool) -> Path:
    """Two nights under a throwaway baselines dir, joinable by ids or not."""
    ids_a = ("q001", "q002", "q003")
    ids_b = ids_a if joinable else ("q004", "q005", "q006")
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    for label, day, ids in (("nightly-20260101", 1, ids_a),
                            ("nightly-20260102", 2, ids_b)):
        night = _night_n(label, day, ids, [1, 1, 1], [1, 1, 1],
                         [0.5, 0.5, 0.5], [0.5, 0.5, 0.5], CORPUS_A)
        (d / f"{label}.json").write_text(json.dumps(night), encoding="utf-8")
    return d


def test_strict_exits_non_zero_on_an_unjoinable_pair(tmp_path, capsys):
    """Without --strict an unjoinable pair reports and exits 0; with it, exit 1.

    Both arms run the same window, so the exit status is the only thing that moves
    — which is the whole contract: --strict changes what the caller sees, not what
    a human reads.
    """
    d = _two_night_window(tmp_path, joinable=False)
    argv = ["--baselines", str(d), "--no-claims"]
    assert main(argv) == 0, "without --strict an unjoinable pair still exits 0"
    capsys.readouterr()
    assert main(argv + ["--strict"]) == 1, "--strict must exit 1 on an unjoinable pair"


def test_strict_exits_zero_when_every_pair_in_the_window_joins(tmp_path, capsys):
    """The converse arm: --strict is not a blanket non-zero exit."""
    d = _two_night_window(tmp_path, joinable=True)
    assert main(["--baselines", str(d), "--no-claims", "--strict"]) == 0, (
        "an all-joinable window must exit 0 under --strict")


# ── the root the --baselines help advertises (#1791) ──────────────────────────
#
# A help string is a claim about a code path, and this one claimed the wrong
# path: it told an operator the default was "the live checkout's eval/baselines,
# which is gitignored and so absent from a worktree", while every branch of
# `default_baselines_dir()` is a data root. An operator reading it from a gate
# worktree concluded the flag pointed at the checkout and either passed
# `--baselines eval/baselines` by hand — which `load_window` refuses with
# `no nightly-*.json under …` (:266), handled at :941-944 as `ERROR:` + exit 2 —
# or trusted a default that does not exist. These four nodes pin the string to
# the resolver, in both directions: what the help may say, and what the code may
# return.


def _baselines_help_description() -> str:
    """The printed description of ``--baselines``, from one real ``--help`` run.

    A subprocess rather than an in-process parser call, because the thing under
    test is what an operator's terminal shows — including whatever argparse's
    wrapping does to it, which is why the block is re-joined before assertions.
    """
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_trend_stats.py"), "--help"],
        capture_output=True, text=True, cwd=ROOT,
        env={**os.environ, "COLUMNS": "400"})
    assert proc.returncode == 0, proc.stderr[-400:]
    lines = proc.stdout.splitlines()
    at = [i for i, ln in enumerate(lines) if ln.strip().startswith("--baselines")]
    assert at, f"--baselines is not in the help at all:\n{proc.stdout[:600]}"
    body = []
    for ln in lines[at[0] + 1:]:
        if re.match(r"\A\s*-{1,2}\w", ln):
            break
        body.append(ln.strip())
    desc = " ".join(" ".join(body).split())
    assert desc, ("the --baselines option printed no description, so every "
                  "assertion below this one would pass on an empty string")
    return desc


def _segments(desc: str) -> list[str]:
    """The description split into sentence-sized pieces, paths intact."""
    return [s.strip() for s in re.split(r"[.;]\s+", desc) if s.strip()]


def _resolve_default_baselines(lloyd_root=None, data_root=None) -> Path:
    """What ``default_baselines_dir()`` returns with the operator's state set to
    *lloyd_root* / *data_root* (neither set = the bare fallback path).

    Each call sets that state and restores it in a ``finally``, so an assertion
    that fails cannot leave the next test resolving against a patched data root.
    ``app.paths.EVAL_BASELINES_DIR`` is patched on the module: the resolver
    imports it inside the function (`scripts/eval_trend_stats.py:1072`), so the
    module attribute is the value it reads.
    """
    import app.paths as app_paths
    had_env, saved_env = ("LLOYD_ROOT" in os.environ), os.environ.get("LLOYD_ROOT")
    saved_data = app_paths.EVAL_BASELINES_DIR
    try:
        os.environ.pop("LLOYD_ROOT", None)
        if lloyd_root is not None:
            os.environ["LLOYD_ROOT"] = str(lloyd_root)
        if data_root is not None:
            app_paths.EVAL_BASELINES_DIR = Path(data_root)
        return default_baselines_dir()
    finally:
        app_paths.EVAL_BASELINES_DIR = saved_data
        os.environ.pop("LLOYD_ROOT", None)
        if had_env:
            os.environ["LLOYD_ROOT"] = saved_env


def test_the_baselines_help_default_is_not_the_repo_copy(tmp_path):
    """Clause 1: what --help calls the default, and what the code resolves, are
    the same root — and neither is the checkout's `eval/baselines`.

    The two halves are one clause because either alone passes on a lie: a help
    string that merely omits the old words says nothing about the code, and a
    resolver that never returns the repo copy says nothing about what the help
    tells the operator to expect.
    """
    desc = _baselines_help_description()
    assert "live checkout" not in desc.lower(), (
        "the help still points at the checkout as the default: " + desc)

    repo_copy = ROOT / "eval" / "baselines"
    # Positive control: the left side of every inequality below has a real
    # directory to be unequal to, and that directory is present and non-empty —
    # the old string's "absent from a worktree" was false about the directory.
    assert repo_copy.is_dir(), "the repo copy went missing; the comparison is vacuous"
    assert [p for p in repo_copy.iterdir() if not p.name.startswith("nightly-")], (
        "the repo copy holds nothing but nightlies now, so the help's account of "
        "it needs rewriting")

    assert _resolve_default_baselines() != repo_copy, (
        "with no override the resolver now returns the repo copy, which is what "
        "the help used to promise and the audit was written to avoid")
    assert _resolve_default_baselines(lloyd_root=Path(tmp_path)) == (
        Path(tmp_path) / "eval" / "baselines"), (
        "LLOYD_ROOT is no longer the override the help says it is")


def test_the_baselines_help_names_the_roots_the_resolver_actually_reads(tmp_path):
    """Clause 2: the description names `app.paths.EVAL_BASELINES_DIR` and the
    `LLOYD_ROOT` override, and both names still mean what the resolver does with
    them.

    Naming the symbol is only half: a help string can name `LLOYD_ROOT` while the
    code ignores it. Each name is therefore checked against the branch it
    describes — the override wins outright, and a populated data-root directory
    is what the fallback consults before production.
    """
    desc = _baselines_help_description()
    assert "EVAL_BASELINES_DIR" in desc, desc
    assert "app.paths" in desc, desc
    assert "LLOYD_ROOT" in desc, desc

    override = tmp_path / "root"
    (override / "eval" / "baselines").mkdir(parents=True)
    assert _resolve_default_baselines(lloyd_root=override) == (
        override / "eval" / "baselines"), (
        "the help names LLOYD_ROOT as an override the resolver does not honour")
    populated = tmp_path / "data" / "eval" / "baselines"
    populated.mkdir(parents=True)
    (populated / "nightly-20260101.json").write_text("{}", encoding="utf-8")
    assert _resolve_default_baselines(data_root=populated) == populated, (
        "the help names EVAL_BASELINES_DIR as the data root the resolver reads; "
        "it read something else")


def test_the_baselines_help_says_what_the_repo_copy_holds_and_why_the_fallback_exists():
    """Clause 3: the repo copy is described as it is — tracked pins, never a
    `nightly-*.json` — and the worktree caveat is the *reason* the production
    data root is consulted, not a description of the default.

    "gitignored and so absent from a worktree" was wrong twice: `.gitignore:134`
    ignores `eval/baselines/*` but allowlists `skill-ab-*.md` and
    `compaction-recall-*.json` at :135 and :137, so the directory is present in a
    worktree and holds tracked pins; only the nightly pattern is missing.
    """
    desc = _baselines_help_description()
    repo = [s for s in _segments(desc) if "repo copy" in s]
    assert repo, "the description stopped accounting for the repo copy at all: " + desc
    seg = repo[0]
    assert "tracked" in seg and "pin" in seg, seg
    assert "nightly-*.json" in seg, seg
    assert "gitignored" not in seg.lower(), seg
    assert "absent" not in desc.lower(), (
        "the description still calls the repo copy absent, which it is not — "
        "nine tracked pins sit in it in every worktree")
    assert "worktree" in seg and "production" in seg, (
        "the worktree caveat must sit with the production data root it explains: "
        + seg)


def test_the_measurement_doc_no_longer_reports_the_help_string_as_disagreeing():
    """Clause 4: the doc's known-warts entry no longer asserts the disagreement.

    The bullet in `architecture/measurement.md` closed with "--help still names
    the repo copy as its default root where this doc names the data root; the
    code backs the doc (#1791)". Left standing, the fix would leave a doc telling
    the next reader the bug is live. The positive control beside the absence is
    what keeps this from passing because the pattern went stale: the doc must
    still state the true side (§Two roots / §The arms) and must still mention
    #1791, now in the past tense with the fix named.
    """
    text = (ROOT / "architecture" / "measurement.md").read_text(encoding="utf-8")
    assert "not from the repo copy" in text, (
        "the doc no longer states which root the trend reads, so the absence "
        "below proves nothing — it may just be that the whole passage went away")
    assert "repo copy as its default" not in text, text
    assert not re.search(r"--help.{0,160}still names", text, re.S), text
    at = [ln for ln in text.splitlines() if "1791" in ln]
    assert at, "the fix disappeared from the changelog entry that records it"
    assert any("fix" in ln.lower() or "help" in ln.lower() for ln in at), at


# ===========================================================================
# #1822 — the #1663 denominator re-base: booked in the printed paragraph,
# and annotated per pair from each record's own gold.
# ===========================================================================

FIVE_RATES = ("entity_hit_rate", "entity_hit_rate_retrieval_carried",
              "doc_hit_rate", "mrr_doc", "ndcg10")
GOLD_LEGS = ("entities", "docs")


def _gold(night: dict, entities: set[str], docs: set[str]) -> dict:
    """Give every record its own ``expected`` block, the way ``run_eval`` writes one.

    Gold is per-query and per-leg, because that shape IS #1663's denominator: each
    scored rate divides over the queries carrying gold for its own leg. A fixture
    carrying one gold flag for the whole night could not tell a leg that moved from
    a leg that did not, which is the half of the clause that names per-metric
    annotation.
    """
    for rec in night["records"]:
        rid = rec["id"]
        rec["expected"] = {
            "entities": [f"ENT-{rid}"] if rid in entities else [],
            "docs": [f"knowledge/{rid}.md"] if rid in docs else [],
        }
    return night


def _ci95(night: dict, n: int) -> dict:
    """Stamp ``summary.overall.ci95[<metric>].n = n`` on all five rates.

    Used as the OTHER candidate denominator: a pre-re-base artifact publishes the
    all-records n there, so a pair can be built whose ci95 says nothing moved while
    its records say the subset did. Deriving from the wrong field is then observable.
    """
    overall = night.setdefault("summary", {}).setdefault("overall", {})
    overall["ci95"] = {m: {"n": n, "ci": [0.3, 0.6], "kind": "wilson"}
                       for m in FIVE_RATES}
    return night


def _write_gold_pair(tmp_path: Path, prev_entities: set[str], prev_docs: set[str],
                     cur_entities: set[str], cur_docs: set[str],
                     prev_ci95_n: int | None = None,
                     cur_ci95_n: int | None = None,
                     with_expected: bool = True) -> Path:
    """Two consecutive nights, identical scores and ids, differing only in gold.

    Every record scores a hit both nights, so nothing but the gold subset can move
    between them: any annotation that appears is the denominator's, not a delta's.
    """
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    entity = [1] * len(IDS)
    ndcg, rr = [0.5] * len(IDS), [0.4] * len(IDS)
    spec = [("nightly-20260101", 1, prev_entities, prev_docs, prev_ci95_n),
            ("nightly-20260102", 2, cur_entities, cur_docs, cur_ci95_n)]
    for label, day, ents, dcs, ci in spec:
        night = _night_n(label, day, IDS, entity, entity, ndcg, rr, CORPUS_A)
        if with_expected:
            _gold(night, ents, dcs)
        if ci is not None:
            _ci95(night, ci)
        (d / f"{label}.json").write_text(json.dumps(night), encoding="utf-8")
    return d


def _all_gold(n_ids: int = len(IDS)) -> set[str]:
    return set(IDS[:n_ids])


def test_the_sizing_block_names_the_denominator_re_base_as_a_fifth_point(tmp_path,
                                                                        capsys):
    """Clause 1: the printed paragraph books #1663 as a fifth re-base point.

    #1663 (`efcee660`) re-defined the denominator of the five scored rates on
    2026-09-28 and booked it in the skill and in `run_eval.py`'s own comment, and
    stated there that `scripts/eval_trend_stats.py` "joins nights by
    `records[].id` and a denominator change on an unchanged corpus is invisible to
    it". This paragraph is the surface that invisibility was excused on; #1663's
    owed-check ruled on 2026-09-29 that the record moves here, so the boundary is
    asserted on the tokens a reader searches for plus the measured step, the way
    the #1547 seeding point above is.
    """
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    for required in ("#1663", "efcee660", "2026-09-28", "fifth re-base point",
                     "nightly-20260929"):
        assert required in sizing, f"{required!r} missing from the sizing block"
    assert "entity_hit_rate 0.488 -> 0.636" in sizing, (
        "the re-base must carry the measured entity step, or a reader cannot tell "
        "a definition change from a corpus change")
    assert "n 86 -> 66" in sizing, "the denominator step is the whole point of #1663"
    for step in ("doc_hit_rate 0.616 -> 0.671", "mrr_doc 0.305 -> 0.332",
                 "ndcg10 0.360 -> 0.392"):
        assert step in sizing, f"{step!r} missing from the fifth point"


def test_the_fifth_re_base_point_sits_beside_the_four_it_must_not_displace(
        tmp_path, capsys):
    """Clause 2: the four named points survive, and the recall legs cross it.

    A re-base paragraph that gains a point by losing one un-informs the reader who
    needed the old one — the same "BESIDE, not instead of" bar the seeding test
    above holds. The other half is scope: #1663 moved the five SCORED rates, while
    the three recall averages already divided over the gold subset, so a trend on
    those crosses the boundary. Prose that warns about "the metrics" generally
    would strand three usable series on the wrong side of 2026-09-28.
    """
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    for other in ("#1319", "2026-09-21", "#1354", "2026-09-24", "second re-base point",
                  "third re-base point", "#1486", "dbfde750", "2026-09-26",
                  "fourth re-base point"):
        assert other in sizing, f"{other!r} re-base lost from the paragraph"
    assert "recall" in sizing.split("fifth re-base point")[1][:1200].lower(), (
        "the fifth point must say what crosses the boundary; the recall series "
        "already divided over the gold subset")
    assert "nightly-20260928" in sizing, (
        "the last pre-re-base night must be named, or the boundary has no left edge")


def test_the_sizing_block_books_the_gold_retirement_as_a_sixth_point(tmp_path, capsys):
    """#1831 clauses 1+2: #1662's 86 -> 81 gold drop is booked, and no gold query is
    left waiting for a collection.

    #1662 (`e64ac4b3`, 2026-09-28) retired the five #1354 checkout-doc queries, and
    `eval/vault_recall_queries.yaml`'s own header books that step for the document
    leg. The paragraph that tells a reader how to read the trend did not: it stopped
    at the 81 -> 86 growth and still promised those five "score as document misses
    until one does", a forward-looking claim about queries the corpus stopped
    containing on 2026-09-28. The metrics and the no-compare warning are asserted
    inside the sixth point's own text and not against the whole block, because
    `doc_hit_rate`, `mrr_doc` and `ndcg10` are already named by the fifth point — a
    membership test on the block would stay green with the sixth point deleted, which
    is the same incidental-pass shape that let the stale sentence outlive the
    `"{n} gold queries"` assert above it. The absence checks run twice on purpose: on
    the printed block, and on the script's source, since the item's own check is
    `grep -n 'until one does' scripts/eval_trend_stats.py` returning nothing.
    """
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    for required in ("#1662", "e64ac4b3", "86 -> 81", "2026-09-28",
                     "sixth re-base point"):
        assert required in sizing, f"{required!r} missing from the sizing block"
    tail = sizing.split("sixth re-base point")[1]
    for metric in ("doc_hit_rate", "doc_recall_avg", "mrr_doc", "ndcg10"):
        assert metric in tail, f"{metric!r} not named by the sixth point itself"
    assert "do not compare absolute DOCUMENT-leg means" in tail, (
        "the step must be told as a boundary a reader cannot average across")
    assert "2026-09-29 night" in tail, (
        "the boundary needs its right edge: 2026-09-29 is the first night scored on 81")
    for stale in ("until one does", "no collection indexes yet"):
        assert stale not in sizing, (
            f"{stale!r} is back — it claims a gold query is still scoring as a "
            "document miss awaiting a collection, which #1662 retired on 2026-09-28")
    source = (ROOT / "scripts" / "eval_trend_stats.py").read_text(encoding="utf-8")
    assert "until one does" not in source, (
        "the claim exists somewhere in the script even though this window does not "
        "print it, so the item's grep would still be non-zero")


def test_the_sixth_re_base_point_sits_beside_the_five_it_must_not_displace(
        tmp_path, capsys):
    """#1831 clause 3: the paragraph gained a point and lost none of the five.

    Same "BESIDE, not instead of" bar the fifth point is held to — a re-base
    paragraph that buys a new boundary by dropping an old one un-informs the reader
    who needed the old one. The third point gets the sharpest look here, because it
    is the one this edit had to change: the 81 -> 86 growth is a real boundary (the
    nights before the drop were scored on 86), and only the "waiting on a collection"
    gloss was false. So the node pins that the growth, its date and its ordinal all
    survive, that the correction reads as a retirement and not as a deletion, and
    that the six ordinals are printed in the order the boundaries happened.
    """
    d = _write_paired_window(tmp_path, BIG_WINDOW_N)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    sizing = capsys.readouterr().out.split("POWER / QUERY-COUNT SIZING")[1]
    for other in ("#1319", "2026-09-21", "20 -> 87", "second re-base point",
                  "87 -> 81", "#1354", "2026-09-24", "81 -> 86", "third re-base point",
                  "#1486", "dbfde750", "2026-09-26", "fourth re-base point",
                  "#1663", "efcee660", "fifth re-base point"):
        assert other in sizing, f"{other!r} re-base lost from the paragraph"
    positions = [sizing.index(t) for t in ("third re-base point", "fourth re-base point",
                                          "fifth re-base point", "sixth re-base point")]
    assert positions == sorted(positions), (
        "the points must be printed in the order the boundaries happened, or the "
        "ordinals stop being a chronology")
    third = sizing.split("third re-base point")[1].split("fourth re-base point")[0]
    assert "stays a point" in third, (
        "the 81 -> 86 growth was demoted instead of corrected: nights before the "
        "drop really were scored on 86 and the boundary is still needed")
    assert "no collection ever indexed them" in third, (
        "the correction must say the five were retired because no collection ever "
        "indexed them, which is what replaces the deleted forward-looking claim")


def test_a_pair_differing_only_in_which_queries_carry_gold_is_annotated(tmp_path,
                                                                       capsys):
    """Clause 3: gold-subset drift is annotated, and the pair still joins.

    The two nights score identically on every record and share every id; the only
    thing that differs is which queries carry gold for which leg (entity leg 8 -> 5,
    doc leg 8 -> 6). Before #1822 this pair printed no trace at all: the id join saw
    an unchanged corpus and the #1637 gold guard stayed silent because neither
    artifact carries a `labels_sha256`. It must come back naming all five rates AND
    printing its ordinary McNemar and bootstrap lines — annotation only, never
    `incomparable`, because #1663's owed-check ruled that pre-re-base nights stay in
    the published window annotated rather than dropped.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         set(IDS[:5]), set(IDS[:6]))
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if "DEFINITION BREAK" in ln]
    assert line, f"no definition-break annotation printed for a moved gold subset:\n{out[:900]}"
    ann = line[0]
    for named in ("entity_hit_rate 8 -> 5", "entity_hit_rate_retrieval_carried 8 -> 5",
                  "doc_hit_rate 8 -> 6", "mrr_doc 8 -> 6", "ndcg10 8 -> 6"):
        assert named in ann, f"{named!r} not named in the annotation: {ann}"
    assert "INCOMPARABLE" not in out, "an annotation must not refuse the pair"
    assert "not joinable" not in out, "an annotation must not break the id join"
    assert "exact McNemar p=" in out, "the joined statistics must still print"
    assert "paired bootstrap 95% interval" in out, (
        "the continuous legs must still print: annotation means the pair is "
        "audited, only with its denominator named")
    trans = audit_transition(*(load_window(d)[0:2]))
    assert trans.joinable and trans.incomparable is None and trans.auditable
    assert trans.legs, "an annotated pair still carries legs"


def test_the_annotation_names_only_the_legs_whose_denominator_moved(tmp_path):
    """Clause 3's other half: per-metric, not a blanket warning.

    Here only the doc leg's subset shrinks (8 -> 6) and the entity leg is untouched,
    so the two entity rates must stay out of the line. An annotation that named all
    five rates on every pair would be indistinguishable from a footer and would
    teach a reader to ignore it.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         _all_gold(), set(IDS[:6]))
    prev, cur = load_window(d)
    ann = definition_break(prev, cur)
    assert ann, "the doc leg's denominator moved; silence here is the bug"
    for named in ("doc_hit_rate 8 -> 6", "mrr_doc 8 -> 6", "ndcg10 8 -> 6"):
        assert named in ann, f"{named!r} missing: {ann}"
    for untouched in ("entity_hit_rate", "entity_hit_rate_retrieval_carried"):
        assert untouched not in ann, f"{untouched!r} named though its leg did not move"


def test_the_annotation_derives_from_record_gold_not_the_published_ci95_n(tmp_path):
    """Clause 4: a pre-re-base artifact whose ci95 n IS the all-records n.

    Both nights stamp ci95 n = 8 for all five rates — the all-records denominator
    every pre-re-base nightly published — while their records say the entity leg's
    gold-bearing subset went 8 -> 5. Deriving the denominator from
    `summary.overall.ci95[<metric>].n` would find two equal numbers and print
    nothing, which is exactly the invisibility #1663 booked the re-base for. The
    loader is what has to retain `records[].expected`: `Night` used to keep only
    `scores` and `labels_sha256`, so the per-leg gold was thrown away at load time.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         set(IDS[:5]), _all_gold(), prev_ci95_n=8, cur_ci95_n=8)
    prev, cur = load_window(d)
    assert prev.scores == cur.scores, "fixture guard: the two nights score identically"
    for m in FIVE_RATES:
        assert prev.path.read_text() and cur.path.read_text()
    assert (json.loads(prev.path.read_text())["summary"]["overall"]["ci95"]
            == json.loads(cur.path.read_text())["summary"]["overall"]["ci95"]), (
        "fixture guard: ci95 must be identical, or the test proves nothing about "
        "which field the denominator came from")
    assert len(prev.gold_ids["entities"]) == 8 and len(cur.gold_ids["entities"]) == 5, (
        "the loader must retain each leg's gold-bearing query ids")
    ann = definition_break(prev, cur)
    assert ann and "entity_hit_rate 8 -> 5" in ann, (
        f"no annotation from record gold alone: {ann!r}")


def test_a_moved_ci95_n_with_unchanged_record_gold_prints_no_annotation(tmp_path):
    """Clause 4's negative control: the published n is NOT the derivation.

    The mirror of the test above — ci95 n 8 vs 5, record gold identical — must print
    nothing. Without it the pair above could be passing off the ci95 field as the
    source and the clause would be unfalsifiable.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         _all_gold(), _all_gold(), prev_ci95_n=8, cur_ci95_n=5)
    prev, cur = load_window(d)
    assert definition_break(prev, cur) is None, (
        "the annotation fired off a published denominator that no record's gold "
        "moved behind — that is the ci95 route, not the records route")


def test_a_pair_whose_records_carry_no_expected_block_prints_no_annotation(tmp_path):
    """Absence of per-record gold is unknown, not a zero denominator.

    Every artifact predating the `expected` block would read as a subset of size 0
    side by side, and 0 against a real number is a difference — so the guard would
    annotate every legacy pair in the window and the one line per window that means
    something would be gone. Same shape as the #1637 guard's treatment of a missing
    fingerprint: absence is silence, never a measurement.
    """
    d = _write_gold_pair(tmp_path, _all_gold(), _all_gold(),
                         set(IDS[:5]), set(IDS[:6]), with_expected=False)
    prev, cur = load_window(d)
    assert prev.gold_ids is None and cur.gold_ids is None
    assert definition_break(prev, cur) is None


# ===========================================================================
# #1852 — a re-worded gold query keeps its id and its gold: the query-text witness
# ===========================================================================

from scripts import eval_trend_stats as _ts  # noqa: E402


def _reworded(doc: dict, ids: tuple[str, ...]) -> dict:
    out = json.loads(json.dumps(doc))
    for rec in out["records"]:
        if rec["id"] in ids:
            rec["query"] = rec["query"] + " (re-worded)"
    return out


def _question_pair(tmp_path, cur_mutator=None, strip_query=()):
    """Two nights with a rejecting entity leg, both corpus halves recorded still —
    the one shape `admissible` can be True for, so withholding it is a measurement."""
    a = _night("nightly-20260101", 1, [0] * 8, [1] * 8, [0.5] * 8, [0.5] * 8,
               _doc_corpus(VECTORS_THEN))
    b = _night("nightly-20260102", 2, [1] * 8, [1] * 8, [0.5] * 8, [0.5] * 8,
               _doc_corpus(VECTORS_THEN))
    if cur_mutator:
        b = cur_mutator(b)
    for which in strip_query:
        for rec in (a if which == "prev" else b)["records"]:
            rec.pop("query", None)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    return d, load_window(d)


def test_a_reworded_query_under_unchanged_ids_is_annotated_and_never_admissible(tmp_path, capsys):
    """The class nothing else can see: same ids, same gold, same corpus counts.

    The pair joins and its statistics print — an annotation, the definition-break
    shape, never a refusal — but the verdict is withheld, because a paired test
    across a re-worded question scores the edit. The line names the ids, derived
    from the two artifacts and from nothing else.
    """
    d, (n0, n1) = _question_pair(tmp_path, lambda doc: _reworded(doc, ("q3", "q7")))
    t = audit_transition(n0, n1)
    assert t.joinable and t.auditable and t.rejected, "the pair is still measured"
    assert t.drift_moved is False and t.doc_drift_moved is False
    assert t.question_break is not None and t.admissible is False
    print_transition(t)
    out = capsys.readouterr().out
    assert "QUESTION BREAK: query text moved under an unchanged query-id set: q3, q7 (2 of 8)" in out, out
    assert "exact McNemar" in out, "the numbers print; this is not a refusal"
    assert "ADMISSIBLE" not in out and "WITHHELD: query text moved" in out, out

    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    full = capsys.readouterr().out
    assert "query text moved under an unchanged id set: 1   <- compared on 1 of 1" in full, full
    assert "verdicts admissible under the drift-controlled contract: 0 of 1" in full
    assert "#1852" in full and "QUESTION BREAK" in full.split("POWER / QUERY-COUNT SIZING")[1], (
        "the re-base paragraph names the class beside the dated points")
    for earlier in ("fifth re-base point", "sixth re-base point"):
        assert earlier in full, f"the {earlier} was displaced"


def test_identical_query_text_prints_nothing_and_leaves_the_verdict_alone(tmp_path, capsys):
    """The control: same fixture, no edit. No annotation, and the pair is admissible
    exactly as it was before the witness existed — the check must not become a
    constant refusal."""
    d, (n0, n1) = _question_pair(tmp_path)
    t = audit_transition(n0, n1)
    assert t.question_break is None and t.admissible is True
    print_transition(t)
    out = capsys.readouterr().out
    assert "QUESTION BREAK" not in out and "ADMISSIBLE" in out, out
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    full = capsys.readouterr().out
    assert "query text moved under an unchanged id set: 0   <- compared on 1 of 1" in full, full


@pytest.mark.parametrize("strip", [("prev",), ("cur",), ("prev", "cur")])
def test_a_missing_question_witness_annotates_nothing(tmp_path, capsys, strip):
    """A night whose records carry no question text is silence, not a move — the
    #1637 rule. The summary says the check compared nothing, so the 0 beside it
    cannot read as a clean bill."""
    d, (n0, n1) = _question_pair(tmp_path, lambda doc: _reworded(doc, ("q3",)),
                                 strip_query=strip)
    t = audit_transition(n0, n1)
    assert t.question_break is None and t.admissible is True
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    full = capsys.readouterr().out
    assert "QUESTION BREAK:" not in full.split("SUMMARY")[0]
    assert "query text moved under an unchanged id set: 0   <- compared on 0 of 1" in full, full


def test_the_question_stamp_is_written_beside_the_labels_stamp_and_ignores_gold():
    """`questions_sha256` is a second witness, not a widened `labels_sha256`: it
    moves on a re-worded question and stands still on a gold edit, and the labels
    hash does the opposite — so the ceiling's identity is untouched (#1852)."""
    import eval.label_agreement_ceiling as lac
    import eval.run_eval as ev

    assert ev.QUESTIONS_KEY == "questions_sha256" == _ts.QUESTIONS_KEY
    src = (ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8")
    assert src.index("GOLD_LABELS_KEY: gold_label_fingerprint(") \
        < src.index("QUESTIONS_KEY: question_text_fingerprint(records)") \
        < src.index('"corpus": corpus,'), "the stamp is written beside labels_sha256"

    gold = [{"id": "a", "query": "what is x", "expect_entities": ["X"]},
            {"id": "b", "query": "what is y", "expect_docs": ["y.md"]}]
    recs = [{"id": q["id"], "query": q["query"]} for q in gold]
    base_q, base_l = ev.question_text_fingerprint(recs), lac.labels_sha256(gold)
    assert base_q and ev.question_text_fingerprint(list(reversed(recs))) == base_q

    reworded = [dict(recs[0], query="what exactly is x"), recs[1]]
    assert ev.question_text_fingerprint(reworded) != base_q
    assert lac.labels_sha256([dict(gold[0], query="what exactly is x"), gold[1]]) == base_l

    regolded = [dict(gold[0], expect_entities=["X2"]), gold[1]]
    assert lac.labels_sha256(regolded) != base_l
    assert ev.question_text_fingerprint(recs) == base_q
    assert ev.question_text_fingerprint([{"id": "a"}]) is None

    night = {"label": "n", "ran_at": "2026-01-01T00:00:00+00:00", ev.QUESTIONS_KEY: base_q,
             "records": [dict(r, scoring={}) for r in recs]}
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "nightly-x.json"
        p.write_text(json.dumps(night), encoding="utf-8")
        loaded = _ts.load_night(p)
    assert loaded.questions_sha256 == base_q
    assert loaded.questions == {"a": "what is x", "b": "what is y"}


# ===========================================================================
# #2060 — a printed binary-leg rate must name the denominator it divided over
# ===========================================================================
#
# #1663 moved the five SCORED rates onto the gold-bearing subset in
# `eval/run_eval.py` alone, so the published headline for
# `nightly-20261002-20261002-060315.json` is 43 hits over 66 gold-bearing queries
# = 0.652 (`ci95.entity_hit_rate.n` = 66) while this tool's own transition line
# printed 43/81 = 0.531 — a rate over every joined query — in the same column
# position, with no denominator beside it. A reader comparing the two saw a 0.12
# regression that does not exist. Whether the audit should move onto the gold
# subset or stay on the joined population is a ruling #2060 reserves to a person;
# what is not open is a bare figure that can be read as the headline, so every
# binary rate and Wilson interval has to say which count it used.


def _labelled_pair(tmp_path: Path, prev_bits, cur_bits,
                   entity_gold: set[str]) -> Path:
    """Two nights whose entity leg is fully specified and whose doc leg stands still.

    `entity_gold` decides which records carry a non-empty ``expected.entities``, the
    way ``run_eval`` writes per-query gold (`_gold` above). The doc leg is all-hits
    and all-gold on both nights so it cannot move and cannot interfere with an
    entity-leg assertion.
    """
    a = _night("nightly-20260101", 1, prev_bits, [1] * len(IDS),
               [0.5] * len(IDS), [0.5] * len(IDS), CORPUS_A)
    b = _night("nightly-20260102", 2, cur_bits, [1] * len(IDS),
               [0.5] * len(IDS), [0.5] * len(IDS), CORPUS_A)
    for night in (a, b):
        _gold(night, entity_gold, set(IDS))
    _write(tmp_path, "nightly-a.json", a)
    return _write(tmp_path, "nightly-b.json", b)


def _leg_line(out: str, label: str) -> str:
    """The one TRANSITION line this section is about, for one binary leg.

    Matched on `label` plus its `delta` field, because the report also carries an
    `entity_hit_rate series:` line that shares the leg's name and is the other figure
    #2060 is about.
    """
    needle = label + " delta "
    hits = [ln for ln in out.splitlines() if needle in ln]
    assert len(hits) == 1, f"expected exactly one {label} leg line, got {hits}"
    return hits[0]


def _named_ns(line: str) -> list[int]:
    """Every query count the line spells out as its own divisor."""
    return [int(g) for g in re.findall(r"over (\d+) paired queries", line)]


def test_a_binary_leg_rate_and_wilson_name_the_divisor_they_used(tmp_path, capsys):
    """Clause 1: the count printed beside a rate is the count that rate divided by.

    Eight queries join and six carry entity gold; three score a hit on the later
    night, two of them gold-bearing. So the joined figure is 3/8 = 0.375 while the
    gold-subset figure the artifact would publish is 2/6 = 0.333 — the two candidates
    that on the real 2026-10-02 night were 43/81 = 0.531 against a published
    43/66 = 0.652. The line must name a count, must name the SAME count for the rate
    and for the interval, and that count must be the divisor the arithmetic actually
    used: `cur_rate` times it is the hit count, and `wilson` is the interval at that n
    and not at the gold n. Naming a number that is not the divisor would satisfy a
    grep and repeat the bug.
    """
    cur = [1, 1, 0, 0, 0, 0, 1, 0]        # q1, q2 (both gold-bearing) + q7 (no gold)
    d = _labelled_pair(tmp_path, cur, cur, entity_gold=set(IDS[:6]))
    prev, night = load_window(d)
    t = audit_transition(prev, night)
    print_transition(t)
    line = _leg_line(capsys.readouterr().out, "entity_hit")
    leg = t.legs["entity_hit"]
    hits = sum(cur)

    assert hits == 3 and len(night.gold_ids["entities"]) == 6, (
        "fixture guard: the joined population and the gold subset must differ, "
        "or naming one of them proves nothing")
    named = _named_ns(line)
    assert named, f"the line prints its rate and interval over an unnamed count: {line}"
    assert len(named) == 2, f"the rate and the interval must each name a count: {line}"
    assert named == [leg["rate_n"]] * 2, (
        f"the count named must be the count the leg's arithmetic used: {line}")
    assert leg["rate_n"] == len(t.prev.ids) == 8, (
        "the divisor in use is the joined paired-query count")
    assert leg["cur_rate"] == pytest.approx(hits / named[0]), (
        "the named count must be the divisor the printed rate used")
    assert leg["wilson"] == wilson_interval(hits, named[1]), (
        "the named count must be the divisor the printed interval used")
    assert leg["wilson"] != wilson_interval(2, 6), (
        "fixture guard: the gold-subset interval must be a different interval, or "
        "this assertion cannot tell the two denominators apart")
    assert "0.375" in line and "0.333" not in line, (
        f"the printed rate must be the one the named divisor produces: {line}")


def test_the_rescored_claim_line_names_the_divisor_beside_its_wilson(tmp_path, capsys):
    """Clause 2: no `Wilson 95% [a, b]` leaves this tool without an n.

    The RE-SCORED CLAIM line is the surface the nightly loop quotes when it rules a
    written regression claim SUPPORTED or UNSUPPORTED, so an unlabelled interval there
    is worse than one on the transition page, not better. The claim is asked for a
    rise that does not clear the test, which is the case that matters: the numbers are
    printed either way. Asserted over the whole report, because the clause is that no
    interval is printed bare anywhere in it.
    """
    cur = [1, 1, 0, 0, 0, 0, 1, 0]
    d = _labelled_pair(tmp_path, [0] * len(IDS), cur, entity_gold=set(IDS[:6]))
    assert main(["--baselines", str(d), "--reps", "200",
                 "--claim",
                 "entity_hit:rise:nightly-20260101:nightly-20260102"]) == 0
    out = capsys.readouterr().out
    claim_block = out.split("RE-SCORED VERDICTS", 1)[1]
    printed = [ln for ln in claim_block.splitlines() if "Wilson 95%" in ln]
    assert printed, f"the exact leg printed no interval at all:\n{claim_block[:600]}"
    want = audit_transition(*load_window(d)).legs["entity_hit"]["rate_n"]
    for ln in printed:
        assert "exact McNemar p=" in ln, f"an exact leg must be named as exact: {ln}"
        assert _named_ns(ln) == [want], f"interval without its denominator: {ln}"
    for ln in out.splitlines():
        if "Wilson 95%" in ln:
            assert _named_ns(ln), f"bare Wilson interval on this line: {ln}"


def test_a_no_gold_query_is_still_a_concordant_pair_for_mcnemar(tmp_path, capsys):
    """Clause 3: the McNemar test still runs over every joined query.

    Three entity hits flip 1 -> 0 between the nights and only one of the three carries
    entity gold, so the joined test is (b=3, c=0) with p = 2 * 0.5**3 = 0.250 while the
    same test over the five gold-bearing queries is (b=1, c=0) and p = 1.000. A no-gold
    query scores `entity_hit: False` — a bool, never null — on both nights, which is
    the fact that made the original framing of #2060 look unfixable: it is not a hole in
    the test, it is a concordant non-hit, and it stays one whatever the rate's divisor
    is. Pinning the joined values is what stops a change to the printed denominator
    from quietly filtering the bits the p-value is derived from.
    """
    prev = [1, 1, 1, 0, 0, 1, 1, 0]        # q6 and q7 carry no entity gold
    cur = [0, 1, 1, 0, 0, 0, 0, 0]        # three losses: q1 gold, q6 + q7 not
    d = _labelled_pair(tmp_path, prev, cur, entity_gold=set(IDS[:5]))
    a_doc = json.loads((d / "nightly-a.json").read_text(encoding="utf-8"))
    no_gold = [r for r in a_doc["records"] if r["id"] in ("q6", "q7", "q8")]
    assert all(r["expected"]["entities"] == [] for r in no_gold), (
        "fixture guard: these queries carry no gold")
    assert all(isinstance(r["scoring"]["entity_hit"], bool) for r in no_gold), (
        "fixture guard: a no-gold record's entity_hit is a bool, so `None` is never "
        "what a missing-gold query looks like")

    prev_n, night = load_window(d)
    t = audit_transition(prev_n, night)
    print_transition(t)
    line = _leg_line(capsys.readouterr().out, "entity_hit")
    leg = t.legs["entity_hit"]

    assert (leg["b"], leg["c"], leg["m"]) == (3, 0, 3), line
    assert leg["p"] == pytest.approx(0.25), line
    assert leg["exact"] is True and leg["n"] == 8
    assert _named_ns(line) == [leg["n"]] * 2, (
        f"the named denominator must be the population the test ran over: {line}")
    assert "b=3 c=0" in line and "p=0.250" in line, line

    gold = sorted(prev_n.gold_ids["entities"])
    subset = mcmemar_exact([_ts._bit(prev_n.scores[i], "entity_hit") for i in gold],
                           [_ts._bit(night.scores[i], "entity_hit") for i in gold])
    assert (subset["b"], subset["c"], subset["p"]) == (1, 0, pytest.approx(1.0)), (
        "fixture guard: the gold-subset test must give a different verdict, or "
        "pinning the joined one above would pin nothing")


def test_a_night_carrying_no_expected_block_still_names_its_denominator(tmp_path,
                                                                        capsys):
    """Clause 4: unknown gold is not a zero denominator, and never a crash.

    Every artifact predating the `expected` block loads with `gold_ids is None` — the
    state #1822 documented as "this artifact says nothing about gold". A print that
    reached for the gold subset would either raise or divide by an empty set, and an
    audit that crashed on a legacy night would simply not run, which is how the
    phantom regression survives a fix that only handles the new shape.
    """
    a = _night("nightly-20260101", 1, [1, 1, 0, 0, 1, 1, 0, 0], [1] * 8,
               [0.5] * 8, [0.5] * 8, CORPUS_A)
    b = _night("nightly-20260102", 2, [1, 0, 0, 0, 1, 1, 0, 0], [1] * 8,
               [0.5] * 8, [0.5] * 8, CORPUS_A)
    d = _write(tmp_path, "nightly-a.json", a)
    _write(tmp_path, "nightly-b.json", b)
    nights = load_window(d)
    assert all(n.gold_ids is None for n in nights), (
        "fixture guard: neither night says anything about gold")

    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0, (
        "a legacy artifact must still be auditable")
    out = capsys.readouterr().out
    line = _leg_line(out, "entity_hit")
    t = audit_transition(*nights)
    leg = t.legs["entity_hit"]

    assert t.n == 8, "fixture guard: eight queries joined the two nights"
    assert _named_ns(line) == [8, 8], (
        f"a rate printed over an unknown-gold night must still name its count: {line}")
    assert leg["rate_n"] == 8, "no gold subset may be invented out of an absent block"
    assert leg["cur_rate"] == pytest.approx(3 / 8), (
        "the rate is still the joined rate: 3 hits over the 8 queries that joined")
    assert not math.isnan(leg["cur_rate"]) and leg["wilson"][0] >= 0.0, (
        "an invented empty gold subset would divide by zero and print nan")
    # Scoped to the audit block: the re-base chronology below SUMMARY quotes the words
    # "DEFINITION BREAK" as prose about the line, and that sentence is not an annotation.
    assert "DEFINITION BREAK:" not in out.split("SUMMARY")[0], (
        "absence of gold evidence annotates nothing, the #1822 rule")


def test_the_per_night_rate_series_header_names_the_population_it_means(capsys,
                                                                        tmp_path):
    """The `entity_hit_rate series:` line borrows the published metric's name.

    `_report_rate_series` folds every night of the window into one number per night by
    averaging `scoring.entity_hit` across EVERY record of that night, while
    `summary.overall.entity_hit_rate` of the same name and in the same artifact divides
    over the queries carrying entity gold (#1663). On nightly-20261002 the two are 0.531
    and 0.652, so an unlabelled series line is the second way this tool reports a
    regression that does not exist. This node owns that header alone: clause 1 is about
    the TRANSITION leg line, and one node per surface keeps a rewording from breaking a
    denominator test two clauses away.
    """
    # Gold on q7 alone: that one query is a hit, so the gold-subset figure is 1/1 =
    # 1.000 while the all-records figure is 3/8 = 0.375. Two candidates 0.04 apart
    # would not discriminate at the series line's two-decimal print.
    d = _labelled_pair(tmp_path, [1, 1, 0, 0, 0, 0, 1, 0], [1, 1, 0, 0, 0, 0, 1, 0],
                       entity_gold={"q7"})
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    series = [ln for ln in out.splitlines() if "entity_hit_rate series" in ln]
    assert len(series) == 1, f"expected one series line, got {series}"
    header = series[0].split(":")[0]
    assert "every record" in header, (
        f"the header must say which records it averaged: {series[0]}")
    assert "gold" in header, (
        f"the header must name the gold-bearing population the published rate of the "
        f"same name divides over instead: {series[0]}")
    printed = series[0].rsplit("=", 1)[1].strip()
    # Compared in the same two-decimal form the print uses, so the assertion is about
    # which population was divided over and not about float epsilon.
    assert printed == f"{3 / len(IDS):.2f}", (
        f"the series averages every record of the night: 3 hits over {len(IDS)} prints "
        f"{3 / len(IDS):.2f}, and it printed {printed}")
    assert printed != f"{1 / 1:.2f}", (
        "the one query carrying entity gold here is a hit, so a series that divided "
        f"over the gold subset would print {1 / 1:.2f}")


def test_the_denominator_survives_the_stdout_boundary_the_nightly_loop_reads(
        tmp_path):
    """The seam #82 actually crosses: this tool as a subprocess, its stdout as text.

    Every other node here calls `main()` in-process, which proves the formatter. What
    the nightly retrieval-eval run does is spawn the script and read its stdout, and a
    label that only exists in an in-process capture is not a label on the surface that
    gets quoted into a run note. So this runs the real argv through a real pipe and
    asserts the counts are in the bytes that crossed it.
    """
    d = _labelled_pair(tmp_path, [0] * len(IDS), [1, 1, 0, 0, 0, 0, 1, 0],
                       entity_gold=set(IDS[:6]))
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_trend_stats.py"),
         "--baselines", str(d), "--reps", "200",
         "--claim", "entity_hit:rise:nightly-20260101:nightly-20260102"],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)
    assert proc.returncode == 0, proc.stderr[-400:]
    leg = _leg_line(proc.stdout, "entity_hit")
    assert "(over 8 paired queries)" in leg, leg
    block = proc.stdout.split("RE-SCORED VERDICTS", 1)[1]
    claim = [ln for ln in block.splitlines()
             if "Wilson 95%" in ln and "exact McNemar p=" in ln]
    assert claim, "the claim audit printed no exact-leg interval across the pipe"
    for ln in claim:
        assert _named_ns(ln) == [8], f"interval crossed the pipe unnamed: {ln}"


#: The path clause 5 names, in the vault. `Path.home()` is how every other
#: vault-reading node here locates the vault (tests/test_action_review_calibration.py
#: :399), and the gate's round home symlinks `obsidian` to the live vault, so this
#: resolves identically in a round and on the box.
WITNESS = Path.home() / "obsidian" / "backlog" / "data" \
    / "nightly-20261002-20261002-060315.json"


def test_the_witness_bytes_re_derive_the_two_denominators_the_item_quotes():
    """Clause 5: the quoted figures come out of committed bytes, not out of prose.

    One JSON line per record of `nightly-20261002-20261002-060315.json`, in that
    artifact's order, keeping the query id, whether the query carries gold on each leg
    (`expected.entities` / `expected.docs` non-empty -- the population #1663 divides the
    published rate over), and the two binary scores. The expected values below are the
    figures #2060 quotes; every value on the left is counted out of the committed bytes,
    so replacing the extract without re-deriving the report turns this red.

    The two pairs are the whole item: 43 hits over the 66 queries carrying entity gold
    is the 0.652 that artifact publishes (`summary.overall.ci95.entity_hit_rate.n` = 66),
    and 43 over all 81 joined records is the 0.531 this tool printed beside it. The same
    on the doc leg, 54/74 = 0.730 against 54/81 = 0.667.
    """
    assert WITNESS.is_file(), f"missing witness {WITNESS}"
    rows = [json.loads(ln) for ln in WITNESS.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 81, (
        f"`wc -l` of the witness is the 81 the item quotes; it is {len(rows)}, so "
        "these are not the bytes the report was re-derived from")

    gold_e = [r for r in rows if r["gold_entities"]]
    gold_d = [r for r in rows if r["gold_docs"]]
    hits_e = sum(1 for r in gold_e if r["entity_hit"])
    hits_d = sum(1 for r in gold_d if r["doc_hit"])
    joined_e = sum(1 for r in rows if r["entity_hit"])
    joined_d = sum(1 for r in rows if r["doc_hit"])

    assert (hits_e, len(gold_e)) == (43, 66), (
        f"the item quotes 43 entity hits over 66 gold-bearing queries, the bytes say "
        f"{hits_e} over {len(gold_e)}")
    assert round(hits_e / len(gold_e), 3) == 0.652, "the published entity rate"
    assert round(joined_e / len(rows), 3) == 0.531, (
        "0.531 is 43 hits over ALL 81 joined records — the figure #2060 is about")
    assert (hits_d, len(gold_d)) == (54, 74), (
        f"the item quotes 54 doc hits over 74 gold-bearing queries, the bytes say "
        f"{hits_d} over {len(gold_d)}")
    assert round(hits_d / len(gold_d), 3) == 0.730, "the published doc rate"
    assert round(joined_d / len(rows), 3) == 0.667, "0.667 is 54 over all 81"

    # The two counts the item's blocking fact rests on: the queries whose gold is empty
    # carry a bool score, never a null, which is why the subset cannot come out of
    # `scoring` and why McNemar keeps them.
    assert len(rows) - len(gold_e) == 15, "15 queries carry no entity gold"
    assert len(rows) - len(gold_d) == 7, "7 queries carry no doc gold"
    assert all(isinstance(r["entity_hit"], bool) for r in rows if not r["gold_entities"])
    assert joined_e == hits_e and joined_d == hits_d, (
        "a query with no gold can still score a hit, so the joined numerator is not "
        "the gold subset's numerator by construction — the two rates differ only in "
        "the population under them")

    committed = subprocess.run(
        ["git", "-C", str(Path.home() / "obsidian"), "diff", "--quiet", "--",
         "backlog/data/nightly-20261002-20261002-060315.json"],
        capture_output=True)
    assert committed.returncode == 0, (
        "the witness on disk differs from the witness in the vault's git, so the bytes "
        "this checked are not the bytes anyone else can re-check")


# ===========================================================================
# #2621 — one exact McNemar per entity leg
#
# The four legs below are graded off `records[].scoring.entity_legs`, the
# per-entity attribution #1548 added and this tool never read. Until now the only
# entity-side difference test was on `entity_hit`, which is the union over
# seed+fact+graph_expanded_fact+graph_neighbor and is carried by the seed leg on
# 42 of the 43 nightly hits, so it holds still while a graph leg empties. These
# tests pin the leg that cannot.
# ===========================================================================

#: 6 queries, every one of which is an entity hit on BOTH nights — the fixture is
#: deliberately built so `entity_hit` has b=0 c=0, because the pair this change
#: exists for (nightly-20261011 -> nightly-20261012) is exactly that.
LEG_IDS = tuple(f"q{i}" for i in range(1, 7))


def _legged_night(label: str, day: int, neighbours: tuple[str, ...],
                  *, expanded: tuple[str, ...] = ("q1", "q2"),
                  facts: tuple[str, ...] = LEG_IDS,
                  emit_attribution: bool = True) -> dict:
    """A baseline document carrying `scoring.entity_legs` in the shape
    `eval/run_eval.py` writes it.

    Every query is carried by its own seed and by the fact leg, and `neighbours` is
    the set of queries the graph-neighbour leg carried that night. Key names are the
    real ones for the same reason `_night` keeps them: a fixture that invented a key
    would pass against a mock and find nothing in `~/lloyd-data/eval/baselines/`.
    """
    records = []
    for q in LEG_IDS:
        legs: dict[str, list[str]] = {"seed": ["seed"]}
        if q in facts:
            legs.setdefault("fact", []).append("fact")
        if q in expanded:
            legs.setdefault("graph_expanded_fact", []).append("graph_expanded_fact")
        if q in neighbours:
            legs.setdefault("graph_neighbor", []).append("graph_neighbor")
        scoring = {"entity_hit": True, "doc_hit": True, "entity_recall": 1.0,
                   "doc_recall": 1.0, "ndcg10": 0.5, "rr_doc": 0.5,
                   "first_doc_rank": 1, "fact_entity_recall": 0.5,
                   "entity_hit_retrieval_carried": q in facts}
        if emit_attribution:
            # One entry per matched gold entity, keyed by the `_norm`'d label, exactly
            # as `_score` writes it. One entity per query is enough: the tool's reader
            # ORs over the values, and the shape it must not be able to assume is more
            # than one.
            scoring["entity_legs"] = {
                f"gold-{q}": {"legs": sorted({leg for legs_ in legs.values()
                                              for leg in legs_}),
                              "retrieval_satisfied": q in facts}}
        records.append({"id": q, "query": f"query {q}", "expected":
                        {"entities": [f"gold-{q}"], "docs": ["memory/x.md"]},
                        "scoring": scoring})
    return {"label": label, "ran_at": f"2026-01-{day:02d}T13:00:00+00:00",
            "records": records,
            "summary": {"overall": {"n_queries": len(records)}},
            "corpus": dict(CORPUS_A)}


def _legged_window(tmp_path: Path, prev_neighbours, cur_neighbours,
                   prev_attribution: bool = True) -> Path:
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    nights = [("nightly-2026-01-10", 10, prev_neighbours, prev_attribution),
              ("nightly-2026-01-11", 11, cur_neighbours, True)]
    for label, day, nbrs, emit in nights:
        doc = _legged_night(label, day, nbrs, emit_attribution=emit)
        (d / f"{label}.json").write_text(json.dumps(doc), encoding="utf-8")
    return d


def test_a_moved_graph_leg_prints_a_non_zero_delta_beside_entity_hit_zero(tmp_path,
                                                                          capsys):
    """#2621 clause 3, and the item's acceptance check in one assert.

    Five of six queries carry a graph-neighbour gold on the first night and four on
    the second, while `entity_hit` is a hit on all six both nights. The page must
    print `entity_hit  delta +0.000` AND a non-zero delta on
    `entity_hit_rate_graph_neighbor_carried`, on the same pair. This is the shape of
    nightly-20261011 -> nightly-20261012 (graph carriers 5 -> 4, entity_hit b=0 c=0),
    which today's tool reports as the entity side not having moved.
    """
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"))
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    ent = next(ln for ln in out.splitlines()
               if ln.strip().startswith("entity_hit delta"))
    assert "delta +0.000" in ent, ent
    assert "discordant b=0 c=0" in ent, ent
    nbr = next(ln for ln in out.splitlines()
               if "entity_hit_rate_graph_neighbor_carried" in ln)
    assert "delta +0.000" not in nbr, nbr
    # 5/6 -> 4/6 = 0.833 -> 0.667.
    assert "delta -0.167" in nbr, nbr
    assert "rates 0.833 -> 0.667" in nbr, nbr
    assert "discordant b=1 c=0" in nbr, nbr
    assert "exact McNemar" in nbr, nbr


def test_a_leg_that_did_not_move_still_prints_zero(tmp_path, capsys):
    """The other half of the same page: a leg whose carrier set is unchanged reads
    `delta +0.000`, so the non-zero line above is a finding and not noise from a
    printer that never says the word zero.

    The seed, fact and expanded legs are constant across this pair; only the
    neighbour leg moves.
    """
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"))
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    for metric in ("entity_hit_rate_seed_carried", "entity_hit_rate_fact_carried",
                   "entity_hit_rate_graph_expanded_fact_carried"):
        line = next(ln for ln in out.splitlines() if metric in ln)
        assert "delta +0.000" in line, (metric, line)


def test_each_entity_leg_is_difference_tested_by_the_same_exact_mcnemar(tmp_path):
    """#2621 clause 3's method half: each per-leg rate goes through
    `mcmemar_exact` and returns the same field set `entity_hit`'s leg entry does.

    The pair is the 5 -> 4 fixture, so the neighbour leg is b=1 c=0 and
    `p == mcmemar_exact(1, 0) == 1.0` exactly — one query flipping one leg can never
    clear any alpha, which is the property the tool's own header states. A leg that
    reported a delta without a p could not be called noise, and the fleet's whole
    claim to withhold is built on that p being there.
    """
    from scripts.eval_trend_stats import ENTITY_LEGS
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"))
    prev, cur = load_window(d)
    t = audit_transition(prev, cur, 1000, 12345)
    assert t.auditable
    # Not a subset check: the per-leg entry has EXACTLY `entity_hit`'s fields, so a
    # consumer that reads one reads the other correctly and nothing had to be renamed
    # or invented to get here.
    for label, _key in ENTITY_LEGS:
        leg = t.legs[label]
        assert set(leg) == set(t.legs["entity_hit"]), (
            label, sorted(set(t.legs["entity_hit"]) ^ set(leg)))
        assert leg["exact"] is True, (
            f"{label}: an entity leg must be the exact test, not the bootstrap arm")
        assert leg["rate_n"] == 6, label
    nbr = t.legs["entity_hit_rate_graph_neighbor_carried"]
    assert (nbr["b"], nbr["c"]) == (1, 0), nbr
    # The same function `entity_hit` goes through, on one discordant pair: the exact
    # answer at b+c = 1 is 1.0, which is why one flipped carrier never clears alpha.
    assert nbr["p"] == mcmemar_exact([1], [0])["p"] == 1.0, nbr
    assert nbr["significant"] is False
    assert nbr["prev_rate"] == pytest.approx(5 / 6) and \
        nbr["cur_rate"] == pytest.approx(4 / 6), nbr
    # Positive control: on the leg that did move, the union leg did not.
    assert t.legs["entity_hit"]["b"] == 0 and t.legs["entity_hit"]["c"] == 0
    assert t.legs["entity_hit"]["significant"] is False


def test_a_leg_losing_half_its_carriers_rejects_the_null(tmp_path, capsys):
    """The new leg has to be able to FAIL, or it is decoration.

    Six of eight carrier queries drop the neighbour leg between nights while every
    query stays an entity hit: b=6 c=0, p = 0.03125, below alpha — the same six-
    one-sided-flips figure the synthetic tests up top pin for `entity_hit`. So the
    instrument can and does reject a graph-only regression that `entity_hit` reports
    as nothing having happened.
    """
    ids8 = tuple(f"q{i}" for i in range(1, 9))
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    for label, day, nbrs in (("nightly-2026-01-10", 10, ids8),
                             ("nightly-2026-01-11", 11, ids8[:2])):
        night = _legged_night8(label, day, nbrs)
        (d / f"{label}.json").write_text(json.dumps(night), encoding="utf-8")
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    ent = next(ln for ln in out.splitlines()
               if ln.strip().startswith("entity_hit delta"))
    assert "delta +0.000" in ent and "b=0 c=0" in ent, ent
    nbr = next(ln for ln in out.splitlines()
               if "entity_hit_rate_graph_neighbor_carried" in ln)
    assert "discordant b=6 c=0" in nbr, nbr
    assert "p=0.031" in nbr and "rejects H0" in nbr, nbr


def _legged_night8(label: str, day: int, neighbours) -> dict:
    """`_legged_night` over eight queries, for the six-flip rejection fixture."""
    global LEG_IDS
    saved = LEG_IDS
    LEG_IDS = tuple(f"q{i}" for i in range(1, 9))
    try:
        return _legged_night(label, day, neighbours)
    finally:
        LEG_IDS = saved


# ===========================================================================
# #2621 clause 4 — a baseline that never had the attribution says UNMEASURED
# ===========================================================================

def test_a_baseline_predating_the_attribution_is_unmeasured_never_zero(tmp_path,
                                                                       capsys):
    """#2621 clause 4: the previous night's artifact carries no `entity_legs` at all,
    so each per-entity-leg rate is reported UNMEASURED and the page never prints
    `delta +0.000` for a leg it could not read.

    The pair is otherwise identical, so a tool that averaged the missing bits as
    zeros would print `delta -0.833` and read as a catastrophic graph collapse. The
    shape is already in production: artifacts before #1548 landed, and the automod
    baseline arm, carry no attribution — which is why the three states (attributed
    hit / attributed miss / never attributed) are distinguished at the reader rather
    than collapsed to 0/1.
    """
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"), prev_attribution=False)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines()
             if "_carried" in ln and " delta " in ln]
    assert len(lines) == 4, out
    for line in lines:
        assert "UNMEASURED" in line, line
        assert "delta +0.000" not in line, line
        assert "p=" not in line, line
    # The scored legs are unaffected: they read `scoring` keys that predate the
    # attribution, so an old artifact still trends on them.
    ent = next(ln for ln in out.splitlines()
               if ln.strip().startswith("entity_hit delta"))
    assert "delta +0.000" in ent and "UNMEASURED" not in ent, ent


def test_an_unmeasured_leg_is_counted_as_unmeasured_not_as_a_non_rejection(tmp_path,
                                                                          capsys):
    """The fleet summary keeps the new legs on their own line and subtracts the
    unreadable ones from the denominator instead of counting them as non-rejections.

    Over one pair whose previous night has no attribution: 4 legs, 4 unmeasured, 0
    readable. Had they been averaged as zeros the line would read `of 4 ... 0`,
    indistinguishable from four legs that were measured and held.
    """
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"), prev_attribution=False)
    assert main(["--baselines", str(d), "--reps", "200", "--no-claims"]) == 0
    out = capsys.readouterr().out
    tally = next(ln for ln in out.splitlines() if "entity-leg carrier legs" in ln)
    assert "of 0 readable, 4 unmeasured" in tally, tally


def test_a_claim_about_an_unmeasured_leg_cannot_be_scored(tmp_path, capsys):
    """#2621 clause 4's other side: a verdict naming a leg the pair cannot read is
    `cannot evaluate`, not UNSUPPORTED.

    Scoring a claim UNSUPPORTED because nothing was recorded is a false green of the
    same family as a +0.000 delta — #1220's whole design is that an absence has its
    own label, because a reader cannot tell "the metric exists and did not fall" from
    "the metric does not exist" without help.
    """
    d = _legged_window(tmp_path, ("q1", "q2", "q3", "q4", "q5"),
                       ("q1", "q2", "q3", "q4"), prev_attribution=False)
    argv = ["--baselines", str(d), "--reps", "200", "--claim",
            "entity_hit_rate_graph_neighbor_carried:declined:"
            "nightly-2026-01-10:nightly-2026-01-11"]
    assert main(argv) == 0
    out = capsys.readouterr().out
    leg = next(ln for ln in out.splitlines()
               if "graph_neighbor_carried" in ln and " -> " in ln
               and "UNMEASURED" in ln)
    assert "cannot evaluate" in leg, leg
    assert "UNMEASURED" in leg, leg
    assert "delta" not in leg and "p=" not in leg, (
        f"a leg that could not be read was graded as if it had been: {leg}")
    # The overall verdict is still UNSUPPORTED, and that is correct rather than
    # generous: an unverifiable claim does not become a verdict. What clause 4 asks
    # for is that the UNVERIFIABILITY be named — `cannot evaluate`, the same label an
    # unjoinable pair gets — and not arrive disguised as a measured non-decline.
    assert "CLAIM VERDICT: UNSUPPORTED" in out, out


def test_the_writer_s_own_artifact_is_what_the_reader_is_measured_on(tmp_path):
    """The process boundary this change actually crosses: `eval/run_eval.py` writes the
    baseline in the nightly eval's process, and this file reads it in a different one
    (and later the skill reads it in a third). A fixture hand-typed in this file proves
    the reader; it cannot prove the two agree.

    So the artifact here is produced by the writer's own scorer
    (`eval/run_eval.py::_score`, the same function `main()` calls before it writes a
    record), serialized to JSON and re-read through `load_window` — the byte round trip
    production takes. Two queries on the same retrieval output: one whose gold is
    carried by the graph neighbour, one by the fact leg alone. The reader must see the
    neighbour leg carried on exactly one of them, and the writer's published per-leg
    rate for that leg must be the same 1/2 the reader's carrier bits compute.

    Had the two sides disagreed about the key name (`graph_neighbors_used` vs
    `graph_neighbors`), about the entity key inside it (`entity` vs `name`), or about
    whether an empty attribution means 0 or "unmeasured", this test fails and every
    hand-typed fixture above still passes.
    """
    sys.path.insert(0, str(ROOT / "eval"))
    import run_eval as writer  # noqa: PLC0415 — the other process's module, on purpose

    result = {"facts": [{"entity": "Lloyd", "text": "t"}],
              "graph_expanded_facts": [],
              "graph_neighbors_used": [{"entity": "Inner Voice", "weight": 1.0}],
              "documents": [{"path": "memory/x.md"}]}
    specs = [
        {"id": "q-nbr", "query": "what is the inner voice", "category": "entity",
         "expect_entities": ["Inner Voice"], "expect_docs": ["memory/x.md"]},
        {"id": "q-fact", "query": "what is lloyd", "category": "entity",
         "expect_entities": ["Lloyd"], "expect_docs": ["memory/x.md"]},
        {"id": "q-miss", "query": "what is qmd", "category": "entity",
         "expect_entities": ["Qmd"], "expect_docs": ["memory/x.md"]},
    ]
    records = []
    for spec in specs:
        scoring = writer._score(spec, result, seeds=["lloyd"])
        records.append({"id": spec["id"], "query": spec["query"],
                        "category": spec["category"], "error": None,
                        "latency_ms": 10.0, "seeds_extracted": ["lloyd"],
                        "result_summary": {}, "expected":
                        {"entities": spec["expect_entities"],
                         "docs": spec["expect_docs"]},
                        "scoring": scoring})
    overall = writer.summarize(records)["overall"]
    d = tmp_path / "baselines"
    d.mkdir(parents=True, exist_ok=True)
    for name, night_records in (("nightly-2026-01-10.json", records),
                                ("nightly-2026-01-11.json", records)):
        (d / name).write_text(json.dumps(
            {"label": name[:-5], "ran_at": f"2026-01-{10 if '10' in name else 11}"
             "T13:00:00+00:00",
             "records": json.loads(json.dumps(night_records)),
             "summary": {"overall": json.loads(json.dumps(overall))},
             "corpus": dict(CORPUS_A)}), encoding="utf-8")

    prev, cur = load_window(d)
    t = audit_transition(prev, cur, 200, 7)
    nbr = t.legs["entity_hit_rate_graph_neighbor_carried"]
    fact = t.legs["entity_hit_rate_fact_carried"]
    assert not nbr.get("unmeasured"), nbr
    # The reader found the writer's attribution at all — and the writer's own published
    # rate is the same proportion the reader's bits compute over the same 3 queries.
    assert nbr["rate_n"] == 3 and (nbr["b"], nbr["c"]) == (0, 0), nbr
    assert nbr["cur_rate"] == pytest.approx(
        overall["entity_hit_rate_graph_neighbor_carried"], abs=1e-3), (
        f"reader {nbr['cur_rate']} vs writer "
        f"{overall['entity_hit_rate_graph_neighbor_carried']}")
    assert fact["cur_rate"] == pytest.approx(
        overall["entity_hit_rate_fact_carried"], abs=1e-3)
    assert nbr["cur_rate"] == pytest.approx(1 / 3) and \
        fact["cur_rate"] == pytest.approx(1 / 3), (nbr, fact)
    # Positive control: the two legs are NOT reading one number. `Qmd` matched nothing,
    # so its query is attributed `{}` — a MISS the reader must count as 0 and not skip.
    assert prev.scores["q-miss"]["entity_legs"] == {}, prev.scores["q-miss"]
    assert t.legs["entity_hit"]["cur_rate"] == pytest.approx(2 / 3), t.legs["entity_hit"]


# ── #4192: the skill folder is read from HEAD, including its siblings ─────────
#
# #4190 spills sections of `SKILL.md` into sibling `.md` files beside it, so the two
# commit-reading `skill_text` fixtures in this file and in
# `tests/test_eval_label_agreement.py` have to see those siblings or the spilled keywords
# read as deleted prose. The widening must not cost them the property they were written
# for: they grade the vault's COMMITTED state, because a spill drafted in the working tree
# and reverted must not leave the contract looking landed. The nodes below build a
# throwaway vault and point `skill_text_from_head` at it — never the live vault, which has
# one file and so cannot show either property.


def _tmp_vault(tmp_path: Path, files: dict[str, str], commit: bool = True) -> Path:
    """A git repo holding `skills/retrieval-eval/<name>` for each entry, committed or not."""
    folder = tmp_path / "skills" / "retrieval-eval"
    folder.mkdir(parents=True)
    for name, body in files.items():
        (folder / name).write_text(body, encoding="utf-8")
    if not commit:
        return tmp_path
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args],
                       capture_output=True, text=True, timeout=60, check=True)
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "skill")
    return tmp_path


def test_a_committed_sibling_joins_skill_text_and_an_uncommitted_one_does_not(tmp_path):
    """Clause 4: siblings widen the text, but only committed ones.

    Both halves are one node because the failure mode is one instrument reading two
    different states: `step3-detail.md` is committed and its prose must arrive;
    `reverted-draft.md` exists only in the working tree and its prose must not. A reader
    built from `iterdir()` would pass the first and fail the second.
    """
    vault = _tmp_vault(tmp_path, {
        "SKILL.md": "# retrieval-eval\n\n## Step 3: Test each night-over-night move\n"
                    "Spilled out; the pointer stayed.\n",
        "step3-detail.md": "## Step 3: Test each night-over-night move\n"
                           "committed-sibling-prose is what moved here.\n"})
    main, union, error = git_skill_folder(vault, SKILL_DIR_RELPATH)
    assert error is None, error
    assert "committed-sibling-prose" not in main, (
        "the throwaway `SKILL.md` already carried the sibling's prose, so the asserts "
        "below would grade nothing")
    assert "committed-sibling-prose" in union, (
        "a committed sibling did not reach the text: the spill's keywords would read as "
        "deleted prose")

    (vault / "skills" / "retrieval-eval" / "reverted-draft.md").write_text(
        "uncommitted-sibling-prose was drafted and reverted.\n", encoding="utf-8")
    assert "uncommitted-sibling-prose" not in git_skill_folder(vault, SKILL_DIR_RELPATH)[1], (
        "the reader fell through to the working tree, so a reverted spill still reads "
        "as landed")


def test_an_unreadable_head_fails_the_fixture_rather_than_skipping(tmp_path):
    """Clause 4's other arm: a folder that cannot be read from HEAD is a failure, not a pass.

    `pytest.fail` raises `Failed`, which is neither a skip nor an error, so the node has to
    name the exception type it expects — a `pytest.skip` here would silently turn #608's
    fifth clause into the green nobody could look at.
    """
    vault = _tmp_vault(tmp_path, {"SKILL.md": "# retrieval-eval\n"}, commit=False)
    with pytest.raises(pytest.fail.Exception):
        skill_text_from_head(vault)
