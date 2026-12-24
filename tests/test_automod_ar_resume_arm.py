"""A gate that refuses after its author's turn ended goes back to that author.

The week to 2026-12-23: 44 of 51 reaper-abandoned rounds had a gate in flight
when the implement turn ended, and in 50 of 51 the deciding gate event landed
after the `finished` row. The reaper could then only abandon the round, and the
item went back for a whole new round told "ran out of clock". 35 of those
refusals were the diff's own — a red test, a graded review with an attempt
left, a static failure — that the author could have answered.

`autocode._resume_if_refused` queues a `resume` row that `execute` runs as one
more turn in the author's own session (`run_prompt_in_session(session_id=...)`)
with the gate's findings. These drive it against a real git worktree, a fake
queue and a fake session runner.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, round as R, state as S, worktree as W
from workers.sources import _common as C
from workers.sources import autocode as I

RID = "SM_20261220_012644"
SID = "20261220_012644_autocode_d0a3"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


class FakeQueue:
    def __init__(self):
        self.rows: list[dict] = []

    def enqueue(self, source, kind, payload=None, priority=50, dedup_key=None):
        if dedup_key and self.has_live(dedup_key):
            return None
        self.rows.append({"id": len(self.rows) + 1, "source": source, "kind": kind,
                          "payload": payload or {}, "priority": priority,
                          "dedup_key": dedup_key, "state": "queued"})
        return len(self.rows)

    def has_live(self, dedup_key):
        return any(r["dedup_key"] == dedup_key and r["state"] in ("queued", "claimed", "running")
                   for r in self.rows)

    def list_items(self, state=None, source=None, limit=100):
        class _QI:
            def __init__(self, r):
                self.kind, self.source = r["kind"], r["source"]
        return [_QI(r) for r in self.rows if (not state or r["state"] == state)
                and (not source or r["source"] == source)]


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
    monkeypatch.setattr(I, "_source_cfg", lambda name: {})
    sio.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    (sio.SESSIONS_DIR / f"{SID}.json").write_text("{}", encoding="utf-8")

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
    (S.ROUNDS_DIR / RID).mkdir(parents=True)
    (S.ROUNDS_DIR / RID / "run_spec.yaml").write_text(yaml.safe_dump(
        {"code": {"base_commit": base, "branch": f"automod/{RID}"}, "item": {"id": 5328}}))

    world = {"repo": repo, "base": base, "head": head, "aborted": [], "spawned": [],
             "queue": FakeQueue()}
    monkeypatch.setattr(I, "_resume_queue", lambda: world["queue"])
    monkeypatch.setattr(R, "abort", lambda rid, reason="": world["aborted"].append(
        (rid, reason)) or {"aborted": rid})

    def spawn(argv, log, cwd=None):
        world["spawned"].append([str(a) for a in argv])
        return 424242
    monkeypatch.setattr(S, "spawn_detached", spawn)
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: int(pid or 0) == 424242)
    fm = {"status": "in_progress", "priority": "medium", "board": "lloyd", "tags": [],
          "created": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()}
    (d / "5328-a-thing.md").write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
        encoding="utf-8")
    return world


TESTS_RUNG = {"name": "tests", "ok": False,
              "detail": "1 of 1 failure(s) are new in this round (tests/test_x.py::test_y)",
              "data": {"new_failures": ["tests/test_x.py::test_y"]}}


def _turn(stop_reason="turn_timeout", ts=None):
    S.append_event({"event": "backlog_implement", "item_id": 5328, "phase": "started",
                    "ts": (ts or time.time()) - 60}, path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 5328, "phase": "finished",
                    "round_id": RID, "session_id": SID, "stop_reason": stop_reason,
                    "ts": ts or time.time()}, path=S.LEDGER_PATH)


def _refuse(env, rung=None, *, at=None):
    """The gate's report on disk and its deciding ledger row, at time `at`."""
    rung = rung or TESTS_RUNG
    path = S.ROUNDS_DIR / RID / "gate.json"
    path.write_text(json.dumps({"round_id": RID, "ok": False, "head": env["head"],
                                "base": env["base"], "rungs": [rung]}), encoding="utf-8")
    at = at or time.time()
    os.utime(path, (at, at))
    data = rung.get("data") or {}
    S.append_event({"event": "gate", "round_id": RID, "rung": rung["name"], "ok": False,
                    "detail": rung["detail"], "ts": at,
                    **{k: v for k, v in data.items()
                       if k in ("new_failures", "review_retry", "review_attempt",
                                "review_findings", "external_blocker",
                                "review_premise_unsound")}},
                   path=S.LEDGER_PATH)


def _events(kind):
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == kind]


# ── the arm fires ───────────────────────────────────────────────────────────

def test_a_refusal_after_the_turn_resumes_the_author_session_instead_of_abandoning(env):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    out = I.reap_abandoned_rounds()
    assert env["aborted"] == [], "the round was abandoned for a refusal its author never saw"
    assert [r["verb"] for r in out] == ["resuming"]
    [row] = env["queue"].rows
    assert row["kind"] == "resume" and row["source"] == I.NAME
    assert row["dedup_key"] == I._resume_key(RID)
    assert row["payload"]["session_id"] == SID and row["payload"]["round_id"] == RID
    assert row["priority"] < I.DEFAULT_PRIORITY, "a resume goes ahead of a new round"
    rec = _events("round_resumed")[0]
    assert rec["head"] == env["head"] and rec["rung"] == "tests" and rec["resume_n"] == 1
    # Parked while it is queued: the next pass leaves the round alone.
    assert I.reap_abandoned_rounds() == [] and env["aborted"] == []


def test_a_stopped_turn_is_resumed_too(env):
    """Finding 5's other half: a clean stop with the gate in flight is not worse
    off than a timeout."""
    now = time.time()
    _turn("stop", ts=now - 600)
    _refuse(env, at=now - 60)
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["resuming"]


def test_a_graded_review_refusal_with_an_attempt_left_is_resumed(env):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, {"name": "review", "ok": False, "detail": "review: 1 met of 2",
                  "data": {"review_retry": True, "review_attempt": 1,
                           "review_findings": "clause 2 has no test across the seam"}},
            at=now - 60)
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["resuming"]


# ── and does not ────────────────────────────────────────────────────────────

def test_a_refusal_the_author_saw_is_closed_as_before(env):
    now = time.time()
    _refuse(env, at=now - 600)
    _turn("stop", ts=now - 60)
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and [a[0] for a in env["aborted"]] == [RID]


@pytest.mark.parametrize("rung", [
    {"name": "review", "ok": False, "detail": "review: 0 met of 2",
     "data": {"review_retry": True, "review_attempt": 2, "review_findings": "x"}},
    {"name": "review", "ok": False, "detail": "premise unsound",
     "data": {"review_premise_unsound": True}},
])
def test_a_verdict_no_edit_can_answer_is_not_resumed(env, rung):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, rung, at=now - 60)
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and [a[0] for a in env["aborted"]] == [RID]


def test_an_external_blocker_is_the_regate_arms_not_this_ones(env):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, {"name": "review", "ok": False, "detail": "review could not run",
                  "data": {"external_blocker": True, "retry_after_s": 0}}, at=now - 60)
    out = I.reap_abandoned_rounds()
    assert env["queue"].rows == []
    assert [r["verb"] for r in out] == ["gating"], out


def test_the_switch_and_the_cap(env, monkeypatch):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"resume_refused_gates": False})
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and env["aborted"], "switch off: abandoned as before"


def test_the_per_round_cap_counts_resumes_that_ran(env, monkeypatch):
    now = time.time()
    _turn(ts=now - 900)
    for n in range(I.RESUME_CAP):
        S.append_event({"event": "round_resume_finished", "round_id": RID, "item_id": 5328,
                        "ran": True, "ts": now - 800 + n}, path=S.LEDGER_PATH)
    _refuse(env, at=now - 60)
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and env["aborted"], "past the cap the round closes"


def test_an_item_that_would_be_spent_anyway_is_not_resumed(env, monkeypatch):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    monkeypatch.setattr(B, "implement_outcomes", lambda ledger, **k: {5328: ("spent", "")})
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and env["aborted"]


def test_edits_after_the_gate_go_to_the_ungated_arm(env):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    (env["repo"] / "mod.py").write_text("X = 3\n")
    out = I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and [r.get("kind") for r in out] == ["ungated"]


# ── the resume turn itself ──────────────────────────────────────────────────

class _Row:
    def __init__(self, payload):
        self.kind, self.payload, self.claimed_at, self.dedup_key = (
            "resume", payload, None, I._resume_key(RID))


def _fake_runner(calls, *, stop_reason="stop"):
    async def fake(prompt, **kw):
        calls.append({"prompt": prompt, **kw})
        return {"text": "fixed and gated", "session_id": kw.get("session_id"),
                "stop_reason": stop_reason, "num_turns": 14, "errors": []}
    return fake


def test_the_resume_runs_in_the_author_session_with_the_findings(env, monkeypatch):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    I.reap_abandoned_rounds()
    calls: list = []
    monkeypatch.setattr(C, "run_prompt_in_session", _fake_runner(calls))
    payload = env["queue"].rows[0]["payload"]
    out = asyncio.run(I.execute(_Row(payload)))
    assert out["status"] == "success" and out["round_id"] == RID
    [call] = calls
    assert call["session_id"] == SID, "the resume must continue the author's session"
    prompt = call["prompt"]
    assert f'round="{RID}"' in prompt and "do NOT call `automod_start`" in prompt
    assert "tests/test_x.py::test_y" in prompt and "FAILED at `tests`" in prompt
    end = _events("round_resume_finished")[-1]
    assert end["ran"] is True and end["stop_reason"] == "stop" and end["session_id"] == SID
    # The turn-end reaper ran: the same refusal is now one the author saw, so the
    # round is closed rather than resumed a second time on the same report.
    assert [a[0] for a in env["aborted"]] == [RID]
    assert len(env["queue"].rows) == 1


def test_a_resume_whose_round_moved_on_is_skipped_and_spends_nothing(env, monkeypatch):
    now = time.time()
    _turn(ts=now - 600)
    _refuse(env, at=now - 60)
    I.reap_abandoned_rounds()
    S.append_event({"event": "round_aborted", "round_id": RID}, path=S.LEDGER_PATH)
    calls: list = []
    monkeypatch.setattr(C, "run_prompt_in_session", _fake_runner(calls))
    out = asyncio.run(I.execute(_Row(env["queue"].rows[0]["payload"])))
    assert out["status"] == "skipped" and calls == []
    end = _events("round_resume_finished")[-1]
    assert end["ran"] is False and "closed" in end["reason"]
    assert I._resumes_run(RID, S.read_events(path=S.LEDGER_PATH)) == 0


def test_a_resume_turn_is_an_implement_turn_in_flight(env):
    q = env["queue"]
    q.enqueue(source=I.NAME, kind="resume", payload={}, dedup_key=I._resume_key(RID))
    assert I._live_resume_rows(q) == 1


def test_a_resumed_round_closes_on_the_review_grading_not_the_stale_outcome(env):
    S.append_event({"event": "round_resumed", "round_id": RID, "item_id": 5328},
                   path=S.LEDGER_PATH)
    assert RID in B.ungated_rescued_rounds(S.LEDGER_PATH)


def test_resumes_that_never_ended_are_bounded_too(env):
    """A backend restart under a resume leaves no terminal row and spends no
    attempt; such rows are capped on their own so a crash loop cannot resume forever."""
    now = time.time()
    _turn(ts=now - 900)
    for n in range(2 * I.RESUME_CAP + 1):
        S.append_event({"event": "round_resumed", "round_id": RID, "item_id": 5328,
                        "ts": now - 800 + n}, path=S.LEDGER_PATH)
    _refuse(env, at=now - 60)
    I.reap_abandoned_rounds()
    assert env["queue"].rows == [] and env["aborted"]
