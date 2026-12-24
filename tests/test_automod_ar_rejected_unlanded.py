"""`rejected` with nothing landed and every reported clause `met` is not a clean close.

Review 2026-12-23, finding 3: of 25 `rejected` closes all-time, 13 reported every
clause met, and the last six (2026-11-25 .. 12-13) were `landed: false` with their
rounds abandoned unpromoted; for #4635 and #4651 the tests and review rungs passed
minutes after the close. The `unnecessary` arm already refused a verdict that
reports a clause met; `rejected` now refuses the all-met, unlanded shape too, and the
acceptance is re-derived from the clauses (`met`, landed false), which leaves the
item open for its landing instead of closing it `done` with the work discarded.
"""

from __future__ import annotations

from scripts.automod import backlog as B


def _outcome(verdicts, *, landed=False, summary="p50 412 ms -> 409 ms; inside the noise"):
    return B.parse_outcome({"acceptance": "rejected", "landed": landed, "deferred_to": [],
                            "spawned": [], "summary": summary,
                            "clause_outcomes": [{"clause": i + 1, "outcome": o,
                                                 "evidence": "t", "deferred_to": []}
                                                for i, o in enumerate(verdicts)]})


def test_all_met_with_nothing_landed_is_refused_and_rederived_as_met():
    out, why = B.settle_item_verdict(_outcome(["met", "met"]), landing_seen=False)
    assert "every reported clause is met" in why
    assert out["item_verdict_refused"] == "rejected"
    assert out["acceptance"] == "met" and out["landed"] is False


def test_a_clause_reported_not_met_keeps_the_rejection():
    parsed = _outcome(["met", "not_met"])
    assert B.settle_item_verdict(parsed, landing_seen=False) == (parsed, "")


def test_a_rejection_with_no_clauses_is_judged_on_its_summary_as_before():
    parsed = _outcome([])
    assert B.settle_item_verdict(parsed, landing_seen=False) == (parsed, "")


def test_the_unnecessary_arm_and_the_rejected_arm_now_agree_on_all_met():
    met = {"clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "t",
                                "deferred_to": []}]}
    for verdict in ("unnecessary", "rejected"):
        parsed = B.parse_outcome({"acceptance": verdict, "landed": False, "deferred_to": [],
                                  "spawned": [], "summary": "measured: nothing to gain here",
                                  **met})
        out, why = B.settle_item_verdict(parsed, landing_seen=False)
        assert why and out["acceptance"] == "met", verdict
