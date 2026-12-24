"""`implement_outcomes` derives its round tables once per ledger fingerprint.

The 2026-12-23 triage review measured `implement_outcomes` at ~4.5 s warm on
the live ledger: `_last_gate_per_round` sorted every gate row on each of ~122
calls inside one table, and `review_events_for_item` re-scanned every implement
and review row once per item. Both are now memoised against the same
fingerprint `_ledger_events` uses, so an append is seen on the next ask.
"""
from __future__ import annotations

import pytest

from scripts.automod import backlog as B, state as S


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    S.ledger_rows_reset()
    B._derived_cache.clear()
    yield
    B._derived_cache.clear()


def _ev(**row):
    S.append_event(row, path=S.LEDGER_PATH)


def _blocked_round(iid: int, rid: str, ts: float) -> None:
    _ev(event="backlog_implement", item_id=iid, phase="started", round_id=rid, ts=ts)
    _ev(event="gate", round_id=rid, rung="preflight", ok=False,
        external_blocker="live tree dirty", ts=ts + 1)
    _ev(event="backlog_implement", item_id=iid, phase="finished", round_id=rid,
        stop_reason="end_turn", num_turns=5, ts=ts + 2)


def test_last_gate_per_round_is_built_once_per_fingerprint(monkeypatch):
    for i in range(5):
        _blocked_round(100 + i, f"SM_{i}", 1000.0 + 10 * i)
    calls = {"n": 0}
    real = B._ledger_events

    def counting(ledger, event, **kw):
        if event == "gate":
            calls["n"] += 1
        return real(ledger, event, **kw)

    monkeypatch.setattr(B, "_ledger_events", counting)
    out = B.implement_outcomes(S.LEDGER_PATH)
    assert {v for v, _ in out.values()} == {"external"}
    first = calls["n"]
    assert first <= 2, "one build per merged/live pair, not one per item"
    B.implement_outcomes(S.LEDGER_PATH)
    assert calls["n"] == first, "a warm ask rebuilds nothing"


def test_an_append_is_seen_on_the_next_ask():
    _blocked_round(7, "SM_a", 1000.0)
    assert B._last_gate_per_round(S.LEDGER_PATH)["SM_a"]["rung"] == "preflight"
    _ev(event="gate", round_id="SM_a", rung="tests", ok=False, ts=2000.0)
    assert B._last_gate_per_round(S.LEDGER_PATH)["SM_a"]["rung"] == "tests"
    # The refusal landed after the turn had stopped, which reads as `incomplete`
    # (not `spent`) since the reaper learned to resume such a round; either way
    # the verdict moved off `external`, so the append was seen.
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "incomplete"


def test_a_caller_mutating_the_answer_cannot_poison_the_memo():
    _blocked_round(7, "SM_a", 1000.0)
    got = B._last_gate_per_round(S.LEDGER_PATH)
    got.clear()
    assert "SM_a" in B._last_gate_per_round(S.LEDGER_PATH)


def test_review_events_for_item_matches_a_plain_scan():
    _ev(event="backlog_implement", item_id=9, phase="started", round_id="SM_r1", ts=10.0)
    _ev(event="review", round_id="SM_r1", blocking=True, ts=11.0, clauses=[])
    _ev(event="review", round_id="SM_other", blocking=True, ts=12.0, clauses=[])
    _ev(event="backlog_retriage", item_id=9, ts=13.0)
    _ev(event="backlog_implement", item_id=9, phase="started", round_id="SM_r2", ts=14.0)
    _ev(event="review", round_id="SM_r2", blocking=False, ts=15.0, clauses=[])
    rows = B.review_events_for_item(S.LEDGER_PATH, 9)
    assert [r["round_id"] for r in rows] == ["SM_r2"], "only after the re-triage mark"
    assert B.review_events_for_item(S.LEDGER_PATH, 10) == []
