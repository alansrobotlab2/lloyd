"""An operator hold refuses the review BEFORE the tests rung (2026-12-24, finding 4).

The hold was read only at dispatch, after the tests rung: four rounds re-gated 3-6
times each within minutes of a long hold, every attempt spending a tests run on a
grade that could not happen, and all four were abandoned with green tests. The
ladder fixture is the one `test_automod_ar_review_prefetch_join.py` builds.
"""
from __future__ import annotations

from scripts.automod import review as RV
from tests.test_automod_ar_review_prefetch_join import (  # noqa: F401 — `armed` is a fixture
    _Gate, _Grader, _green, _reviews, armed)


def _ran_tests():
    seen = {"tests": 0}

    def tests(g):
        seen["tests"] += 1
        return True, "pytest passed", {"passed": 1}
    return seen, tests


def test_a_held_pool_refuses_the_review_before_the_tests_run(armed):
    armed["mp"].setattr(RV, "operator_hold_armed", lambda: "alan")
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    seen, tests = _ran_tests()
    report = _Gate(armed["tmp"], tests).run()
    assert report.ok is False
    assert seen["tests"] == 0, "no tests run is spent on a round that cannot be graded"
    assert grader.calls == []
    last = report.rungs[-1]
    assert last.name == "review" and last.ok is False
    assert last.data["blocker_kind"] == "operator_hold" and last.data["external_blocker"] is True
    assert last.data["retry_after_s"] == 1800 and last.data["operator_hold"] == "alan"
    assert "tests" not in [r.name for r in report.rungs]
    assert _reviews(armed["events"]) == [], "no grade, so no review row"


def test_no_hold_runs_the_ladder_as_before(armed):
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    seen, tests = _ran_tests()
    assert _Gate(armed["tmp"], tests).run().ok
    assert seen["tests"] == 1


def test_a_round_that_owes_no_grade_is_not_held(armed):
    """An answer from the ledger (here the hard cap) needs no grader, so a hold is
    nothing to wait for: the tests run and the rung answers as it always did."""
    armed["mp"].setattr(RV, "operator_hold_armed", lambda: "alan")
    armed["prior"].extend({"event": "review", "round_id": "SM_PJ", "ok": True,
                           "blocking": False, "head": f"{i}" * 40} for i in range(5))
    seen, tests = _ran_tests()
    report = _Gate(armed["tmp"], tests).run()
    assert seen["tests"] == 1
    assert report.rungs[-1].data.get("blocker_kind") != "operator_hold"


def test_switched_off_the_hold_is_read_at_dispatch_only(armed):
    from app.config import CONFIG
    automod = dict(CONFIG["automod"])
    automod["review"] = {**(automod.get("review") or {}), "hold_precheck": False}
    armed["mp"].setitem(CONFIG, "automod", automod)
    armed["mp"].setattr(RV, "operator_hold_armed", lambda: "alan")
    armed["mp"].setattr(RV, "grade", _Grader())
    seen, tests = _ran_tests()
    _Gate(armed["tmp"], tests).run()
    assert seen["tests"] == 1
