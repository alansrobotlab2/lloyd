"""A backlog write applies its own delta to the file as it stands at the write.

`record_verdict` and the MCP update path both read an item, did slow work
outside the lock (a `hand_run` receipt subprocess; a `promotion_ruling` ledger
read), and wrote their stale parse back: `write_item` merges only
`activity_log` from disk, so a body append or a key another lane wrote in that
window was lost (finding 11 of the 2026-12-23 triage review).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from agent_mcp import backlog as BL
from agent_mcp import backlog_similar as SIM
from scripts.automod import backlog as B, state as S


@pytest.fixture
def board(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(BL, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(SIM, "DEDUPE_LOG", tmp_path / "dedupe.jsonl")
    monkeypatch.setattr(SIM, "dedupe_config", lambda: dict(SIM.DEFAULTS))
    monkeypatch.setattr(SIM, "semantic_candidates", lambda text, **kw: [])
    S.ledger_rows_reset()
    return d


def write_item(d, iid):
    created = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    fm = {"status": "draft", "priority": "medium", "created": created, "board": "lloyd",
          "tags": ["backlog"], "activity_log": ["**2026-12-20** — filed"]}
    p = d / f"{iid}-item.md"
    p.write_text(f"---\n{yaml.dump(fm)}---\n\n# Item {iid}\n\nThe claim.\n", encoding="utf-8")
    return p


def _concurrent_append(path):
    """Another lane appends a Findings section and sets a key, via the locked writer."""
    from app.atomic_io import commit_lock
    from app import backlog_write as BW
    with commit_lock(path) as lock:
        fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
        fm["owed"] = [{"kind": "decide", "what": "x"}]
        BW.write_item(path, fm, body.rstrip() + "\n\n## Findings (other lane)\n\n- CONCURRENT\n",
                      lock=lock)


def _fm(path):
    return B._split_frontmatter(path.read_text(encoding="utf-8"))


def test_record_verdict_keeps_an_append_made_while_it_was_working(board, monkeypatch):
    path = write_item(board, 7)
    item = B.item_by_id(7)
    from scripts.automod import owed as O
    real = O.hand_run_pending

    def pending_with_a_concurrent_write(fm):
        _concurrent_append(path)          # lands inside record_verdict's unlocked window
        return real(fm)
    monkeypatch.setattr(O, "hand_run_pending", pending_with_a_concurrent_write)
    B.record_verdict(item, "stale", "gone", check="grep", close=True)
    fm, body = _fm(path)
    assert "CONCURRENT" in body, "the other lane's append survives"
    assert "## Automod triage" in body
    assert fm["owed"] == [{"kind": "decide", "what": "x"}], "and its key"
    assert fm["status"] == "done", "and this call's own change is written"


def test_mcp_update_keeps_an_append_made_while_it_was_working(board, monkeypatch):
    path = write_item(board, 8)
    real = BL._promotion

    def promotion_with_a_concurrent_write(*a, **kw):
        _concurrent_append(path)
        return real(*a, **kw)
    monkeypatch.setattr(BL, "_promotion", promotion_with_a_concurrent_write)
    out = json.loads(BL._handle_write({"task_id": 8, "status": "draft",
                                       "description": "- MY-APPEND"}))
    assert out["success"]
    fm, body = _fm(path)
    assert "CONCURRENT" in body and "MY-APPEND" in body
    assert body.index("CONCURRENT") < body.index("MY-APPEND")
    assert fm["owed"] == [{"kind": "decide", "what": "x"}]


def test_a_replace_still_wins_over_the_disk_body(board, monkeypatch):
    path = write_item(board, 9)
    real = BL._promotion

    def promotion_with_a_concurrent_write(*a, **kw):
        _concurrent_append(path)
        return real(*a, **kw)
    monkeypatch.setattr(BL, "_promotion", promotion_with_a_concurrent_write)
    BL._handle_write({"task_id": 9, "status": "draft", "description": "NEW BODY",
                      "description_mode": "replace"})
    _fm_, body = _fm(path)
    assert "NEW BODY" in body and "CONCURRENT" not in body
    assert _fm_["owed"], "a key the call did not touch is still disk's"


def test_rebase_frontmatter_applies_only_the_delta(board):
    path = write_item(board, 10)
    before, _ = _fm(path)
    after = {**before, "status": "up_next"}
    after.pop("priority")
    _concurrent_append(path)
    out, body = B.rebase_frontmatter(path, before, after, "stale body")
    assert out["status"] == "up_next" and "priority" not in out
    assert out["owed"] and "CONCURRENT" in body
