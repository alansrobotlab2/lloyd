"""Three small holes in the review rung's inputs (2026-12-24, finding 12)."""
from __future__ import annotations

import pytest

from scripts.automod import backlog as B, gate as G, review as RV

MET = {"premise": "sound", "summary": "", "test_honesty": [], "seams_unverified": [],
       "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "", "evidence_line": 0,
                    "test_node_id": "", "how_verified": "read", "note": ""}]}


def _parse(obj, tmp_path):
    return RV.parse_review(obj, worktree=tmp_path, changed_tests=[], n_clauses=1)


def test_a_missing_amendment_answer_is_recorded_as_unanswered(tmp_path):
    parsed = _parse(MET, tmp_path)
    assert parsed["amendments_answered"] is False
    assert parsed["amendments_ok"] is True, "the old reading stays for readers of the key"
    assert _parse({**MET, "amendments_ok": False}, tmp_path)["amendments_answered"] is True


@pytest.mark.parametrize("kind,ratified", [("pass", True), ("retry", False)])
def test_silence_ratifies_only_a_passing_review(tmp_path, monkeypatch, kind, ratified):
    seen = {}
    monkeypatch.setattr(B, "settle_amendments",
                        lambda item, rid, *, ratified, note: seen.update(r=ratified, note=note))
    g = G.Gate("SM_AM", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
    g._settle_amendments([{"clause": 2, "now": "x"}],
                         {"amendments_ok": True, "amendments_answered": False}, kind)
    assert seen["r"] is ratified and "no amendments_ok answer" in seen["note"]


def test_an_explicit_answer_is_taken_as_given(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(B, "settle_amendments",
                        lambda item, rid, *, ratified, note: seen.update(r=ratified))
    g = G.Gate("SM_AM", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
    g._settle_amendments([{"clause": 2}], {"amendments_ok": True,
                                           "amendments_answered": True}, "retry")
    assert seen["r"] is True


def test_the_rung_reads_the_whole_live_ledger(tmp_path, monkeypatch):
    limits = []
    monkeypatch.setattr(G.S, "read_events",
                        lambda limit=100: limits.append(limit) or [])
    monkeypatch.setattr(G.W, "head", lambda p: "h" * 40)
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": ""})
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    g = G.Gate("SM_AM", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
    g._patch_id = lambda: ""
    ctx = g._review_prepare()
    assert isinstance(ctx, dict) and max(limits) >= RV.REVIEW_LEDGER_SCAN > 1000


def test_the_graded_head_is_the_tested_head(tmp_path, monkeypatch):
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": ""})
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    g = G.Gate("SM_AM", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
    g._patch_id = lambda: ""
    g.report.head = "t" * 40                       # what preflight pinned and tests ran
    monkeypatch.setattr(G.W, "head", lambda p: "m" * 40)   # a commit made mid-gate
    assert g._review_prepare()["head"] == "t" * 40
