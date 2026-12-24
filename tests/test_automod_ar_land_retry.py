"""A passed gate whose landing failed for a reason outside the round is landed again.

`SM_20261222_013910` passed its gate; the landing's under-lock re-gate took long
enough for `main` to move again and the fast-forward failed (`land_failed`,
`external_blocker: true`). Any prior `land_failed` blocked a second landing, so
the round was abandoned with a change that had passed every rung. The landing
stream marks such failures external and leaves the branch at the gated head; the
reaper retries while the newest failure is external, up to three attempts.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, round as R, state as S, worktree as W
from workers.sources import _common as C
from workers.sources import autocode as I

RID = "SM_20261222_013910"
HEAD = "d" * 40
ITEM = 5350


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
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(W, "head", lambda path: HEAD)
    world = {"aborted": [], "spawned": []}
    monkeypatch.setattr(R, "abort", lambda rid, reason="": world["aborted"].append(rid)
                        or {"aborted": rid})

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
    (S.ROUNDS_DIR / RID).mkdir(parents=True)
    (S.ROUNDS_DIR / RID / "gate.json").write_text(json.dumps(
        {"round_id": RID, "ok": True, "head": HEAD, "base": "b", "rungs": []}), encoding="utf-8")
    S.append_event({"event": "backlog_implement", "item_id": ITEM, "phase": "finished",
                    "round_id": RID, "session_id": "s-1", "stop_reason": "stop",
                    "ts": time.time() - 7200}, path=S.LEDGER_PATH)
    return world


def _failed(external: bool, age_s: float):
    S.append_event({"event": "land_failed", "round_id": RID, "ok": False,
                    "external_blocker": external, "detail": "fast-forward failed",
                    "ts": time.time() - age_s}, path=S.LEDGER_PATH)


def _landings(env):
    return [a for a in env["spawned"] if "land" in a]


def test_an_external_land_failure_is_landed_again(env):
    S.append_event({"event": "land_rescued", "round_id": RID, "ts": time.time() - 3000},
                   path=S.LEDGER_PATH)
    _failed(True, age_s=600)
    out = I.reap_abandoned_rounds()
    assert [r["verb"] for r in out] == ["landing"] and env["aborted"] == []
    assert out[0]["attempt"] == 2 and "attempt 2 of 3" in out[0]["reason"]
    assert _landings(env)


def test_the_retry_waits_a_little_and_parks_meanwhile(env):
    _failed(True, age_s=10)
    assert I.reap_abandoned_rounds() == [] and env["aborted"] == [] and not _landings(env)


def test_the_rounds_own_landing_failure_closes_as_before(env):
    _failed(False, age_s=600)
    I.reap_abandoned_rounds()
    assert not _landings(env) and env["aborted"] == [RID]


def test_three_landing_attempts_at_most(env):
    for n in range(I.LAND_ATTEMPT_CAP):
        _failed(True, age_s=3000 - n)
    I.reap_abandoned_rounds()
    assert not _landings(env) and env["aborted"] == [RID]


def test_a_retry_already_started_is_not_started_twice(env):
    _failed(True, age_s=600)
    S.append_event({"event": "land_rescued", "round_id": RID, "ts": time.time() - 300},
                   path=S.LEDGER_PATH)
    assert I._landing_retry_due(RID, S.read_events(path=S.LEDGER_PATH), None) is None


def test_the_switch(env, monkeypatch):
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"land_retry_external": False})
    _failed(True, age_s=600)
    I.reap_abandoned_rounds()
    assert not _landings(env) and env["aborted"] == [RID]
