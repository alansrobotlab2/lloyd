"""A re-triaged item is told why its last round failed, and asked to change the contract.

The 2026-12-23 triage review: of 135 spent re-triage marks in 30 d, 54 carried
nothing but the old clause list though the ledger held the round's not-met
clause outcomes, failing rung or abort reason; the second triage re-confirmed
103 of 134 with the same or more clauses, and those rounds promoted 50% against
63% first time. `backlog.last_round_failure_summary` reads that account off the
ledger and `autotriage._origin_block` puts it in front of the second triage.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import autotriage as M


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    S.ledger_rows_reset()
    B._derived_cache.clear()
    return d


def write_item(d, item_id):
    created = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    fm = {"status": "draft", "priority": "medium", "created": created, "board": "lloyd",
          "tags": ["backlog", B.RETRIAGE_TAG]}
    (d / f"{item_id}-item.md").write_text(
        f"---\n{yaml.dump(fm)}---\n\n# Item {item_id}\n\nDo it.\n", encoding="utf-8")


def _ev(**row):
    S.append_event(row, path=S.LEDGER_PATH)


def _failed_round(iid=7, rid="SM_1"):
    _ev(event="backlog_implement", item_id=iid, phase="started", round_id=rid, ts=100.0)
    _ev(event="gate", round_id=rid, rung="tests", ok=False, ts=110.0,
        detail="2 of 2 failures are new in this round",
        new_failures=["tests/test_x.py::test_a", "tests/test_x.py::test_b"])
    _ev(event="round_aborted", round_id=rid, ts=115.0,
        reason="Clause 2 is under-specified: no test can observe the nightly job")
    _ev(event="backlog_implement", item_id=iid, phase="finished", round_id=rid, ts=120.0,
        stop_reason="end_turn", num_turns=33,
        outcome={"clause_outcomes": [
            {"clause": 1, "outcome": "met", "evidence": "tests/test_x.py::test_a"},
            {"clause": 2, "outcome": "not_met", "evidence": "needs the nightly run"}]})


def test_no_round_on_record_is_an_empty_summary():
    assert B.last_round_failure_summary(7) == {}
    assert B.failure_summary_text({}) == ""


def test_the_summary_names_rung_failures_clauses_and_abort_reason():
    _failed_round()
    s = B.last_round_failure_summary(7)
    assert s["round_id"] == "SM_1"
    assert s["failing_rung"] == "tests"
    assert s["new_failures"] == ["tests/test_x.py::test_a", "tests/test_x.py::test_b"]
    assert s["clauses"] == [{"clause": 2, "verdict": "not_met", "note": "needs the nightly run"}]
    assert "under-specified" in s["abort_reason"]
    assert s["external"] is False
    assert s["stop_reason"] == "end_turn" and s["num_turns"] == 33


def test_the_review_verdicts_win_over_the_turns_own_outcomes():
    _failed_round()
    _ev(event="review", round_id="SM_1", ts=118.0, ok=True, blocking=True,
        findings="clause 1 has no test node",
        clauses=[{"clause": 1, "verdict": "partial", "note": "no node"},
                 {"clause": 2, "verdict": "met", "note": ""}])
    s = B.last_round_failure_summary(7)
    assert s["clauses"] == [{"clause": 1, "verdict": "partial", "note": "no node"}]


def test_an_external_block_is_marked_external():
    _ev(event="backlog_implement", item_id=8, phase="started", round_id="SM_2", ts=10.0)
    _ev(event="gate", round_id="SM_2", rung="preflight", ok=False, ts=11.0,
        external_blocker="live tree dirty", blocker_kind="operator_hold")
    s = B.last_round_failure_summary(8)
    assert s["external"] is True and s["blocker_kind"] == "operator_hold"
    assert "EXTERNAL" in B.failure_summary_text(s)


def test_a_failed_landing_reads_as_the_land_rung():
    _ev(event="backlog_implement", item_id=9, phase="started", round_id="SM_3", ts=10.0)
    _ev(event="gate", round_id="SM_3", rung="drill", ok=True, ts=11.0)
    _ev(event="land_failed", round_id="SM_3", ok=False, external_blocker=True, ts=12.0,
        detail="fast-forward failed")
    s = B.last_round_failure_summary(9)
    assert s["failing_rung"] == "land" and s["external"] is True


def test_the_retriage_origin_carries_the_failure_and_the_prompt_asks_for_a_change(isolated):
    write_item(isolated, 7)
    _failed_round()
    _ev(event="backlog_retriage", item_id=7, round_id="SM_1", ts=130.0,
        outcome_detail="", previous_clauses=["a", "b"], clauses=[], unmet_twice=[])
    text = M.render_prompt(B.item_by_id(7), ledger=S.LEDGER_PATH)
    origin = text.split("<origin", 1)[1].split("</origin>", 1)[0]
    assert "why the last round failed:" in origin
    assert "failed at the `tests` rung" in origin
    assert "tests/test_x.py::test_a" in origin
    assert "2 not_met (needs the nightly run)" in origin
    assert "under-specified" in origin
    flat = " ".join(text.split())
    assert "Change the contract in response to it; do not re-issue it." in flat
    # The switch removes the line and nothing else.
    off = M.render_prompt(B.item_by_id(7), ledger=S.LEDGER_PATH, failure_summary=False)
    assert "why the last round failed:" not in off.split("</origin>", 1)[0]
    assert "RE-TRIAGED" in off


def test_a_contractless_mark_gets_no_failure_line(isolated):
    write_item(isolated, 7)
    _failed_round()
    _ev(event="backlog_retriage", item_id=7, round_id="", ts=130.0,
        kind=B.CONTRACTLESS_RETRIAGE_KIND, previous_clauses=[])
    origin = M.render_prompt(B.item_by_id(7), ledger=S.LEDGER_PATH).split("</origin>", 1)[0]
    assert "why the last round failed:" not in origin


def test_the_switch_rides_the_payload():
    import asyncio

    class Q:
        def __init__(self):
            self.payloads = []

        def enqueue(self, **kw):
            self.payloads.append(kw["payload"])
            return None

    q = Q()
    try:
        asyncio.run(M.enqueue_if_due(q, {"retriage_failure_summary": False, "max_inflight": 1}))
    except Exception:  # noqa: BLE001 - the work check after the enqueue is not under test
        pass
    assert q.payloads and q.payloads[0]["retriage_failure_summary"] is False
