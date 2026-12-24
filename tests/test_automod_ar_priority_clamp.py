"""`priority` is the human's field: an unattended backlog write cannot set it.

The 2026-12-23 triage review: 74 of 616 `spawned-by-*` items in 30 d were
created `high` by unattended sessions, and `high` skips the sweep, the depth
gate and the implement order. `agent_mcp.backlog._priority_clamp` drops the
field for a background, subagent or bench writer; a `blocker` is exempt.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from agent_mcp import backlog as BL
from agent_mcp import backlog_similar as SIM


@pytest.fixture
def board(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(BL, "BACKLOG_DIR", d)
    monkeypatch.setattr(SIM, "DEDUPE_LOG", tmp_path / "dedupe.jsonl")
    monkeypatch.setattr(SIM, "dedupe_config", lambda: dict(SIM.DEFAULTS))
    monkeypatch.setattr(SIM, "semantic_candidates", lambda text, **kw: [])
    return d


def _as(monkeypatch, cls):
    # A sid per test: the spawn cap counts creates per (session, tag) in-process.
    import uuid
    sid = f"sid_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(BL, "_session_class", lambda: (cls, sid))


def _write(args):
    return json.loads(BL._handle_write(args))


def _fm(board, iid):
    text = next(board.glob(f"{iid}-*.md")).read_text()
    return yaml.safe_load(text.split("---")[1])


def _existing(board, iid, priority="medium"):
    created = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    fm = {"status": "draft", "priority": priority, "created": created, "board": "lloyd",
          "tags": ["backlog"]}
    (board / f"{iid}-x.md").write_text(f"---\n{yaml.dump(fm)}---\n\n# X\n\nbody\n")


NEW = {"name": "a distinct finding about the scheduler clock", "board": "lloyd",
       "description": "the scheduler reads the wall clock twice per tick", "priority": "high"}


@pytest.mark.parametrize("cls", ["background", "subagent", "bench"])
def test_an_unattended_create_is_written_at_the_default_priority(board, monkeypatch, cls):
    _as(monkeypatch, cls)
    out = _write({**NEW, "tags": ["spawned-by-triage"]})
    assert out["success"] and out["created"]
    assert _fm(board, out["task_id"])["priority"] == BL.DEFAULT_PRIORITY
    assert "priority high not written" in out["priority_clamped"]
    assert any("priority high not written" in str(x) for x in _fm(board, out["task_id"])["activity_log"])


def test_a_chat_create_keeps_its_priority(board, monkeypatch):
    _as(monkeypatch, "chat")
    out = _write(NEW)
    assert _fm(board, out["task_id"])["priority"] == "high"
    assert "priority_clamped" not in out


def test_a_blocker_is_exempt(board, monkeypatch):
    _as(monkeypatch, "background")
    out = _write({**NEW, "tags": ["spawned-by-autocode", "blocker"]})
    assert _fm(board, out["task_id"])["priority"] == "high"


def test_an_unattended_update_cannot_change_a_priority(board, monkeypatch):
    _existing(board, 40, priority="high")
    _as(monkeypatch, "background")
    out = _write({"task_id": 40, "priority": "low", "activity": "lowered"})
    assert out["success"]
    assert _fm(board, 40)["priority"] == "high", "a person's high is not lowered by a worker"
    _existing(board, 41, priority="low")
    _write({"task_id": 41, "priority": "high"})
    assert _fm(board, 41)["priority"] == "low"


def test_the_switch_turns_the_clamp_off(board, monkeypatch):
    _as(monkeypatch, "background")
    monkeypatch.setattr(BL, "_priority_clamp_enabled", lambda: False)
    out = _write({**NEW, "tags": ["spawned-by-triage"]})
    assert _fm(board, out["task_id"])["priority"] == "high"


def test_the_config_key_ships_on():
    from pathlib import Path
    raw = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())
    assert raw["backlog"]["priority_clamp_unattended"] is True
