"""The board steward ticks only when the state machine has a move pending.

Review of 2026-12-23, finding 7: `apply` is false, so a tick is worth its engine
time only as a measurement against the machine, and 873 of 912 persisted ticks
had no machine move pending (18.8 of 19.8 engine-hours).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import board_steward as W

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def board(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "STATE_DIR", tmp_path / "state")
    return d


def _item(i, status):
    from tests.test_board_steward import _write
    _write(B.BACKLOG_DIR, i, status)
    return B.item_by_id(i)


def _turn_spy(monkeypatch):
    from workers.sources import _common as C
    calls = []

    async def turn(prompt, **kw):
        calls.append(prompt)
        return {"text": "", "session_id": "s", "stop_reason": "stop", "num_turns": 1,
                "structured": {"moves": [], "next_pick": None, "next_pick_reason": "",
                               "summary": "nothing", "notes": []}}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    return calls


def test_no_pending_machine_move_skips_before_the_session(board, monkeypatch):
    calls = _turn_spy(monkeypatch)
    monkeypatch.setattr(B, "open_items", lambda *a, **k: [_item(1, "up_next")])
    monkeypatch.setattr(B, "desired_statuses", lambda *a, **k: {1: ("up_next", "confirmed")})
    out = asyncio.run(W.execute(SimpleNamespace(payload={"apply": False,
                                                         "only_when_pending": True})))
    assert out["status"] == "skipped" and "no machine move pending" in out["summary"]
    assert calls == []


def test_a_pending_machine_move_still_ticks(board, monkeypatch):
    calls = _turn_spy(monkeypatch)
    monkeypatch.setattr(B, "open_items", lambda *a, **k: [_item(1, "draft")])
    monkeypatch.setattr(B, "desired_statuses", lambda *a, **k: {1: ("up_next", "confirmed")})
    S.append_event({"event": "backlog_triage", "item_id": 1, "verdict": "confirmed"},
                   path=S.LEDGER_PATH)
    asyncio.run(W.execute(SimpleNamespace(payload={"apply": False,
                                                   "only_when_pending": True})))
    assert len(calls) == 1


def test_without_the_switch_the_gate_does_not_apply(board, monkeypatch):
    calls = _turn_spy(monkeypatch)
    monkeypatch.setattr(B, "open_items", lambda *a, **k: [_item(1, "up_next")])
    monkeypatch.setattr(B, "desired_statuses", lambda *a, **k: {1: ("up_next", "confirmed")})
    asyncio.run(W.execute(SimpleNamespace(payload={"apply": False})))
    assert len(calls) == 1


def test_config_ships_the_gate_on_and_apply_off():
    block = yaml.safe_load((ROOT / "config.yaml").read_text())["workers"]["sources"]["board-steward"]
    assert block["only_when_pending"] is True and block["apply"] is False


def test_the_enqueue_carries_the_switch():
    class Q:
        def enqueue(self, **kw):
            self.kw = kw
            return 1
    q = Q()
    asyncio.run(W.enqueue_if_due(q, {"only_when_pending": True}))
    assert q.kw["payload"]["only_when_pending"] is True
