"""An abandoned round's reason says what last judged it.

Finding 9 of the 2026-12-23 review, and the reaper half of the review-rung
report's finding 6: the reason was a fixed sentence — "no passed gate, no
unreviewed gate, no ungated work" — and `SM_20261222_013910` read "no passed
gate" beside `gate_ok: true`; and `_review_note` matched any failed review
rung, so 9 of 20 "the review rung sent the round back" abandons were a grader
that never ran.
"""

from __future__ import annotations

from workers.sources import autocode as I

RID = "SM_X"


def _ev(**kw):
    return {"round_id": RID, "ts": kw.pop("ts", 1.0), **kw}


def test_a_review_that_could_not_run_is_not_a_review_refusal():
    unreachable = _ev(event="gate", rung="review", ok=False, external_blocker=True,
                      detail="review could not run: review exceeded 600.0s")
    assert I._review_note([unreachable], RID) is None
    cause = I._abandon_cause(RID, [unreachable])
    assert "sent the round back" not in cause and "could not run" in cause


def test_a_graded_refusal_is_named_with_its_findings():
    graded = _ev(event="gate", rung="review", ok=False, review_retry=True, review_attempt=2,
                 review_findings="clause 2 has no test across the seam")
    assert I._review_note([graded], RID) is graded
    cause = I._abandon_cause(RID, [graded])
    assert "sent the round back (attempt 2)" in cause and "clause 2 has no test" in cause


def test_a_landing_failure_after_a_pass_is_not_no_passed_gate():
    rows = [_ev(event="gate", rung="drill", ok=True, ts=1.0),
            _ev(event="land_failed", ok=False, external_blocker=True,
                detail="fast-forward failed after rebasing and retesting", ts=2.0)]
    cause = I._abandon_cause(RID, rows)
    assert "its gate passed and its landing failed (outside the round)" in cause
    assert "no passed gate" not in cause


def test_the_rung_that_refused_is_named():
    rows = [_ev(event="gate", rung="preflight", ok=True, ts=1.0),
            _ev(event="gate", rung="tests", ok=False, ts=2.0,
                detail="1 of 1 failure(s) are new in this round")]
    assert I._abandon_cause(RID, rows) == ("its last gate refused at `tests`: 1 of 1 "
                                           "failure(s) are new in this round")
    assert I._abandon_cause(RID, []) == "no gate ever judged it"
