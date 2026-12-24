"""The reaper's re-gate honours the blocker's retry hint and its kind.

The week to 2026-12-23: 27 re-gates over 16 rounds promoted 3, 50 of 165 review
rungs could not run, and `SM_20261220_175133` spent its whole cap of two re-gates
16 s apart against an operator pool hold. The `blocker_kind` contract between the
gate streams: `tests_lock_timeout` and `suite_infra` (tests rung),
`grader_timeout` and `operator_hold` (review rung), each with `retry_after_s`.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, round as R, state as S, worktree as W
from workers.sources import _common as C
from workers.sources import autocode as I

RID = "SM_20261220_175133"
HEAD = "c" * 40
ITEM = 5340


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    import app.sessions_io as sio
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: True)
    monkeypatch.setattr(C, "source_inner_voice", lambda source, default=True: True)
    monkeypatch.setattr(sio, "active_sessions_snapshot", lambda: [])
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"resume_refused_gates": False,
                                                        "gate_ungated": False})
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(W, "head", lambda path: HEAD)
    world = {"aborted": [], "spawned": []}
    monkeypatch.setattr(R, "abort", lambda rid, reason="": world["aborted"].append(rid)
                        or {"aborted": rid})
    monkeypatch.setattr(R, "predating_regate_skip", lambda *a, **k: None)
    monkeypatch.setattr(R, "_spec_base", lambda rid: "")

    def spawn(argv, log, cwd=None):
        world["spawned"].append([str(a) for a in argv])
        return 424242
    monkeypatch.setattr(S, "spawn_detached", spawn)
    monkeypatch.setattr(S, "marker_pid_is_live", lambda pid, started_at=None: False)
    fm = {"status": "in_progress", "priority": "medium", "board": "lloyd", "tags": [],
          "created": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()}
    (d / f"{ITEM}-a-thing.md").write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
        encoding="utf-8")
    S.append_event({"event": "backlog_implement", "item_id": ITEM, "phase": "finished",
                    "round_id": RID, "session_id": "s-1", "stop_reason": "stop",
                    "ts": time.time() - 3600}, path=S.LEDGER_PATH)
    return world


def _gate(rung: str, data: dict, *, age_s: float):
    (S.ROUNDS_DIR / RID).mkdir(parents=True, exist_ok=True)
    path = S.ROUNDS_DIR / RID / "gate.json"
    path.write_text(json.dumps({"round_id": RID, "ok": False, "head": HEAD, "base": "b",
                                "rungs": [{"name": rung, "ok": False, "detail": "could not run",
                                           "data": {"external_blocker": True, **data}}]}),
                    encoding="utf-8")
    at = time.time() - age_s
    os.utime(path, (at, at))


def _rescues():
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "gate_rescued"]


def test_a_regate_waits_out_the_blockers_retry_hint_and_the_round_stays_open(env):
    _gate("review", {"blocker_kind": "grader_timeout", "retry_after_s": 120}, age_s=16)
    assert I.reap_abandoned_rounds() == []
    assert env["spawned"] == [] and env["aborted"] == [], "re-gated 16 s in, or closed"
    _gate("review", {"blocker_kind": "grader_timeout", "retry_after_s": 120}, age_s=130)
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["gating"]


def test_an_operator_hold_spends_no_regate_and_backs_off(env):
    for n in range(I.REGATE_CAP + 2):
        S.clear_gate_marker(RID)
        wait = I._regate_wait_s({"name": "review", "data": {"blocker_kind": "operator_hold",
                                                            "retry_after_s": 300}}, n)
        _gate("review", {"blocker_kind": "operator_hold", "retry_after_s": 300}, age_s=wait + 1)
        out = I.reap_abandoned_rounds()
        assert [r["verb"] for r in out] == ["gating"], (n, out)
    assert env["aborted"] == [], "an operator hold spent the round's re-gates"
    assert {r["blocker_kind"] for r in _rescues()} == {"operator_hold"}
    assert I._regate_wait_s({"name": "review", "data": {"blocker_kind": "operator_hold",
                                                        "retry_after_s": 300}}, 3) == 2400


def test_uncharged_regates_are_still_bounded(env):
    for n in range(I.REGATE_UNCHARGED_CAP):
        S.append_event({"event": "gate_rescued", "round_id": RID, "item_id": ITEM,
                        "blocker_kind": "operator_hold"}, path=S.LEDGER_PATH)
    _gate("review", {"blocker_kind": "operator_hold", "retry_after_s": 0}, age_s=10_000)
    I.reap_abandoned_rounds()
    assert env["spawned"] == [] and env["aborted"] == [RID]


def test_a_tests_lock_timeout_is_regated_and_not_charged(env):
    """Six rounds in the week ended on a tests rung `LockHeld`; with the gate's
    `external_blocker` + `blocker_kind: tests_lock_timeout` they are re-gated."""
    for _ in range(I.REGATE_CAP):
        S.append_event({"event": "gate_rescued", "round_id": RID, "item_id": ITEM},
                       path=S.LEDGER_PATH)
    _gate("tests", {"blocker_kind": "tests_lock_timeout", "retry_after_s": 60}, age_s=61)
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["gating"]
    assert _rescues()[-1]["blocker_kind"] == "tests_lock_timeout"


def test_the_older_fields_name_the_same_kinds():
    assert I._blocker_kind({"name": "review", "data": {"external_reason": "operator hold"}}) \
        == "operator_hold"
    assert I._blocker_kind({"name": "tests", "detail": "LockHeld: gate-tests.lock",
                            "data": {}}) == "tests_lock_timeout"
    assert I._blocker_kind({"name": "review", "data": {"external_reason": "grader unreachable"}}) == ""


def test_a_charged_blocker_still_stops_at_the_cap(env):
    for _ in range(I.REGATE_CAP):
        S.append_event({"event": "gate_rescued", "round_id": RID, "item_id": ITEM,
                        "blocker_kind": "grader_timeout"}, path=S.LEDGER_PATH)
    _gate("review", {"blocker_kind": "grader_timeout", "retry_after_s": 0}, age_s=10)
    I.reap_abandoned_rounds()
    assert env["spawned"] == [] and env["aborted"] == [RID]
