"""The grader's agreement with itself, where the rung holds two grades of one head
(2026-12-24, finding 9). Recorded on the review row; it decides nothing."""
from __future__ import annotations

from scripts.automod import review as RV
from tests.test_automod_ar_review_prefetch_join import (  # noqa: F401 — `armed` is a fixture
    MET, RED, _Gate, _Grader, _after_grader, _on_red, _reviews, armed)

UNMET = {**MET, "clauses": [{**MET["clauses"][0], "verdict": "unmet"}]}


def test_two_grades_of_one_head_record_how_they_agree(armed):
    grader = _Grader({"ok": True, "structured": _on_red(RED[0])},
                     {"ok": True, "structured": UNMET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    rev = _reviews(armed["events"])[0]
    assert rev["self_agreement"] == {"other_session": "sess_1", "decisions": ["pass", "refuse"],
                                     "decision_agrees": False, "clauses_agree": 0, "clauses": 1}
    assert rev["blocking"] is True, "the record changes no verdict: the serial grade decides"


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
