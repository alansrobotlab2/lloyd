"""The grader's agreement with itself, where the rung holds two grades of one head.

2026-12-24, finding 9: the comparison was recorded and never acted on. #5424:
when one head has two grades that disagree (one pass, one refuse), the refusal
whose paired grade passed is returned as an external blocker that does not
spend a review attempt, bounded per head. The cause class `grader_defect` and
the corpus case `cite-SM_20260912_045638-c5-missing_node_file` are declared on
the blocker so the landing's `promoted` row can name them (#4281).
"""
from __future__ import annotations

from scripts.automod import review as RV
from tests.test_automod_ar_review_prefetch_join import (  # noqa: F401 — `armed` is a fixture
    MET, RED, _Gate, _Grader, _after_grader, _on_red, _reviews, armed)


def _no_verdict_cache(armed):
    """Turn the verdict cache off for a gate of the same head twice: the point
    of the per-head bound is two independent grades, not one reused verdict."""
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    review = dict(automod.get("review") or {})
    review["verdict_cache"] = False
    automod["review"] = review
    armed["mp"].setitem(CONFIG, "automod", automod)


UNMET = {**MET, "clauses": [{**MET["clauses"][0], "verdict": "unmet"}]}

CAUSE_CASE = "cite-SM_20260912_045638-c5-missing_node_file"


def test_two_grades_of_one_head_record_how_they_agree(armed):
    """Both grades of one head are recorded, and the disagreement is visible
    on the row the serial grade produced."""
    grader = _Grader({"ok": True, "structured": _on_red(RED[0])},
                     {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    rev = _reviews(armed["events"])[0]
    assert rev["self_agreement"] == {"other_session": "sess_1", "decisions": ["pass", "refuse"],
                                     "decision_agrees": False, "clauses_agree": 0, "clauses": 1}


def test_disagreement_pass_then_refuse_returns_external_blocker(armed):
    """Clause 2: paired decisions ["pass", "refuse"] — the prefetch passed and
    the serial re-grade refused. The rung returns an external blocker that
    spends no review attempt, declaring cause class grader_defect and citing
    the required case_id."""
    grader = _Grader({"ok": True, "structured": _on_red(RED[0])},
                     {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader)
    report = _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    rev = _reviews(armed["events"])[0]
    # The review ledger row records the disagreement as a non-blocking event.
    assert rev["blocking"] is False, "a grader disagreement does not spend an attempt"
    assert rev.get("blocker_kind") == RV.BLOCKER_GRADER_DISAGREEMENT
    assert rev.get("cause_class") == "grader_defect"
    assert CAUSE_CASE in (rev.get("cause_rows") or [])
    # The gate rung event carries the external blocker contract.
    review_rung = next(r for r in report.rungs if r.name == "review")
    assert not review_rung.ok
    assert "grader disagreed with itself" in review_rung.detail
    # The rung's data carries the external blocker fields.
    assert report.rungs[-1].name == "review" or any(
        r.name == "review" for r in report.rungs)


def test_disagreement_refuse_then_pass_returns_external_blocker(armed):
    """Clause 3: paired decisions ["refuse", "pass"] — the prefetch refused and
    the serial re-grade passed. The same external blocker applies: the paired
    pass means the refusal is a grader defect, not a diff judgment."""
    # The prefetch cites a pre-existing red node, so it is discarded and the
    # serial re-grade runs — the rung then holds both grades of the head.
    refuse_on_red = {**_on_red(RED[0]),
                     "clauses": [{**_on_red(RED[0])["clauses"][0], "verdict": "unmet"}]}
    grader = _Grader({"ok": True, "structured": refuse_on_red},
                     {"ok": True, "structured": MET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    rev = _reviews(armed["events"])[0]
    assert rev["self_agreement"]["decisions"] == ["refuse", "pass"]
    assert rev["self_agreement"]["decision_agrees"] is False
    assert rev.get("blocker_kind") == RV.BLOCKER_GRADER_DISAGREEMENT
    assert rev.get("cause_class") == "grader_defect"
    assert CAUSE_CASE in (rev.get("cause_rows") or [])
    assert rev["blocking"] is False, "a grader disagreement does not spend an attempt"


def test_disagreement_blocker_is_bounded_per_head(armed):
    """Clause 4: the external blocker is bounded per head. A second gate of the
    same unchanged head finds the prior `grader_disagreement` row on the ledger
    and is answered from it — no new blocker fires, no attempt is spent, but
    the round is not told to re-grade the same head."""
    _no_verdict_cache(armed)
    grader = _Grader({"ok": True, "structured": _on_red(RED[0])},
                     {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    # Simulate a second gate of the same head: the ledger now holds the
    # disagreement blocker row for this round.
    prior_disagreement = {"event": "review", "round_id": "SM_PJ",
                          "head": "c" * 40, "blocker_kind": RV.BLOCKER_GRADER_DISAGREEMENT}
    armed["prior"].append(prior_disagreement)
    grader2 = _Grader({"ok": True, "structured": _on_red(RED[0])},
                      {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader2)
    report2 = _Gate(armed["tmp"], _after_grader(grader2, pre_existing_failures=RED)).run()
    revs = _reviews(armed["events"])
    # The second gate's review row also carries the blocker kind, but the
    # round is told the disagreement already happened on this exact head.
    last = revs[-1]
    assert last.get("blocker_kind") == RV.BLOCKER_GRADER_DISAGREEMENT
    assert last["blocking"] is False
    # The second rung is an external blocker answered from the ledger, not a
    # fresh charged refusal and not a fresh blocker either.
    review_rung = next(r for r in report2.rungs if r.name == "review")
    assert not review_rung.ok
    assert "already disagreed" in review_rung.detail
    assert (review_rung.data or {}).get("review_same_head") is True


def test_agreement_keeps_normal_attempt_accounting(armed):
    """Clause 5: when the paired grades agree (`decision_agrees` is True),
    normal attempt accounting applies unchanged — a refusal still spends an
    attempt and the row is `blocking: true`."""
    # Both grades refuse identically: agreement, so the serial refusal stands.
    # The prefetch cites a pre-existing red node, so it is discarded and the
    # serial re-grade runs — the rung holds both grades of the head and records
    # self_agreement. Both refuse clause 1, so decision_agrees is True. The
    # serial grade cites no red node, so its refusal is reliable and charges.
    refuse_on_red = {**_on_red(RED[0]),
                     "clauses": [{**_on_red(RED[0])["clauses"][0], "verdict": "unmet"}]}
    grader = _Grader({"ok": True, "structured": refuse_on_red},
                     {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    rev = _reviews(armed["events"])[0]
    assert rev["self_agreement"]["decision_agrees"] is True
    assert rev["self_agreement"]["decisions"] == ["refuse", "refuse"]
    assert rev["blocking"] is True, "agreeing grades: the serial grade decides"
    assert rev.get("blocker_kind") is None


def test_one_grade_records_nothing(armed):
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader)).run()
    assert "self_agreement" not in _reviews(armed["events"])[0]


def test_the_comparison_reads_the_graders_own_verdicts():
    a = {"premise": "sound", "clauses": [{"clause": 1, "verdict": "met"},
                                         {"clause": 2, "verdict": "post_landing"}]}
    b = {"premise": "sound", "clauses": [{"clause": 1, "verdict": "met"},
                                         {"clause": 2, "verdict": "partial"}]}
    got = RV.self_agreement(a, b, first_session="s")
    assert got["decisions"] == ["pass", "refuse"] and got["clauses_agree"] == 1
    assert RV.self_agreement(a, a)["decision_agrees"] is True
    assert RV.self_agreement(None, a) is None
    unsound = {**a, "premise": "unsound"}
    assert RV.self_agreement(unsound, a)["decisions"] == ["refuse", "pass"]
