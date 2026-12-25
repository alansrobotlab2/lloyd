"""Paired per-case comparison for fitness benches (#5423).

The aggregate Wilson bound cannot register an item-sized gain at the bench sizes
the manifest runs (fitness.n_to_register: +0.05 needs n=196 on tool_choice,
189 on errand, 284 on skill_activation, 344 on memory_history, 355 on skill_match,
against current n of 20/14/45/267/54). A paired comparison joins parent and
candidate outcomes by stable case id and asks a sharper question: of the cases
that changed, how many improved? A one-sided sign test on the discordant cases
does that without assuming normality.

This module is PURE: no IO, no clock, no git. It does not enable
`automod.landing.measured_close` (config.yaml ships it `off`; that switch is a
fenced key this round cannot change) and it does not touch the ruling logic in
scripts/automod/measured_close.py. It exposes the mechanism and its limits so a
later round can wire persistent per-case rows into the nightly pool and
measured close.

Sensitivity caveat (triage 2026-12-24): pairing does NOT make a five-point gain
detectable on every bench. A +0.05 gain is one discordant case on tool_choice
(n=20) and errand (n=14), two on skill_activation (n=45), three on skill_match
(n=54), and thirteen on memory_history (n=267). Even with every discordant case
improving, the one-sided sign-test p-values are 0.5, 0.5, 0.25 and 0.125
respectively — only memory_history (13 discordant cases, p≈0.000122) clears a
conventional alpha. The function therefore returns an explicit
`insufficient` result when there are too few discordant cases, and reports the
smallest detectable gain so a reader can see the limit before trusting a p-value.
"""

from __future__ import annotations

import math
from typing import Mapping

#: Conventional alpha for the one-sided sign test. A result at or below this
#: is "detected"; above it the comparison reports `insufficient` rather than
#: claiming a gain it cannot support.
SIGN_ALPHA = 0.05

#: The gain the Wilson bound needs to register (the item's motivating size).
ITEM_GAIN = 0.05


def sign_test_p(improved: int, regressed: int) -> float:
    """One-sided sign-test p-value for improvements exceeding regressions.

    Under the null each discordant case is equally likely to improve or regress.
    The upper tail P(X >= improved) for X ~ Binomial(improved + regressed, 0.5)
    is the probability of seeing at least this many improvements. Zero
    discordant cases returns 1.0: there is no evidence to evaluate.
    """
    if improved < 0 or regressed < 0:
        raise ValueError("sign_test_p: discordant counts must be non-negative")
    n = improved + regressed
    if n == 0:
        return 1.0
    if improved == 0:
        return 1.0
    # P(X >= improved), not P(X <= improved): all-improving discordant cases
    # must produce a small p-value, while all-regressing cases produce 1.0.
    return sum(math.comb(n, k) for k in range(improved, n + 1)) / 2 ** n


def smallest_detectable_gain(n: int, *, alpha: float = SIGN_ALPHA) -> float | None:
    """The smallest per-case outcome gain (in outcome units, 0..1) the paired
    sign test can detect at `n` paired cases and `alpha`, assuming every
    discordant case improves. Returns None when even a perfect improvement of
    every case cannot reach `alpha` (too few cases to say anything).

    A +0.05 gain at n=267 needs about 13 improving discordant cases
    (0.05 * 267 ≈ 13.35), which gives p≈0.000122 — detectable. At n=20 a +0.05
    gain is one discordant case, p=0.5 — not detectable at any alpha below 0.5.
    """
    if n <= 0:
        return None
    # Find the smallest k (improving discordant cases) with sign_test_p(k, 0) <= alpha.
    # Then the smallest gain is k / n (each discordant case flips the outcome by
    # one case's worth; a gain of g over n cases is about g*n discordant cases).
    for k in range(1, n + 1):
        if sign_test_p(k, 0) <= alpha:
            return round(k / n, 6)
    return None


def _case_outcomes(rows, label: str) -> dict[str, float]:
    """Normalize one run's case outcomes without silently dropping ids.

    Accepts a mapping (case id -> outcome) or an iterable of (case id, outcome)
    pairs. Duplicate ids are refused: converting pairs to a dict would otherwise
    keep only the last value and turn a malformed run into a different test.
    """
    if isinstance(rows, Mapping):
        items = list(rows.items())
    else:
        try:
            items = list(rows)
        except TypeError as exc:
            raise TypeError(f"paired_compare: {label} must be a mapping or pairs") from exc
    out: dict[str, float] = {}
    for item in items:
        try:
            case_id, value = item
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"paired_compare: {label} entries must be (case id, outcome) pairs") from exc
        case_id = str(case_id)
        if case_id in out:
            raise ValueError(f"paired_compare: duplicate case id {case_id!r} in {label}")
        out[case_id] = float(value)
    return out


def paired_compare(parent: Mapping[str, float] | list[tuple[str, float]],
                   candidate: Mapping[str, float] | list[tuple[str, float]],
                   *,
                   alpha: float = SIGN_ALPHA) -> dict:
    """Join parent and candidate per-case outcomes on stable case id and compare
    them with a one-sided sign test.

    `parent` and `candidate` map case id -> outcome (a float in [0, 1], or any
    numeric where a higher value is better), or an iterable of (case id, outcome)
    pairs. Both must name exactly the same case ids: a missing id in either run,
    or a duplicate id in a pair sequence, is refused rather than silently dropped
    — a paired test over a subset is a different test.

    Returns a dict with:
      n               — number of paired cases
      improved        — discordant cases where candidate > parent
      regressed       — discordant cases where candidate < parent
      unchanged       — cases where candidate == parent
      discordant      — improved + regressed
      sign_p          — one-sided sign-test p-value (1.0 when discordant == 0)
      smallest_detectable_gain — smallest gain detectable at this n and alpha,
                         or None when even all-improve cannot reach alpha
      detected        — True when sign_p <= alpha AND improved > regressed
      status          — "detected", "insufficient" (too few discordant cases
                        or the result is underpowered), or "refuted"
                        (regressions dominate and the result is not detected)

    Pure: no IO, no clock, no git.
    """
    parent = _case_outcomes(parent, "parent")
    candidate = _case_outcomes(candidate, "candidate")
    p_ids = set(parent)
    c_ids = set(candidate)
    if p_ids != c_ids:
        missing_in_candidate = sorted(p_ids - c_ids)
        missing_in_parent = sorted(c_ids - p_ids)
        raise ValueError(
            f"paired_compare: case-id sets differ; "
            f"missing in candidate: {missing_in_candidate[:5]}{'...' if len(missing_in_candidate) > 5 else ''}, "
            f"missing in parent: {missing_in_parent[:5]}{'...' if len(missing_in_parent) > 5 else ''}")
    ids = sorted(p_ids)
    n = len(ids)
    improved = 0
    regressed = 0
    unchanged = 0
    for cid in ids:
        p_val = float(parent[cid])
        c_val = float(candidate[cid])
        if c_val > p_val:
            improved += 1
        elif c_val < p_val:
            regressed += 1
        else:
            unchanged += 1
    discordant = improved + regressed
    p = sign_test_p(improved, regressed)
    sdg = smallest_detectable_gain(n, alpha=alpha)
    detected = p <= alpha and improved > regressed
    if discordant == 0:
        status = "insufficient"
        why = "no discordant cases: parent and candidate agree on every case"
    elif detected:
        status = "detected"
        why = f"{improved} improving vs {regressed} regressing discordant cases, p={p:.6g}"
    elif improved > regressed:
        status = "insufficient"
        why = (f"improvements dominate but p={p:.6g} > alpha={alpha}; "
               f"the comparison is underpowered at n={n}")
    elif improved == regressed and discordant > 0:
        status = "insufficient"
        why = f"equal improving and regressing discordant cases (p={p:.6g})"
    else:
        status = "refuted"
        why = f"{regressed} regressing vs {improved} improving discordant cases, p={p:.6g}"
    return {
        "n": n,
        "improved": improved,
        "regressed": regressed,
        "unchanged": unchanged,
        "discordant": discordant,
        "sign_p": p,
        "alpha": alpha,
        "smallest_detectable_gain": sdg,
        "detected": detected,
        "status": status,
        "why": why,
    }


def bench_detectability(n: int, reference_value: float,
                        *, bench: str | None = None,
                        gain: float = ITEM_GAIN, alpha: float = SIGN_ALPHA) -> dict:
    """Per-bench detectability at a given paired n and reference value.

    Returns the Wilson n a `gain` would need to register (the aggregate bound)
    alongside the paired smallest detectable gain and the discordant cases a
    `gain` implies. A reader can see, for each bench, whether pairing rescues a
    gain the Wilson bound misses — and when it does not.

    Pure.
    """
    from scripts.automod import fitness as F
    wilson_need = F.n_to_register(reference_value, gain)
    # A gain of `gain` over n cases implies about gain*n discordant cases if all
    # improve. Use the nearest whole case: the triage's +0.05 fixtures are 1 case
    # at n=20 and n=14, 2 at n=45, 13 at n=267 and 3 at n=54. A sub-case gain is
    # not observable on an integer case count and is reported as undetectable.
    implied_discordant = gain * n
    k = max(1, round(implied_discordant))
    paired_p = sign_test_p(k, 0) if implied_discordant >= 0.5 else 1.0
    sdg = smallest_detectable_gain(n, alpha=alpha)
    return {
        "bench": bench,
        "n": n,
        "reference_value": reference_value,
        "gain": gain,
        "wilson_n_needed": wilson_need,
        "implied_discordant_cases": k if implied_discordant >= 0.5 else 0,
        "ideal_discordant_cases": round(implied_discordant, 3),
        "paired_sign_p_if_all_improve": paired_p,
        "smallest_detectable_gain": sdg,
        "paired_detects": paired_p <= alpha and k >= 1 and implied_discordant >= 0.5,
        "wilson_detects_at_this_n": (wilson_need is not None and n >= wilson_need),
    }
