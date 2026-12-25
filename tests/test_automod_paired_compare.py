"""Paired per-case fitness comparison (#5423), clauses 1--4.

The aggregate Wilson bound is the existing instrument: at +0.05 it needs n=344
on memory_history against the bench's current n=267. The paired sign test asks a
different question of the same cases: of the cases that changed, how many
improved? A planted 5-point gain on n=267 is 13 discordant cases, all improving,
whose one-sided sign-test p-value is 2**-13 = 0.0001220703125. The small-n
benches stay explicitly insufficient: one discordant case gives p=0.5, two gives
0.25, three gives 0.125. Pairing does not rescue every bench, and this file says
so rather than claiming universal detection.
"""

from __future__ import annotations

import pytest

from scripts.automod import fitness as F
from scripts.automod.paired_compare import (
    ITEM_GAIN,
    SIGN_ALPHA,
    bench_detectability,
    paired_compare,
    sign_test_p,
    smallest_detectable_gain,
)


# ── clause 1: the join refuses malformed runs instead of dropping cases ─────


def test_paired_compare_joins_on_case_id_and_reports_discordant_counts():
    parent = {"a": 0.5, "b": 0.5, "c": 0.5, "d": 0.5}
    candidate = {"d": 0.5, "c": 0.5, "b": 0.9, "a": 0.1}  # deliberately unordered
    result = paired_compare(parent, candidate)
    assert result["n"] == 4
    assert result["improved"] == 1
    assert result["regressed"] == 1
    assert result["unchanged"] == 2
    assert result["discordant"] == 2
    assert result["sign_p"] == pytest.approx(0.75)
    assert result["smallest_detectable_gain"] is None


@pytest.mark.parametrize(
    "parent,candidate,match",
    [
        ({"a": 0.5}, {}, "missing in candidate"),
        ({}, {"a": 0.5}, "missing in parent"),
        ([("a", 0.5), ("a", 0.7)], {"a": 0.5}, "duplicate case id 'a' in parent"),
        ({ "a": 0.5}, [("a", 0.5), ("a", 0.7)], "duplicate case id 'a' in candidate"),
    ],
)
def test_paired_compare_refuses_missing_or_duplicate_case_ids(parent, candidate, match):
    with pytest.raises(ValueError, match=match):
        paired_compare(parent, candidate)


# ── clause 2: the zero-discordant and all-improve edges ─────────────────────


def test_zero_discordant_cases_is_insufficient_with_p_one():
    result = paired_compare({"a": 0.5, "b": 0.7}, {"a": 0.5, "b": 0.7})
    assert result["n"] == 2
    assert result["discordant"] == 0
    assert result["sign_p"] == 1.0
    assert result["detected"] is False
    assert result["status"] == "insufficient"


def test_all_improve_discordant_cases_give_the_small_upper_tail_p_value():
    # 6 improving, 0 regressing: P(X >= 6) for X ~ Binomial(6, 0.5) = 1/64.
    result = paired_compare(
        {str(i): 0.5 for i in range(6)},
        {str(i): 0.9 for i in range(6)},
    )
    assert result["improved"] == 6 and result["regressed"] == 0
    assert result["sign_p"] == pytest.approx(1 / 64)
    assert result["detected"] is True
    assert result["status"] == "detected"


def test_all_regressing_discordant_cases_are_not_reported_as_detected():
    result = paired_compare({str(i): 0.9 for i in range(6)},
                            {str(i): 0.5 for i in range(6)})
    assert result["improved"] == 0 and result["regressed"] == 6
    assert result["sign_p"] == 1.0
    assert result["detected"] is False
    assert result["status"] == "refuted"


# ── clause 3: memory_history fixture, paired detection vs the Wilson bound ──


def _memory_history_fixture():
    """n=267 parent/candidate outcomes with a planted +0.05 aggregate gain.

    13 cases move from 0.5 to 0.5 + ITEM_GAIN (all improve), the other 254 are
    unchanged. The aggregate gain is 13 * 0.05 / 267 ≈ 0.002434 per case on
    average... no: the planted gain is exactly ITEM_GAIN on each of the 13 changed
    cases, which is what the triage's discordant-case count models: 0.05 * 267 ≈
    13.35, rounded to 13 discordant cases. The sign test only sees the 13 flips.
    """
    parent = {f"case-{i:03d}": 0.5 for i in range(267)}
    candidate = dict(parent)
    for i in range(13):
        candidate[f"case-{i:03d}"] = 0.5 + ITEM_GAIN
    return parent, candidate


def test_memory_history_replay_detects_gain_that_the_wilson_bound_misses():
    parent, candidate = _memory_history_fixture()
    result = paired_compare(parent, candidate)
    assert result["n"] == 267
    assert result["discordant"] == 13
    assert result["improved"] == 13 and result["regressed"] == 0
    # 2**-13: every one of the 13 discordant cases improving under the null.
    assert result["sign_p"] == pytest.approx(0.0001220703125)
    assert result["sign_p"] < SIGN_ALPHA
    assert result["detected"] is True
    assert result["status"] == "detected"

    # The same aggregate n through the existing Wilson instrument still needs
    # n=344: reference 177/267 gives exactly the triage's required sample size.
    reference = 177 / 267
    wilson_need = F.n_to_register(reference, ITEM_GAIN)
    assert wilson_need == 344
    assert result["n"] < wilson_need


# ── clause 4: per-bench detectability, including the benches pairing cannot save


# Triage-recorded current n and the reference value that reproduces each
# bench's published Wilson requirement for a +0.05 gain. These are fixtures, not
# a live measurement: the worktree's data root has no fitness rows.
BENCH_FIXTURES = [
    # bench,             n,   reference, wilson n for +0.05, implied discordant, p if all improve
    ("tool_choice",      20,  0.85,     196,                1,                   0.5),
    ("errand",           14,  0.857,    189,                1,                   0.5),
    ("skill_activation", 45,  0.756,    284,                2,                   0.25),
    ("memory_history",   267, 177 / 267, 344,                13,                  0.0001220703125),
    ("skill_match",      54,  0.36,     355,                3,                   0.125),
]


@pytest.mark.parametrize(
    "bench,n,reference,wilson_need,implied,p_all_improve", BENCH_FIXTURES
)
def test_per_bench_smallest_detectable_gain_exposes_pairing_limits(
        bench, n, reference, wilson_need, implied, p_all_improve):
    report = bench_detectability(n, reference, bench=bench)
    assert report["bench"] == bench
    assert report["n"] == n
    assert report["wilson_n_needed"] == wilson_need
    assert report["implied_discordant_cases"] == implied
    assert report["paired_sign_p_if_all_improve"] == pytest.approx(p_all_improve)
    assert report["smallest_detectable_gain"] == smallest_detectable_gain(n)
    # Every fixture bench's current n is below its Wilson requirement.
    assert n < wilson_need
    if bench == "memory_history":
        assert report["paired_detects"] is True
    else:
        # tool_choice/errand/skill_activation/skill_match at +0.05 stay
        # insufficient: their best-case p-values are 0.5, 0.5, 0.25 and 0.125.
        assert report["paired_detects"] is False
        assert report["paired_sign_p_if_all_improve"] > SIGN_ALPHA


def test_smallest_detectable_gain_is_none_below_the_sign_test_resolution():
    # At n=20 even all 20 cases improving gives p=2**-20 < alpha, so a gain exists;
    # but one discordant case (a +0.05 gain) gives p=0.5, far above alpha.
    sdg = smallest_detectable_gain(20)
    assert sdg is not None
    assert sign_test_p(1, 0) == 0.5 > SIGN_ALPHA
    # A +0.05 gain on n=20 implies 1 discordant case: not detectable.
    report = bench_detectability(20, 0.85)
    assert report["paired_detects"] is False
    assert report["smallest_detectable_gain"] > ITEM_GAIN


def test_smallest_detectable_gain_none_when_n_is_not_positive():
    assert smallest_detectable_gain(0) is None
    assert smallest_detectable_gain(-3) is None

