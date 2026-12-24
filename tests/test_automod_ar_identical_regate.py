"""A gate at a commit the tests rung already refused is answered, not re-run.

#5328's second round (2026-12-20) resumed the first round's branch onto an
unchanged base — the same commit — and its gate re-ran the whole suite for
4282 s to name the same single node. `agent_mcp.automod._identical_tests_refusal`
answers that gate from the earlier round's report.
"""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml

import agent_mcp.automod as M
from scripts.automod import round as R, state as S, worktree as W

OLD, NEW = "SM_20261220_012644", "SM_20261220_041133"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    repo = tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "mod.py").write_text("X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "mod.py").write_text("X = 2\n")
    _git(repo, "commit", "-qam", "work")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(W, "worktree_path", lambda rid: repo)
    for rid in (OLD, NEW):
        (S.ROUNDS_DIR / rid).mkdir(parents=True)
        (S.ROUNDS_DIR / rid / "run_spec.yaml").write_text(yaml.safe_dump(
            {"code": {"base_commit": base}, "item": {"id": 5328}}))
        S.append_event({"event": "round_start", "round_id": rid, "item_id": 5328},
                       path=S.LEDGER_PATH)
    spawned: list = []
    monkeypatch.setattr(R, "gate_detached",
                        lambda rid, **kw: spawned.append(rid) or {"pid": 1, "log": "x"})
    monkeypatch.setattr(M, "_background_tasks_for_session", lambda: [])
    return {"repo": repo, "base": base, "head": head, "spawned": spawned}


def _report(env, rid, *, ok=False, rung=None, head=None):
    rung = rung or {"name": "tests", "ok": False, "seconds": 4282.0,
                    "detail": "1 of 1 failure(s) are new in this round",
                    "data": {"new_failures": ["tests/test_x.py::test_y"]}}
    (S.ROUNDS_DIR / rid / "gate.json").write_text(json.dumps(
        {"round_id": rid, "ok": ok, "base": env["base"], "head": head or env["head"],
         "rungs": [rung] if not ok else []}), encoding="utf-8")


def test_the_same_commit_refused_by_an_earlier_round_of_the_item_is_answered(env):
    _report(env, OLD)
    out = M._gate_detached(NEW)
    assert env["spawned"] == [], "the suite was re-run at a commit it already refused"
    assert out["answered_from"] == OLD and out["new_failures"] == ["tests/test_x.py::test_y"]
    assert "not gated" in out["error"] and "gated in full" in out["next"]
    row = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "identical_regate_answered"][0]
    assert row["saved_seconds"] == 4282.0 and row["head"] == env["head"]


@pytest.mark.parametrize("change", ["new_commit", "dirty", "flaky", "external", "other_rung",
                                    "newer_pass"])
def test_anything_that_makes_the_commit_or_the_verdict_different_is_gated(env, change):
    rung = None
    if change == "flaky":
        rung = {"name": "tests", "ok": False, "detail": "flaky",
                "data": {"new_failures": ["tests/test_x.py::test_y"],
                         "flaky_node_ids": ["tests/test_x.py::test_y"]}}
    elif change == "external":
        rung = {"name": "tests", "ok": False, "detail": "LockHeld",
                "data": {"external_blocker": True, "new_failures": ["a"]}}
    elif change == "other_rung":
        rung = {"name": "review", "ok": False, "detail": "review: 1 met of 2", "data": {}}
    _report(env, OLD, rung=rung)
    if change == "new_commit":
        (env["repo"] / "mod.py").write_text("X = 3\n")
        _git(env["repo"], "commit", "-qam", "fix")
    elif change == "dirty":
        (env["repo"] / "mod.py").write_text("X = 4\n")
    elif change == "newer_pass":
        _report(env, NEW, ok=True)
    M._gate_detached(NEW)
    assert env["spawned"] == [NEW], change


def test_the_switch(env, monkeypatch):
    from app import config as cfg_mod
    _report(env, OLD)
    monkeypatch.setitem(cfg_mod.CONFIG, "workers", {"sources": {"autocode": {
        "answer_identical_tests_refusals": False}}})
    M._gate_detached(NEW)
    assert env["spawned"] == [NEW]
