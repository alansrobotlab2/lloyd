"""Behavioural-regression detection for a landed self-modification.

The measured fact this is built on: five consecutive `eval/run_eval.py` runs
against an unchanged vault produced identical values for every quality metric
(stdev 0.0000). The eval contributes no noise. What *does* move is the vault
underneath it, which is why the comparison is a paired same-data A/B rather
than a check against a number recorded at the last promotion.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import time
import tokenize
from pathlib import Path

import pytest

from workers.sources import automod_regression as R


# The artifact's provenance, computed from the SAME query file `check_promotion`
# hashes at runtime, so every fixture below that means "a floor measured against
# these questions" is fresh, and one that writes a different value is exactly the
# stale case `test_a_stale_floor_reports_without_asking_for_a_rollback` pins.
# Without this the field is simply absent, `check_promotion` calls that artifact
# stale, and #1352 made staleness decision-bearing — a fixture that silently
# lands on the no-verdict path would stop testing what its name says.
FINGERPRINT = R.queries_fingerprint()

ZERO_NOISE = {"metrics": {k: {"stdev": 0.0} for k in R.ARMED_METRICS},
              "queries_fingerprint": FINGERPRINT}


def base(**over):
    d = {k: 0.6 for k in R.ARMED_METRICS}
    d["errors"] = 0
    d.update(over)
    return d


# ---------------------------------------------------------------------------
# evaluate — pure
# ---------------------------------------------------------------------------

def test_identical_runs_are_not_a_regression():
    regressed, reasons, _ = R.evaluate(base(), base(), ZERO_NOISE)
    assert not regressed and reasons == []


def test_a_drop_beyond_tolerance_regresses():
    regressed, reasons, _ = R.evaluate(base(entity_hit_rate=0.45), base(), ZERO_NOISE)
    assert regressed
    assert "entity_hit_rate" in reasons[0]


def test_an_improvement_is_never_a_regression():
    regressed, _, _ = R.evaluate(base(entity_hit_rate=0.95), base(), ZERO_NOISE)
    assert not regressed


def test_float_wobble_within_the_floor_is_tolerated():
    """MIN_SIGMA exists only to absorb representation noise, not vault drift."""
    tiny = 0.6 - (R.MIN_SIGMA * R.SIGMA_MULTIPLIER / 2)
    regressed, _, _ = R.evaluate(base(entity_hit_rate=tiny), base(), ZERO_NOISE)
    assert not regressed


def test_every_armed_metric_can_fire():
    for metric in R.ARMED_METRICS:
        regressed, reasons, _ = R.evaluate(base(**{metric: 0.1}), base(), ZERO_NOISE)
        assert regressed, f"{metric} did not fire"
        assert metric in reasons[0]


def test_report_only_metrics_never_fire():
    """latency moves 562ms run to run; it must not be able to revert code."""
    cur = base(); cur["latency_ms_avg"] = 9999.0
    was = base(); was["latency_ms_avg"] = 100.0
    regressed, reasons, detail = R.evaluate(cur, was, ZERO_NOISE)
    assert not regressed, reasons
    assert detail["latency_ms_avg"]["armed"] is False


def test_the_skill_arm_metric_is_not_in_the_compared_set():
    """#4399 clause 4: `skill_hit_at_1` may not join `ARMED_METRICS`.

    The arm has no baseline history and no measured noise floor of its own — its corpus
    is `eval/skill_match_queries.yaml`, not the retrieval gold set `ZERO_NOISE`'s
    fingerprint describes. An armed metric graded against a σ measured on a different
    question set is #1352's unjustified floor — and #4399's step 6 two-night watch is
    discharged anyway (four nightly points, 2026-11-26..29), which changes nothing here:
    discharging a watch is not a reason to arm a metric. The gate compares
    `ARMED_METRICS` and nothing else, so staying out of that tuple is the whole of what
    keeps an untrended arm from moving a promotion verdict.
    """
    assert "skill_hit_at_1" not in R.ARMED_METRICS
    assert not [m for m in R.ARMED_METRICS if "skill" in m], R.ARMED_METRICS


def test_a_skill_arm_collapse_cannot_move_a_promotion_verdict():
    """The same claim behaviourally: hit@1 0.722 -> 0.000 with every armed metric flat.

    Shaped like `test_report_only_metrics_never_fire` — one metric collapsed, the rest
    identical — because the tuple membership above is worth only what the verdict is:
    `regressed` is the rollback request, so the question is whether this number can put
    a word into `reasons`. It cannot.
    """
    cur = base(); cur["skill_hit_at_1"] = 0.0
    was = base(); was["skill_hit_at_1"] = 0.722
    regressed, reasons, detail = R.evaluate(cur, was, ZERO_NOISE)
    assert not regressed, reasons
    assert reasons == []
    assert "skill_hit_at_1" not in detail, sorted(detail)


def test_the_absent_streak_is_not_a_compared_metric_either():
    """#4715 clause 5: `skill_arm_absent_streak` may not join `ARMED_METRICS`.

    The streak the arm line gains counts NIGHTS, not turns, and it exists only to route a
    standing absence to a human. Arming it would put a promotion verdict one stale label away
    from a re-label nobody has done yet — the opposite of what #4399's report-only ruling is
    for, and the same mistake `test_the_skill_arm_metric_is_not_in_the_compared_set` keeps the
    rate from making. Pinned three ways: membership of `ARMED_METRICS`, a behavioural collapse
    of the key alone through `R.evaluate`, and the absence of the name from the gate module
    that reads that tuple.

    Where both sides are, so this node is checkable from this file alone: `ARMED_METRICS` is
    the tuple opened at `workers/sources/automod_regression.py:128` and closed on the next
    line — seven names, ending `doc_recall_avg` — read by `evaluate` at its
    `for key in ARMED_METRICS:`; the producer is `attach_skill_arm` in `eval/run_eval.py`,
    which writes the key into `summary.overall`. To run only this: `pytest
    tests/test_automod_regression.py -k absent_streak_is_not_a_compared_metric` — no GPU, and
    no artifact read.
    """
    assert "skill_arm_absent_streak" not in R.ARMED_METRICS
    cur = base(); cur["skill_arm_absent_streak"] = 7
    was = base(); was["skill_arm_absent_streak"] = 0
    regressed, reasons, detail = R.evaluate(cur, was, ZERO_NOISE)
    assert not regressed, reasons
    assert reasons == []
    assert "skill_arm_absent_streak" not in detail, sorted(detail)
    gate = (Path(__file__).resolve().parent.parent
            / "workers" / "sources" / "automod_regression.py").read_text(encoding="utf-8")
    assert "skill_arm_absent_streak" not in gate
    # And the producer does publish it, so the two halves are pinned together rather than
    # both quietly agreeing on a key neither side writes.
    harness = (Path(__file__).resolve().parent.parent
               / "eval" / "run_eval.py").read_text(encoding="utf-8")
    assert "skill_arm_absent_streak" in harness


def test_the_regression_source_never_names_the_skill_arm_metric():
    """Byte-level: no new code path in the gate may read the arm.

    `evaluate` and the two comparison-table builders all read `ARMED_METRICS`, so the
    name appearing anywhere in this module would mean a fifth site invented its own
    metric list. The count assertion is here so that if those sites ever move or go,
    this node fails instead of quietly asserting about a name no longer referenced.
    """
    src = (Path(__file__).resolve().parent.parent
           / "workers" / "sources" / "automod_regression.py").read_text(encoding="utf-8")
    assert "skill_hit_at_1" not in src
    assert src.count("ARMED_METRICS") >= 4, (
        "the armed-metric sites moved; re-read this module before trusting the claim "
        "above that ARMED_METRICS is the only thing the gate compares")


# ---------------------------------------------------------------------------
# the absolute latency budget (#1129)
# ---------------------------------------------------------------------------
#
# `test_report_only_metrics_never_fire` above is deliberately UNCHANGED by this
# change, including its default `context` (a 9,999 ms run was inside the
# 14,000 ms paired-check ceiling, a no-verdict comparison; since #1247 it reads
# over budget and still does not regress, the same property). It is the property
# the report-only exemption existed to protect, and the acceptance keeps it green
# as written rather than editing it to fit. The two new halves — a verdict that
# fires past the ceiling, and one that still cannot reach the rollback channel —
# are pinned by the tests below instead of by rewriting that one.

# What each context has recorded. `nightly` is `eval/run_eval.py` at production
# defaults against the live daemon (`matches_production_defaults: true`), read
# off `eval/baselines/*.json` on 2026-09-18 — artifacts the 2026-09-22 data wipe
# has since deleted, so they are cited from the ledger and architecture/automod.md
# §8.1a, not from disk. `paired_check` is this module's own two-arm run against
# the frozen snapshot, and its figures are the current era's, published
# 2026-12-14T15:42Z by `scripts/maintenance/published_maxima_probe.py`, which
# runs the re-check command in `automod_regression.py` verbatim:
# `regression_check` rows since c6e79b45's first check, 2026-09-22T04:08:33Z,
# pin naming `agent-qmd-daemon.conf`, read from `promotions.jsonl` AND every
# `promotions-archive-*.jsonl.gz` rotated beside it — n=2,114 rows, 4,228 arm
# readings, none of them over the bound, at the read that stamped
# 2026-12-14T15:42Z. `n` is a count of rows at that instant and it grows by one on
# every check, so it is quoted beside its stamp and never as a property of the
# ledger: 256 of those rows were in the live file and 1,858 in the three archives
# (2026-09 / -10 / -11), so the live ledger alone was 12 % of the population at
# that read and reading only it is the mistake #3037 was
# about. That era is the population the ceiling was set from on 2026-09-24 (#1247)
# and is re-checked against since (#2145). The bound is fixed; these constants are
# its evidence, not its formula.
#
# RETIRED, dated, not deleted — two publications, each kept because each is
# evidence, not because either was wrong when taken:
#
#  * the 2026-10-20T02:29Z publication — 1,035 rows, 2,070 arm readings, maxima
#    905.3 ms fresh (ledger 2026-10-19T15:30:09Z, commit 4a68589b) and 401.3 ms
#    graded (2026-10-17T07:54:49Z, commit bf52e97c) — was superseded by the read
#    below five days and 169 rows later. It sat 21.97 % under the fresh arm's
#    ledger maximum and 16.02 % under the graded arm's, and nothing in this suite
#    could see it: `test_no_recorded_run_reads_over_budget` only asks whether
#    1,600.0 clears the published figure. The recorder is what closes that gap.
#  * the 2026-10-25T12:11Z publication (#3304, the read that closed the gap above)
#    — 1,204 rows, 2,408 arm readings, maxima 1,160.2 ms fresh (ledger
#    2026-10-20T21:37:13Z, commit 64914c67a) and 477.9 ms graded
#    (2026-10-21T22:13:46Z, commit d2847a349) — was superseded 50 days and 910
#    rows later by the read above. Unlike its predecessor this drift was SEEN: the
#    recorder raised it as a red row on 26 of 39 daily rows recorded up to
#    2026-12-14T14:38Z, the first red from
#    2026-11-19T01:58:49+00:00 on a 0.8 ms gap and the last on
#    391.5 ms, every one of them beside an `over_bound_count` of 0 and a journal
#    row that still appended, so the job reported `success` and only stderr said
#    otherwise. What #5208 settles is what that red row OBLIGES: re-publish the
#    pair beside new stamps, never move the bound. The two nodes named below are
#    what keep each retirement readable here.
POST_WIDENING_MS = {
    # The step #504 bought: 708 ms nightly before it, 4,230-4,379 ms after, and
    # nobody graded it because nothing read the field.
    R.CONTEXT_NIGHTLY: 4378.8,        # nightly-20260917-20260917-060324.json
    # The graded (current, replayed) arm's highest reading in the published set.
    R.CONTEXT_PAIRED_CHECK: 786.8,    # ledger 2026-11-29T00:11:56Z, commit 646fd7de8
}
# The highest reading each context has published, and the two contexts are NOT
# one date: the nightly pair is still the `eval/baselines/*.json` read of
# 2026-09-18 (artifacts the wipe deleted, so their re-derivation is a human's and
# is explicitly out of #3304's scope), and the paired pair is the era-D ledger
# maxima `scripts/maintenance/published_maxima_probe.py` printed on
# 2026-12-14T15:42Z. Each figure is named by its own stamp below — its own, not
# the set's: 21 era-D ledger rows separate the graded peak at 2026-11-29T00:11:56Z
# from the fresh peak at 2026-11-30T07:36:29Z — 31 h 24 min, not one day — and a set
# stamped with only the newer of the two is half re-stamped,
# which is the shape a hand-copied publication keeps.
# The next current-era record moves the paired figures and nothing else — it never
# moves the bound. They are deliberately NOT called the population's worst-ever,
# because nothing in this suite re-reads the ledger: a constant that claimed to
# BE the maximum would silently stop being one, which is the rot #3037 fixes and
# the reason #2145 kept them as evidence rather than as a derived value. What
# #3304 adds is the thing that can see the figure go stale: the recorder, off the
# suite, whose alarm is the only route from "the ledger moved" to "these
# constants need a ruling".
#
# The nightly one is a 2026-09-04 outlier that predates #504, read off artifacts
# the wipe has since deleted. The paired one is the fresh BASELINE arm — in the
# population because a change that moves djev's input is judged on the fresh
# floor. It is NOT half the ceiling: the ceiling was set at twice the fresh-arm
# worst on 2026-09-24 and has been FIXED since, re-checked against this
# population rather than recomputed from it (the module comment above
# LATENCY_BUDGET_MS says why — 2 x 1,551.7 = 3,103.4 ms would round up to
# 3,200 ms, and that looser bound is declined on this read for the same reason it
# was declined on 2026-10-03 and again on the 2026-10-25 read, when the arithmetic
# was 2 x 1,160.230 = 2,320.5 ms -> 2,400 ms: 0 of the 2,114 rows of this
# publication's read reaches 1,600.
# The arithmetic changed three times; the decision did not, and only a ruling
# changes it. (The two retired publications ran the same arithmetic on
# 2 x 905.256 and 2 x 1,160.230 and reached 1,900 ms and 2,400 ms.)
PUBLISHED_MAXIMA_MS = {
    R.CONTEXT_NIGHTLY: 4408.0,        # nightly-20260904-20260904-060219.json
    R.CONTEXT_PAIRED_CHECK: 1551.7,   # ledger 2026-11-30T07:36:29Z, commit cf06a3163
}
# Excluded from the paired population on purpose: readings before a54ccda
# (2026-09-19T01:22Z) measured a pin that restated qmd's settings, not
# production's retriever. 12,863.4 ms (`automod-check-20260917-024810`) is the
# worst of those and was what the 14,000 ms ceiling cleared until 2026-09-24.
PRE_CORRECTION_PAIRED_MS = 12863.4
# And the 2026-09-20 tail (three healthy cross-encoder runs) is not cleared
# either: 2.5x the corrected-pin median of that era, and the item's clause 1.
CROSS_ENCODER_TAIL_MS = 10735.0


def test_there_are_two_named_budgets_and_every_context_has_one():
    """One ceiling for both runs would be wrong in whichever direction it moved.

    Nightly runs fresh queries against the live daemon; the paired check's graded
    arm is usually djev's replay of the baseline's answers (median 161 ms against
    nightly's 541-766): the same queries at a different absolute cost, so a
    single number either calls every gate run over budget or tolerates any
    nightly step.
    """
    assert set(R.LATENCY_BUDGET_MS) == {R.CONTEXT_NIGHTLY, R.CONTEXT_PAIRED_CHECK}
    assert R.LATENCY_BUDGET_MS[R.CONTEXT_NIGHTLY] != R.LATENCY_BUDGET_MS[R.CONTEXT_PAIRED_CHECK]
    for context in PUBLISHED_MAXIMA_MS:
        assert R.latency_budget(context) > 0, f"{context} has no budget"


def test_no_recorded_run_reads_over_budget():
    """Each ceiling clears the highest reading PUBLISHED for the population it came from.

    The budget cannot fire on that history — it exists to catch the NEXT step of
    the class #504 was. A budget set below the current numbers would either be
    edited the first time it fired or silence the report it is for.

    The graded quantity is `PUBLISHED_MAXIMA_MS`, and it is a dated publication,
    not a property of the ledger: the four figures are what the module's re-check
    command printed on 2026-10-20T02:29Z, the next current-era ledger record
    moves them, and a moved figure says only that this file needs a re-check — it
    never moves the bound, which is fixed. For nightly that is the highest across
    every artifact ever recorded (a 4,408.0 ms night on 2026-09-04 that predates
    #504). For the paired check it is the current era only — the ledger's
    `regression_check` rows since c6e79b45 (2026-09-22T04:08:33Z) on the
    corrected pin, either arm, read from the live ledger AND its rotated
    archives — and the 12,863.4 ms artifact of 2026-09-17 is cited only as
    EXCLUDED: it measured the pin's restated settings, not the retriever, and
    clearing it is what kept this ceiling at 14,000 ms while the check read 161 ms.
    """
    for context, published in PUBLISHED_MAXIMA_MS.items():
        assert R.latency_budget(context) >= published, (
            f"the {context} budget {R.latency_budget(context)} ms is below the "
            f"{published} ms its own baselines already report")
        verdict = R.over_budget({"latency_ms_avg": published}, context)
        assert verdict["over"] is False, f"{context} already reads over budget"
    for context, post in POST_WIDENING_MS.items():
        assert R.latency_budget(context) >= post
        assert not R.over_budget({"latency_ms_avg": post}, context)["over"]


def test_the_paired_constants_are_the_2026_12_14_publication_with_their_stamps():
    """#3037 clause 1, re-stamped by #3304 and by #5208: the paired figures equal
    the era-D ledger maxima as published on 2026-12-14T15:42Z, and each names its row.

    `tests/` reads these constants, never the ledger, so a figure with no stamp is
    a figure nobody can re-check. The fresh arm's 1,551.7 ms is the ledger row at
    2026-11-30T07:36:29Z on commit cf06a3163; the graded arm's 786.8 ms is the row
    at 2026-11-29T00:11:56Z on 646fd7de8 — stored 1,551.661 and 786.77, which are
    the exact values the probe prints as `fresh_max_exact` and `graded_max_exact`, read
    by the module's own archive-inclusive re-check filter run verbatim by
    `scripts/maintenance/published_maxima_probe.py` over n=2,114 era rows (4,228 arm
    readings) at the 2026-12-14T15:42Z read, of which 256 sat in the live ledger and
    1,858 in the three rotated
    archives. The floors are asserted too, because a refreshed figure that came in
    BELOW the row it names would be a transcription error and still keep the suite
    green: 1,551.7 and 786.8 are what that query answered, and the bound they sit
    under stays 1,600.0 — 48.3 ms of headroom, which is the number the next era-D
    record eats and the reason this node's floors are floors and not comfort.

    What this node cannot do is notice the NEXT record — it reads this file, and
    `tests/conftest.py` sends `LLOYD_AUTOMOD_STATE` to a scratch dir, so a
    ledger-reading assertion here is vacuously green inside a gate round. That
    knowing is what #3304's recorder is for; the floors below are a transcription
    check, not a freshness check, and are described as such so nobody reads green
    here as evidence the publication is current.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    graded = src[src.index("POST_WIDENING_MS = {"):src.index("# The highest reading")]
    fresh = src[src.index("PUBLISHED_MAXIMA_MS = {"):]
    for block, figure, stamp, sha in (
            (fresh, "1551.7", "2026-11-30T07:36:29Z", "cf06a3163"),
            (graded, "786.8", "2026-11-29T00:11:56Z", "646fd7de8")):
        line = next((ln for ln in block.splitlines() if f": {figure}," in ln), "")
        assert line, f"the paired {figure} ms figure is no longer a constant"
        assert stamp in line and sha in line, (
            f"the {figure} ms constant lost its ledger stamp ({stamp}, commit {sha}); "
            "an unstamped maximum is the hand-copied number #1247 exists to kill")
    assert PUBLISHED_MAXIMA_MS[R.CONTEXT_PAIRED_CHECK] >= 1551.7
    assert POST_WIDENING_MS[R.CONTEXT_PAIRED_CHECK] >= 786.8
    assert R.LATENCY_BUDGET_MS[R.CONTEXT_PAIRED_CHECK] == 1600.0, (
        "the bound is fixed: refreshing a maximum never lifts it")


def test_the_superseded_publications_are_kept_as_dated_retirements():
    """#3304 clause 4, extended by #5208: both retired sets stay readable, anchored
    to a phrase.

    Neither superseded publication is deleted from this file. The 2026-10-20T02:29Z
    set is the evidence that a pair can sit 21.97 % and 16.02 % under the ledger with
    the whole suite green; the 2026-10-25T12:11Z set is the opposite evidence — it is
    the pair the recorder CAUGHT, red on 26 of 39 daily rows from
    2026-11-19T01:58:49+00:00, first on a 0.8 ms gap and last on 391.5 ms, every one
    of them appending a journal row and reporting `success` while only stderr said
    otherwise. #1247's rule against an un-owned number applies to a retirement as
    much as to a publication. Each needle is a PHRASE, never a bare figure —
    `architecture/automod.md:1827` carries an unrelated −0.482, and this file carries
    a retired `2 x 905.256` — and each is shown to bite the retired sentence it
    belongs to by sitting inside `retirement`, the block that opens
    `# RETIRED, dated, not deleted`.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    head = src[:src.index("POST_WIDENING_MS = {")]
    retirement = head[head.index("# RETIRED, dated, not deleted"):]
    block = " ".join(ln[1:].strip() if ln.lstrip().startswith("#") else ln
                     for ln in retirement.splitlines())
    for phrase in ("1,035 rows", "2,070 arm readings", "905.3 ms", "401.3 ms",
                   "2026-10-20T02:29Z", "21.97 %", "16.02 %",
                   # #5208: the second retirement, with the alarm history that is
                   # the whole reason this pair's staleness is a RULING and not an
                   # oversight — 26 red rows seen, not one missed.
                   "1,204 rows", "2,408 arm readings", "1,160.2 ms", "477.9 ms",
                   "2026-10-25T12:11Z", "26 of 39", "2026-11-19T01:58:49+00:00",
                   "0.8 ms", "391.5 ms"):
        assert phrase in block, (
            f"{phrase!r} is a retired publication's own wording: dropping it drops "
            "the record of how this set went stale, and whether the recorder saw it")
    # And the retired figures must no longer be what the constants SAY. The
    # constants themselves are the two lines, not the prose around them.
    for figure in ("905.3", "401.3", "1160.2", "477.9"):
        constant_lines = [ln for ln in src.splitlines()
                          if ln.lstrip().startswith("R.CONTEXT_PAIRED_CHECK:")]
        assert all(figure not in ln for ln in constant_lines), (
            f"{figure} is back as a constant value; the retired figure belongs in the "
            "retirement note above, where it is dated")
    assert PUBLISHED_MAXIMA_MS[R.CONTEXT_PAIRED_CHECK] == 1551.7
    assert POST_WIDENING_MS[R.CONTEXT_PAIRED_CHECK] == 786.8


def test_the_paired_constants_are_a_dated_publication_not_the_worst_ever():
    """#3037 clause 2: the population-maximum claim is gone from the prose that
    carries the constants, and from the test that reads them.

    The retired wording said the paired figure is what the population HAS PRODUCED,
    which is what made "no recorded run reads over budget" read as a statement of
    fact rather than of one dated read. Nothing in this suite re-reads the ledger, so
    that sentence was true only on the day it was written and silently stopped being
    true at the next record — which is how a superseded figure sat here for weeks
    with the suite green (the 1,600 ms bound clears the current maxima with room, so
    no test can notice: this node is the only thing that can). What replaces it is a
    claim that cannot rot the same way: a dated publication, named to the minute,
    produced by the module's re-check command, which the next ledger record moves and
    which never moves the bound. The constant's own NAME asserted the same property,
    so the name went with the claim — an identifier keeps publishing its property
    after the comment around it has been corrected.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    raw = src[src.index("# What each context has recorded."):
              src.index("PRE_CORRECTION_PAIRED_MS")]
    # Folded the same way `_budget_prose` folds the module's comment: the claim to
    # retire is a sentence, and a sentence here reflows across comment lines, so a
    # check against the raw text would pass on a phrase the wrap merely split.
    block = " ".join(" ".join(ln[1:].strip() if ln.lstrip().startswith("#") else ln
                              for ln in raw.splitlines()).split())
    for retired in ("population has produced", "literally true",
                    "worst each context", "WORST_EVER"):
        assert retired not in block, (
            f"{retired!r} is back: the constant is presented as a property of the "
            "ledger again, and the suite will stay green the next time it is false")
    assert "2026-10-20T02:29Z" in block, "the publication lost its date"
    assert "re-check command" in block, "the publication no longer names its source"
    assert "moves the bound" not in block.replace("never moves the bound", ""), (
        "something here now lets a new record move the bound")
    doc = test_no_recorded_run_reads_over_budget.__doc__ or ""
    for retired in ("population has produced", "literally true"):
        assert retired not in doc, f"the budget test docstring still says {retired!r}"
    assert "dated publication" in doc and "never moves the bound" in doc, (
        "the docstring no longer says what the figure is and what it can never do")


def test_the_paired_ceiling_is_derived_from_the_corrected_pin_not_the_defect():
    """#1247. The 14,000 ms ceiling was calibrated against readings the pin took
    on published qmd's default settings (11-15 s a question), and it stood while
    the corrected check read 4.3 s and then, under djev, 0.16 s — so no
    re-widening short of 90x could report. Clause 1: the ceiling sits strictly
    below 2.5x the corrected-pin median; the excluded artifact reads over it; the
    fresh arm's worst healthy reading does not. Clauses 2-3: the comment above
    the constant states the one rule, its population, and the three era breaks
    that bound it, so the next re-derivation starts from the same sentence.
    """
    budget = R.latency_budget(R.CONTEXT_PAIRED_CHECK)
    assert budget < CROSS_ENCODER_TAIL_MS
    assert R.over_budget({"latency_ms_avg": CROSS_ENCODER_TAIL_MS}, R.CONTEXT_PAIRED_CHECK)["over"]
    assert R.over_budget({"latency_ms_avg": PRE_CORRECTION_PAIRED_MS}, R.CONTEXT_PAIRED_CHECK)["over"]
    assert not R.over_budget({"latency_ms_avg": PUBLISHED_MAXIMA_MS[R.CONTEXT_PAIRED_CHECK]},
                             R.CONTEXT_PAIRED_CHECK)["over"]
    assert budget == 2 * 800.0, "the rule is 2x the era's worst arm reading, rounded up to 100 ms"

    src = Path(R.__file__).read_text(encoding="utf-8")
    rule = src[src.index("# Two contexts, because"):src.index("LATENCY_BUDGET_MS = {")]
    for needle in ("promotions.jsonl", "agent-qmd-daemon.conf", "2026-09-22T04:08:33Z",
                   "a54ccda", "aa6bee8", "c6e79b45", "report-only", "NOT cleared"):
        assert needle in rule, f"the budget comment no longer names {needle!r}"


def _budget_prose() -> tuple[str, str]:
    """The paired_check provenance block, as flattened prose and as raw lines.

    Two shapes because the two things worth pinning have opposite needs: a
    sentence is only contiguous once the line wraps are folded (the comment reflows
    at ~78 columns, so `"2 x 905.256 = 1,810.5"` straddles a newline in the file),
    and a
    command is only runnable with its `# ` prefixes stripped and its continuations
    kept apart.
    """
    src = Path(R.__file__).read_text(encoding="utf-8")
    block = src[src.index("# paired_check —"):src.index("LATENCY_BUDGET_MS = {")]
    lines = [ln[1:].strip() if ln.lstrip().startswith("#") else ln for ln in block.splitlines()]
    return " ".join(" ".join(lines).split()), lines


def test_the_paired_provenance_publishes_the_era_d_recomputation():
    """Clause 1 (#2145), re-stamped by #3037: the comment states the 2026-10-20
    publication, and the figures it replaced are gone from the file.

    This is the defect #2145 exists to close, and #3037 is it happening again one
    stamp later: the comment carried the 2026-09-24 read as though it were current
    and derived the ceiling as twice that read's fresh-arm max, rounded up. Over
    the same filter, read live-ledger-AND-archives, the ledger answered 1,035 rows
    on 2026-10-20T02:29Z — graded arm median 221.0 / max 401.3 ms, fresh arm
    median 611.9 / max 905.3 ms, 0 of the 1,035 over 1,600, last row in the
    population 2026-10-20T02:22:57Z — where the 2026-10-03 read had answered a
    smaller population and two lower maxima, both since superseded. A reader who
    took the old sentence as a live formula would recompute a looser ceiling and
    believe they had
    corrected it, so the superseded read may not survive as the comment's stamp —
    and the derivation chain that priced the bound from a max may not reappear in
    any form (pinned below without re-typing the retired figures, because this
    file's own constants are a provenance surface too).
    """
    src = Path(R.__file__).read_text(encoding="utf-8")
    prose, _ = _budget_prose()
    for needle in ("1,035 rows", "221.0", "401.3", "611.9", "905.3",
                   "2026-10-20T02:29Z", "2026-09-22T04:08:33Z", "c6e79b45",
                   "agent-qmd-daemon.conf", "promotions.jsonl"):
        assert needle in prose, f"the paired_check provenance no longer states {needle!r}"
    assert "0 of the 1,035" in prose, (
        "the comment does not say how many of the population read over the bound, "
        "which is the evidence the fixed bound stands on")

    # #3304: that needle set above is satisfied by the RETIRED paragraph alone, so
    # on its own it cannot tell a refreshed block from one that was never refreshed
    # — which is how the 2026-10-20 figures came to sit here 21.97 % under the
    # ledger's fresh-arm record with the suite green. The LIVE read is therefore
    # needle-set complete in its own right, sliced between this publication's own
    # opening and the retirement paragraph that closes it, so a figure that drifts
    # in the live block fails here rather than quietly matching the retired text.
    live = prose[prose.index("Re-checked 2026-12-14T15:42Z"):
                 prose.index("RETIRED, dated, not deleted")]
    for needle in ("2,114 rows", "4,228 arm readings",
                   "2026-09-22T04:08:33Z to 2026-12-14T15:27:27Z",
                   "256 of the rows in the live ledger",
                   "1,858 across the three monthly archives",
                   "median 269.5", "p95 406.5, max 786.8 ms", "786.77",
                   "2026-11-29T00:11:56Z", "commit 646fd7de8",
                   "median 645.4", "p95 765.4, max 1,551.7 ms", "1,551.661",
                   "2026-11-30T07:36:29Z", "commit cf06a3163",
                   "P95 is nearest-rank", "published_maxima_probe",
                   "0 of the 2,114 rows reads over 1,600 ms"):
        assert needle in live, (
            f"the live provenance block no longer states {needle!r} beside the "
            "2026-12-14T15:42Z stamp — this is the block the published constants "
            "are read out of by eye, so a figure drifting here is the #3037 rot "
            "with a fresh date on it")
    for superseded in ("1,160.2", "477.9 ", "1,204", "2,408", "620.1", "227.7",
                      "64914c67a", "d2847a349", "2026-10-25T11:34:04Z",
                      "2026-10-20T21:37:13Z", "2026-10-21T22:13:46Z"):
        assert superseded not in live, (
            f"{superseded!r} is back in the LIVE provenance block: it is the "
            "2026-10-25T12:11Z publication's figure, and its place now is the dated "
            "retirement below, where a reader can tell it from the current read")
    assert "2026-12-14T15:42Z" in prose, (
        "the provenance block lost the stamp of the publication it publishes, so a "
        "reader cannot tell current maxima from the read before them")

    # The re-check command the comment publishes must survive as a command: it is
    # the only thing a later reader has, and a `# ` prefix folded into the string
    # or a broken line join silently returns nothing while looking complete. The
    # block is a shell line continued with `\` inside comment lines, so the same
    # join the shell does has to be the join here.
    lines = src.splitlines()
    start = next(i for i, ln in enumerate(lines) if '-c "import json' in ln)
    pieces = []
    for ln in lines[start:]:
        body = ln[1:].strip() if ln.lstrip().startswith("#") else ln
        cont = body.endswith("\\")
        pieces.append(body[:-1] if cont else body)
        if not cont:
            break
    code = " ".join(pieces).split(' -c "', 1)[1].rstrip().rstrip('"')
    assert code, "the published re-check command is gone from the comment"
    # What the command ASKS for, rather than what it prints: the population filter
    # is the part that rots, and a live ledger read here would make the suite
    # depend on traffic that has not happened yet.
    assert "regression_check" in code and "agent-qmd-daemon.conf" in code, (
        "the published command no longer selects the era-D population")
    assert "2026-09-22T04:08:33Z" in code, (
        "the published command no longer bounds the population at era D's first check")
    # #3037: the population is no longer one file. The retention sweep rotates
    # `promotions.jsonl` monthly and the era spans two of those cuts, so a
    # live-file-only read answered 506 of the 1,035 era rows when this was measured
    # and looks exactly as complete as a full one. Naming the live ledger is no
    # longer sufficient; naming the archives is not either unless the command
    # actually decompresses them, which is the only way `read_text()` on a `.gz`
    # returns anything other than bytes no `json.loads` survives.
    assert "promotions.jsonl" in code, (
        "the published command no longer reads the live ledger")
    assert "promotions-archive-*.jsonl.gz" in code and ".glob(" in code, (
        "the published command reads only the live ledger again: the retention "
        "sweep rotates it monthly, so it would silently answer for about half the "
        "era it cites and still print a plausible n")
    assert "gzip" in code and "read_bytes" in code, (
        "the command names the archives but cannot open them: a .gz read with "
        "read_text() yields nothing that parses")
    compile(code, "<published-recheck-command>", "exec")

    # The superseded read may not survive as the comment's own stamp. Its DATE is
    # named below — a stamp carries no price, so naming it costs nothing, and it is
    # the thing whose absence the clause is about. The stale ARITHMETIC, by
    # contrast, is pinned structurally: this file's constants are themselves a
    # provenance surface, so a retired ms figure belongs in one file at a time
    # (`test_automod_doc_claims.py` is where the doc's retired figures are named),
    # and re-typing one here to assert it is gone would double the rot surface.
    assert "2026-09-24T13:46Z" not in src, (
        "the paired_check comment is stamped with the superseded read again")
    assert "-> 1,600 ms" not in prose, (
        "the comment has grown back a max-derived `… -> 1,600 ms` chain; the bound "
        "is fixed and says so")
    paired_only = prose[:prose.index("nightly —")]
    # #3304 clause 6 restates the DECLINED recomputation on the current read (2 x
    # 1,160.230 = 2,320.5 -> 2,400 ms, refused on 2026-10-03's own grounds) while the
    # retired price stays quoted, so a reader sees the same rule run against the
    # superseded publication. Both are declined arithmetic: neither sets nor moves the
    # bound. Each is stripped only as a WHOLE quoted price — stripping the bare prefix
    # `2 x 905.256` the way this rail used to would let a third derivation through by
    # hiding behind a partial match, and the point of the assert is to catch a third.
    declined = ("2 x 1,551.661 = 3,103.3 -> 3,200 ms",
                "2 x 1,160.230 = 2,320.5 -> 2,400 ms", "2 x 905.256 = 1,810.5")
    for price in declined:
        assert price in paired_only, (
            f"the comment no longer quotes the declined recomputation {price!r}, so "
            "the bound looks arbitrary rather than a decision that was taken and "
            "re-declined on a newer read")
        paired_only = paired_only.replace(price, "")
    assert "2 x " not in paired_only, (
        "a third max-derivation has appeared in the paired_check provenance; the two "
        "quoted declined prices are the record, and nothing else is priced from a max "
        "here")


def test_the_paired_ceiling_is_a_fixed_bound_not_a_max_derived_number():
    """Clause 2 (#2145): 1,600 ms is re-checked against the ledger, not recomputed.

    The rule the ceiling was SET by — twice the worst arm reading, rounded up — run
    over the 1,035 era-D rows the 2026-10-20T02:29Z publication read answers 2 x
    905.256 = 1,810.5 -> 1,900 ms. Stating that number and declining it in the same
    comment is the whole point: a constant re-derived from the running max can only
    grow, so every new record quietly widens the tolerance the check exists to hold,
    and the looser bound reports nothing new (the ~4,250 ms cross-encoder step this
    ceiling is for reads over either figure, and 0 of the 1,035 rows reaches 1,600).
    """
    prose, _ = _budget_prose()
    assert "1,900" in prose, (
        "the comment does not name the number the rule WOULD produce today, which "
        "is the number a reader would otherwise 'correct' the ceiling up to")
    assert "1,810.5" in prose, "the 2 x 905.256 arithmetic behind 1,900 is missing"
    assert "not recomputed" in prose.lower() or "NOT recomputed" in prose, (
        "the comment does not say plainly that the bound is not recomputed from "
        "the max")
    assert "re-checked" in prose.lower(), (
        "the comment does not say the bound is re-checked against the ledger")
    assert "4,250" in prose, (
        "the comment does not name the step the ceiling catches, which is why the "
        "looser bound was declined")
    assert "can only grow" in prose, (
        "the comment does not name the monotonic-growth defect this closes")
    # The declined alternative must stay declined in the constant, not just in
    # prose: 1,700 is what recomputation gives, so the shipped value being 1,600
    # IS the decision.
    assert R.LATENCY_BUDGET_MS[R.CONTEXT_PAIRED_CHECK] == 1600.0, (
        "the paired_check bound moved: it is re-decided by a ruling, never lifted "
        "to clear a new max")
    assert R.LATENCY_BUDGET_MS[R.CONTEXT_NIGHTLY] == 4800.0, (
        "the nightly bound is not this round's to move either")


def test_the_2026_09_20_tail_is_ruled_not_left_to_a_human():
    """Clause 3 (#2145), extended by #3037: the hedge is gone, the ruling is in its
    place, and the cause is unattributed WITH a negative control.

    #1247's owed entry 2 ruled the three 2026-09-20 rows (03:23:02Z 28812b97,
    05:00:17Z bc13c5cc, 05:36:01Z 202a00db) an unattributed HOST-LEVEL latency
    stall of the excluded cross-encoder era — not a retrieval degradation. Its
    evidence, all five of it: both arms slow together (before-arm 8,053.5 / 6,798.7
    / 11,973.5 ms against that era's ~4,300 ms before-median), ranking quality
    identical to those eras' medians (ndcg10 0.592 / 0.582, doc_hit_rate 1.00 on
    both arms), no recurrence in the 2,114 current-era rows, the journal still
    covering that day, and the one host-level candidate it offers measured against
    and not fitting. "a human's call" was still standing when the tail had already
    been called, so the module read as open on a question the board closed.

    The fifth piece replaces a claim that was simply untrue: the comment said the
    raw logs that could pin a cause had rotated away, and `journalctl` answers back
    to 2026-08-24T14:04:45Z, which covers 2026-09-19 and 2026-09-20. What that day
    does hold is APEI/GHES corrected PCIe errors — 45 non-empty calendar half-hour
    buckets at median 60 and nearest-rank p90 102 — and the three tail instants
    read 70 / 76 / 97 in their calendar buckets and 75 / 85 / 108 in the +/-15 min
    window centred on each, inside that distribution (the day's 1,410 comparable
    centred windows run median 58 / p90 102 / max 150). So the honest wording is
    unattributed with a control, not unknowable, and the needles below name the
    readings so a reader can re-run them.
    """
    src = Path(R.__file__).read_text(encoding="utf-8")
    assert "a human's call" not in src, (
        "the tail hedge is back: the ruling is 2026-10-03, #1247 owed entry 2")
    prose, _ = _budget_prose()
    for needle in ("16,256", "11,868", "11,561", "HOST-LEVEL", "cross-encoder era",
                   "NOT a retrieval degradation", "BOTH arms", "2,114 current-era"):
        assert needle in prose, f"the tail ruling no longer states {needle!r}"
    # The negative control as readings, not as a mood: the journal's reach, the
    # record class, the three tail readings, the day's control distribution, and
    # the grep that answers 0 here (`journalctl -k`) so a false zero is never read
    # as an absence — the trap #3037's triage caught.
    for needle in ("did NOT rotate away", "2026-08-24T14:04:45Z", "APEI",
                   "event severity: corrected", "median 60", "nearest-rank p90 102",
                   "70 / 76 / 97", "75 / 85 / 108", "1,410", "max 150",
                   "WITH a negative control", "journalctl -k", "false zero"):
        assert needle in prose, (
            f"the tail's negative control no longer states {needle!r}, and without "
            "it the paragraph is an assertion that the logs were unread")
    assert "have rotated away" not in prose, (
        "the comment claims again that the journal lost 2026-09-20, which it never "
        "did — the records are still there and were read")
    assert "28812b97" in prose and "bc13c5cc" in prose and "202a00db" in prose, (
        "the tail ruling no longer names the three runs it rules on, so a reader "
        "cannot re-check it against the ledger")
    # The ruling is an ATTRIBUTION of kind, not a cause: it must not be rewritten
    # into something the evidence does not support.
    assert "unattributed" in prose.lower(), (
        "the tail is recorded as attributed; the ruling is that its cause is "
        "unknown but its class is not a retrieval degradation")


def test_the_nightly_default_tolerates_a_paired_check_sized_run():
    """The two contexts are two questions, not one threshold with two names.

    3,000 ms is over what the pinned check's graded arm has read since djev
    ranks the recall (max 752 ms on either arm) and inside the nightly ceiling,
    which still clears the pre-wipe 4,408 ms night — so the context, not the
    number, is what makes the verdict meaningful. Until 2026-09-24 the two were
    ordered the other way (6,000 ms over nightly, inside paired); the straddle
    inverted when the paired ceiling was re-derived on the corrected pin (#1247).
    """
    over_paired = R.over_budget({"latency_ms_avg": 3000.0}, R.CONTEXT_PAIRED_CHECK)
    inside_nightly = R.over_budget({"latency_ms_avg": 3000.0}, R.CONTEXT_NIGHTLY)
    assert over_paired["over"] is True
    assert inside_nightly["over"] is False


def test_the_budget_comment_prices_itself_on_fresh_queries():
    """The 165 ms figure that justified #504's 6x step was a cached repeat.

    `agent_mcp/vault.py`'s own docstring warns that "the daemon caches query
    embeddings, so a sequential A/B measures arm order, not arm" — and the
    number that priced the widening came from exactly that. The ceiling may only
    be justified by a fresh-query measurement, and the comment has to name both
    the command and the cold-vs-warm spread it is set against, or the next
    widening re-derives a fake number again.
    """
    src = Path(R.__file__).read_text(encoding="utf-8")
    header = src[src.index("# ── the latency budget"):src.index("LATENCY_BUDGET_MS = {")]
    assert "_qmd_daemon_search" in header, "the budget names no measurement command"
    assert "3,672-4,027" in header and "119-183" in header, (
        "the budget must name the fresh-vs-cached spread it is set from "
        "(3,672-4,027 ms fresh vs 119-183 ms cached at pool 240)")
    assert "FRESH" in header and "CACHED" in header, (
        "a price in this comment that does not name its sample kind is exactly "
        "the defect that priced the widening at 55 ms")
    # Whole module, not the header slice: the sentence this retires ("the one
    # thing that still moves, by ~1.7s between a cold and warm embedding cache")
    # lived ABOVE `ARMED_METRICS`, outside the budget block, so a header-scoped
    # check would pass with the retired justification still in the file. This is
    # where that retirement is pinned — `architecture/automod.md` never contained
    # the string (`git log -S'1.7s' -- architecture/automod.md` is empty).
    assert "1.7s" not in src and "1.7 s" not in src, (
        "the asserted cold/warm band is wrong by more than 2x (measured 3.9 s "
        "cold-to-warm today); the file may not carry a band that no test can grade")
    # The two ceilings must be justifiable from the numbers above them: the
    # nightly one sits over the worst nightly artifact, and the comment says which.
    assert "worst ever" in src[src.index("LATENCY_BUDGET_MS = {"):], (
        "the budget constants no longer name the recorded run each clears")


def test_an_unknown_context_is_no_verdict_not_a_pass():
    """A ceiling nobody priced must not be able to certify a run healthy."""
    assert R.latency_budget("made_up_context") == 0.0
    assert R.over_budget({"latency_ms_avg": 999_999.0}, "made_up_context") is None


def test_a_missing_average_is_no_verdict_not_a_pass():
    verdict = R.over_budget({}, R.CONTEXT_NIGHTLY)
    assert verdict is None, "no latency measured is not latency inside budget"


def test_over_budget_never_enters_the_rollback_channel():
    """The property the report-only exemption existed to protect (#1129).

    The ceiling makes a 6x step REPORTABLE; it must not make it revertable. A
    comparison that is over budget in both contexts at once, with every armed
    metric untouched, yields the verdict and no `regressed`, no reason, and no
    new armed metric — the seven quality metrics stay the only armed ones.
    """
    cur = base(latency_ms_avg=99_000.0)
    for context in (R.CONTEXT_NIGHTLY, R.CONTEXT_PAIRED_CHECK):
        regressed, reasons, detail = R.evaluate(cur, base(), ZERO_NOISE, context)
        assert regressed is False, reasons
        assert reasons == []
        assert detail["latency_ms_avg"]["budget"]["context"] == context
        assert detail["latency_ms_avg"]["budget"]["over"] is True
    assert set(R.ARMED_METRICS) == {
        "entity_hit_rate", "entity_recall_avg", "fact_entity_recall_avg",
        "ndcg10", "mrr_doc", "doc_hit_rate", "doc_recall_avg"}, (
        "arming latency is the one thing this change must not do")


def test_an_in_budget_comparison_emits_no_verdict_at_all():
    """Inside the ceiling there is a reading and no verdict — it is not a gauge.

    `detail["latency_ms_avg"]["budget"]` still carries the ceiling the run was
    read against, because a reader has to be able to tell "measured, inside" from
    "never measured" — the same distinction this module already draws for a
    missing noise file. What must be absent is `latency_over_budget`.
    """
    cur = base(latency_ms_avg=R.latency_budget(R.CONTEXT_PAIRED_CHECK) - 1)
    _, _, detail = R.evaluate(cur, base(), ZERO_NOISE, R.CONTEXT_PAIRED_CHECK)
    assert R.OVER_BUDGET_FIELD not in detail["latency_ms_avg"], (
        "an in-budget comparison emitted an over-budget verdict")
    assert detail["latency_ms_avg"]["budget"]["over"] is False
    inside = R.over_budget({"latency_ms_avg": 100.0}, R.CONTEXT_NIGHTLY)
    assert inside["over"] is False and inside["budget_ms"] == R.latency_budget(R.CONTEXT_NIGHTLY)


def test_an_over_budget_comparison_emits_the_named_verdict():
    """The other half of the pair above: past the ceiling the verdict is there."""
    cur = base(latency_ms_avg=R.latency_budget(R.CONTEXT_NIGHTLY) + 1)
    regressed, reasons, detail = R.evaluate(cur, base(), ZERO_NOISE, R.CONTEXT_NIGHTLY)
    verdict = detail["latency_ms_avg"][R.OVER_BUDGET_FIELD]
    assert verdict["over"] is True and verdict["context"] == R.CONTEXT_NIGHTLY
    assert regressed is False and reasons == []


def test_new_eval_errors_regress():
    regressed, reasons, _ = R.evaluate(base(errors=3), base(errors=0), ZERO_NOISE)
    assert regressed and "errors" in reasons[0]


def test_pre_existing_errors_do_not_regress():
    regressed, _, _ = R.evaluate(base(errors=3), base(errors=2), ZERO_NOISE)
    assert not regressed


def test_a_measured_sigma_widens_the_tolerance():
    noisy = {"metrics": {"entity_hit_rate": {"stdev": 0.05}}}
    # 0.10 drop is inside 3σ=0.15 for a metric measured as noisy...
    regressed, _, _ = R.evaluate(base(entity_hit_rate=0.50), base(), noisy)
    assert not regressed
    # ...but fires against the zero-variance floor.
    regressed, _, _ = R.evaluate(base(entity_hit_rate=0.50), base(), ZERO_NOISE)
    assert regressed


def test_missing_metrics_are_skipped_not_assumed_good():
    regressed, reasons, detail = R.evaluate({"errors": 0}, {"errors": 0}, ZERO_NOISE)
    assert not regressed
    assert all(not d.get("armed") for d in detail.values())


# ---------------------------------------------------------------------------
# execute — the guard rails
# ---------------------------------------------------------------------------

class _FakePin:
    """Stands in for the pinned corpus. The real one snapshots 1 GB and starts
    a daemon; these tests are about `execute`'s decisions, not the pin.
    `measure_noise` now probes this pin's corpus before arming (#1749), so the
    three tests that drive it patch a health answer through `_noise_health`."""
    name = "evalpin"
    provenance = {"index": "/fake/evalpin.sqlite", "documents": 11756}
    port = 8182

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def env_for(self, base=None, *, code_root=None):
        return {"LLOYD_CONFIG_OVERLAY": "/fake/overlay.yaml",
                "LLOYD_CODE_ROOT": str(code_root or "/fake/tree")}

    def discard(self):
        pass


@contextlib.contextmanager
def _fake_worktree(commit):
    yield Path("/fake/worktree")


def _pin_ok(monkeypatch):
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _FakePin())
    monkeypatch.setattr(R, "_baseline_worktree", _fake_worktree)


class _Item:
    payload: dict = {}


def _observing(**over):
    import time
    d = {"commit": "b" * 40, "parent": "a" * 40, "state": "observing",
         "landed_ts": time.time(), "changed_paths": ["app/x.py"]}
    d.update(over)
    return d


async def test_nothing_recent_to_check_is_a_noop(monkeypatch):
    import scripts.automod.state as S
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "read_last_settled", lambda: None)
    out = R._execute_blocking()
    assert "skipped" in out


async def test_a_settled_promotion_is_still_checked(monkeypatch, tmp_path):
    """The window is 15 minutes and this job runs hourly at best.

    Keying on `current.json` alone meant the subject was gone before the check
    ever ran — which is why this source has never produced a single run.
    """
    import scripts.automod.state as S
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "read_last_settled", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "absent.json")
    out = R._execute_blocking()
    # Got past subject selection: it failed on the noise floor, not on
    # "nothing to check".
    assert "no measured noise floor" in out["skipped"]


async def test_the_baseline_is_the_parent_not_the_lkg(monkeypatch, tmp_path):
    """After settling, the LKG pointer IS the promoted commit.

    Comparing against it would check out the same code in both arms and be
    structurally incapable of finding anything.
    """
    import scripts.automod.state as S
    seen = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(S, "read_lkg", lambda: {"commit": "b" * 40})   # == promoted
    _pin_ok(monkeypatch)
    monkeypatch.setattr(R, "_baseline_worktree",
                        lambda c: seen.setdefault("baseline", c) and _fake_worktree(c)
                        or _fake_worktree(c))
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: None)
    R._execute_blocking()
    assert seen["baseline"] == "a" * 40, "must compare against the parent"


async def test_one_measurement_per_promotion(monkeypatch, tmp_path):
    """Both arms are full evals plus a worktree; the answer cannot change."""
    import scripts.automod.state as S
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_last_settled", lambda: None)
    monkeypatch.setattr(S, "read_events", lambda **k: [
        {"event": "regression_check", "commit": "b" * 40}])
    out = R._execute_blocking()
    assert "already checked" in out["skipped"]


async def test_an_empty_corpus_arm_cannot_evaluate(monkeypatch, tmp_path):
    """An empty graph is not a low score, it is a measurement that did not happen.

    And it does not look like one: with the graph deleted, mrr_doc, ndcg10 and
    doc_hit_rate come back identical to a real run.
    """
    import scripts.automod.state as S
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    _pin_ok(monkeypatch)
    arms = iter([{"overall": base(), "corpus_ok": True, "corpus": {}},
                 {"overall": base(), "corpus_ok": False, "corpus": {"entities": 0}}])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()
    assert "empty corpus" in out["skipped"]


async def test_a_regression_is_handed_to_the_guardian(monkeypatch, tmp_path):
    """Never rolled back inline: the rollback stops the process doing it."""
    import scripts.automod.state as S
    captured = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(S, "write_eval_last", lambda payload: None)
    monkeypatch.setattr(S, "request_rollback", lambda **kw: captured.update(kw) or kw)
    _pin_ok(monkeypatch)
    bad = {"overall": base(entity_hit_rate=0.1), "corpus_ok": True, "corpus": {}}
    # Three arms: a regression is looked at twice before anyone acts on it.
    arms = iter([{"overall": base(), "corpus_ok": True, "corpus": {}}, bad, dict(bad)])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()
    assert out["regressed"] is True
    assert captured["trigger"] == "regression"
    assert captured["target"] == "a" * 40 and captured["commit"] == "b" * 40
    assert out["fact_side_reasons"], "a fact-layer drop must be reported as such"


async def test_an_over_budget_run_is_recorded_and_never_rolled_back(monkeypatch, tmp_path):
    """The whole point of #1129, across the seam into the state files.

    #504 landed with every rung green while nightly retrieval latency went
    708 ms → 4,230 ms, because the field was written into twenty artifacts and
    read by nothing. So the verdict has to reach the two places a reader actually
    looks — the `regression_check` ledger event and `eval_last.json`, which the
    guardian folds into the LKG record — and must not reach the guardian's
    rollback queue. Both directions are pinned here: the field is present with
    `regressed` False, and `request_rollback` is never called.
    """
    import scripts.automod.state as S
    events: list = []
    eval_last: dict = {}
    rollback: dict = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda ev, **k: events.append(ev))
    monkeypatch.setattr(S, "write_eval_last", lambda payload: eval_last.update(payload))
    monkeypatch.setattr(S, "request_rollback", lambda **kw: rollback.update(kw) or kw)
    _pin_ok(monkeypatch)
    slow = 99_000.0     # 7x the paired-check ceiling; quality untouched
    arms = iter([_arm(20, []), _arm(20, [], latency_ms_avg=slow)])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()

    assert out["regressed"] is False, out
    assert not rollback, "an over-budget latency run must never request a rollback"
    check = next(e for e in events if e.get("event") == "regression_check")
    assert check[R.OVER_BUDGET_FIELD]["over"] is True
    assert check[R.OVER_BUDGET_FIELD]["context"] == R.CONTEXT_PAIRED_CHECK
    assert check["regressed"] is False and check["reasons"] == []
    assert eval_last[R.OVER_BUDGET_FIELD]["over"] is True
    assert eval_last["regressed"] is False


async def test_an_in_budget_run_records_the_reading_and_no_verdict(monkeypatch, tmp_path):
    """`latency_budget` is written for every measurable run; the verdict is not.

    The reading has to be present even when the answer is "fine", so a reader can
    tell an inside-budget run from one where the check never ran; the named
    verdict appears only past the ceiling, so nothing has to learn a new meaning
    for "null" in `latency_over_budget`.
    """
    import scripts.automod.state as S
    events: list = []
    eval_last: dict = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda ev, **k: events.append(ev))
    monkeypatch.setattr(S, "write_eval_last", lambda payload: eval_last.update(payload))
    monkeypatch.setattr(S, "request_rollback", lambda **kw: kw)
    _pin_ok(monkeypatch)
    inside = R.latency_budget(R.CONTEXT_PAIRED_CHECK) - 1.0
    arms = iter([_arm(20, []), _arm(20, [], latency_ms_avg=inside)])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()

    assert out["regressed"] is False
    assert eval_last[R.OVER_BUDGET_FIELD] is None, (
        "an inside-budget run emitted an over-budget verdict")
    assert eval_last["latency_budget"]["over"] is False
    assert eval_last["latency_budget"]["latency_ms_avg"] == inside
    assert eval_last["regressed"] is False


async def test_a_missing_noise_file_means_cannot_evaluate(monkeypatch, tmp_path):
    """Never 'no regression'. `eval/baselines/` is gitignored and can be absent."""
    import scripts.automod.state as S
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "absent.json")
    out = R._execute_blocking()
    assert "no measured noise floor" in out["skipped"]


async def test_a_failed_paired_baseline_does_not_silently_pass(monkeypatch, tmp_path):
    import scripts.automod.state as S
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "read_lkg", lambda: {"commit": "a" * 40})
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    _pin_ok(monkeypatch)
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: None)
    out = R._execute_blocking()
    assert "paired baseline run failed" in out["skipped"]


def test_the_recorded_noise_floor_is_what_the_code_expects():
    """Whatever σ the published artifact carries, it must not produce a floor
    below one question of the denominator that artifact was measured over.

    This guard used to read the other way — assert every stdev under 0.01, so a
    re-measurement that found the eval noisy failed loudly — and that made it
    fight the fix. #1352's remedy for a floor narrower than the metric's own
    quantum is a σ that describes the instrument, published per metric, and a
    measured σ can legitimately come back at 0.01 or more; the floor then widens
    to `k·σ`, which is the whole point. What must stay true, and what broke on
    2026-09-21 with `stdev: 0.0` for all eight metrics, is that the artifact's σ
    plus its denominator yields a floor at least one question wide. Fails loudly
    if a future artifact is published without an `n_queries` it can be read
    against, or with a σ so small it under-floors the metric again.
    """
    if not R.NOISE_PATH.exists():
        # Two-branch instead of a skip (#2637), for the same reason as every
        # other conversion in this round: the `tests` rung's suite-wide ceiling
        # is 40 and this box sits at 39-41, so this node's skip was competing
        # with real work for the same budget. The absent state still has a
        # check that can fail: the floor is derived per metric over an armed
        # list, and a σ-less artifact is only harmless while that list is
        # non-empty — an emptied `ARMED_METRICS` would silently disarm every
        # metric again, which is exactly the 2026-09-21 failure this node
        # exists to catch.
        assert R.ARMED_METRICS, (
            "no noise-floor artifact on this box AND no armed metric: the floor "
            "guards nothing, so this node would be vacuous rather than unevaluated")
        return
    noise = json.loads(R.NOISE_PATH.read_text())
    n = int((noise.get("metrics") or {}).get("n_queries", {}).get("mean") or 0)
    assert n > 0, "the artifact publishes no denominator, so no floor can be checked"
    for metric in R.ARMED_METRICS:
        if metric not in (noise.get("metrics") or {}):
            continue
        floor = R.effective_floor(noise, metric, n)["floor"]
        assert floor >= 1.0 / n, (
            f"{metric}: artifact yields floor {floor:.6f}, narrower than one "
            f"question of its own {n}-question set")


# ---------------------------------------------------------------------------
# a query the daemon did not answer is not a score
# ---------------------------------------------------------------------------

def _record(qid, n_docs, error=None):
    return {"id": qid, "result_summary": {"n_docs": n_docs}, "error": error}


def test_doc_coverage_names_the_unanswered_queries():
    """An errored query is already counted by `errors`; a record from before
    `result_summary` existed reports nothing, so an old baseline cannot refuse."""
    cov = R._doc_coverage([_record("a", 20), _record("b", 0),
                           _record("c", 0, error="boom"), {"id": "legacy"}])
    assert cov["n_records"] == 4
    assert cov["empty_doc_queries"] == ["b"]


def test_a_partial_empty_arm_is_not_a_measurement():
    arm = {"n_records": 20, "empty_doc_queries": ["backlog-363"]}
    assert R.unanswered_doc_queries(arm) == ["backlog-363"]


def test_an_arm_with_every_query_empty_is_a_score():
    """The one shape a change under test can produce: retrieval itself broke."""
    assert R.unanswered_doc_queries({"n_records": 3, "empty_doc_queries": ["a", "b", "c"]}) == []
    assert R.unanswered_doc_queries({"n_records": 3, "empty_doc_queries": []}) == []
    assert R.unanswered_doc_queries({}) == []


def test_load_run_carries_doc_coverage(tmp_path):
    blob = {"summary": {"overall": base()}, "corpus_ok": True,
            "records": [_record("a", 5), _record("b", 0)]}
    (tmp_path / "automod-check-x.json").write_text(json.dumps(blob))
    run = R._load_run(tmp_path, "automod-check")
    assert run["n_records"] == 2 and run["empty_doc_queries"] == ["b"]


def _arm(n_records, empty, **over):
    return {"overall": base(**over), "corpus_ok": True, "corpus": {},
            "n_records": n_records, "empty_doc_queries": empty}


async def test_an_arm_the_daemon_did_not_answer_cannot_evaluate(monkeypatch, tmp_path):
    """2026-09-17 05:34Z: one query of twenty came back with zero documents and
    no error, the eval scored it 0, and a change to a memory-maintenance
    script was reverted for a -0.05 `doc_hit_rate`."""
    import scripts.automod.state as S
    captured = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(S, "request_rollback", lambda **kw: captured.update(kw) or kw)
    _pin_ok(monkeypatch)
    arms = iter([_arm(20, []), _arm(20, ["backlog-363"], doc_hit_rate=0.55)])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()
    assert "did not answer" in out["skipped"] and "backlog-363" in out["skipped"]
    assert not captured, "a non-measurement must never request a rollback"


async def test_a_retriever_that_answers_nothing_is_still_a_regression(monkeypatch, tmp_path):
    import scripts.automod.state as S
    captured = {}
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(S, "write_eval_last", lambda payload: None)
    monkeypatch.setattr(S, "request_rollback", lambda **kw: captured.update(kw) or kw)
    _pin_ok(monkeypatch)
    blind = _arm(3, ["a", "b", "c"], doc_hit_rate=0.0, mrr_doc=0.0)
    arms = iter([_arm(3, []), blind, dict(blind)])      # the second look is blind too
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(arms))
    out = R._execute_blocking()
    assert out["regressed"] is True and captured["trigger"] == "regression"


def test_measure_noise_drops_a_trial_the_daemon_did_not_answer(monkeypatch, tmp_path):
    """A flake inside the floor would widen every tolerance by the flake."""
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _FakePin())
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "noise.json")
    _noise_health(monkeypatch, 39210)   # the corpus is scoreable; the flake is one trial
    runs = iter([_arm(2, []), _arm(2, ["q1"], doc_hit_rate=0.3), _arm(2, [])])
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: next(runs))
    noise = R.measure_noise(3, fresh_trials=1)
    assert noise["metrics"]["doc_hit_rate"]["n"] == 2
    assert noise["metrics"]["doc_hit_rate"]["stdev"] == 0.0
    assert noise["dropped_trials"] == ["trial-1: q1"]


# ---------------------------------------------------------------------------
# The fact leg (#1250): a leg that read nothing is not a zero and not a score
# ---------------------------------------------------------------------------

# Measured on the live arms of 2026-09-18, copied into this fixture so the test
# names the real numbers: the last healthy arm averaged fact_entity_recall_avg
# 0.375 with 191 facts across its 20 queries; the six arms from
# ran_at 2026-09-18T18:03:25Z onward averaged 0.0 with 0 facts, `error: null` on
# every query, `errors: 0` and `corpus_ok: true`, against a corpus naming
# 315,462 facts and 26,146 entities.
HEALTHY_FACT_COV = {"n_records": 20, "n_facts_reports": 20, "n_facts_total": 191,
                    "empty_fact_queries": [], "n_fact_reads_failed_total": 0,
                    "fact_read_first_error": None}
ZEROED_FACT_COV = {"n_records": 20, "n_facts_reports": 20, "n_facts_total": 0,
                   "empty_fact_queries": [f"q{i}" for i in range(20)],
                   "n_fact_reads_failed_total": 20,
                   "fact_read_first_error": "StoreUnavailable: kg.sqlite is not readable"}
CORPUS_WITH_FACTS = {"facts": 315462, "entities": 26146, "edges_active": 53416}


def _fact_arm(coverage, *, fact_metric=0.0, corpus_ok=True, corpus=CORPUS_WITH_FACTS):
    """An arm whose ONLY defect is its fact leg: doc metrics normal, corpus
    flagged readable, no query errored. Every existing guard passes it."""
    overall = base(**{"fact_entity_recall_avg": fact_metric})
    return {"overall": overall, "corpus_ok": corpus_ok, "corpus": dict(corpus),
            "n_records": coverage["n_records"],
            "empty_doc_queries": [], "fact_coverage": dict(coverage)}


def _arms_by_label(baseline: dict, current: dict, on_call=None):
    """`_run_arm` by arm label — the check's two arms come from one function, so
    a test that wants different defects on each side dispatches on the label."""
    def run(_tree, label, _env):
        if on_call is not None:
            on_call(label)
        if "lkg" in label:
            return baseline
        return current
    return run


def _fact_check_env(monkeypatch, tmp_path):
    """The paired check with everything but its two arms stubbed (#1250 tests).

    Reuses this file's existing harness: `_pin_ok` for the pinned corpus and the
    two worktrees, `_observing()` for the promotion under watch, and a noise
    floor of stdev 0.0 — which is the MEASURED value for a pinned corpus, not a
    convenience (the module docstring: five consecutive runs on an unchanged
    vault produced identical quality metrics). Returns the list a rollback
    request would be appended to, so a test can assert the channel stayed shut.
    """
    import scripts.automod.state as S
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_lkg", lambda: {"commit": "a" * 40})
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    requested: list = []
    monkeypatch.setattr(S, "request_rollback", lambda *a, **k: requested.append(a))
    _pin_ok(monkeypatch)
    return requested


def test_a_zeroed_fact_leg_is_a_skip_and_not_a_regression(monkeypatch, tmp_path):
    """The fact-leg mirror of the doc-leg refusals (#1250).

    `fact_entity_recall_avg` is ARMED, and under a pinned corpus the measured
    stdev is 0.0, so the tolerance is the MIN_SIGMA floor: 0.375 -> 0.0 is a
    regression by any arithmetic, and it becomes a ROLLBACK REASON for a commit
    that touched nothing in the fact path. That false rollback — not the "graded
    seven runs" line in the item — is the live exposure, so the claim here is
    both halves: the paired check does not report `no regressions`, and it does
    not report a regression either. It says `cannot evaluate`, no rollback is
    requested, and no verdict row is written as a success.

    The CURRENT arm is the only defective one: doc metrics normal, `corpus_ok`
    true, no query errored — so `corpus_ok`, `unanswered_doc_queries` and
    `all_queries_empty` all pass it. That is why this needed its own guard.
    """
    requested = _fact_check_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        current=_fact_arm(ZEROED_FACT_COV),
        baseline=_fact_arm(HEALTHY_FACT_COV, fact_metric=0.375)))

    out = R._execute_blocking()
    assert out["status"] == "skipped", out
    assert out.get("regressed") is not True, out
    assert requested == [], f"a zeroed fact leg reached the rollback channel: {requested}"
    assert "current arm's fact leg read nothing" in out["skipped"], out
    assert "cannot evaluate" in out["skipped"], out
    # The evidence that makes the skip actionable. The swallow that hid this
    # destroyed the traceback, so the failed-read count and the first failure's
    # repr are the only things a person can act on.
    assert "20 failed fact reads" in out["skipped"], out
    assert "StoreUnavailable" in out["skipped"], out
    assert "315462" in out["skipped"], out


def test_a_zeroed_fact_leg_refuses_on_the_baseline_side_too(monkeypatch, tmp_path):
    """Either arm. The baseline tree is a commit checked out and measured by
    whatever code was current then, so a zeroed baseline manufactures a false
    verdict as readily as a zeroed current arm: 0.0 -> 0.375 reads as an
    improvement, and two zeroed arms read as perfect stability."""
    requested = _fact_check_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        baseline=_fact_arm(ZEROED_FACT_COV),
        current=_fact_arm(HEALTHY_FACT_COV, fact_metric=0.375)))

    out = R._execute_blocking()
    assert out["status"] == "skipped", out
    assert out.get("regressed") is not True, out
    assert requested == [], requested
    assert "baseline arm's fact leg read nothing" in out["skipped"], out


def test_a_zeroed_fact_leg_costs_no_confirm_run(monkeypatch, tmp_path):
    """The confirm arm is not spent "confirming" a 0.0 (#1250).

    A regression has to reproduce before anyone acts on it, so the paired check
    normally runs a third arm. An arm whose fact leg read nothing is refused as a
    non-measurement, so that third run could only re-measure the same nothing —
    `_would_regress` says False and the check stops after the two arms it needs.
    """
    assert R._would_regress(_fact_arm(HEALTHY_FACT_COV, fact_metric=0.375),
                            _fact_arm(ZEROED_FACT_COV), ZERO_NOISE) is False, (
        "a zeroed fact leg told the checker a confirm arm was worth spending")

    arms: list = []
    _fact_check_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        baseline=_fact_arm(HEALTHY_FACT_COV, fact_metric=0.375),
        current=_fact_arm(ZEROED_FACT_COV),
        on_call=arms.append))

    out = R._execute_blocking()
    assert out["status"] == "skipped", out
    assert "automod-check-confirm" not in arms, (
        f"the refusal still spent a confirm arm: {arms}")
    assert arms == ["automod-paired-lkg", "automod-check"], arms


def test_a_zeroed_fact_leg_on_the_confirm_arm_refuses_the_rollback(monkeypatch, tmp_path):
    """A fact leg that read nothing cannot CONFIRM a rollback either (#1250).

    The refusal on the two paired arms is not enough: the confirm arm is the one
    whose agreement turns a suspected regression into a rollback request, and it
    was gated on `corpus_ok is False or unanswered_doc_queries(confirm)` only.
    Neither sees this state — `corpus_ok` is the graph half of the store, and
    `unanswered_doc_queries` keys on `n_docs`, which a zeroed FACT leg leaves
    populated — so the arm reached `evaluate` and counted as the second
    independent observation of a regression whose stated cause was
    `fact_entity_recall_avg`.

    Here the DOCUMENT regression is real and its arm is scoreable, so the confirm
    run is genuinely consulted; only the confirm arm's fact leg read nothing (0
    facts on 20 queries against a corpus indexing 315,462 — the shape of the six
    arms on 2026-09-18). The check must refuse rather than roll back, and its
    reason must name the FACT leg: a skip reading "did not get an answer to every
    query" when every query got its documents sends the next reader looking at the
    retrieval daemon instead of the fact tree.
    """
    requested = _fact_check_env(monkeypatch, tmp_path)
    calls: list = []

    def run_by_label(_tree, label, _env):
        calls.append(label)
        if "lkg" in label:
            return _fact_arm(HEALTHY_FACT_COV, fact_metric=0.375)
        if "confirm" in label:
            # Documents answered, facts none: the paired arms' doc guard is green
            # on this artifact, which is exactly why it needs its own check.
            return _fact_arm(ZEROED_FACT_COV, fact_metric=0.0)
        # The candidate: an ARMED document metric regressed (doc_hit_rate 0.6 ->
        # 0.3 against a noise floor of stdev 0.0 — `base()` puts every armed
        # metric at 0.6) on a HEALTHY fact leg, so the paired refusal does not
        # fire and a confirm arm is legitimately spent.
        candidate = _fact_arm(HEALTHY_FACT_COV, fact_metric=0.375)
        candidate["overall"]["doc_hit_rate"] = 0.3
        return candidate

    monkeypatch.setattr(R, "_run_arm", run_by_label)

    out = R._execute_blocking()

    assert "automod-check-confirm" in calls, (
        f"precondition: the confirm arm never ran, so this proves nothing about it: {calls}")
    assert requested == [], (
        f"a confirm arm whose fact leg read nothing requested a rollback: {requested}")
    assert out["status"] == "skipped", (
        f"a confirm leg that read nothing became a verdict instead of a refusal: {out}")
    assert "cannot evaluate" in out["skipped"], out["skipped"]
    assert "fact leg" in out["skipped"], (
        "the refusal must name which leg died; the document leg answered every query "
        f"here: {out['skipped']}")


def test_a_fact_leg_that_returned_something_keeps_its_real_score():
    """A per-query zero is legitimate; only an all-zero leg is not (#1250).

    The healthy arm's own distribution is nineteen 10s and one 1 — zero queries
    at 0 — so the guard is total-across-queries. A run with some empty queries
    and a real total is a measurement and gets judged as one.
    """
    partial = dict(HEALTHY_FACT_COV, n_facts_total=3, empty_fact_queries=["q7", "q13"])
    assert R.empty_fact_leg(_fact_arm(partial)) is False
    assert R.empty_fact_leg(_fact_arm(HEALTHY_FACT_COV)) is False
    assert R.empty_fact_leg(_fact_arm(ZEROED_FACT_COV)) is True


def test_a_zeroed_fact_leg_over_an_empty_fact_tree_is_not_a_refusal():
    """The other half of the distinction: no facts to read IS a measurement.

    An arm over a corpus with no fact tree scores 0.0 legitimately — that is a
    fact about the corpus, and `corpus_ok` already refuses the empty-graph case.
    Refusing here would turn a real baseline into an unmeasurable one.
    """
    arm = _fact_arm(ZEROED_FACT_COV, corpus={"facts": 0, "entities": 0, "edges_active": 0})
    assert R.empty_fact_leg(arm) is False


def test_a_zeroed_fact_leg_without_a_known_corpus_is_not_a_refusal():
    """Unknown is not evidence of a non-empty tree.

    The corpus block can be missing from the arm's own artifact; with nothing to
    say the tree was populated, 0 facts is not enough to call the run a
    non-measurement — a guard that fires on silence would refuse every old
    baseline.
    """
    arm = _fact_arm(ZEROED_FACT_COV)
    arm.pop("corpus")
    assert R.empty_fact_leg(arm) is False


def test_the_fact_guard_reads_a_baseline_arm_written_by_older_code(tmp_path):
    """A baseline artifact predating the per-query counter still gets judged.

    The baseline arm is a file some other checkout wrote, so the guard may NOT
    require the `n_fact_reads_failed` keys #1250 adds to each record: it keys on
    the per-query `n_facts` that has been recorded all along. The six broken arms
    of 2026-09-18 are exactly these files — `n_facts: 0` on every query,
    `error: null`, a non-empty corpus block.
    """
    def rec(nfacts):
        return {"id": f"q{nfacts}", "error": None, "result_summary": {"n_facts": nfacts},
                "scoring": {"fact_entity_recall": 0.0}}

    blob = {"summary": {"overall": base(**{"fact_entity_recall_avg": 0.0})},
            "corpus_ok": True, "corpus": dict(CORPUS_WITH_FACTS),
            "records": [rec(0) for _ in range(4)]}
    (tmp_path / "automod-check-20260918-170645.json").write_text(json.dumps(blob))
    arm = R._load_run(tmp_path, "automod-check")
    assert arm is not None
    assert arm["fact_coverage"]["n_facts_total"] == 0
    assert arm["fact_coverage"]["n_fact_reads_failed_total"] == 0, (
        "an older artifact has no failure counter; reading its absence as "
        "failures would refuse every historical baseline")
    assert R.empty_fact_leg(arm) is True, (
        "the historical broken arm is still not recognised as a non-measurement")

    healthy = dict(blob, records=[rec(10) for _ in range(3)] + [rec(1)])
    (tmp_path / "automod-check-20260918-080311.json").write_text(json.dumps(healthy))
    ok = R._load_run(tmp_path, "automod-check")
    assert ok["fact_coverage"]["n_facts_total"] == 31
    assert R.empty_fact_leg(ok) is False


def test_evaluate_would_call_a_zeroed_fact_leg_a_rollback_reason():
    """Why the refusal has to happen before `evaluate`, not inside it.

    Pinned-corpus noise is stdev 0.0, so the tolerance is the MIN_SIGMA floor and
    0.375 -> 0.0 on an ARMED metric is a regression by any arithmetic. This is
    the false-rollback path the item names as the live exposure: an arm that read
    nothing becomes a rollback reason for an unrelated commit. The paired check
    must catch it upstream — `evaluate` is a comparator and has no idea whether
    the zero was read or measured.
    """
    assert "fact_entity_recall_avg" in R.FACT_LAYER_METRICS
    regressed, reasons, _ = R.evaluate(
        base(**{"fact_entity_recall_avg": 0.0}),
        base(**{"fact_entity_recall_avg": 0.375}), ZERO_NOISE)
    assert regressed and any("fact_entity_recall_avg" in r for r in reasons), reasons


def test_a_null_armed_metric_is_never_compared_and_never_crashes():
    """`evaluate` must survive the null clause 3 makes it read (#1250).

    Clause 3 changes what `run_eval` RECORDS: a run whose every fact leg was
    empty gets `fact_entity_recall_avg: null` where it used to get a scored 0.0.
    `evaluate` is downstream of that writer and does its comparison with
    `float(current[key])`, which on a null raises `TypeError: float() argument
    must be a string or a real number, not 'NoneType'`. In `_would_regress` the
    blanket handler swallowed that into `return False`; anywhere else it is an
    exception out of the check. Either way the check stops reporting WHY the leg
    was empty and starts reporting a crash — the same class of defect this item
    is filed under, moved from the fact read into the comparator.

    A null is treated exactly like an absent key: no verdict on that metric, and
    an explicit `not_measured` entry in the detail, so the ledger can never read
    the metric as compared-and-flat. A run that nulls one metric still gets its
    real verdict on the others.
    """
    null_current = base(**{"fact_entity_recall_avg": None})

    detail = R.evaluate(null_current, base(**{"fact_entity_recall_avg": 0.375}),
                        ZERO_NOISE)[2]
    assert detail["fact_entity_recall_avg"] == {
        "before": 0.375, "after": None, "armed": True, "not_measured": True}, detail
    assert R.evaluate(null_current, base(**{"fact_entity_recall_avg": 0.375}),
                      ZERO_NOISE)[0] is False, (
        "a metric that was not measured was reported as a regression")

    # The null is one metric's condition, not the run's: an ARMED document metric
    # that moved past the tolerance still fires with the fact metric null.
    regressed, reasons, _ = R.evaluate(
        dict(null_current, doc_hit_rate=0.3),
        base(**{"fact_entity_recall_avg": 0.375}), ZERO_NOISE)
    assert regressed and any("doc_hit_rate" in r for r in reasons), reasons

    # And a null on the BASELINE side, which is the arm written by the pinned
    # older commit — the direction that would otherwise read as an improvement
    # out of nowhere.
    assert R.evaluate(base(**{"fact_entity_recall_avg": 0.375}), null_current,
                      ZERO_NOISE)[0] is False


# ---------------------------------------------------------------------------
# djev in the loop (2026-09-21): replay, refusal, and which floor
# ---------------------------------------------------------------------------
#
# Two promotions that touched no retrieval code were rolled back that day for a
# doc_hit drop of one query. djev had begun ranking every recall a few hours
# earlier, and it does not repeat itself: identical requests came back with
# label logprobs 1-3 nats apart. The first check compared two draws of it; the
# second ran while djev was being restarted for an experiment, so part of one
# arm fell back to the cross-encoder. Each arm now runs under a replay file
# (`app.djev.replay_env`) and these tests pin what the check does with it.

from app import djev as _djev  # noqa: E402

FRESH_FLOOR = {k: {"stdev": 0.01} for k in R.ARMED_METRICS}


def _replay_arms(outcomes: dict, blobs: dict, seen: list | None = None):
    """`_run_arm` that records djev outcomes for its arm in the check's replay
    file, as the real client would, and returns the arm by label."""
    def run(_tree, label, env):
        arm = env[_djev.REPLAY_ARM_ENV]
        if seen is not None:
            seen.append((label, arm, env[_djev.REPLAY_ANCHOR_ENV]))
        conf = (env[_djev.REPLAY_ENV], arm, env[_djev.REPLAY_ANCHOR_ENV])
        for outcome, n in (outcomes.get(arm) or {}).items():
            for _ in range(n):
                _djev._replay_note(conf, outcome)
        if "lkg" in label:
            return blobs["baseline"]
        return blobs["confirm" if "confirm" in label else "current"]
    return run


def _replay_check_env(monkeypatch, tmp_path, *, fresh_floor: bool = True):
    import scripts.automod.state as S
    requested = _fact_check_env(monkeypatch, tmp_path)
    noise = dict(ZERO_NOISE)
    if fresh_floor:
        noise["metrics_fresh_ranker"] = FRESH_FLOOR
    (tmp_path / "noise.json").write_text(json.dumps(noise))
    events: list = []
    monkeypatch.setattr(S, "append_event", lambda e, *a, **k: events.append(e))
    monkeypatch.setattr(S, "write_eval_last", lambda payload: None)
    return requested, events


@pytest.mark.parametrize("failing", ["baseline", "current"])
def test_djev_not_answering_in_either_arm_is_a_skip_not_a_rollback(monkeypatch, tmp_path, failing):
    """2026-09-21 21:44Z: dbec85aa changed only the scheduler and was rolled back
    for doc_hit -0.011, measured while djev was down for an experiment."""
    requested, _ = _replay_check_env(monkeypatch, tmp_path)
    outcomes = {"baseline": {"fresh": 81}, "current": {"replayed_anchor": 81}}
    outcomes[failing] = {"fresh": 70, "unreachable": 11}
    monkeypatch.setattr(R, "_run_arm", _replay_arms(outcomes, {
        "baseline": _arm(81, []), "current": _arm(81, [], doc_hit_rate=0.589),
        "confirm": _arm(81, [], doc_hit_rate=0.589)}))
    out = R._execute_blocking()
    assert out["status"] == "skipped", out
    assert f"djev did not answer 11 rank request(s) in the {failing} arm" in out["skipped"]
    assert requested == [], "an arm djev did not answer must never request a rollback"


def test_a_replayed_ranker_is_judged_on_the_pinned_floor(monkeypatch, tmp_path):
    """Every rank request the change made was one the baseline asked, so djev
    answered it identically: a drop is the change, on the pinned floor.

    The drop is THREE questions (Δ-0.04 at n=81), not one, and that is #1352
    rather than convenience. Under replay a single flipping question is genuinely
    caused by the code — determinism makes it attributable — but this rung reverts
    commits, and #1352 set the floor at one question's quantum or wider for every
    armed metric, so a one-question delta is recorded and not acted on whatever
    the ranker is doing. Three questions is still past the pinned floor's
    resolution term (0.0133 at n=81) and past the 0.03 fresh-ranker floor, while
    the companion test below shows that same fresh floor forgiving a
    one-question drop at this n — so the pair still contrasts a narrow pinned
    floor against a wide live one, and the number naming the narrow one is now
    the metric's own resolution rather than a constant.
    """
    requested, events = _replay_check_env(monkeypatch, tmp_path)
    seen: list = []
    drop = _arm(81, [], n_queries=81, doc_hit_rate=0.56)
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"baseline": {"fresh": 81}, "current": {"replayed_anchor": 81},
         "confirm": {"replayed_anchor": 81}},
        {"baseline": _arm(81, [], n_queries=81), "current": drop,
         "confirm": dict(drop)}, seen))
    out = R._execute_blocking()
    assert out["regressed"] is True and requested, out
    # Resolution governs the pinned floor here: 3σ is 0.0030 against 0.0133 for
    # one question at n=81, and the delta is three times that.
    floors = out["metric_floors"]["doc_hit_rate"]
    assert floors["floor_governed_by"] == R.FLOOR_BY_RESOLUTION
    assert floors["floor"] == pytest.approx(1.0 / 81 + 0.001)
    assert floors["n_queries"] == 81
    check = next(e for e in events if e.get("event") == "regression_check")
    assert check["ranker"]["reading"] == "replayed"
    assert check["ranker"]["floor"] == "replayed"
    # Every arm is anchored on the baseline, and the confirm run is its own arm,
    # so a request the change moved is drawn again rather than replayed.
    assert [(arm, anchor) for _l, arm, anchor in seen] == [
        ("baseline", "baseline"), ("current", "baseline"), ("confirm", "baseline")]


def test_a_changed_ranker_input_is_judged_on_the_fresh_floor(monkeypatch, tmp_path):
    """The change moved what djev was asked for five recalls, so those answers
    are single draws of a ranker that does not repeat itself: one query's worth
    of movement is inside the fresh floor and rolls nothing back."""
    requested, events = _replay_check_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"baseline": {"fresh": 81}, "current": {"fresh": 5, "replayed_anchor": 76}},
        {"baseline": _arm(81, []), "current": _arm(81, [], doc_hit_rate=0.588),
         "confirm": _arm(81, [], doc_hit_rate=0.588)}))
    out = R._execute_blocking()
    assert out["regressed"] is False and requested == [], out
    check = next(e for e in events if e.get("event") == "regression_check")
    assert check["ranker"] == {"arms": {"baseline": {"fresh": 81},
                                        "current": {"fresh": 5, "replayed_anchor": 76}},
                               "reading": "fresh", "floor": "fresh_ranker"}


def test_a_fresh_draw_with_no_fresh_floor_says_so(monkeypatch, tmp_path):
    """A floor file measured before replay existed has no fresh floor; the check
    keeps the pinned one and records that it had nothing better."""
    _requested, events = _replay_check_env(monkeypatch, tmp_path, fresh_floor=False)
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"baseline": {"fresh": 81}, "current": {"fresh": 81}},
        {"baseline": _arm(81, []), "current": _arm(81, []), "confirm": _arm(81, [])}))
    R._execute_blocking()
    check = next(e for e in events if e.get("event") == "regression_check")
    assert check["ranker"]["floor"] == "replayed_no_fresh_floor"


def test_ranker_reading_is_unknown_for_an_arm_that_left_no_record():
    """Code from before replay writes nothing, and says nothing either way."""
    assert R.ranker_reading({}, "current") == "unknown"
    assert R.ranker_reading({"current": {"replayed_anchor": 3}}, "current") == "replayed"
    assert R.ranker_reading({"current": {"replayed_anchor": 3, "fresh": 1}}, "current") == "fresh"


def test_measure_noise_records_both_floors(monkeypatch, tmp_path):
    """Replayed trials anchor on trial 0 and must agree; fresh trials each draw
    djev on their own and carry its spread."""
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _FakePin())
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "noise.json")
    _noise_health(monkeypatch, 39210)   # scoreable corpus: the arms are what this tests
    seen: list = []

    def run(_tree, label, env):
        seen.append((env[_djev.REPLAY_ARM_ENV], env[_djev.REPLAY_ANCHOR_ENV]))
        if "fresh" in label:
            return _arm(2, [], doc_hit_rate=0.6 + 0.02 * len(seen))
        return _arm(2, [])

    monkeypatch.setattr(R, "_run_arm", run)
    noise = R.measure_noise(3, fresh_trials=3)
    assert seen == [("trial-0", "trial-0"), ("trial-1", "trial-0"), ("trial-2", "trial-0"),
                    ("fresh-1", "fresh-1"), ("fresh-2", "fresh-2")]
    assert noise["metrics"]["doc_hit_rate"] == {"mean": 0.6, "stdev": 0.0, "min": 0.6,
                                                "max": 0.6, "n": 3}
    fresh = noise["metrics_fresh_ranker"]["doc_hit_rate"]
    assert fresh["n"] == 3 and fresh["stdev"] > 0.0
    assert json.loads((tmp_path / "noise.json").read_text())["metrics_fresh_ranker"]


def test_measure_noise_drops_a_trial_djev_did_not_answer(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _FakePin())
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "noise.json")
    _noise_health(monkeypatch, 39210)   # scoreable corpus; djev is what drops the trial
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"trial-1": {"unreachable": 2}},
        {"baseline": _arm(2, []), "current": _arm(2, [], doc_hit_rate=0.1),
         "confirm": _arm(2, [])}))
    noise = R.measure_noise(3, fresh_trials=1)
    assert noise["dropped_trials"] == ["trial-1: djev {'unreachable': 2}"]
    assert noise["metrics"]["doc_hit_rate"]["n"] == 2


# ---------------------------------------------------------------------------
# #1352: the floor an instrument cannot defend rolls nothing back
# ---------------------------------------------------------------------------
#
# Two promotions were reverted on 2026-09-21 whose every delta was one question of
# an 87-question eval flipping. Three defects made that possible and each is
# pinned once below: the floor was a constant (3 × MIN_SIGMA = 0.0030) with the
# artifact's `stdev` 0.0 because it had been measured against a DIFFERENT 20-query
# question set, and the `noise_floor_stale` flag that said so was written into
# every record and read by nothing; that floor was also narrower than the metric's
# own quantum (1/87 = 0.0115), so "no change at all" and "one question flipped"
# were the same number; and the second look decided on SIGN, so the 21:44 pair
# (ndcg10 Δ-0.0060, then Δ-0.0200 on the same settled commit) was booked as
# corroboration. The four tests below take the clauses in order, and the fifth
# pins that a real drop still reverts, so the three guards are not a disarming.

def _floor_noise(**over):
    """A noise artifact that matches THESE questions, unless `over` says otherwise."""
    noise = dict(ZERO_NOISE)
    noise.update(over)
    return noise


def test_a_stale_floor_reports_the_deltas_and_asks_for_nothing(monkeypatch, tmp_path):
    """A drop past the quantum, judged against a floor from another experiment.

    Same all-zero stdevs the checks of 2026-09-21 carried, a
    `queries_fingerprint` that is not the live one, and a drop big enough to clear
    the resolution floor too (doc_hit_rate 0.529 → 0.506 at n=87: Δ-0.023, two and
    a half questions) — because clause 2 already swallows a one-question flip on
    arithmetic alone, and this clause is the backstop for what it cannot: a delta
    the effective floor does flag, on an artifact whose σ was measured against a
    different question set. The deltas stay recorded and named in the ledger
    reason; the rollback channel stays shut. A σ for another experiment is not a
    measurement of this one, so the rung cannot say what its own threshold means.
    """
    requested = _fact_check_env(monkeypatch, tmp_path)
    events: list = []
    import scripts.automod.state as S
    monkeypatch.setattr(S, "append_event", lambda payload, **kw: events.append(payload))
    noise = _floor_noise(queries_fingerprint="000000000000")  # ≠ the live fingerprint
    (tmp_path / "noise.json").write_text(json.dumps(noise))
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        baseline=_arm(87, [], n_queries=87, doc_hit_rate=0.529),
        current=_arm(87, [], n_queries=87, doc_hit_rate=0.506)))

    out = R._execute_blocking()
    assert requested == [], f"a stale floor asked for a rollback: {requested}"
    assert out["regressed"] is False, out
    assert out["noise_floor_stale"] is True, out
    # The deltas survive into the record — withholding the verdict is not
    # withholding the observation, and the next reader has to be able to see the
    # movement that the person who cleared the halt is going to be asked about.
    assert out["detail"]["doc_hit_rate"]["delta"] == pytest.approx(-0.023)
    assert out["summary"].startswith("STALE FLOOR"), out["summary"]
    row = next(e for e in events if e["event"] == "regression_check")
    assert row["noise_floor_stale"] is True and row["regressed"] is False
    assert "stale floor" in row["reasons"][0], row["reasons"]


def test_the_same_drop_under_a_fresh_floor_still_requests_a_rollback(
        monkeypatch, tmp_path):
    """Clauses 1-3 must not disarm the rung: with a σ measured against THESE
    questions, a drop past the effective floor still reverts."""
    requested = _fact_check_env(monkeypatch, tmp_path)
    noise = _floor_noise(metrics={k: {"stdev": 0.0} for k in R.ARMED_METRICS})
    (tmp_path / "noise.json").write_text(json.dumps(noise))
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        baseline=_arm(87, [], n_queries=87, doc_hit_rate=0.529),
        current=_arm(87, [], n_queries=87, doc_hit_rate=0.506)))

    out = R._execute_blocking()
    assert out["regressed"] is True, out
    assert out["noise_floor_stale"] is False, out
    assert len(requested) == 1, requested
    # Two questions at n=87 (Δ-0.023) against an effective floor of 1/87 + the
    # rounding step: the narrowest threshold the rung is allowed to use.
    assert out["metric_floors"]["doc_hit_rate"]["floor"] == pytest.approx(
        1.0 / 87 + R.SCORE_ROUND_STEP)


def test_no_armed_metric_is_judged_on_a_floor_below_one_question():
    """One question flipping is the smallest event a hit-rate has, so it is the
    smallest thing the rung may treat as an effect.

    The three values the evening of 2026-09-21 rolled back on — 0.529, 0.517,
    0.506 — are 46/87, 45/87 and 44/87: the same question, three times, and each
    cleared the 0.0030 floor by 4x. This asserts the quantum for every armed
    metric, on both sides of the trade: one question is tolerated, two are not.
    """
    n = 87
    for key in R.ARMED_METRICS:
        floor = R.effective_floor(ZERO_NOISE, key, n)["floor"]
        assert floor >= 1.0 / n, f"{key} floor {floor} is below one question"
        one = base(n_queries=n, **{key: 0.6 - 1.0 / n})
        regressed, _, detail = R.evaluate(one, base(n_queries=n), ZERO_NOISE)
        assert regressed is False, f"{key}: one question flipped reverted a commit"
        assert detail[key]["floor_governed_by"] == R.FLOOR_BY_RESOLUTION
        assert detail[key]["n_queries"] == n
        assert detail[key]["sigma_source"] == R.SIGMA_SOURCE_MIN_FLOOR
        two = base(n_queries=n, **{key: 0.6 - 2.0 / n})
        regressed2, reasons2, _ = R.evaluate(two, base(n_queries=n), ZERO_NOISE)
        assert regressed2 is True, f"{key}: two questions cannot register"
        assert "noise_floor_stale=False" in reasons2[0]


def test_a_sigma_measured_against_these_questions_widens_the_floor_further():
    """`measured` and `min_sigma_floor` are told apart, and a real σ wins when
    it is the wider term — which is what a published paired σ is for."""
    measured = {"metrics": {"ndcg10": {"stdev": 0.02}},
                "queries_fingerprint": FINGERPRINT}
    ev = R.effective_floor(measured, "ndcg10", 87)
    assert ev["sigma"] == pytest.approx(0.02)
    assert ev["sigma_source"] == R.SIGMA_SOURCE_MEASURED
    assert ev["floor_governed_by"] == R.FLOOR_BY_SIGMA
    assert ev["floor"] == pytest.approx(3.0 * 0.02)
    # And the reason text says floor and σ side by side, in those words.
    _, reasons, _ = R.evaluate(base(n_queries=87, ndcg10=0.5), base(n_queries=87),
                               measured)
    assert reasons[0].count("floor=") == 1 and "σ=" in reasons[0]
    assert "measured" in reasons[0]


def test_the_confirm_arm_decides_on_size_not_on_direction(monkeypatch, tmp_path):
    """Two same-sign draws INSIDE the published paired σ corroborate nothing.

    The 21:44Z pair was ndcg10 Δ-0.0060 then Δ-0.0200 on one settled commit, and
    the second look accepted it because the metric was "past the threshold again".
    Here the instrument's own published spread over independent draws is σ=0.01
    (k·σ = 0.03) while the first pass is judged on the deterministic floor —
    resolution 0.0133 at n=81 — so a pair of Δ-0.024 observations clears every
    threshold in the file and is still inside 3σ of what this instrument does to
    itself. What has to change is the verdict, not the numbers: `unconfirmed`,
    `regressed: false`, and no request.
    """
    requested, events = _replay_check_env(monkeypatch, tmp_path)  # fresh σ 0.01
    seen: list = []
    drop = _arm(81, [], n_queries=81, doc_hit_rate=0.576)   # Δ-0.024 = 2 questions
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"baseline": {"fresh": 81}, "current": {"replayed_anchor": 81},
         "confirm": {"replayed_anchor": 81}},
        {"baseline": _arm(81, [], n_queries=81), "current": drop,
         "confirm": dict(drop)}, seen))
    out = R._execute_blocking()
    assert out["regressed"] is False, out
    assert requested == [], f"the pair was confirmed on sign: {requested}"
    assert out["unconfirmed_reasons"], "the pair vanished instead of being refused"
    assert "size" in out["unconfirmed_reasons"][0]
    check = next(e for e in events if e.get("event") == "regression_check")
    assert check["regressed"] is False and check["confirmed_by"] == []


def test_two_draws_beyond_the_paired_sigma_still_confirm(monkeypatch, tmp_path):
    """The same pair with no published paired σ is still an effect: the screen
    needs a measurement to refuse, and with none it falls back to the floor the
    first pass was judged on — which these clear by eight times."""
    requested, _events = _replay_check_env(monkeypatch, tmp_path, fresh_floor=False)
    seen: list = []
    drop = _arm(81, [], n_queries=81, doc_hit_rate=0.576)
    monkeypatch.setattr(R, "_run_arm", _replay_arms(
        {"baseline": {"fresh": 81}, "current": {"replayed_anchor": 81},
         "confirm": {"replayed_anchor": 81}},
        {"baseline": _arm(81, [], n_queries=81), "current": drop,
         "confirm": dict(drop)}, seen))
    out = R._execute_blocking()
    assert out["regressed"] is True, out
    assert len(requested) == 1, requested


def test_a_rollback_request_carries_the_floor_it_claimed(monkeypatch, tmp_path):
    """The alert a halt is read from has to say whether any metric moved past a
    floor the instrument could defend — which is the whole difference between the
    two rollbacks of 2026-09-21 and a real regression.

    Asserted on the payload the guardian consumes (`metric_floors`,
    `noise_floor_stale`) AND on the prose, because the guardian quotes `reason`
    verbatim into its alert body and truncates it at 2000 chars: the floors
    clause therefore has to come FIRST, ahead of the per-metric list it explains.
    """
    _fact_check_env(monkeypatch, tmp_path)
    import scripts.automod.state as S
    captured: dict = {}
    monkeypatch.setattr(S, "request_rollback",
                        lambda **kw: captured.update(kw) or kw)
    (tmp_path / "noise.json").write_text(json.dumps(_floor_noise(
        metrics={k: {"stdev": 0.0} for k in R.ARMED_METRICS})))
    monkeypatch.setattr(R, "_run_arm", _arms_by_label(
        baseline=_arm(87, [], n_queries=87, doc_hit_rate=0.529),
        current=_arm(87, [], n_queries=87, doc_hit_rate=0.506)))

    out = R._execute_blocking()
    assert out["regressed"] is True, out
    ev = captured["metric_floors"]["doc_hit_rate"]
    for field in ("floor", "sigma", "sigma_source", "resolution", "n_queries",
                  "delta", "noise_floor_stale"):
        assert field in ev, f"{field} missing from the request: {ev}"
    assert captured["noise_floor_stale"] is False
    reason = captured["reason"]
    assert reason.index("[floors]") < reason.index("doc_hit_rate 0."), \
        "the justification sits behind the list it justifies, where truncation eats it"
    assert "noise_floor_stale=False" in reason
    assert out["summary"].count("floor=") >= 1


# ---------------------------------------------------------------------------
# #1412 — the holdout leg: delta_dev, delta_holdout, overfit_suspected
# ---------------------------------------------------------------------------

# Fixture arm sizes for the synthetic `_arm(n_queries=…)` records below, and
# nothing to do with the gold corpus. They are two distinct integers because the
# holdout maths under test here (`delta_dev` against `delta_holdout`, the overfit
# rule) only bites when the dev and holdout denominators differ; any other pair of
# distinct sizes would serve. The count that does describe a corpus lives in
# eval/vault_recall_queries.yaml, whose `- id:` entries are re-counted every run by
# tests/test_eval_corpus_guard.py::test_the_gold_file_states_the_size_it_actually_has
# — so this line quotes no corpus size at all. It used to be spelled in the bare
# two-token shape a corpus constant has everywhere else in this suite, and the 86 it
# held had been stale since #1662 retired five queries on 2026-09-28 while still
# reading like today's gold n (#1831).
FIXTURE_DEV_N, FIXTURE_HOLD_N = 86, 27


def test_the_holdout_arm_sizes_do_not_read_like_the_corpus_size():
    """#1831 (b): the fixture denominators say fixture, in the name and in the note.

    Two mechanical claims, because what was wrong was a reader's inference and the
    only way to pin an inference is to pin the tokens it is drawn from. (1) The
    token someone greps this file for when they want its gold query count is absent
    from it: the constants are `FIXTURE_*_N` now, a shape no corpus reading would
    produce, and every use site below (this line through the last one at `:1551`)
    passes one as a synthetic `n_queries=` to a fabricated `_arm`. (2) The note above
    the assignment points at the file that holds the real count instead of restating
    a number that goes stale the way 86 did.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    # Built by concatenation, so this file contains no instance of the strings it
    # forbids — a pin that wrote them out would fail the check it exists to make.
    for forbidden in ("N_" + "DEV", "N_" + "HOLD"):
        assert forbidden not in src, (
            "a module-level constant is back to the two-token shape that reads as "
            "today's gold query count; name it FIXTURE_*_N")
    head = src.split("FIXTURE_DEV_N, FIXTURE_HOLD_N")[0][-900:]
    assert "fixture" in head.lower(), (
        "the note above the assignment no longer says these are fixture sizes")
    assert "eval/vault_recall_queries.yaml" in head, (
        "the note must point at the file whose `- id:` entries are the corpus "
        "rather than quote a count that moves with it")


def _four_arms(dev_base, dev_cur, hold_base, hold_cur, *, calls=None):
    """`_run_arm` keyed on label AND leg, so each of the four arms is its own."""
    def run(_tree, label, _env, timeout=900.0, *, leg="dev"):
        if calls is not None:
            calls.append((label, leg))
        if leg == "holdout":
            return hold_base if label == R.HOLDOUT_LABEL_BASELINE else hold_cur
        return dev_base if "lkg" in label else dev_cur
    return run


def _holdout_env(monkeypatch, tmp_path):
    import scripts.automod.state as S
    events, rollback = [], []
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(ZERO_NOISE))
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(S, "read_current", lambda: _observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda ev, **k: events.append(ev))
    monkeypatch.setattr(S, "write_eval_last", lambda payload: None)
    monkeypatch.setattr(S, "request_rollback", lambda **kw: rollback.append(kw) or kw)
    monkeypatch.delenv(R.HOLDOUT_LEG_SWITCH_ENV, raising=False)
    _pin_ok(monkeypatch)
    return events, rollback


def _check(events):
    return next(e for e in events if e.get("event") == "regression_check")


def test_a_dev_only_gain_is_overfit_suspected_and_never_reads_as_no_regression(monkeypatch, tmp_path):
    """Clause 5: gained on dev past its floor, lost on holdout past its floor."""
    events, rollback = _holdout_env(monkeypatch, tmp_path)
    calls: list = []
    monkeypatch.setattr(R, "_run_arm", _four_arms(
        _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N, ndcg10=0.70),
        _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N, ndcg10=0.50), calls=calls))
    out = R._execute_blocking()

    assert out["regressed"] is False and not rollback, "the flag must never request a rollback"
    assert out["overfit_suspected"] is True
    assert out["summary"].startswith("OVERFIT SUSPECTED"), out["summary"]
    assert "no regression after" not in out["summary"]
    assert "ndcg10" in out["summary"]
    check = _check(events)
    assert check["overfit_suspected"] is True and check["reasons"] == []
    assert check["delta_dev"]["ndcg10"] == pytest.approx(0.10)
    assert check["delta_holdout"]["ndcg10"] == pytest.approx(-0.10)
    assert check["transfer_gap"]["ndcg10"] == pytest.approx(0.20)
    assert check["holdout"]["status"] == "measured"
    assert check["holdout"]["overfit_metrics"] == ["ndcg10"]
    assert check["holdout"]["n_holdout"] == FIXTURE_HOLD_N
    assert check["holdout"]["split_hash"], "the record names the split it measured"
    # Human clause 4's shape: both legs scored on both trees, holdout after dev.
    assert ("holdout-paired-lkg", "holdout") in calls and ("holdout-check", "holdout") in calls
    assert [leg for _, leg in calls] == ["dev", "dev", "holdout", "holdout"]


def test_a_gain_that_transfers_is_a_plain_no_regression(monkeypatch, tmp_path):
    events, _ = _holdout_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _four_arms(
        _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N, ndcg10=0.70),
        _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N, ndcg10=0.68)))
    out = R._execute_blocking()
    assert out["overfit_suspected"] is False
    assert out["summary"].startswith("no regression after"), out["summary"]
    check = _check(events)
    assert check["delta_holdout"]["ndcg10"] == pytest.approx(0.08)
    assert check["transfer_gap"]["ndcg10"] == pytest.approx(0.02)


def test_a_holdout_loss_inside_its_floor_is_not_flagged(monkeypatch, tmp_path):
    """One question's worth at n=27 is ~0.038: a smaller loss is the leg's own grain."""
    _holdout_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "_run_arm", _four_arms(
        _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N, ndcg10=0.70),
        _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N, ndcg10=0.57)))
    out = R._execute_blocking()
    assert out["overfit_suspected"] is False, out["summary"]


def test_the_flag_leaves_the_rollback_decision_exactly_as_it_was(monkeypatch, tmp_path):
    """A real dev regression rolls back with the same reasons whether or not the
    holdout leg ran and whatever it said."""
    bad = _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N, entity_hit_rate=0.1, ndcg10=0.70)

    def run(disabled: bool):
        events, rollback = _holdout_env(monkeypatch, tmp_path)
        if disabled:
            monkeypatch.setenv(R.HOLDOUT_LEG_SWITCH_ENV, "0")
        monkeypatch.setattr(R, "_run_arm", _four_arms(
            _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), dict(bad), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N, ndcg10=0.4)))
        return R._execute_blocking(), rollback, _check(events)

    with_leg, rb_with, check_with = run(False)
    without, rb_without, check_without = run(True)
    assert with_leg["regressed"] is True and without["regressed"] is True
    assert with_leg["reasons"] == without["reasons"]
    assert [r["target"] for r in rb_with] == [r["target"] for r in rb_without] == ["a" * 40]
    assert check_with["overfit_suspected"] is True
    assert check_without["holdout"]["status"] == "disabled"
    assert check_without["overfit_suspected"] is False


def test_an_unmeasured_holdout_arm_is_a_count_never_an_id(monkeypatch, tmp_path):
    events, _ = _holdout_env(monkeypatch, tmp_path)
    reserved_probe = "reserved-probe-id"
    monkeypatch.setattr(R, "_run_arm", _four_arms(
        _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N, ndcg10=0.70),
        _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [reserved_probe], n_queries=FIXTURE_HOLD_N, ndcg10=0.50)))
    out = R._execute_blocking()
    check = _check(events)
    assert check["holdout"]["status"] == "unmeasured"
    assert check["overfit_suspected"] is False and out["overfit_suspected"] is False
    assert reserved_probe not in json.dumps(check), "a holdout id reached the ledger"
    assert "1 of 27" in check["holdout"]["reason"]
    assert check["delta_holdout"] is None and check["delta_dev"]["ndcg10"] == pytest.approx(0.10)


def test_a_refused_manifest_does_not_run_the_holdout_leg(monkeypatch, tmp_path):
    events, _ = _holdout_env(monkeypatch, tmp_path)
    calls: list = []
    monkeypatch.setattr(R.retrieval_holdout, "load_manifest", lambda root=None: None)
    monkeypatch.setattr(R, "_run_arm", _four_arms(
        _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_DEV_N, [], n_queries=FIXTURE_DEV_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), _arm(FIXTURE_HOLD_N, [], n_queries=FIXTURE_HOLD_N), calls=calls))
    R._execute_blocking()
    assert [leg for _, leg in calls] == ["dev", "dev"]
    assert _check(events)["holdout"]["status"] == "unmeasured"


# ---------------------------------------------------------------------------
# A stale floor is re-measured by the runner, once per question set
# ---------------------------------------------------------------------------
#
# From 2026-09-23 to 09-27 every check (120) was report-only: rounds had grown
# the question set from 81 to 86 queries, and re-measuring was a command nobody
# ran. `refresh_stale_floor` runs after the queue drains, under the lock.

@pytest.fixture
def floor_env(monkeypatch, tmp_path):
    import scripts.automod.promote as P
    import scripts.automod.state as S
    events: list = []
    said: list = []
    bodies: list = []
    monkeypatch.setattr(S, "append_event", lambda row, **kw: events.append(row))
    monkeypatch.setattr(S, "read_events", lambda **kw: list(events))

    def announce(title, body="", **kw):
        said.append(title)
        bodies.append(body)
    monkeypatch.setattr(P, "announce", announce)
    monkeypatch.setattr(R, "NOISE_PATH", tmp_path / "noise.json")
    monkeypatch.setattr(R, "queries_fingerprint", lambda: "new-fp")
    monkeypatch.delenv("LLOYD_QMD_HEALTH_URL", raising=False)  # doc_corpus.health_url_for override
    (tmp_path / "noise.json").write_text(json.dumps({"queries_fingerprint": "old-fp", "metrics": {}}))
    return {"events": events, "said": said, "bodies": bodies, "path": tmp_path / "noise.json"}


def _measured(n):
    def measure(*a, **kw):
        noise = {"queries_fingerprint": "new-fp",
                 "metrics": {"doc_hit_rate": {"mean": 0.6, "stdev": 0.01, "n": n}}}
        R.NOISE_PATH.write_text(json.dumps(noise))
        return noise
    return measure


def test_a_stale_floor_is_remeasured_and_said(floor_env, monkeypatch):
    monkeypatch.setattr(R, "measure_noise", _measured(5))
    row = R.refresh_stale_floor()
    assert row["ok"] is True and row["previous_fingerprint"] == "old-fp"
    assert json.loads(floor_env["path"].read_text())["queries_fingerprint"] == "new-fp"
    assert floor_env["said"] == ["Regression floor re-measured"]


def test_a_current_floor_is_left_alone(floor_env, monkeypatch):
    floor_env["path"].write_text(json.dumps({"queries_fingerprint": "new-fp"}))
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail("measured a current floor"))
    assert R.refresh_stale_floor() is None and floor_env["events"] == []


def test_one_attempt_per_question_set(floor_env, monkeypatch):
    monkeypatch.setattr(R, "measure_noise", _measured(1))
    first = R.refresh_stale_floor()
    assert first["ok"] is False
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail("tried twice"))
    assert R.refresh_stale_floor() is None
    assert floor_env["said"] == ["Regression floor is stale"]


def test_a_thin_measurement_keeps_the_old_floor(floor_env, monkeypatch):
    monkeypatch.setattr(R, "measure_noise", _measured(2))
    row = R.refresh_stale_floor()
    assert row["ok"] is False and "too few samples" in row["error"]
    assert json.loads(floor_env["path"].read_text())["queries_fingerprint"] == "old-fp", \
        "a floor too thin to be a σ must not be published"


# ---------------------------------------------------------------------------
# A refresh that could not even start: the corpus, said by name (#1749)
# ---------------------------------------------------------------------------
#
# Since 2026-09-27 every refresh attempt died inside `eval/run_eval.py`'s
# #1374 empty-corpus guard: all nine noise arms drew `vectors=0` from the
# pinned daemon and died in ~1 s each, the ledger row said only "too few
# samples per metric (0 < 3)" — naming neither the corpus nor which half of
# the guard had failed — and the guard at the top of `refresh_stale_floor`
# then refused that fingerprint forever, so a stale floor could never come
# back by itself. The refresh now reads the SAME document-corpus count that
# guard consumes (`doc_corpus.collect`/`vectors_of`, the pin daemon's own
# /health), BEFORE any arm launches, records the pin's document and vector
# counts on the row, and treats an un-launchable corpus as an environment
# failure that does not spend the one-attempt-per-fingerprint budget.

_UNPROBEABLE = object()


class _NoisePin:
    """The pinned corpus as a noise refresh sees it. The daemon's /health
    answer is supplied per-test through `_noise_health`, because that answer's
    `vecIndex.vectors` is the count the eval's own #1374 guard reads: the
    refresh crosses the same HTTP seam through the same `doc_corpus.collect`
    and `vectors_of` functions, with only the socket replaced."""

    name = "evalpin"
    port = 8182
    PIN_DOCUMENTS = 11979

    def __init__(self, trace: list | None = None):
        self.trace = trace if trace is not None else []
        self.provenance = {"index": "/fake/evalpin.sqlite", "documents": self.PIN_DOCUMENTS,
                           "bytes": 642445312, "port": 8182}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def warm_up(self):
        self.trace.append("warm")   # the same warm-up a promotion check does

    def env_for(self, base=None, *, code_root=None):
        return {"LLOYD_CONFIG_OVERLAY": "/fake/overlay.yaml",
                "LLOYD_CODE_ROOT": str(code_root or "/fake/tree")}

    def discard(self):
        pass


def _noise_health(monkeypatch, vectors, trace: list | None = None):
    """What the pinned daemon's /health answers for `vecIndex.vectors`;
    `_UNPROBEABLE` means it answered no count at all."""
    def fetch(url, timeout=None):
        (trace if trace is not None else []).append("health")
        if vectors is _UNPROBEABLE:
            raise OSError("connection refused")
        return {"vectors": _NoisePin.PIN_DOCUMENTS, "vecIndex": {"vectors": vectors}}
    monkeypatch.setattr(R.doc_corpus, "fetch_json", fetch)


def test_the_probe_reads_the_count_the_eval_guard_reads(monkeypatch):
    """The pre-arm probe asks the pin's own daemon, on the pin's own port,
    through the eval guard's own reader functions — not a constant."""
    monkeypatch.delenv("LLOYD_QMD_HEALTH_URL", raising=False)
    _noise_health(monkeypatch, 39210)
    probe = R.probe_noise_corpus(_NoisePin())
    assert probe == {"vectors": 39210, "health_url": "http://localhost:8182/health",
                     "index_path": str(R.pin_index_path("evalpin")),
                     "documents": _NoisePin.PIN_DOCUMENTS}


def test_an_empty_doc_corpus_launches_no_arm_and_names_the_failing_half(floor_env, monkeypatch):
    """Clause 1 + 2: vectors=0 at the pin's /health means no arm is ever
    launched, and the row and the announcement name the document half, the
    count and its health url — not "too few samples"."""
    trace: list = []
    _noise_health(monkeypatch, 0, trace)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin(trace))
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: pytest.fail(
        "a noise arm launched against a zero-vector document corpus"))
    row = R.refresh_stale_floor()

    assert row["ok"] is False and row["env_failure"] is True
    assert row["pin_documents"] == _NoisePin.PIN_DOCUMENTS and row["doc_vectors"] == 0
    assert trace == ["warm", "health"], "the pin was warmed and probed, and no arm ran"
    err = row["error"]
    assert "vectors=0" in err and "http://localhost:8182/health" in err
    assert "document corpus" in err and "not the fact half" in err
    assert "too few samples" not in err
    assert json.loads(floor_env["path"].read_text())["queries_fingerprint"] == "old-fp", \
        "an environment failure must leave the published floor alone"
    assert floor_env["said"] == ["Regression floor is stale"]
    assert "vectors=0" in floor_env["bodies"][0] and "too few samples" not in floor_env["bodies"][0]


def test_an_unprobeable_doc_corpus_still_yields_a_row_naming_the_health_url(floor_env, monkeypatch):
    """Clause 2 + 5: a daemon that answers no count is unprovable, and
    unprovable is un-launchable — a row naming the health url, never a
    silent None that reads as "nothing happened"."""
    _noise_health(monkeypatch, _UNPROBEABLE)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin())
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: pytest.fail(
        "a noise arm launched against an unprobeable document corpus"))
    row = R.refresh_stale_floor()

    assert row is not None, "an unprobeable pin must never read as 'nothing happened'"
    assert row["ok"] is False and row["env_failure"] is True and row["doc_vectors"] is None
    assert row["pin_documents"] == _NoisePin.PIN_DOCUMENTS
    assert "unprovable" in row["error"] and "http://localhost:8182/health" in row["error"]
    assert "too few samples" not in row["error"]
    assert floor_env["said"] == ["Regression floor is stale"]
    assert "http://localhost:8182/health" in floor_env["bodies"][0]


def test_an_environment_failure_does_not_spend_the_question_set(floor_env, monkeypatch):
    """Clause 3: after an env-failed attempt a later refresh at the SAME
    live fingerprint attempts again, and every attempt announces loudly."""
    _noise_health(monkeypatch, 0)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin())
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: pytest.fail("an arm launched on an empty corpus"))
    first = R.refresh_stale_floor()
    second = R.refresh_stale_floor()

    assert first["env_failure"] is True
    assert second is not None and second["env_failure"] is True, \
        "an environment failure must leave the fingerprint retryable"
    rows = [e for e in floor_env["events"] if e["event"] == "noise_refreshed"]
    assert len(rows) == 2 and all(r["queries_fingerprint"] == "new-fp" for r in rows)
    assert floor_env["said"] == ["Regression floor is stale"] * 2, \
        "every attempt still announces; never silent gating"


def test_a_pin_that_never_came_up_is_an_environment_failure_too(floor_env, monkeypatch):
    from scripts.automod.evalpin import PinError

    def dead(workdir, **kw):
        raise PinError("the pinned daemon did not come up")
    monkeypatch.setattr(R, "PinnedCorpus", dead)
    row = R.refresh_stale_floor()

    assert row["ok"] is False and row["env_failure"] is True
    assert "pinned corpus never came up" in row["error"]
    assert R.refresh_stale_floor() is not None, "a dead pin must not spend the fingerprint"


def test_a_full_refresh_against_an_answerable_corpus_publishes_the_floor(floor_env, monkeypatch):
    """Clause 5's healthy half and clause 4's publish gate: all nine arms
    run, every metric has n = 5 >= MIN_FLOOR_SAMPLES, the artifact and the
    row carry the pin's counts, and the floor goes live."""
    trace: list = []
    _noise_health(monkeypatch, 39210, trace)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin(trace))
    good = {"overall": {"doc_hit_rate": 0.6, "ndcg10": 0.4}, "corpus_ok": True,
            "corpus": {}, "n_records": 81, "empty_doc_queries": []}
    arms: list = []

    def arm(tree, label, env, **kw):
        arms.append(label)
        assert env.get("LLOYD_CONFIG_OVERLAY"), "an arm ran without the pinned overlay"
        return {**good, "overall": dict(good["overall"])}
    monkeypatch.setattr(R, "_run_arm", arm)

    row = R.refresh_stale_floor()
    assert row["ok"] is True and not row["env_failure"]
    assert len(arms) == 9, f"five replayed and four fresh arms must all run: {arms}"
    assert row["pin_documents"] == _NoisePin.PIN_DOCUMENTS and row["doc_vectors"] == 39210
    art = json.loads(floor_env["path"].read_text())
    assert art["queries_fingerprint"] == "new-fp"
    assert art["doc_vectors"] == 39210 and art["pin_documents"] == _NoisePin.PIN_DOCUMENTS
    assert min(m["n"] for m in art["metrics"].values()) >= R.MIN_FLOOR_SAMPLES
    assert floor_env["said"] == ["Regression floor re-measured"]


def test_a_thin_full_refresh_publishes_nothing_and_spends_the_fingerprint(floor_env, monkeypatch):
    """Clause 4 through the real arm path, and the other half of clause 3:
    a measurement below MIN_FLOOR_SAMPLES is not published, keeps the old
    artifact, says "too few samples" — and, being a measurement, spends the
    fingerprint exactly as it always did."""
    _noise_health(monkeypatch, 39210)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin())

    def arm(tree, label, env, **kw):
        if not label.endswith("trial-0"):
            return None       # the arm died (rc != 0), exactly as `_run_arm` returns
        return {"overall": {"doc_hit_rate": 0.6}, "corpus_ok": True, "corpus": {},
                "n_records": 81, "empty_doc_queries": []}
    monkeypatch.setattr(R, "_run_arm", arm)

    row = R.refresh_stale_floor()
    assert row["ok"] is False and row["env_failure"] is False
    assert "too few samples per metric (1 < 3)" in row["error"]
    assert row["doc_vectors"] == 39210 and row["pin_documents"] == _NoisePin.PIN_DOCUMENTS
    assert json.loads(floor_env["path"].read_text())["queries_fingerprint"] == "old-fp", \
        "below MIN_FLOOR_SAMPLES the floor must not be published"
    assert R.refresh_stale_floor() is None, "a measurement this thin still spends the fingerprint"


# ---------------------------------------------------------------------------
# The spend has a cadence now, and the cadence is a constant (#1844)
# ---------------------------------------------------------------------------
#
# Spending a fingerprint used to be permanent for exactly as long as the ledger
# remembered the row, and the length of that memory was the retry rhythm: at the
# 89.8 rows/hour measured on 2026-09-29 the guard's 4000-row window forgot a
# fingerprint in ~44 h regardless of the floor's age, while inside the window it
# refused forever. Live instance: fingerprint 045dbbf05ffe spent by an
# ok:false / no-env_failure row at 2026-09-28T16:14:59Z with the published floor
# still stamped 2026-09-22T01:20:36Z. Both directions are now decided by
# FLOOR_RETRY_INTERVAL_S — one week — read off the published artifact's own
# `measured_at` (the ledger has no successful row to read it from: all four
# `noise_refreshed` rows on this box are ok:false).

def _past_the_interval() -> float:
    """One day past `FLOOR_RETRY_INTERVAL_DAYS` — the age that makes a
    timestamp, or an attempt, unambiguously outside the retry interval."""
    return (R.FLOOR_RETRY_INTERVAL_DAYS + 1) * 86400


def _stamp(seconds_ago: float) -> str:
    """An ISO-8601 `Z` stamp `seconds_ago` in the past, exactly as
    `state.now_iso()` and `measure_noise` write them."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))


def _old_floor(floor_env, *, with_stamp=True):
    """Publish a floor measured a day past the retry interval, on the stale
    fingerprint. Returns the artifact's exact bytes for a restore comparison."""
    doc = {"queries_fingerprint": "old-fp", "metrics": {"doc_hit_rate": {"stdev": 0.01}}}
    if with_stamp:
        doc["measured_at"] = _stamp(_past_the_interval())
    text = json.dumps(doc, indent=2)
    floor_env["path"].write_text(text)
    return text


def _spent_row(floor_env, *, seconds_ago: float) -> dict:
    row = {"event": "noise_refreshed", "ok": False, "queries_fingerprint": "new-fp",
           "error": "too few samples per metric (1 < 3)"}
    if seconds_ago is not None:
        row["created_at"] = _stamp(seconds_ago)
    floor_env["events"].append(row)
    return row


def test_a_spent_fingerprint_is_retried_once_the_published_floor_is_past_the_interval(
        floor_env, monkeypatch):
    """Clause 1: the row that spent the fingerprint no longer blocks a
    re-measure by itself. Floor older than the interval AND the spend older
    than the interval -> the measurement runs and appends its own row."""
    _old_floor(floor_env)
    _spent_row(floor_env, seconds_ago=_past_the_interval())
    monkeypatch.setattr(R, "measure_noise", _measured(5))

    row = R.refresh_stale_floor()

    assert row is not None and row["ok"] is True, \
        "a week-old floor must be re-measurable despite the spent fingerprint"
    refreshes = [e for e in floor_env["events"] if e["event"] == "noise_refreshed"]
    assert len(refreshes) == 2 and refreshes[-1]["queries_fingerprint"] == "new-fp"
    assert json.loads(floor_env["path"].read_text())["queries_fingerprint"] == "new-fp"


def test_a_floor_measured_inside_the_interval_is_not_retried_however_old_the_spend(
        floor_env, monkeypatch):
    """Clause 2, first half: a fresh floor is nobody's business. The spend row
    is older than the interval here, so only the floor's own age can stop
    this — which is what keeps the extra attempt off every drained run."""
    floor_env["path"].write_text(json.dumps(
        {"queries_fingerprint": "old-fp", "metrics": {},
         "measured_at": _stamp(3600)}))
    _spent_row(floor_env, seconds_ago=_past_the_interval())
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail(
        "re-measured a floor published an hour ago"))

    assert R.refresh_stale_floor() is None
    assert len([e for e in floor_env["events"] if e["event"] == "noise_refreshed"]) == 1


def test_a_spend_inside_the_interval_bounds_the_extra_attempt_to_one(
        floor_env, monkeypatch):
    """Clause 2, second half: the floor IS old enough, so the only thing left
    stopping a second nine-arm measurement this interval is the attempt itself."""
    _old_floor(floor_env)
    _spent_row(floor_env, seconds_ago=3600)      # this interval's attempt, already taken
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail(
        "took a second attempt inside the retry interval"))

    assert R.refresh_stale_floor() is None


def test_an_attempt_inside_the_interval_is_still_counted_once_it_leaves_the_recent_window(
        floor_env, monkeypatch):
    """Clause 2's bound holds across a long ledger, which is the whole point of
    scanning past the guard's old 4000-row window. `read_events` returns
    `rows[-limit:]`, so this spend row is 5,000 rows from the end and INVISIBLE
    to the old guard: the run that forgot it re-measured on every drained run,
    at a cadence set by how fast unrelated jobs write rows."""
    _old_floor(floor_env)
    spend = _spent_row(floor_env, seconds_ago=7200)
    import scripts.automod.state as S
    ledger = [{"event": "gate", "n": i} for i in range(5000)]
    ledger.insert(0, spend)
    monkeypatch.setattr(S, "read_events",
                        lambda limit=100, **kw: ledger[-limit:] if limit else ledger)
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail(
        "re-measured a fingerprint whose last attempt is two hours old, 5000 rows down"))

    assert R.refresh_stale_floor() is None


def test_an_artifact_stamping_nothing_is_fresh_and_never_retried(floor_env, monkeypatch):
    """Clause 3: an age the artifact never stated is read as FRESH. The spend
    here is well past the interval, so only the missing `measured_at` can be
    what stops the measurement — the reason the `floor_env` fixture and
    `test_a_thin_full_refresh_publishes_nothing_and_spends_the_fingerprint`
    keep passing with this guard weakened."""
    _old_floor(floor_env, with_stamp=False)
    _spent_row(floor_env, seconds_ago=_past_the_interval())
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail(
        "retried a floor whose age is unknown"))

    assert R.refresh_stale_floor() is None


def test_an_unparseable_stamp_is_fresh_too(floor_env, monkeypatch):
    """Clause 3's other reading: a `measured_at` that cannot be parsed is an
    age nobody may infer, so it is not treated as a very old one."""
    floor_env["path"].write_text(json.dumps(
        {"queries_fingerprint": "old-fp", "metrics": {}, "measured_at": "last tuesday"}))
    _spent_row(floor_env, seconds_ago=_past_the_interval())
    monkeypatch.setattr(R, "measure_noise", lambda *a, **kw: pytest.fail(
        "inferred an age from an unparseable measured_at"))

    assert R.refresh_stale_floor() is None


def test_a_retried_thin_measurement_publishes_nothing_and_spends_the_interval_again(
        floor_env, monkeypatch):
    """Clause 4: what the weakened guard is for. The retry runs the real arm
    path, comes back under MIN_FLOOR_SAMPLES, publishes nothing, restores the
    previous artifact byte for byte, and the attempt it just made is what
    stops the next drained run — one extra attempt per interval, not one."""
    before = _old_floor(floor_env)
    _spent_row(floor_env, seconds_ago=_past_the_interval())
    _noise_health(monkeypatch, 39210)
    monkeypatch.setattr(R, "PinnedCorpus", lambda workdir, **kw: _NoisePin())
    arms: list = []

    def arm(tree, label, env, **kw):
        arms.append(label)
        if not label.endswith("trial-0"):
            return None
        return {"overall": {"doc_hit_rate": 0.6}, "corpus_ok": True, "corpus": {},
                "n_records": 81, "empty_doc_queries": []}
    monkeypatch.setattr(R, "_run_arm", arm)

    row = R.refresh_stale_floor()

    assert row is not None and row["ok"] is False and row["env_failure"] is False, \
        "the retry had to run the measurement to come back this thin"
    assert len(arms) == 9, f"all nine arms ran: {arms}"
    assert "too few samples per metric (1 < 3)" in row["error"]
    assert R.MIN_FLOOR_SAMPLES == 3
    assert floor_env["path"].read_text() == before, \
        "the previous artifact comes back byte for byte, stamp included"
    assert floor_env["said"] == ["Regression floor is stale"]
    assert R.refresh_stale_floor() is None, "the attempt just taken is this interval's one"



def test_the_refresh_runs_only_from_a_drained_run_holding_the_lock(monkeypatch):
    """Clause 3's other half: the refresh is reached only from `run_pending`
    inside `regression.lock` after the queue drains — and NOT when the last
    check requested a rollback, which lets the guardian act first."""
    import scripts.automod.state as S
    trace: list = []

    class _FakeLock:
        def __init__(self, *a, **kw):
            pass

        def acquire(self):
            trace.append("lock")
            return self

        def release(self):
            trace.append("unlock")

    monkeypatch.setattr(S, "Lock", _FakeLock)
    monkeypatch.setattr(R, "sweep_stale_scratch", lambda: trace.append("sweep"))
    monkeypatch.setattr(R, "_arm_watchdog", lambda c: None)
    monkeypatch.setattr(R, "_disarm_watchdog", lambda: None)
    monkeypatch.setattr(R, "refresh_stale_floor", lambda: trace.append("refresh") or None)

    monkeypatch.setattr(R, "pending_promotions", lambda: [])
    R.run_pending()
    assert trace == ["lock", "sweep", "refresh", "unlock"], \
        "the refresh runs inside the regression lock, after the queue drains"

    trace.clear()
    queue: list = [[{"commit": "a" * 40, "parent": "b" * 40}], []]
    monkeypatch.setattr(R, "pending_promotions", lambda: queue.pop(0) if queue else [])
    monkeypatch.setattr(R, "check_promotion",
                        lambda item, stage: trace.append("checked") or {"status": "measured",
                                                                        "regressed": True})
    out = R.run_pending()
    assert out and out[-1]["regressed"] is True
    assert "refresh" not in trace, "a requested rollback precedes the floor refresh"


# ── #2358: the two counterfactual audit keys cannot reach a promotion ──────────
#
# `eval/run_eval.py` now writes `counterfactual_unverified_pairs` and
# `counterfactual_axis_size` into `summary.overall` on every nightly. The ruling that
# let them in (#2187 owed entry 2, 2026-10-07) was "a REPORTED, non-gating field
# only", so what has to be true is not that someone remembered to ignore them but
# that the comparison cannot see them. It cannot structurally: the promotion gate
# compares an explicit allowlist — `FACT_LAYER_METRICS`, three names — not the keys an
# artifact happens to carry, so a new key of any name is outside the comparison
# whatever its value. That is what these two nodes pin, at the seam where the gate
# lives rather than in the file that writes the fields.

def test_the_fact_layer_allowlist_is_still_exactly_three_names():
    """The allowlist #2358's non-gating ruling leans on: three metrics, no more.

    `counterfactual_unverified_pairs` and `counterfactual_axis_size` are absent by
    construction, and a run carrying them is scored on `entity_hit_rate`,
    `entity_recall_avg` and `fact_entity_recall_avg` — the same three it was scored
    on before either key existed. Pinned as a set equality on purpose: an allowlist
    this a report can add to is not a bound, and the first metric added for its
    name rather than for what it measures is the day "reported, not gated" stops
    being a property of the code.
    """
    assert set(R.FACT_LAYER_METRICS) == {
        "entity_hit_rate", "entity_recall_avg", "fact_entity_recall_avg"}
    for key in ("counterfactual_unverified_pairs", "counterfactual_axis_size",
                "counterfactual_moved_rate", "counterfactual_pinned_rate"):
        assert key not in R.FACT_LAYER_METRICS, key
        assert key not in R.ARMED_METRICS, key


def test_a_run_reporting_39_unverified_pairs_gates_nothing():
    """The worst value the new field can hold moves no verdict at all.

    Baseline reports a clean audit (0 of 39), the candidate reports every one of the
    39 entity-axis swaps unverified against a graph that pruned the canonicals the
    frozen plan names — the August 2026 state that cost 12 days of silent eval — and
    every armed metric is identical, so the ONLY difference between the two summaries
    is the audit. `evaluate` must not call that a regression: the pairs are frozen,
    so this reading indicts the graph, not the diff under test, and a gate that
    blocked on it would block every round until a human re-pointed the plan.
    Reporting it is #2358; letting it decide anything is owed ruling 1, not this diff.
    """
    clean = base(**{"counterfactual_unverified_pairs": 0,
                    "counterfactual_axis_size": 39})
    broken = base(**{"counterfactual_unverified_pairs": 39,
                     "counterfactual_axis_size": 39})
    regressed, reasons, _ = R.evaluate(broken, clean, ZERO_NOISE)
    assert not regressed, reasons
    assert reasons == []
    # Control: the same two summaries, differing now in one ALLOWED metric, do
    # regress — so the node above passes because the field is unread, not because
    # `evaluate` never flags anything.
    regressed, _, _ = R.evaluate(base(**{"counterfactual_unverified_pairs": 0,
                                         "counterfactual_axis_size": 39,
                                         "entity_hit_rate": 0.45}),
                                 clean, ZERO_NOISE)
    assert regressed


def test_the_recorder_stays_off_the_promotion_path_and_the_bound_is_untouched():
    """#3304 clause 5: the recorder observes the ledger, it does not gate anything,
    and refreshing a maximum never moved the ceiling.

    Three separate properties, one node each is overkill for a diff this size:

    * **The bound did not move.** `LATENCY_BUDGET_MS` is asserted by VALUE and by
      the bytes of the line that no clause asked to change: `nightly` 4,800.0 with
      its pre-wipe citation intact, and the `paired_check` entry still `1600.0`.
      The paired line's COMMENT did change — clause 3 requires the new publication
      stamp beside the budget, and clause 5 requires the bound unchanged, so the
      number and the comment are pinned apart rather than conflated into one
      "byte-identical" claim that could not be true of both.
    * **The recorder is not wired into this suite.** These two files may name the
      probe in prose (they must, or the provenance would be a mystery), but neither
      imports it, exec's it, nor reads its exit code — importing it here would make
      a ledger-reading job part of the suite that `tests/conftest.py:93` points at a
      scratch dir, which is precisely the vacuous-green test the ruling refused.
    * **Nothing in the promotion path reads it.** No file under `scripts/automod/`
      or `workers/` mentions it at all, so no gate rung, landing decision or
      rollback path can be gated on a measurement the gate cannot re-run.

    `test_no_recorded_run_reads_over_budget` above is unchanged by this diff and
    still passes in a throwaway detached worktree off the base commit
    (`git worktree add --detach ~/lloyd-work/check-$ HEAD`, then
    `.venvs/lloyd/bin/python -m pytest tests/test_automod_regression.py
    tests/test_automod_doc_claims.py -q` → 214 passed), which is the check that
    proves the refresh did not quietly retune the one ceiling assertion the suite
    has.
    """
    here = Path(__file__)
    repo = here.parent.parent
    # The recorder's name is spelled in pieces, twice over in places, so that this
    # node does not match itself: its own source has to mention the probe to forbid
    # mentioning it, and a check that trips over its own literals is a check that can
    # never live in the file it guards.
    probe = "published_maxima_" + "probe"

    def _folds(node):
        """Every string an expression can denote, with literal `+` folded.

        Needed because the execution this rail exists to refuse does not have to
        spell the script's name in one piece: `subprocess.run(["python",
        "scripts/maintenance/published_maxima_" + "probe.py"])` is a concatenation of
        two literals, and a scan that reads each `ast.Constant` on its own sees two
        harmless fragments and calls it green. Folding is syntactic only (literals,
        adjacent f-string parts, `+` of the above, and list/tuple/set/dict element
        lists) — it is not trying to evaluate Python, only to close the split-literal
        gap a grep would leave open.
        """
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.JoinedStr):
            out = set()
            for part in node.values:
                out |= _folds(part)
            return out
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return {l + r for l in _folds(node.left) for r in _folds(node.right)}
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out = set()
            for elt in node.elts:
                out |= _folds(elt)
            return out
        if isinstance(node, ast.Dict):
            out = set()
            for val in node.values:
                out |= _folds(val)
            return out
        return set()

    def _mentions(path, calls_only):
        """Places in `path` where the recorder is named by CODE, not by prose.

        Two strictness levels, because the two halves of the clause need different
        things. For the promotion path (`calls_only=False`) any string constant or
        dotted name anywhere in the module is refused, comments excluded — a module
        under `scripts/automod/` has no legitimate reason to hold the recorder's name
        in data, so a wide net costs nothing and catches `argv = [PROBE]` built
        outside the call. For the two suite files (`calls_only=True`) a *needle list*
        of figure names is legitimate data and must not be refused, so what is refused
        is a folded mention appearing inside a call — an import, an exec, a
        `subprocess.run`, a `spec_from_file_location` — plus any import of it. A
        comment or a docstring may name it anywhere: clause 3 REQUIRES
        `automod_regression.py` to carry this very name in its provenance comment, and
        a first draft of this rail grepped raw text and failed on that requirement.
        """
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        prose_lines = {ln.start[0] for ln in tokenize.generate_tokens(
            io.StringIO(text).readline) if ln.type == tokenize.COMMENT}
        prose_lines |= {n for node in ast.walk(tree)
                        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                             ast.AsyncFunctionDef))
                        for n in (range(node.body[0].lineno, node.body[0].end_lineno + 1)
                                  if isinstance(node.body[0], ast.Expr)
                                  and ast.get_docstring(node) is not None else range(0))}
        bad = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.ImportFrom) and probe in (node.module or "")) or (
                    isinstance(node, ast.Import)
                    and any(probe in (a.name or "") for a in node.names)):
                bad.append(f"{path.name}:{node.lineno} imports the recorder")
                continue
            if getattr(node, "lineno", None) in prose_lines:
                continue
            if calls_only and not isinstance(node, ast.Call):
                continue
            # A `Call` is folded from its ARGUMENTS, not from itself: `_folds` of the
            # call node would be the empty set, and a first draft written that way
            # left `subprocess.run(["python", "…/published_maxima_" + "probe.py"])`
            # green — the exact hole the gate's review named.
            cands = set()
            if isinstance(node, ast.Call):
                for arg in node.args:
                    cands |= _folds(arg)
                for kw in node.keywords:
                    cands |= _folds(kw.value)
            else:
                cands = _folds(node)
            hit = next((v for v in cands if probe in v), None)
            if hit is not None:
                bad.append(f"{path.name}:{node.lineno} names the recorder in code "
                           f"({hit[:60]!r})")
        return bad

    # The two suite files that could pull the recorder into a gate run. Doing it
    # there would be vacuously green, because `tests/conftest.py:93` points
    # `LLOYD_AUTOMOD_STATE` at a scratch dir: the probe would read an empty ledger,
    # print n=0, and check nothing — the failure mode that made the recorder a
    # scheduled job rather than a test.
    suite_bad = (_mentions(here, calls_only=True)
                 + _mentions(here.parent / "test_automod_doc_claims.py", calls_only=True))
    assert not suite_bad, (
        f"the suite executes or imports the recorder: {suite_bad} — it must be named "
        "only in prose, or the drift alarm goes green on an empty ledger")

    # And nothing on the promotion path: no gate rung, landing decision or rollback
    # may depend on a measurement the gate itself cannot re-run.
    path_bad = [m for rel in ("scripts/automod", "workers")
                for p in (repo / rel).rglob("*.py") for m in _mentions(p, calls_only=False)]
    assert not path_bad, (
        f"the promotion path runs the recorder: {path_bad} — it is an observation, "
        "never a gate")

    assert R.LATENCY_BUDGET_MS == {"nightly": 4800.0, "paired_check": 1600.0}
    src = Path(R.__file__).read_text(encoding="utf-8")
    block = src[src.index("LATENCY_BUDGET_MS = {"):src.index("\n}\n") + 3]
    assert '"nightly": 4800.0,          # worst ever 4,408.0 (nightly-20260904-060219, pre-wipe)' in block, (
        "the nightly budget line changed, including its comment: that figure is a "
        "human's re-derivation and no part of #3304 touches it")
    paired_line = next(ln for ln in block.splitlines() if '"paired_check"' in ln)
    assert paired_line.split("#")[0].strip().endswith("1600.0,"), (
        f"the paired_check bound moved: {paired_line!r}")
    assert "2026-12-14T15:42Z" in paired_line and "1,551.7" in paired_line, (
        "the budget line lost the stamp of the publication it publishes beside it")
    assert "1,160.2" in paired_line, (
        "the budget line dropped the retirement #5208 published over")
    assert "905.3" in paired_line, (
        "the budget line dropped the retired publication it is a refresh OF")
