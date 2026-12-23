"""2026-09-11: eighteen rounds, seventeen aborts, zero landings — and not one
review finding reached the model that could have acted on it.

The chain: a gate with the review rung runs longer than the MCP transport's
read timeout; the pool re-sent the call and gated the same round twice; the
review cap counted both; `review_disagreement` read the duplicate pair as the
author refusing to fix a clause. This file pins each link as fixed, plus the
three things the loop can now do for itself that the day showed it could not:
refuse to gate over its own running measurement, amend a clause the reviewer
calls unsatisfiable (subject to ratification), and keep human-only
conditions out of the contract it is graded on.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from agent_mcp import annotations as A
from agent_mcp import automod as T
from scripts.automod import backlog as B, gate as G, review as RV, round as R
from scripts.automod import state as S, worktree as W
from workers.sources import _common as C
from workers.sources import autocode as I
from workers.sources import autotriage as AT


@pytest.fixture(autouse=True)
def _seams_first(monkeypatch):
    """This file tests the review rung's mechanics — seams by attempt,
    precheck severities, amendment handling — so it pins `seams_block: first`,
    under which a testable seam still refuses on attempt 1. The shipped
    setting is `never` (2026-09-24, `tests/test_review_grader_policy.py`).
    Set through the config `review.seams_policy` reads, not by patching it.
    (These tests ran under the `table` policy until it was retired the same
    day; they decide under the grader policy, the only one there is.)"""
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    review = dict(automod.get("review") or {})
    review["seams_block"] = "first"
    automod["review"] = review
    monkeypatch.setitem(CONFIG, "automod", automod)



def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    # #3926: a *.running marker now counts as live only when the pid at it
    # is an automod process. These fixtures plant a live pid that is not one
    # (this pytest process, or pid 1), and identity is not their subject —
    # tests/test_automod_marker_identity.py pins that leg. Liveness here stays
    # what it was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    return d


def write_item(d: Path, item_id, *, status="up_next", clauses=None, human=None, board="lloyd") -> Path:
    created = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    fm = {"status": status, "priority": "medium", "created": created, "board": board, "tags": []}
    if clauses:
        fm["acceptance_clauses"] = list(clauses)
    if human:
        fm["human_clauses"] = list(human)
    path = d / f"{item_id}-a-thing.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
                    encoding="utf-8")
    return path


def _fm(path):
    return B._split_frontmatter(path.read_text())[0]


def _review(rid, item_id, *, head, clauses, blocking=True, ok=True, attempt=1, findings="f"):
    S.append_event({"event": "review", "round_id": rid, "item_id": item_id, "ok": ok,
                    "blocking": blocking, "kind": "retry" if blocking else "pass",
                    "premise": "sound", "attempt": attempt, "head": head, "findings": findings,
                    "clauses": [{"clause": i, "verdict": v} for i, v in clauses.items()]},
                   path=S.LEDGER_PATH)


# ── the marker: one gate per round ────────────────────────────────────────

def test_gate_marker_round_trip_and_liveness():
    S.write_gate_marker("SM_m", pid=os.getpid(), head="abc", by="test")
    assert S.read_gate_marker("SM_m")["pid"] == os.getpid()
    assert S.gate_in_progress("SM_m")["head"] == "abc"
    S.write_gate_marker("SM_m", pid=2 ** 22 + 12345)  # almost certainly no such pid
    assert S.gate_in_progress("SM_m") is None, "a dead pid is not a running gate"
    assert S.read_gate_marker("SM_m") is not None, "…but the marker is left for the reader to judge"
    S.clear_gate_marker("SM_m")
    assert S.read_gate_marker("SM_m") is None
    S.clear_gate_marker("SM_m")  # idempotent


class _Report:
    def __init__(self, base):
        self.base = base
        self.ok = True

    def to_dict(self):
        return {"ok": True, "base": self.base, "rungs": []}


def _arm_run_gate(monkeypatch, tmp_path, *, run):
    import builtins

    wt = tmp_path / "wt"
    (wt / "scripts" / "automod").mkdir(parents=True)
    # The candidate is deliberately loaded by file path. A builtins callback is
    # the smallest dependency-free seam for this test double.
    (wt / "scripts" / "automod" / "gate.py").write_text(
        "import builtins\n\n"
        "class Gate:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        return builtins._AUTOMOD_TEST_RUN()\n",
        encoding="utf-8")
    monkeypatch.setattr(builtins, "_AUTOMOD_TEST_RUN", run, raising=False)
    (S.ROUNDS_DIR / "SM_g").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_g" / "run_spec.yaml").write_text(yaml.safe_dump(
        {"code": {"base_commit": "b" * 40}, "item": {"id": 7}}))
    monkeypatch.setattr(R.W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(R.W, "head", lambda p: "h" * 40)


def test_run_gate_owns_the_marker_for_its_lifetime_and_clears_it(monkeypatch, tmp_path):
    seen = {}

    def run():
        seen["marker"] = S.read_gate_marker("SM_g")
        return _Report("b" * 40)
    _arm_run_gate(monkeypatch, tmp_path, run=run)
    R.run_gate("SM_g")
    assert seen["marker"]["pid"] == os.getpid() and seen["marker"]["by"] == "run_gate"
    assert S.read_gate_marker("SM_g") is None
    assert (S.ROUNDS_DIR / "SM_g" / "gate.json").exists()


def test_run_gate_clears_the_marker_when_the_ladder_raises(monkeypatch, tmp_path):
    def run():
        raise RuntimeError("boom")
    _arm_run_gate(monkeypatch, tmp_path, run=run)
    with pytest.raises(RuntimeError):
        R.run_gate("SM_g")
    assert S.read_gate_marker("SM_g") is None


def test_run_gate_refuses_a_second_concurrent_gate(monkeypatch, tmp_path):
    _arm_run_gate(monkeypatch, tmp_path, run=lambda: _Report("b" * 40))
    S.write_gate_marker("SM_g", pid=os.getppid(), by="other")  # a live pid that is not us
    with pytest.raises(RuntimeError, match="already running"):
        R.run_gate("SM_g")


# ── the tool: detached start, bounded wait ────────────────────────────────

def test_automod_gate_refuses_over_a_running_background_task(monkeypatch, tmp_path):
    (tmp_path / "wt").mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "wt")
    monkeypatch.setattr(T, "_background_tasks_for_session",
                        lambda: [{"task_id": "bg-1", "description": "scored run", "elapsed_s": 40}])
    spawned = []
    monkeypatch.setattr(S, "spawn_detached", lambda *a, **k: spawned.append(a) or 1)
    out = T._gate_detached("SM_t")
    assert "error" in out and out["background_tasks"][0]["task_id"] == "bg-1"
    assert not spawned


def test_automod_gate_starts_detached_writes_the_marker_and_says_wait(monkeypatch, tmp_path):
    (tmp_path / "wt").mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "wt")
    monkeypatch.setattr(W, "head", lambda p: "c" * 40)
    monkeypatch.setattr(T, "_background_tasks_for_session", lambda: [])
    spawned = []
    monkeypatch.setattr(S, "spawn_detached", lambda argv, log, cwd=None: spawned.append(argv) or 4242)
    out = T._gate_detached("SM_t", skip_smoke=True)
    assert out["gate_started"] == "SM_t" and out["pid"] == 4242
    assert "automod_gate_wait" in out["next"] and "Do NOT edit" in out["next"]
    argv = [str(a) for a in spawned[0]]
    assert argv[-3:] == ["gate", "SM_t", "--skip-smoke"]
    assert S.read_gate_marker("SM_t")["pid"] == 4242


def test_automod_gate_on_a_running_round_does_not_start_a_second(monkeypatch, tmp_path):
    (tmp_path / "wt").mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "wt")
    S.write_gate_marker("SM_t", pid=os.getpid(), by="x")
    spawned = []
    monkeypatch.setattr(S, "spawn_detached", lambda *a, **k: spawned.append(a) or 1)
    out = T._gate_detached("SM_t")
    assert out["running"] is True and "already running" in out["note"] and not spawned


def test_gate_wait_returns_the_report_once_the_marker_is_gone(tmp_path):
    (S.ROUNDS_DIR / "SM_w").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_w" / "gate.json").write_text(json.dumps({"ok": False, "rungs": [
        {"name": "review", "ok": False, "detail": "clause 2 unmet"}]}))
    out = T._gate_wait("SM_w", wait_seconds=0)
    assert out["gate_finished"] and out["rungs"][0]["detail"] == "clause 2 unmet"


def test_gate_wait_reports_progress_while_the_process_lives(tmp_path):
    S.write_gate_marker("SM_w", pid=os.getpid(), by="x")
    S.append_event({"event": "gate", "round_id": "SM_w", "rung": "tests", "ok": True,
                    "detail": "3000 passed", "seconds": 120}, path=S.LEDGER_PATH)
    import time
    t0 = time.time()
    out = T._gate_wait("SM_w", wait_seconds=0)
    assert time.time() - t0 < 5, "0 means look once — the first cut read it as `or 240`"
    assert out["running"] is True and out["rungs_so_far"] == ["PASS tests (120s): 3000 passed"]
    assert "again" in out["next"]


def test_gate_wait_names_a_gate_that_died_without_a_report(tmp_path):
    S.write_gate_marker("SM_w", pid=2 ** 22 + 4321, by="x")
    out = T._gate_wait("SM_w", wait_seconds=0)
    assert "died" in out["error"] and S.read_gate_marker("SM_w") is None


def test_gate_wait_with_no_gate_says_so():
    out = T._gate_wait("SM_none", wait_seconds=0)
    assert "call automod_gate first" in out["error"]


def test_land_refuses_while_a_gate_is_running(monkeypatch, tmp_path):
    (S.ROUNDS_DIR / "SM_l").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_l" / "gate.json").write_text(json.dumps({"ok": True, "rungs": []}))
    S.write_gate_marker("SM_l", pid=os.getpid(), by="x")
    assert "still running" in T._land_detached("SM_l")["error"]


def test_land_marks_the_round_before_the_turn_can_end(monkeypatch, tmp_path):
    """The implement source reaps an open round the moment its turn ends, and
    `automod_land` returns before the detached promoter has imported anything.
    The marker, with the child's pid, is what keeps that round alive."""
    (S.ROUNDS_DIR / "SM_m").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_m" / "gate.json").write_text(json.dumps({"ok": True, "rungs": []}))
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path)
    monkeypatch.setattr(S, "spawn_detached", lambda argv, log, cwd=None: os.getpid())
    out = T._land_detached("SM_m")
    assert out["pid"] == os.getpid()
    assert S.land_in_progress("SM_m")["by"] == "automod_land"
    assert "already running" in T._land_detached("SM_m")["error"], "a second landing of one round"


# ── the rung: attempts are graded refusals of distinct commits ────────────

class _Gate(G.Gate):
    def __init__(self, item_id, changed, tmp_path, *, live=None):
        super().__init__("SM_REV", tmp_path, "a" * 40, item_id=item_id, live_root=live)
        self.report.changed_paths = changed
        self.report.rungs.append(G.RungResult("tests", True, "ok", 1.0, {"passed": 10}))


def _grader(structured, *, ok=True, error=""):
    def grade(**kw):
        grade.calls.append(kw)
        return {"ok": ok, "error": error, "session_id": "sess_r", "structured": structured,
                "structured_error": "", "text": "", "stop_reason": "stop", "duration_s": 1.0}
    grade.calls = []
    return grade


def _arm(monkeypatch, tmp_path, *, grade, prior=(), head="h" * 40, contract=None):
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(prior))
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(G.W, "head", lambda p: head)
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: contract or {
        "id": iid, "title": "t", "body": "b", "clauses": ["the thing happens once"], "path": "",
        "amendments": [], "human_clauses": []})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    return events


UNMET = {"premise": "sound", "summary": "", "clauses": [
    {"clause": 1, "verdict": "unmet", "evidence_path": "", "evidence_line": 0,
     "test_node_id": "", "how_verified": "inferred", "note": "still"}],
    "test_honesty": [], "seams_unverified": [], "amendments_ok": True, "amendments_note": ""}


def _refusal(head, attempt, findings="f"):
    return {"event": "review", "round_id": "SM_REV", "ok": True, "blocking": True,
            "attempt": attempt, "head": head, "findings": findings}


def test_the_same_commit_refused_before_is_answered_from_the_ledger(monkeypatch, tmp_path):
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, prior=[_refusal("h" * 40, 1, "clause 1 unmet: still")])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and data["review_same_head"] and data["review_attempt"] == 1
    assert "nothing has been committed since" in detail and "clause 1 unmet: still" in detail
    assert grade.calls == [], "no grading turn for a commit the reviewer already judged"


def test_a_grader_timeout_spends_no_attempt(monkeypatch, tmp_path):
    grade = _grader(UNMET)
    timed_out = {"event": "review", "round_id": "SM_REV", "ok": False, "blocking": False,
                 "error": "review exceeded 600.0s"}
    _arm(monkeypatch, tmp_path, grade=grade, prior=[timed_out, timed_out, timed_out])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_attempt"] == 1 and len(grade.calls) == 1
    assert "1/2" in detail


def test_two_distinct_commits_refused_exhausts_and_the_findings_are_the_last(monkeypatch, tmp_path):
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_refusal("a" * 40, 1, "first"), _refusal("b" * 40, 2, "second")])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_exhausted"] and data["review_attempt"] == 3
    assert data["review_findings"] == "second" and grade.calls == []


def test_a_duplicate_pair_on_one_commit_counts_once(monkeypatch, tmp_path):
    """The 2026-09-11 shape: two review rows for the same head. One attempt."""
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_refusal("a" * 40, 1), _refusal("a" * 40, 1)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_attempt"] == 2 and len(grade.calls) == 1
    assert "abort and report" in detail


def test_the_review_event_carries_the_head_and_the_snapshot_verdict(monkeypatch, tmp_path):
    events = _arm(monkeypatch, tmp_path, grade=_grader(UNMET), head="")
    _Gate(7, ["app/x.py"], tmp_path).rung_review()
    ev = events[-1]
    assert ev["event"] == "review" and "head" in ev and ev["snapshot"] is False
    assert "working tree" in ev["snapshot_note"]


def test_the_review_rung_records_the_tree_its_citations_were_validated_against(
        monkeypatch, tmp_path):
    """#1442: the refusal cited `agent_mcp/facts.py:520-540` as a test and a
    landing at `08a4f4f0` that is not an object, and the record never said which
    tree it had graded — so the next reader could not re-run either check. A
    refusal now names its own tree."""
    grade = _grader(UNMET)
    events = _arm(monkeypatch, tmp_path, grade=grade, head="h" * 40)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and data["review_retry"] is True
    assert data["review_validated_head"] == "h" * 40
    assert data["review_validated_worktree"] == str(tmp_path)
    assert "hhhhhhhh" in detail and str(tmp_path) in detail
    ev = events[-1]
    assert ev["validated_head"] == "h" * 40 and ev["validated_worktree"] == str(tmp_path)


def test_the_recorded_tree_is_the_snapshot_the_grader_actually_read(
        monkeypatch, tmp_path, live_repo):
    """The tree the citations were checked in is the detached checkout, not the
    author's working tree, so that is the path the record carries."""
    repo, wt = live_repo
    head = git(wt, "rev-parse", "HEAD").stdout.strip()
    seen: dict = {}

    def grade(**kw):
        seen["root"] = Path(kw["worktree"])
        return {"ok": True, "error": "", "session_id": "s", "structured": UNMET,
                "structured_error": "", "text": "", "stop_reason": "stop", "duration_s": 1}

    events = _arm(monkeypatch, tmp_path, grade=grade, head=head)
    ok, detail, data = _Gate(7, ["app/x.py"], wt, live=repo).rung_review()
    assert ok is False and seen["root"] != wt
    assert data["review_validated_head"] == head
    assert data["review_validated_worktree"] == str(seen["root"])
    assert str(seen["root"]) in detail, "the refusal states the tree it graded"
    assert events[-1]["validated_worktree"] == str(seen["root"])
    assert events[-1]["validated_head"] == head


@pytest.fixture
def live_repo(tmp_path):
    repo = tmp_path / "live"; repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "app").mkdir(); (repo / "app" / "x.py").write_text("x = 1\n")
    git(repo, "add", "."); git(repo, "commit", "-q", "-m", "base")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "automod/SM_REV", str(wt))
    (wt / "app" / "x.py").write_text("x = 2\n")
    git(wt, "commit", "-q", "-am", "change")
    return repo, wt


def test_the_grader_reads_a_detached_checkout_of_the_commit_not_the_working_tree(
        monkeypatch, tmp_path, live_repo):
    repo, wt = live_repo
    head = git(wt, "rev-parse", "HEAD").stdout.strip()
    seen = {}

    def grade(**kw):
        root = Path(kw["worktree"])
        seen["root"] = root
        seen["head"] = git(root, "rev-parse", "HEAD").stdout.strip()
        seen["content"] = (root / "app" / "x.py").read_text()
        seen["existed"] = root.exists()
        return {"ok": True, "error": "", "session_id": "s", "structured": UNMET,
                "structured_error": "", "text": "", "stop_reason": "stop", "duration_s": 1}
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": "",
        "amendments": [], "human_clauses": []})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    # The author keeps editing: the working tree is dirty when the review runs.
    (wt / "app" / "x.py").write_text("x = 3  # mid-write\n")
    g = _Gate(7, ["app/x.py"], wt, live=repo)
    g.rung_review()
    assert seen["existed"] and seen["root"] != wt
    assert seen["head"] == head and seen["content"] == "x = 2\n", "the commit, not the edit"
    assert not seen["root"].exists(), "the snapshot is removed after grading"
    assert "worktree" not in " ".join(git(repo, "worktree", "list").stdout.split("\n")[1:]) or \
        str(seen["root"]) not in git(repo, "worktree", "list").stdout
    assert events[-1]["snapshot"] is True and events[-1]["head"] == head


# ── the backlog: a duplicate pair is not a disagreement ───────────────────

def test_two_refusals_of_one_commit_are_not_a_disagreement(isolated):
    write_item(isolated, 578, clauses=["clause a", "clause b"])
    for rid in ("SM_1",):
        S.append_event({"event": "backlog_implement", "item_id": 578, "phase": "finished",
                        "round_id": rid, "stop_reason": "stop", "num_turns": 5}, path=S.LEDGER_PATH)
    _review("SM_1", 578, head="h" * 40, clauses={1: "met", 2: "unmet"}, attempt=1)
    _review("SM_1", 578, head="h" * 40, clauses={1: "met", 2: "unmet"}, attempt=1)
    assert B.review_disagreement(S.LEDGER_PATH, 578) is None
    _review("SM_1", 578, head="i" * 40, clauses={1: "met", 2: "unmet"}, attempt=2)
    assert B.review_disagreement(S.LEDGER_PATH, 578) == 2
    # Rows without a head — every review before 2026-09-11 — keep the old reading.
    write_item(isolated, 579, clauses=["clause a"])
    S.append_event({"event": "backlog_implement", "item_id": 579, "phase": "finished",
                    "round_id": "SM_2", "stop_reason": "stop", "num_turns": 5}, path=S.LEDGER_PATH)
    _review("SM_2", 579, head="", clauses={1: "unmet"})
    _review("SM_2", 579, head="", clauses={1: "unmet"})
    assert B.review_disagreement(S.LEDGER_PATH, 579) == 1


# ── amendments: the contract can move, under the second reader's eye ─────

def _unsat_review(rid, item_id, clause):
    _review(rid, item_id, head="h" * 40, clauses={clause: "unsatisfiable"})


def _implement(item_id, rid):
    """The row `review_events_for_item` needs to attribute a round to an item."""
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": rid, "stop_reason": "stop", "num_turns": 5}, path=S.LEDGER_PATH)


def _round_start(rid, *, item_id=None, **extra):
    row = {"event": "round_start", "round_id": rid, "base": "b" * 40}
    if item_id:
        row["item_id"] = int(item_id)
    S.append_event({**row, **extra}, path=S.LEDGER_PATH)


def _resume_of(item):
    """The round id each #4992-clause-2 negative opens under."""
    return {4993: "SM_none", 4994: "SM_wrong", 4995: "SM_self",
            4996: "SM_conflict", 4997: "SM_missing"}[item]


# ── a resumed round inherits the amendment its prior round was told to make ─
#
# #4992, measured on #4988 across two rounds and one byte-identical file
# (`tests/test_autonomy_jobs_doc_claims.py` is blob c2cb97b9bd59ad94d2c3eccf6f045f0f9ae59513
# at both a20024825 and ac45fda72). Round SM_20261208_074120's last graded review
# booked clause 4 `unsatisfiable` and its rung told the round to amend it with
# `automod_amend_clause`; that turn died on `turn_timeout` without amending. The
# round that followed, SM_20261208_084458, was opened `from_branch=automod/SM_20261208_074120`
# — same commit content, new head after the rebase — and graded the same clause
# `partial`. The door asked only for THIS round's word, refused naming the round
# that was never told anything, and the item ended in `review_escalated` at
# 2026-12-08T09:09:01Z with its unattended attempts spent.
#
# The asymmetry is the defect: the rung may speak from the prior round's verdict
# (`gate.py` builds the amend instruction off any clause graded `unsatisfiable`)
# while the door could not hear it. The third arm below admits exactly one thing —
# the resumed round, the same item, the same clause index.

def test_a_resumed_round_amends_the_clause_its_prior_round_was_told_to_amend(isolated):
    """#4992 clause 1: the replay of the #4988 sequence."""
    path = write_item(isolated, 4988, clauses=["clause a", "clause b", "clause c", "clause d",
                                               "clause e"])
    for rid in ("SM_20261208_074120", "SM_20261208_084458"):
        _implement(4988, rid)
    _round_start("SM_20261208_084458", item_id=4988,
                 from_branch="automod/SM_20261208_074120", rebased_onto="e" * 40)
    _review("SM_20261208_074120", 4988, head="a2002482" + "0" * 32,
            clauses={1: "met", 2: "met", 3: "met", 4: "unsatisfiable", 5: "met"})
    _review("SM_20261208_084458", 4988, head="ac45fda7" + "0" * 32,
            clauses={1: "met", 2: "met", 3: "met", 4: "partial", 5: "met"})
    want = "the header comment names only divergences whose kind is stated in the table"
    rec = B.amend_clause(4988, 4, want, "no node grades comment prose, so no diff can meet it",
                         round_id="SM_20261208_084458")
    assert rec["state"] == "pending" and rec["clause"] == 4
    assert rec["round_id"] == "SM_20261208_084458", "recorded under THIS round, settled by its next review"
    assert rec["was"] == "clause d" and rec["now"] == want
    assert "SM_20261208_074120" in rec["basis"], rec["basis"]
    assert "unsatisfiable" in rec["basis"] and "partial" in rec["basis"], rec["basis"]
    fm = _fm(path)
    assert fm["acceptance_clauses"] == ["clause a", "clause b", "clause c", want, "clause e"]
    assert B.pending_amendments(fm) == [rec]
    log = fm["activity_log"][-1]
    assert "amended clause 4" in log and "SM_20261208_074120" in log
    assert f"round SM_20261208_084458 amended clause 4 ({rec['basis']}" in log


def test_a_resumed_round_can_amend_before_its_own_review_has_run(isolated):
    """The first refusal in the real case fired at ~08:5xZ, before SM_20261208_084458
    had a review row of its own at all (its only row is ts 1796720689, 09:04Z). A
    round obeying the instruction it was handed must not need its own grading first."""
    path = write_item(isolated, 4989, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p", "SM_c"):
        _implement(4989, rid)
    _round_start("SM_c", item_id=4989, from_branch="automod/SM_p")
    _unsat_review("SM_p", 4989, 4)
    assert B.last_graded_review(S.LEDGER_PATH, "SM_c") is None
    rec = B.amend_clause(4989, 4, "clause d, narrowed", "no grader can cite a node for it",
                         round_id="SM_c")
    assert rec["state"] == "pending" and "SM_p" in rec["basis"]
    assert _fm(path)["acceptance_clauses"] == ["clause a", "clause b", "clause c",
                                               "clause d, narrowed"]


def test_a_resumed_round_writes_the_resume_the_amender_can_read(monkeypatch, tmp_path, isolated):
    """The two halves of the third arm live in different modules: `round.start`
    writes the `round_start` row and `amend_clause` reads it. This drives the real
    `start()` over a resume — a branch that exists, a rebase that succeeds, the old
    branch deleted — so the key the door trusts is the one that is actually
    written, not one the test invented."""
    path = write_item(isolated, 5011, clauses=["clause a", "clause b", "clause c", "clause d"])
    _implement(5011, "SM_PRIOR")
    _unsat_review("SM_PRIOR", 5011, 4)
    monkeypatch.setattr(S, "ensure_dirs", lambda: None)
    monkeypatch.setattr(S, "require_enabled", lambda *a, **k: None)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)

    class _Lock:
        def __init__(self, **k): pass
        def acquire(self): return self
        def release(self): pass
    monkeypatch.setattr(S, "Lock", _Lock)
    monkeypatch.setattr(W, "dirty_paths", lambda repo=None: [])
    monkeypatch.setattr(W, "prune", lambda repo=None: None)
    monkeypatch.setattr(W, "prune_orphans", lambda repo=None: [])
    monkeypatch.setattr(W, "branch_exists", lambda repo, branch: True)
    monkeypatch.setattr(W, "create_from_branch", lambda rid, branch, repo=None: tmp_path / "wt")
    monkeypatch.setattr(W, "rebase_onto", lambda wt, onto, *, upstream=None: (True, "", []))
    monkeypatch.setattr(W, "delete_branch", lambda repo, branch: True)
    monkeypatch.setattr(R, "_round_id", lambda: "SM_RESUME")
    out = R.start("implement #5011", base="a" * 40, item_id=5011,
                  from_branch="automod/SM_PRIOR")
    assert out["from_branch"] == "automod/SM_PRIOR" and out["rebased_onto"] == "a" * 40
    rec = B.amend_clause(5011, 4, "clause d, narrowed", "the prior round's grader called it "
                                                      "unsatisfiable", round_id="SM_RESUME")
    assert rec["state"] == "pending" and "SM_PRIOR" in rec["basis"]
    assert _fm(path)["acceptance_clauses"][3] == "clause d, narrowed"


def test_the_prior_verdict_only_opens_the_door_for_a_round_that_resumed_that_branch(isolated):
    """#4992 clause 2: the resume is what the prior verdict buys, so every other
    shape of `from_branch` keeps the old refusal, byte for byte, naming THIS round.
    `round.py` writes the key on EVERY round start — including a resume that
    conflicted or found no branch, which leaves a FRESH worktree — so a key
    present is not a resume."""
    for item, extra in {
            4993: {},                                        # no from_branch at all
            4994: {"from_branch": "automod/SM_other"},        # a different round's branch
            4995: {"from_branch": "automod/SM_self"},         # the round's OWN name
            4996: {"from_branch": "automod/SM_p", "from_branch_conflict": ["app/x.py"]},
            4997: {"from_branch": "automod/SM_p", "from_branch_missing": True},
    }.items():
        path = write_item(isolated, item, clauses=["clause a", "clause b", "clause c", "clause d"])
        rid = _resume_of(item)
        _implement(item, "SM_p")
        _implement(item, rid)
        _unsat_review("SM_p", item, 4)
        _round_start(rid, item_id=item, **extra)
        with pytest.raises(ValueError) as exc:
            B.amend_clause(item, 4, "clause d, narrowed", "because", round_id=rid)
        assert str(exc.value) == (
            f"the review rung has not judged clause 4 unsatisfiable in round {rid}; "
            "only a clause the grader marked unsatisfiable may be amended"), item
        assert not B.pending_amendments(_fm(path))
        assert _fm(path)["acceptance_clauses"] == ["clause a", "clause b", "clause c", "clause d"]


def test_the_look_back_is_per_item_and_per_clause_index(isolated):
    """#4992 clause 3: a prior `unsatisfiable` opens only its own item's own clause."""
    # Same item, a different clause index: clause 2 was the unsatisfiable one.
    write_item(isolated, 5001, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p1", "SM_r1"):
        _implement(5001, rid)
    _round_start("SM_r1", item_id=5001, from_branch="automod/SM_p1")
    _unsat_review("SM_p1", 5001, 2)
    with pytest.raises(ValueError, match="not judged clause 4 unsatisfiable in round SM_r1"):
        B.amend_clause(5001, 4, "clause d, narrowed", "because", round_id="SM_r1")
    # …and the clause the prior round really did call unsatisfiable does open.
    assert B.amend_clause(5001, 2, "clause b, narrowed", "same defect",
                          round_id="SM_r1")["clause"] == 2
    # A prior graded review belonging to a DIFFERENT item does not travel.
    write_item(isolated, 5002, clauses=["clause a", "clause b", "clause c", "clause d"])
    write_item(isolated, 5003, clauses=["clause a"])
    _implement(5003, "SM_p2")            # the resumed round's item was 5003
    _implement(5002, "SM_r2")            # this round is on 5002
    _round_start("SM_r2", item_id=5002, from_branch="automod/SM_p2")
    _unsat_review("SM_p2", 5003, 4)
    with pytest.raises(ValueError, match="not judged clause 4 unsatisfiable in round SM_r2"):
        B.amend_clause(5002, 4, "clause d, narrowed", "because", round_id="SM_r2")
    # Only the PRIOR round's LAST graded review counts. A first `unsatisfiable`
    # that its own next review walked back to `partial` is not a standing verdict.
    write_item(isolated, 5004, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p3", "SM_r3"):
        _implement(5004, rid)
    _round_start("SM_r3", item_id=5004, from_branch="automod/SM_p3")
    _review("SM_p3", 5004, head="f" * 40, clauses={4: "unsatisfiable"})
    _review("SM_p3", 5004, head="g" * 40, clauses={4: "partial"})
    with pytest.raises(ValueError, match="not judged clause 4 unsatisfiable in round SM_r3"):
        B.amend_clause(5004, 4, "clause d, narrowed", "because", round_id="SM_r3")
    # A review row that never graded (`ok` false) is not a grading either.
    write_item(isolated, 5005, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p4", "SM_r4"):
        _implement(5005, rid)
    _round_start("SM_r4", item_id=5005, from_branch="automod/SM_p4")
    _review("SM_p4", 5005, head="h" * 40, ok=False, blocking=False,
            clauses={4: "unsatisfiable"})
    with pytest.raises(ValueError, match="not judged clause 4 unsatisfiable in round SM_r4"):
        B.amend_clause(5005, 4, "clause d, narrowed", "because", round_id="SM_r4")


def test_a_prior_basis_amendment_is_settled_by_this_rounds_next_review(isolated):
    """#4992 clause 4: the record rides THIS round's id, so ratification keeps the
    new text and a refusal restores the old — exactly as for an amendment the
    round's own grader opened."""
    path = write_item(isolated, 5006, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p5", "SM_r5"):
        _implement(5006, rid)
    _round_start("SM_r5", item_id=5006, from_branch="automod/SM_p5")
    _unsat_review("SM_p5", 5006, 4)
    _review("SM_r5", 5006, head="h" * 40, clauses={4: "partial"})
    B.amend_clause(5006, 4, "clause d, narrowed", "prior round said unsatisfiable",
                   round_id="SM_r5")
    assert B.settle_amendments(5006, "SM_r5", ratified=True) == [4]
    fm = _fm(path)
    assert fm["acceptance_clauses"][3] == "clause d, narrowed"
    assert fm["clause_amendments"][-1]["state"] == "ratified"
    # A refusal, on a fresh amendment opened the same way, puts the text back.
    path2 = write_item(isolated, 5007, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p6", "SM_r6"):
        _implement(5007, rid)
    _round_start("SM_r6", item_id=5007, from_branch="automod/SM_p6")
    _unsat_review("SM_p6", 5007, 4)
    _review("SM_r6", 5007, head="h" * 40, clauses={4: "partial"})
    B.amend_clause(5007, 4, "clause d, weakened", "prior round said unsatisfiable",
                   round_id="SM_r6")
    assert B.settle_amendments(5007, "SM_r6", ratified=False, note="weaker than the held-out half") == [4]
    fm = _fm(path2)
    assert fm["acceptance_clauses"] == ["clause a", "clause b", "clause c", "clause d"]
    assert fm["clause_amendments"][-1]["state"] == "refused"
    assert B.pending_amendments(fm) == []


def test_a_prior_basis_amendment_buys_no_extra_graded_review(monkeypatch, tmp_path, isolated):
    """#4992 clause 4, the other half: an unratified one is orphaned like any
    leftover and cannot lift the two-attempt cap (`:1166`'s guard, this time on an
    amendment whose basis names a round that is not the gate's own)."""
    path = write_item(isolated, 5008, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p7", "SM_r7"):
        _implement(5008, rid)
    _round_start("SM_r7", item_id=5008, from_branch="automod/SM_p7")
    _unsat_review("SM_p7", 5008, 4)
    B.amend_clause(5008, 4, "clause d, narrowed", "prior round said unsatisfiable",
                   round_id="SM_r7")
    real_contract = RV.item_contract
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_refusal("a" * 40, 1, "first"), _refusal("b" * 40, 2, "second")])
    monkeypatch.setattr(RV, "item_contract", real_contract)
    ok, detail, data = _Gate(5008, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and data["review_exhausted"] and grade.calls == []
    fm = _fm(path)
    assert fm["clause_amendments"][0]["state"] == "orphaned"
    assert fm["acceptance_clauses"] == ["clause a", "clause b", "clause c", "clause d"]


def test_the_narrow_door_still_catches_an_implementer_rewriting_its_own_contract(isolated):
    """#4992 clause 5: a first-time `partial` with no `unsatisfiable` anywhere on
    the item still refuses — and the look-back is a SEPARATE lookup, so
    `last_graded_review` still sees nothing item-wide."""
    path = write_item(isolated, 5009, clauses=["clause a", "clause b", "clause c", "clause d"])
    _implement(5009, "SM_solo")
    _round_start("SM_solo", item_id=5009)
    _review("SM_solo", 5009, head="h" * 40, clauses={4: "partial"})
    with pytest.raises(ValueError, match="not judged clause 4 unsatisfiable in round SM_solo"):
        B.amend_clause(5009, 4, "clause d, narrowed", "because", round_id="SM_solo")
    # An `unmet` is the same case, and a stored sentinel still opens on the
    # grader's own `partial` with no prior round on the item at all.
    _review("SM_solo", 5009, head="i" * 40, clauses={3: "unmet"})
    with pytest.raises(ValueError, match="not judged clause 3 unsatisfiable in round SM_solo"):
        B.amend_clause(5009, 3, "clause c, narrowed", "because", round_id="SM_solo")
    assert _fm(path)["acceptance_clauses"] == ["clause a", "clause b", "clause c", "clause d"]
    # The separate-lookup claim: the prior round HAS a graded review and this
    # round resumes it, yet `last_graded_review` still returns None for a round
    # with no rows of its own (#860, pinned at :483).
    write_item(isolated, 5010, clauses=["clause a", "clause b", "clause c", "clause d"])
    for rid in ("SM_p8", "SM_r8"):
        _implement(5010, rid)
    _round_start("SM_r8", item_id=5010, from_branch="automod/SM_p8")
    _unsat_review("SM_p8", 5010, 4)
    assert B.last_graded_review(S.LEDGER_PATH, "SM_r8") is None, "#860: nothing item-wide"
    assert B.amend_clause(5010, 4, "clause d, narrowed", "prior round",
                          round_id="SM_r8")["state"] == "pending"


def test_amend_refuses_a_clause_the_reviewer_did_not_call_unsatisfiable(isolated):
    path = write_item(isolated, 600, clauses=["clause a", "clause b"])
    with pytest.raises(ValueError, match="not judged clause 1 unsatisfiable"):
        B.amend_clause(600, 1, "a, narrowed", "because", round_id="SM_a")
    _unsat_review("SM_a", 600, 2)
    with pytest.raises(ValueError, match="not judged clause 1"):
        B.amend_clause(600, 1, "a, narrowed", "because", round_id="SM_a")
    assert _fm(path)["acceptance_clauses"] == ["clause a", "clause b"]


def _confirm(item_id, surface):
    S.append_event({"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
                    "surface": surface, "acceptance": "x"}, path=S.LEDGER_PATH)


def test_amend_on_a_vault_surface_item_names_the_surface_and_the_route_that_works(isolated):
    """#1987: no vault row carries a round_id, so the old answer — "the review rung
    has not judged clause N unsatisfiable" — was a claim about a review this lookup
    cannot see."""
    path = write_item(isolated, 1987, clauses=["clause a", "clause b"])
    _confirm(1987, "vault")
    assert B.last_graded_review(S.LEDGER_PATH, "SM_other") is None, "#860: nothing item-wide"
    with pytest.raises(ValueError) as exc:
        B.amend_clause(1987, 2, "b, narrowed", "cannot be met", round_id="SM_other")
    msg = str(exc.value)
    assert "vault surface" in msg and B.VAULT_NO_AMENDMENT_ROUTE in msg
    assert "edit the clause on the backlog item" in msg and "file a blocker" in msg
    assert "not judged" not in msg and "unsatisfiable" not in msg
    assert _fm(path)["acceptance_clauses"] == ["clause a", "clause b"]


def test_amend_on_a_code_surface_item_is_unchanged_by_the_vault_refusal(isolated):
    path = write_item(isolated, 1988, clauses=["clause a", "clause b"])
    _confirm(1988, "code")
    with pytest.raises(ValueError, match="not judged clause 2 unsatisfiable"):
        B.amend_clause(1988, 2, "b, narrowed", "why", round_id="SM_c")
    _unsat_review("SM_c", 1988, 2)
    rec = B.amend_clause(1988, 2, "b, narrowed", "why", round_id="SM_c")
    assert rec["state"] == "pending" and rec["round_id"] == "SM_c"
    assert _fm(path)["acceptance_clauses"] == ["clause a", "b, narrowed"]
    assert [a["state"] for a in B.pending_amendments(_fm(path))] == ["pending"]
    # A vault-surface item that DOES have a graded code review for the round is
    # judged on that review, like any other.
    write_item(isolated, 1989, clauses=["clause a"])
    _confirm(1989, "vault")
    _unsat_review("SM_d", 1989, 1)
    assert B.amend_clause(1989, 1, "a2", "why", round_id="SM_d")["state"] == "pending"


def test_amend_writes_pending_and_the_next_review_ratifies_or_restores(isolated):
    path = write_item(isolated, 601, clauses=["clause a", "clause b"])
    _unsat_review("SM_a", 601, 2)
    rec = B.amend_clause(601, 2, "b, satisfiable", "the held-out half is in USER.md", round_id="SM_a")
    fm = _fm(path)
    assert fm["acceptance_clauses"] == ["clause a", "b, satisfiable"]
    assert B.pending_amendments(fm) == [rec] and rec["state"] == "pending" and rec["was"] == "clause b"
    assert "amended clause 2" in fm["activity_log"][-1]
    with pytest.raises(ValueError, match="already amended"):
        B.amend_clause(601, 2, "again", "x", round_id="SM_a")
    # the contract the grader and implementer read is the amended one
    assert B.acceptance_clauses_of({}, fm) == ["clause a", "b, satisfiable"]
    assert B.settle_amendments(601, "SM_a", ratified=False, note="weaker") == [2]
    fm = _fm(path)
    assert fm["acceptance_clauses"] == ["clause a", "clause b"] and fm["clause_amendments"][0]["state"] == "refused"
    assert B.pending_amendments(fm) == []
    # …and a ratification keeps the text
    _unsat_review("SM_b", 601, 2)
    B.amend_clause(601, 2, "b, take two", "still", round_id="SM_b")
    assert B.settle_amendments(601, "SM_b", ratified=True) == [2]
    fm = _fm(path)
    assert fm["acceptance_clauses"] == ["clause a", "b, take two"]
    assert fm["clause_amendments"][-1]["state"] == "ratified"
    assert B.settle_amendments(601, "SM_b", ratified=True) == [], "settled once"


# ── a sentinel clause is amendable without the grader's word ───────────────
#
# #4951 reached the review rung holding the triage sentinel `PLACEHOLDER` as its
# clause 1, and the grader wrote in its own note that the clause "states no
# condition any diff could satisfy" — while booking the verdict as `partial`.
# The amendment route asks only for the token `unsatisfiable`, that token appears
# nowhere in such a grading, and so the one tool built to replace a sentinel
# refused to replace one: two rounds spent, and an item in the pool with no
# contract it can pass. The arm added here decides from the STORED TEXT — a row
# that is nothing but a sentinel word states no condition by definition, whatever
# the grader called it — and leaves every other clause exactly as it was.

def test_a_sentinel_clause_is_amendable_on_the_graders_own_partial(isolated):
    """#4953 clause 1: the repair route opens on a stored sentinel word.

    The word list is owed.py's `_PLACEHOLDER_NAMES` plus `fixme`, so the row is
    recognised case-insensitively and after `clean_clauses` folded a numbered row
    into `PLACEHOLDER PLACEHOLDER`.
    """
    path = write_item(isolated, 4951, clauses=["PLACEHOLDER", "clause b"])
    _review("SM_4951", 4951, head="h" * 40, clauses={1: "partial", 2: "met"})
    want = "task 117 is rostered once in every membership surface"
    rec = B.amend_clause(4951, 1, want, "the stored clause is a sentinel, not a condition",
                         round_id="SM_4951")
    assert rec["state"] == "pending" and rec["was"] == "PLACEHOLDER" and rec["now"] == want
    assert rec["round_id"] == "SM_4951" and rec["clause"] == 1
    fm = _fm(path)
    assert fm["acceptance_clauses"] == [want, "clause b"]
    assert B.pending_amendments(fm) == [rec]
    assert B.acceptance_clauses_of({}, fm) == [want, "clause b"]
    log = fm["activity_log"][-1]
    assert "amended clause 1" in log
    assert "judged it unsatisfiable" not in log, (
        "the log must not book a grading this round never got")
    # Every sentinel spelling that can reach disk, and the folded row, open the
    # same arm. Lowercase `todo`/`tbd`/`fixme` cannot be stored at all — a bare
    # lowercase word is the payload-key shape `names_a_demand` refuses — so the
    # spellings on disk are the uppercase ones, and the rest of the vocabulary is
    # checked on the predicate itself below.
    for n, stored in ((4952, "TODO"), (4953, "FIXME"), (4954, "Follow-up"),
                      (4955, "PLACEHOLDER PLACEHOLDER")):
        write_item(isolated, n, clauses=[stored])
        _review(f"SM_{n}", n, head="h" * 40, clauses={1: "partial"})
        rec = B.amend_clause(n, 1, "a condition a diff can meet", "sentinel",
                             round_id=f"SM_{n}")
        assert rec["was"] == stored, f"{stored!r} did not read as a sentinel: {rec}"
    # The whole vocabulary, and the false positive that must stay graded.
    assert [w for w in ("placeholder", "PLACEHOLDER", "PLACEHOLDER placeholder", "todo", "tbd",
                        "tbd.", "1. FIXME", "follow-up", "follow up", "none", "TBD.")
            if not B.clause_is_placeholder(w)] == [], "a sentinel spelling read as a condition"
    assert not B.clause_is_placeholder("the placeholder fixture is renamed")
    assert not B.clause_is_placeholder("the item is filed under the name TODO and reaped")


def test_a_real_clause_still_needs_the_graders_word_after_the_sentinel_arm(isolated):
    """#4953 clause 2: the new arm opens on a sentinel and on nothing else.

    `test_amend_refuses_a_clause_the_reviewer_did_not_call_unsatisfiable` is the
    node that pins the old rule; this one pins that the rule still holds on the
    SAME item where a neighbouring clause is now amendable, with the refusal
    message byte-for-byte what it was — it names the round and the clause index.
    """
    path = write_item(isolated, 602, clauses=["PLACEHOLDER", "clause b"])
    _review("SM_e", 602, head="h" * 40, clauses={1: "partial", 2: "partial"})
    with pytest.raises(ValueError) as exc:
        B.amend_clause(602, 2, "b, narrowed", "because", round_id="SM_e")
    assert str(exc.value) == (
        "the review rung has not judged clause 2 unsatisfiable in round SM_e; only a "
        "clause the grader marked unsatisfiable may be amended")
    assert _fm(path)["acceptance_clauses"] == ["PLACEHOLDER", "clause b"]
    assert B.pending_amendments(_fm(path)) == []
    # …while the sentinel clause on the same item is amendable right now.
    assert B.amend_clause(602, 1, "a real condition", "sentinel",
                          round_id="SM_e")["was"] == "PLACEHOLDER"


# ── a prose-only contract is still a contract the amender can see ─────────
#
# The review rung reads an item's clauses through `acceptance_clauses_of`
# (front matter, then the confirmed triage event, then the prose acceptance as
# one clause) while `amend_clause` read the front matter alone. An item
# confirmed with prose acceptance and an empty parsed list — the shape
# `record_verdict` writes when triage emits prose — therefore had a grader that
# could see the clause and an amendment route that could not. Measured
# 2026-09-21: 6 open confirmed items in that state (#527, #545, #682, #1012,
# #1173, #1301), and on each one a review-rung `unsatisfiable` refusal on
# clause 1 was unamendable, which made the round unlandable by construction
# (#1349; round SM_20260921_204125 on #1012, whose gate.json literally says
# "amend it with automod_amend_clause and gate again").

PROSE_ACCEPTANCE = ("the survey must not read memory/facts/ and every source_file it "
                    "emits must resolve on disk")
PROSE_LETTERED = ("(a) the survey must not read memory/facts/; (b) every source_file it "
                  "emits must resolve on disk")


def _prose_only_confirmed(d: Path, item_id, *, prose=PROSE_ACCEPTANCE, parsed=()):
    """An item with no `acceptance_clauses` in front matter, confirmed with
    `acceptance_clauses: []` and prose — #1012's recorded shape."""
    path = write_item(d, item_id)
    S.append_event({"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
                    "acceptance": prose, "acceptance_clauses": list(parsed)},
                   path=S.LEDGER_PATH)
    return path


def test_a_prose_only_clause_can_be_amended_and_seeds_the_front_matter(isolated):
    """The grader's clause and the amender's clause become one list (#1349)."""
    path = _prose_only_confirmed(isolated, 640)
    graded = RV.item_contract(640)["clauses"]          # what the review rung reads
    assert graded == [PROSE_ACCEPTANCE], "the prose fallback is one clause"
    _unsat_review("SM_p", 640, 1)
    rec = B.amend_clause(640, 1, "grep memory/facts/ -> 0, and every emitted source_file "
                                 "resolves", "the graded arms are both human_clauses",
                         round_id="SM_p")
    assert rec["state"] == "pending" and rec["was"] == graded[0], "the seeded index is the graded index"
    fm = _fm(path)
    assert fm["acceptance_clauses"] == [rec["now"]], "the seeded list, entry 1 replaced"
    assert B.pending_amendments(fm) == [rec]
    assert "amended clause 1" in fm["activity_log"][-1]
    # the next review reads the amended contract, not the prose it came from
    after = RV.item_contract(640)["clauses"]
    assert after == [rec["now"]] and PROSE_ACCEPTANCE not in " ".join(after)


def test_seeding_writes_the_grader_s_whole_list_and_only_touches_the_amended_index(isolated):
    """A lettered prose acceptance is TWO clauses to the grader; seeding must
    land all of them, so the amended index stays the graded index."""
    path = _prose_only_confirmed(isolated, 641, prose=PROSE_LETTERED)
    graded = RV.item_contract(641)["clauses"]
    assert len(graded) == 2, graded
    _unsat_review("SM_p", 641, 1)
    rec = B.amend_clause(641, 1, "grep memory/facts/ -> 0", "clause (a) is graded against a "
                                                            "human-only arm", round_id="SM_p")
    assert rec["was"] == graded[0]
    fm = _fm(path)
    assert fm["acceptance_clauses"] == [rec["now"], graded[1]]
    assert RV.item_contract(641)["clauses"] == [rec["now"], graded[1]]


def test_a_seeded_amendment_ratifies_or_restores_like_any_other(isolated):
    """`settle_amendments` reads the on-disk list, so seeding is what lets a
    refused amendment put the prose clause back (#1349 clause 3)."""
    path = _prose_only_confirmed(isolated, 642, prose=PROSE_LETTERED)
    graded = RV.item_contract(642)["clauses"]
    _unsat_review("SM_p", 642, 2)
    rec = B.amend_clause(642, 2, "every emitted source_file resolves", "narrowed to the "
                                                                       "measurement half",
                         round_id="SM_p")
    assert rec["was"] == graded[1]
    assert _fm(path)["acceptance_clauses"] == [graded[0], rec["now"]]
    assert B.settle_amendments(642, "SM_p", ratified=False, note="weaker") == [2]
    fm = _fm(path)
    assert fm["acceptance_clauses"] == graded, "the graded clause restored, not lost"
    assert fm["clause_amendments"][0]["state"] == "refused" and B.pending_amendments(fm) == []
    _unsat_review("SM_q", 642, 2)
    B.amend_clause(642, 2, "every emitted source_file resolves, pinned by test", "again",
                   round_id="SM_q")
    assert B.settle_amendments(642, "SM_q", ratified=True) == [2]
    assert _fm(path)["acceptance_clauses"] == [graded[0], "every emitted source_file resolves, "
                                                          "pinned by test"]


def test_an_item_with_no_clause_from_either_source_still_refuses(isolated):
    """The #1020 refusal survives: seeding may invent a contract that was never
    confirmed, so an item with neither on-disk clauses nor prose refuses."""
    no_prose = _prose_only_confirmed(isolated, 643, prose="none")
    _unsat_review("SM_p", 643, 1)
    with pytest.raises(ValueError, match="has no acceptance_clauses on disk to amend"):
        B.amend_clause(643, 1, "anything", "because", round_id="SM_p")
    never_confirmed = write_item(isolated, 644)
    _unsat_review("SM_p", 644, 1)
    with pytest.raises(ValueError, match="has no acceptance_clauses on disk to amend"):
        B.amend_clause(644, 1, "anything", "because", round_id="SM_p")
    assert "acceptance_clauses" not in _fm(no_prose)
    assert "acceptance_clauses" not in _fm(never_confirmed)


def test_seeding_never_rewrites_a_front_matter_that_parsed_to_no_keys(isolated):
    """Seeding from the ledger makes `_write_item` reachable on an item whose
    front matter failed to parse — the #1020 destruction shape. It refuses."""
    path = _prose_only_confirmed(isolated, 645)
    broken = ('---\nstatus: up_next\nacceptance_clauses: ["unterminated\n'
              '---\n\n# A thing\n\nDo it.\n')
    path.write_text(broken, encoding="utf-8")
    _unsat_review("SM_p", 645, 1)
    with pytest.raises(ValueError, match="parsed to no keys"):
        B.amend_clause(645, 1, "anything", "because", round_id="SM_p")
    assert path.read_text(encoding="utf-8") == broken, "the unparseable front matter stands"


def test_the_amend_tool_reports_a_seeded_amendment_instead_of_the_error(isolated, tmp_path):
    """The seam the refusal actually travels: the round calls
    `automod_amend_clause`, the MCP tool binds the item from its run spec and
    calls `amend_clause`. On a prose-only item that call answered with the
    error #1349 is named for, inside the round that had no way to act on it."""
    (S.ROUNDS_DIR / "SM_p").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_p" / "run_spec.yaml").write_text(yaml.safe_dump(
        {"code": {"base_commit": "b" * 40}, "item": {"id": 646}}))
    _prose_only_confirmed(isolated, 646)
    _unsat_review("SM_p", 646, 1)
    out = T._amend_clause("SM_p", 1, "the measurement half alone", "both graded arms are human-only")
    assert out.get("amended", {}).get("now") == "the measurement half alone", out
    assert out["item_id"] == 646 and "Gate again" in out["next"]


def test_decide_names_the_amend_tool_and_a_refused_amendment(tmp_path):
    parsed = RV.parse_review({"premise": "sound", "summary": "", "clauses": [
        {"clause": 1, "verdict": "unsatisfiable", "evidence_path": "", "evidence_line": 0,
         "test_node_id": "", "how_verified": "read", "note": "the split is contaminated"}],
        "test_honesty": [], "seams_unverified": [], "amendments_ok": False,
        "amendments_note": "the new clause drops the A/B"},
        worktree=tmp_path, changed_tests=[], n_clauses=1)
    assert parsed["amendments_ok"] is False and parsed["amendments_note"].startswith("the new")
    kind, findings = RV.decide(parsed, [], amendments=[{"clause": 1}])
    assert kind == "retry"
    assert "amendment of clause(s) 1 refused" in findings and "drops the A/B" in findings
    assert "automod_amend_clause(round_id, clause=1" in findings
    # no amendments shown → the flag is inert whatever the grader wrote
    kind, findings = RV.decide(parsed, [], amendments=[])
    assert "refused" not in findings
    # absent from the object → ok
    assert RV.parse_review({"premise": "sound", "summary": "", "clauses": [], "test_honesty": [],
                            "seams_unverified": []}, worktree=tmp_path, changed_tests=[],
                           n_clauses=1)["amendments_ok"] is True


def test_the_review_schema_carries_the_new_verdict_and_the_ratification_flag():
    props = RV.REVIEW_SCHEMA["properties"]
    assert "unsatisfiable" in props["clauses"]["items"]["properties"]["verdict"]["enum"]
    assert "amendments_ok" in RV.REVIEW_SCHEMA["required"]
    assert RV.summarize_clauses({"clauses": [{"verdict": "unsatisfiable"}]}) == "1 unsatisfiable"


def test_the_rung_settles_amendments_with_the_verdict(monkeypatch, tmp_path):
    settled = []
    monkeypatch.setattr(B, "settle_amendments",
                        lambda iid, rid, *, ratified, note="": settled.append((iid, rid, ratified)) or [1])
    obj = dict(UNMET, amendments_ok=False, amendments_note="weaker")
    contract = {"id": 7, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": "",
                "amendments": [{"clause": 1, "was": "c0", "now": "c", "reason": "r", "round_id": "SM_REV"}],
                "human_clauses": []}
    _arm(monkeypatch, tmp_path, grade=_grader(obj), head="", contract=contract)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert settled == [(7, "SM_REV", False)] and "refused" in detail


def test_the_prompt_shows_amendments_and_human_clauses(tmp_path):
    contract = {"id": 7, "title": "t", "body": "b", "clauses": ["the first flag defaults to off", "the second flag defaults to off"], "path": "",
                "amendments": [{"clause": 2, "was": "old", "now": "new", "reason": "why", "round_id": "SM_x"}],
                "human_clauses": ["Alan audits ten items"]}
    text = RV.build_prompt(contract=contract, diff="", diff_truncated=False, changed_tests=[],
                           test_counts={}, worktree=tmp_path, run_tests=tmp_path / "rt")
    assert "<amendments>" in text and "was: old" in text and "now: new" in text
    assert "<human_clauses>" in text and "Alan audits ten items" in text
    assert "graded here" in text
    assert "`unsatisfiable` if NO diff" in text
    # A clause that needs live traffic is `post_landing` — it lands and waits
    # for a person — while `unsatisfiable` stays for a clause no diff could
    # ever satisfy, whose remedy is an amendment. Telling the grader to use
    # the second for the first is what parked #859 with the mechanism
    # complete on both commits.
    assert "only be OBSERVED after the change has landed" in text
    assert "is `post_landing`" in text
    assert "does not refuse the round" in text
    assert "not `partial` and not `unsatisfiable`" in text


def test_the_new_tools_are_denied_to_the_grader_and_to_workers_and_annotated():
    for name in ("automod_gate_wait", "automod_amend_clause"):
        assert name in RV.REVIEW_DENY
        assert name in C.WORKER_AUTOMOD_BAN
    assert "automod_amend_clause" in A.REPEAT_EXPECTED
    assert "automod_gate_wait" in A.READ_ONLY and "automod_gate_wait" not in A.REPEAT_EXPECTED


def test_amend_tool_binds_the_item_from_the_run_spec(isolated, tmp_path):
    (S.ROUNDS_DIR / "SM_a").mkdir(parents=True)
    (S.ROUNDS_DIR / "SM_a" / "run_spec.yaml").write_text(yaml.safe_dump(
        {"code": {"base_commit": "b" * 40}, "item": {"id": 602}}))
    write_item(isolated, 602, clauses=["clause a"])
    out = T._amend_clause("SM_a", 1, "a'", "r")
    assert "not judged clause 1 unsatisfiable" in out["error"]
    _unsat_review("SM_a", 602, 1)
    out = T._amend_clause("SM_a", 1, "a'", "r")
    assert out["amended"]["now"] == "a'" and out["item_id"] == 602 and "Gate again" in out["next"]
    assert "no run spec" in T._amend_clause("SM_none", 1, "a", "r")["error"]


# ── human clauses: a person's job stays out of the contract ──────────────

def test_triage_parses_human_clauses_from_both_paths():
    text = ("VERDICT: confirmed\nSURFACE: code\nCHECK: x\nEVIDENCE: y\nACCEPTANCE: z\n"
            "ACCEPTANCE_CLAUSES:\n1. a runner exists\nHUMAN_CLAUSES:\n1. Alan audits ten items\n"
            "SPAWNED: none\n")
    parsed = AT.parse_verdict(text)
    assert parsed["acceptance_clauses"] == ["a runner exists"]
    assert parsed["human_clauses"] == ["Alan audits ten items"]
    structured = AT._from_structured({"verdict": "confirmed", "surface": "code", "check": "x",
                                      "evidence": "y", "acceptance": "z",
                                      "acceptance_clauses": ["a runner exists"], "human_clauses": ["h ruling pending"],
                                      "spawned": []}, B.VERDICTS, B.SURFACES)
    assert structured["human_clauses"] == ["h ruling pending"]
    assert "human_clauses" in B.TRIAGE_VERDICT_SCHEMA["required"]
    assert "HUMAN_CLAUSES:" in AT.PROMPT and "not an acceptance clause" in AT.PROMPT
    assert "can only run after landing" in AT.PROMPT


def test_record_verdict_writes_human_clauses_beside_the_contract(isolated):
    path = write_item(isolated, 610, status="draft")
    item = B.load_item(path)
    B.record_verdict(item, "confirmed", "ev", check="c", close=False, acceptance="acc",
                     acceptance_clauses=["clause a"], human_clauses=["Alan signs off"])
    fm = _fm(path)
    assert fm["acceptance_clauses"] == ["clause a"] and fm["human_clauses"] == ["Alan signs off"]
    assert "Owed after landing" in path.read_text()
    assert B.human_clauses_of({}, fm) == ["Alan signs off"]
    assert B.human_clauses_for_item(path, {}) == ["Alan signs off"]
    assert B.human_clauses_for_item(None, {"human_clauses": ["x sign-off"]}) == ["x sign-off"]


def test_a_met_landing_with_human_clauses_closes_and_owes_them(isolated):
    """#1210 rewrote this test's expectation: it asserted the landing stayed
    OPEN (`closed: False`, `status != "done"`) and tagged, and staying open
    meant `draft` — the pool single-item triage reads. The loop's half of a
    `met` landing is done, so it closes; what survives the closure is the
    named debt — on the `owed` list since 2026-09-27, the tag before."""
    path = write_item(isolated, 611, status="in_progress", clauses=["clause a"], human=["Alan audits"])
    S.append_event({"event": "backlog_implement", "item_id": 611, "phase": "finished",
                    "round_id": "SM_h", "stop_reason": "stop", "num_turns": 5,
                    "outcome": {"landed": True, "acceptance": "met", "clause_outcomes": []}},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": "SM_h", "commit": "d" * 40}, path=S.LEDGER_PATH)
    S.append_event({"event": "settled", "commit": "d" * 40}, path=S.LEDGER_PATH)
    done = B.close_settled_items(S.LEDGER_PATH)
    assert done == [{"item_id": 611, "closed": True, "acceptance": "met"}]
    fm = _fm(path)
    assert fm["status"] == "done" and fm.get("completed"), "closed, with completed stamped"
    from scripts.automod import owed as O
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or [])
    assert [e["what"] for e in O.entries_of(fm)] == ["Alan audits"], "the debt rides the closure"
    assert "still owed, for the owed-check job: Alan audits" in path.read_text()
    assert fm[B.LANDED_MARKER] == "d" * 40
    # …and without human clauses the same landing closes too, untagged: the tag
    # is now the only thing that distinguishes the two
    path2 = write_item(isolated, 612, status="in_progress", clauses=["clause a"])
    S.append_event({"event": "backlog_implement", "item_id": 612, "phase": "finished",
                    "round_id": "SM_i", "stop_reason": "stop", "num_turns": 5,
                    "outcome": {"landed": True, "acceptance": "met", "clause_outcomes": []}},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": "SM_i", "commit": "e" * 40}, path=S.LEDGER_PATH)
    S.append_event({"event": "settled", "commit": "e" * 40}, path=S.LEDGER_PATH)
    assert [d for d in B.close_settled_items(S.LEDGER_PATH) if d["item_id"] == 612][0]["closed"]
    assert _fm(path2)["status"] == "done"
    assert B.NEEDS_HUMAN_TAG not in _fm(path2)["tags"], "nothing owed, so no tag"


def test_the_implement_prompt_renders_human_clauses_as_not_yours():
    block = I._human_clauses_block(["Alan audits ten items"])
    assert "not yours to do" in block and "Alan audits ten items" in block
    assert I._human_clauses_block([]) == ""
    assert "{human_clauses}" in I.PROMPT
    # `automod_gate_wait`, `automod_amend_clause` and the do-not-edit-while-
    # gating rule are procedure and live in the skill the prompt names
    # (cut 4); `test_prompt_pacing_and_ordering` pins them there.
    assert "automod-change-own-code" in I.PROMPT


UNSAT = {"premise": "sound", "summary": "", "clauses": [
    {"clause": 1, "verdict": "unsatisfiable", "evidence_path": "", "evidence_line": 0,
     "test_node_id": "", "how_verified": "read", "note": "a live-ledger measurement"}],
    "test_honesty": [], "seams_unverified": [], "amendments_ok": True, "amendments_note": ""}


def _unsat_refusal(head, attempt):
    return {**_refusal(head, attempt, "clause 1 unsatisfiable"),
            "clauses": [{"clause": 1, "verdict": "unsatisfiable"}]}


def test_a_refusal_of_the_contract_spends_no_attempt(monkeypatch, tmp_path):
    """#860: the second review was the first `unsatisfiable`, and the rung
    said abort. Amend-and-regate has to be a move the cap allows."""
    grade = _grader(UNSAT)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_refusal("a" * 40, 1, "clause 2 unmet"), _unsat_refusal("b" * 40, 2)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data.get("review_exhausted") is None and len(grade.calls) == 1
    assert data["review_attempt"] == 2, "one real refusal spent, the unsatisfiable one did not"
    assert "spends no attempt" in detail and "automod_amend_clause" in detail
    assert "1/2 spent" in detail


def test_the_hard_ceiling_ends_a_round_that_keeps_getting_free_reviews(monkeypatch, tmp_path):
    grade = _grader(UNSAT)
    prior = [_unsat_refusal(f"{i:040d}", i + 1) for i in range(RV.REVIEW_HARD_CAP)]
    _arm(monkeypatch, tmp_path, grade=grade, head="z" * 40, prior=prior)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_exhausted"] and grade.calls == [] and "ceiling" in detail
    # ...and passes count toward that ceiling too, refusals or not
    passes = [{"event": "review", "round_id": "SM_REV", "ok": True, "blocking": False,
               "head": f"{i:040d}"} for i in range(RV.REVIEW_HARD_CAP)]
    _arm(monkeypatch, tmp_path, grade=_grader(UNSAT), head="y" * 40, prior=passes)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_exhausted"]


def test_a_downgraded_partial_is_not_a_disagreement(isolated):
    """The grader said `met` twice and Python downgraded it twice for missing
    evidence; that is agreement without receipts, not the author refusing."""
    write_item(isolated, 860, clauses=["clause a", "clause b"])
    S.append_event({"event": "backlog_implement", "item_id": 860, "phase": "finished",
                    "round_id": "SM_d", "stop_reason": "stop", "num_turns": 5}, path=S.LEDGER_PATH)
    def review(head, clauses):
        S.append_event({"event": "review", "round_id": "SM_d", "item_id": 860, "ok": True,
                        "blocking": True, "kind": "retry", "head": head, "clauses": clauses},
                       path=S.LEDGER_PATH)
    down = {"clause": 2, "verdict": "partial", "downgraded": ["evidence_path missing"]}
    review("a" * 40, [{"clause": 1, "verdict": "unmet"}, down])
    review("b" * 40, [{"clause": 1, "verdict": "met"}, down])
    assert B.review_disagreement(S.LEDGER_PATH, 860) is None
    review("c" * 40, [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "partial"}])
    review("d" * 40, [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "partial"}])
    assert B.review_disagreement(S.LEDGER_PATH, 860) == 2, "a judged partial twice still is"


def test_only_a_blocking_honesty_finding_refuses_the_round(tmp_path):
    """#866: ten clauses met twice, refused twice on lists carrying a positive
    observation, two vault-note remarks and one unpinned constant beside one
    real defect. Severity decides; a non-test file is advisory whatever the
    grader called it; an object without the field keeps the old reading."""
    met = {"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 1,
           "test_node_id": "tests/test_x.py::test_it", "how_verified": "ran", "note": "ok"}
    (tmp_path / "app").mkdir(); (tmp_path / "app" / "x.py").write_text("1\n")
    def parsed(honesty):
        return RV.parse_review({"premise": "sound", "summary": "fine", "clauses": [met],
                                "test_honesty": honesty, "seams_unverified": [],
                                "amendments_ok": True, "amendments_note": ""},
                               worktree=tmp_path, changed_tests=["tests/test_x.py"], n_clauses=1)
    advisory_only = parsed([
        {"file": "tests/test_x.py", "line": 5, "severity": "advisory", "problem": "tolerance is loose"},
        {"file": "knowledge/ai/note.md", "line": 107, "severity": "blocking", "problem": "claim is false"},
    ])
    assert [h["severity"] for h in advisory_only["test_honesty"]] == ["advisory", "advisory"]
    kind, findings = RV.decide(advisory_only, [])
    assert kind == "pass" and "advisory tests/test_x.py:5" in findings and "note.md:107" in findings
    blocking = parsed([{"file": "tests/test_x.py", "line": 9, "severity": "blocking",
                        "problem": "cannot fail"},
                       {"file": "tests/test_x.py", "line": 5, "severity": "advisory",
                        "problem": "tolerance"}])
    kind, findings = RV.decide(blocking, [])
    assert kind == "retry" and findings.startswith("test honesty tests/test_x.py:9")
    assert "advisory tests/test_x.py:5" in findings
    legacy = parsed([{"file": "tests/test_x.py", "line": 3, "problem": "or True"}])
    assert legacy["test_honesty"][0]["severity"] == "blocking"
    assert RV.decide(legacy, [])[0] == "retry"
    # the deterministic prechecks stay blocking
    kind, _ = RV.decide(parsed([]), [{"file": "tests/test_x.py", "line": 1, "problem": "`or True`"}])
    assert kind == "retry"
    assert "severity" in RV.REVIEW_SCHEMA["properties"]["test_honesty"]["items"]["required"]
    text = RV.build_prompt(contract={"id": 1, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": ""},
                           diff="", diff_truncated=False, changed_tests=[], test_counts={},
                           worktree=tmp_path, run_tests=tmp_path / "rt")
    assert "Only \\\n`blocking` entries refuse the round" in text or "`blocking` entries refuse the round" in text
    assert "does not belong" in text


def test_the_vault_honesty_demotion_leaves_a_code_round_refusing_the_same_entry(tmp_path):
    """#3105 clause 3: #3105's demotion keys on the SURFACE the caller graded, so a
    code round loses nothing. The entry that is advisory under
    `require_tests=False` is blocking here, in a worktree that really contains
    `tests/`, and it still refuses; the entry about a note stays advisory on both
    surfaces, which is the pre-existing path rule this must not disturb.
    `test_only_a_blocking_honesty_finding_refuses_the_round` above is the same
    code-surface rule it must not weaken, and it passes unchanged.
    """
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_it():\n    assert 1\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text("1\n")
    met = {"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 1,
           "test_node_id": "tests/test_x.py::test_it", "how_verified": "ran", "note": "ok"}
    entry = {"file": "tests/test_x.py", "line": 9, "severity": "blocking",
             "problem": "cannot fail", "actionable_in_round": True, "same_as_prior": False}
    note = {**entry, "file": "knowledge/ai/note.md", "line": 107,
            "problem": "the claim in the note is false"}

    def graded(require_tests: bool):
        return RV.parse_review({"premise": "sound", "summary": "fine", "clauses": [met],
                                "test_honesty": [entry, note], "seams_unverified": [],
                                "amendments_ok": True, "amendments_note": ""},
                               worktree=tmp_path, changed_tests=["tests/test_x.py"],
                               n_clauses=1, require_tests=require_tests,
                               tests_passed=True)

    code = graded(True)
    assert [h["severity"] for h in code["test_honesty"]] == ["blocking", "advisory"]
    kind, findings = RV.decide(code, [])
    assert kind == "retry" and findings.startswith("test honesty tests/test_x.py:9"), findings
    vault = graded(False)
    assert [h["severity"] for h in vault["test_honesty"]] == ["advisory", "advisory"]
    assert RV.decide(vault, [])[0] == "pass"


def test_evidence_paths_with_symbols_anchors_or_a_dead_absolute_prefix_still_resolve(tmp_path):
    (tmp_path / "app").mkdir(); (tmp_path / "app" / "x.py").write_text("1\n")
    n = RV.normalize_evidence_path
    assert n("app/x.py::helper", tmp_path) == "app/x.py"
    assert n("app/x.py:helper", tmp_path) == "app/x.py"
    assert n("app/x.py#L12", tmp_path) == "app/x.py"
    assert n("app/x.py:12-14,", tmp_path) == "app/x.py"
    assert n("[app/x.py]", tmp_path) == "app/x.py"
    # #870's clause 2, verbatim: two locations in one field, downgraded for the semicolon
    assert n("app/x.py:377; tests/test_y.py:534", tmp_path) == "app/x.py"
    assert n("/gone/checkout/review-abc/app/x.py", tmp_path) == "app/x.py"
    assert n("app/missing.py", tmp_path) == ""
    # ...and a met that still cannot resolve records what the grader wrote
    parsed = RV.parse_review({"premise": "sound", "summary": "", "clauses": [
        {"clause": 1, "verdict": "met", "evidence_path": "nowhere/y.py", "evidence_line": 3,
         "test_node_id": "tests/test_x.py::t", "how_verified": "ran", "note": "n"}],
        "test_honesty": [], "seams_unverified": []},
        worktree=tmp_path, changed_tests=["tests/test_x.py"], n_clauses=1)
    assert parsed["clauses"][0]["verdict"] == "partial"
    assert "grader wrote 'nowhere/y.py'" in parsed["clauses"][0]["downgraded"][0]


def test_only_a_seam_a_test_could_cross_before_landing_refuses(tmp_path):
    """#870: eight clauses met, every honesty entry advisory, refused on two
    seams the grader raised fresh on the last attempt — one of which it
    called a post-landing check itself. A seam only production can cross is
    recorded, never a refusal; a bare-string seam keeps the old reading."""
    met = {"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 1,
           "test_node_id": "tests/test_x.py::test_it", "how_verified": "ran", "note": "ok"}
    (tmp_path / "app").mkdir(); (tmp_path / "app" / "x.py").write_text("1\n")
    def parsed(seams):
        return RV.parse_review({"premise": "sound", "summary": "s", "clauses": [met],
                                "test_honesty": [], "seams_unverified": seams,
                                "amendments_ok": True, "amendments_note": ""},
                               worktree=tmp_path, changed_tests=["tests/test_x.py"], n_clauses=1)
    p = parsed([{"seam": "a real pool tick", "testable_before_landing": False},
                {"seam": "loopback POST to the test server", "testable_before_landing": True}])
    assert [s["testable_before_landing"] for s in p["seams_unverified"]] == [False, True]
    # Under `first` (the file's fixture pins it) a testable seam refuses on
    # attempt 1; the shipped `never` advises — see the rung test above.
    kind, findings = RV.decide(p, [], policy=RV.seams_policy())
    assert kind == "retry" and findings.startswith("seam unverified: loopback POST")
    assert "post-landing seam (not refusing): a real pool tick" in findings
    p = parsed([{"seam": "a real pool tick", "testable_before_landing": False}])
    kind, findings = RV.decide(p, [])
    assert kind == "pass" and "post-landing seam" in findings
    legacy = parsed(["_meta over MCP"])
    # A bare-string seam still reads as testable — and, since the grader
    # started judging its own findings, as actionable and not a repeat.
    assert legacy["seams_unverified"] == [{"seam": "_meta over MCP", "testable_before_landing": True,
                                           "actionable_in_round": True, "same_as_prior": False}]
    assert RV.decide(legacy, [])[0] == "retry"
    items = RV.REVIEW_SCHEMA["properties"]["seams_unverified"]["items"]
    assert "testable_before_landing" in items["required"]
    text = RV.build_prompt(contract={"id": 1, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": ""},
                           diff="", diff_truncated=False, changed_tests=[], test_counts={},
                           worktree=tmp_path, run_tests=tmp_path / "rt")
    assert "recorded on the item as a post-landing check" in " ".join(text.split())
    assert "Only a testable seam refuses the round" not in text


def test_the_review_event_records_seams_as_text_and_names_the_untestable_ones(monkeypatch, tmp_path):
    obj = dict(UNMET, clauses=[], seams_unverified=[
        {"seam": "live pool tick", "testable_before_landing": False},
        {"seam": "loopback POST", "testable_before_landing": True}])
    contract = {"id": 7, "title": "t", "body": "b", "clauses": [], "path": "",
                "amendments": [], "human_clauses": []}
    events = _arm(monkeypatch, tmp_path, grade=_grader(obj), head="", contract={**contract, "clauses": ["the flag defaults to off"]})
    _Gate(7, ["app/x.py"], tmp_path).rung_review()
    ev = events[-1]
    assert ev["seams_unverified"] == ["live pool tick", "loopback POST"]
    assert ev["seams_untestable"] == ["live pool tick"]


def test_a_re_offer_with_every_clause_met_runs_before_a_fresh_confirmation(isolated):
    """Five re-offers at all-clauses-met sat behind fresh umbrellas on
    2026-09-11, each of which took an hour and aborted at attempt two."""
    def confirm(iid, created_days_ago):
        created = (datetime.now(timezone.utc) - timedelta(days=created_days_ago)).isoformat()
        path = isolated / f"{iid}-x.md"
        path.write_text(f"---\nstatus: up_next\npriority: medium\ncreated: '{created}'\n"
                        f"board: lloyd\ntags: []\nacceptance_clauses:\n- clause a\n---\n\n# x\n\nbody\n")
        S.append_event({"event": "backlog_triage", "item_id": iid, "verdict": "confirmed",
                        "acceptance": "the check passes", "acceptance_clauses": ["clause a"]},
                       path=S.LEDGER_PATH)
    confirm(901, 3)   # fresh, oldest
    confirm(902, 1)   # re-offered, refused on a seam with every clause met
    confirm(903, 2)   # re-offered, refused with a clause unmet
    for iid, rid, verdict in ((902, "SM_902", "met"), (903, "SM_903", "unmet")):
        S.append_event({"event": "backlog_implement", "item_id": iid, "phase": "finished",
                        "round_id": rid, "stop_reason": "stop", "num_turns": 9}, path=S.LEDGER_PATH)
        S.append_event({"event": "review", "round_id": rid, "item_id": iid, "ok": True,
                        "blocking": True, "kind": "retry", "head": "h" * 40,
                        "clauses": [{"clause": 1, "verdict": verdict}]}, path=S.LEDGER_PATH)
        S.append_event({"event": "gate", "round_id": rid, "rung": "review", "ok": False,
                        "detail": "sent back", "review_retry": True,
                        "review_findings": "seam" if verdict == "met" else "clause 1 unmet"},
                       path=S.LEDGER_PATH)
    assert B.last_review_all_met(S.LEDGER_PATH) == {902}
    order = []
    remaining = {901, 902, 903}
    while remaining:
        pick = B.select_confirmed(S.LEDGER_PATH)
        assert pick is not None
        order.append(pick[0].id)
        remaining.discard(pick[0].id)
        (isolated / f"{pick[0].id}-x.md").unlink()
    assert order == [902, 901, 903], "nearest to landing, then fresh, then other re-offers"


# ── landing pace, 2026-09-13 ─────────────────────────────────────────────────
#
# Amendments are per round; a pass keeps what the grader still said; the
# grader sees the item's history while attempts count the round's own.

def _item_with_stale_amendment(d: Path) -> Path:
    path = write_item(d, 7, clauses=["the thing happens, amended"])
    fm, body = B._split_frontmatter(path.read_text())
    fm["clause_amendments"] = [{"clause": 1, "was": "the thing happens once",
                                "now": "the thing happens, amended", "reason": "r",
                                "round_id": "SM_OLD", "at": "2026-09-11T18:35:42",
                                "state": "pending"}]
    B._write_item(path, fm, body)
    return path


def test_a_stale_amendment_from_another_round_does_not_buy_a_third_attempt(
        monkeypatch, tmp_path, isolated):
    """#860 carried a `pending` amendment from SM_20260911_183542 into a round
    two days later; it skipped the same-head check, the patch-id reuse and the
    two-attempt cap, and bought a third graded review ("3/2")."""
    path = _item_with_stale_amendment(isolated)
    real_contract = RV.item_contract
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_refusal("a" * 40, 1, "first"), _refusal("b" * 40, 2, "second")])
    monkeypatch.setattr(RV, "item_contract", real_contract)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and data["review_exhausted"] and grade.calls == []
    fm = _fm(path)
    assert fm["clause_amendments"][0]["state"] == "orphaned"
    assert fm["acceptance_clauses"] == ["the thing happens once"], "an unratified amendment is not the contract"
    assert "SM_OLD" in fm["activity_log"][-1]
    assert "the thing happens, amended" in fm["activity_log"][-1], "quoted, so it can be re-amended in one call"


def test_the_round_filter_holds_even_when_orphaning_cannot_write(monkeypatch, tmp_path):
    grade = _grader(UNMET)
    contract = {"id": 7, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": "", "human_clauses": [],
                "amendments": [{"clause": 1, "was": "c0", "now": "c", "reason": "r",
                                "round_id": "SM_OLD"}]}
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40, contract=contract,
         prior=[_refusal("a" * 40, 1), _refusal("b" * 40, 2)])
    def boom(*a, **k):
        raise OSError("read-only vault")
    monkeypatch.setattr(B, "orphan_stale_amendments", boom)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_exhausted"] and grade.calls == []


def test_this_rounds_own_amendment_still_reopens_the_question(monkeypatch, tmp_path):
    grade = _grader(UNMET)
    contract = {"id": 7, "title": "t", "body": "b", "clauses": ["the flag defaults to off"], "path": "", "human_clauses": [],
                "amendments": [{"clause": 1, "was": "c0", "now": "c", "reason": "r",
                                "round_id": "SM_REV"}]}
    _arm(monkeypatch, tmp_path, grade=grade, head="b" * 40, contract=contract,
         prior=[_refusal("a" * 40, 1), _refusal("b" * 40, 2)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1, "same head, but the contract moved: graded once"
    assert grade.calls[0]["contract"]["amendments"][0]["round_id"] == "SM_REV"


def test_orphaning_is_idempotent_and_leaves_the_open_rounds_amendment_alone(isolated):
    path = _item_with_stale_amendment(isolated)
    fm, body = B._split_frontmatter(path.read_text())
    fm["clause_amendments"].append({"clause": 1, "was": "x", "now": "y", "reason": "r",
                                    "round_id": "SM_NOW", "state": "pending"})
    B._write_item(path, fm, body)
    assert B.orphan_stale_amendments(7, "SM_NOW") == [1]
    assert B.orphan_stale_amendments(7, "SM_NOW") == []
    fm = _fm(path)
    assert [a["state"] for a in fm["clause_amendments"]] == ["orphaned", "pending"]
    assert B.pending_amendments(fm, "SM_NOW") == [fm["clause_amendments"][1]]
    assert B.pending_amendments(fm, "SM_OLD") == []


def test_round_start_orphans_before_the_implementer_reads_the_clauses(monkeypatch, tmp_path, isolated):
    path = _item_with_stale_amendment(isolated)
    monkeypatch.setattr(S, "ensure_dirs", lambda: None)
    monkeypatch.setattr(S, "require_enabled", lambda *a, **k: None)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    class _Lock:
        def __init__(self, **k): pass
        def acquire(self): return self
        def release(self): pass
    monkeypatch.setattr(S, "Lock", _Lock)
    monkeypatch.setattr(S, "append_event", lambda e, **k: None)
    monkeypatch.setattr(W, "dirty_paths", lambda repo=None: [])
    monkeypatch.setattr(W, "prune_orphans", lambda repo=None: [])
    monkeypatch.setattr(W, "create", lambda rid, base=None, repo=None: tmp_path / "wt")
    monkeypatch.setattr(R, "_round_id", lambda: "SM_NEW")
    R.start("implement #7", base="a" * 40, item_id=7)
    assert _fm(path)["clause_amendments"][0]["state"] == "orphaned"


def test_a_pass_records_advisory_seams_on_the_item_and_in_the_rung_data(monkeypatch, tmp_path, isolated):
    """The prompt promised the grader an untestable seam is "recorded for the
    item as a post-landing check"; on a pass the rung kept the clauses and
    dropped every advisory."""
    path = write_item(isolated, 7, clauses=["the thing happens once"])
    (tmp_path / "app").mkdir(); (tmp_path / "app" / "x.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir(); (tmp_path / "tests" / "test_x.py").write_text("def test_it():\n    pass\n")
    obj = {"premise": "sound", "summary": "good", "amendments_ok": True, "amendments_note": "",
           "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 1,
                        "test_node_id": "tests/test_x.py::test_it", "how_verified": "ran", "note": "ok"}],
           "test_honesty": [{"file": "tests/test_x.py", "line": 1, "severity": "advisory",
                             "problem": "docstring says 118", "actionable_in_round": True,
                             "same_as_prior": False}],
           "seams_unverified": [{"seam": "the nightly job over the live vault",
                                 "testable_before_landing": False, "actionable_in_round": False,
                                 "same_as_prior": False}]}
    events = _arm(monkeypatch, tmp_path, grade=_grader(obj), head="",
                  contract={"id": 7, "title": "t", "body": "b", "clauses": ["the thing happens once"],
                            "path": str(path), "amendments": [], "human_clauses": []})
    ok, detail, data = _Gate(7, ["app/x.py", "tests/test_x.py"], tmp_path).rung_review()
    assert ok is True, detail
    assert data["advisory_seams"] == ["the nightly job over the live vault"]
    assert data["advisory_findings"] == ["tests/test_x.py:1: docstring says 118"]
    fm = _fm(path)
    assert fm["post_landing_seams"] == ["the nightly job over the live vault"]
    assert "passed round SM_REV with advisories" in fm["activity_log"][-1]
    assert "docstring says 118" in fm["activity_log"][-1]
    assert "needs-human" not in (fm.get("tags") or []), "recorded, never held open for a seam"
    review = [e for e in events if e["event"] == "review"][-1]
    assert review["seams"] == obj["seams_unverified"], "the whole judgment, for a later re-decide"


def test_under_the_shipped_never_a_testable_seam_rides_the_pass_to_the_item(
        monkeypatch, tmp_path, isolated):
    """`seams_block: never` (2026-09-24): every clause met and one TESTABLE,
    actionable, new seam on attempt 1 — the case that sent 72 of 130 rounds
    back in a week. The rung passes; the findings say the seam was advisory,
    the rung data carries it in `advisory_seams`, and the item gets it as a
    post-landing check."""
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    automod["review"] = {**(automod.get("review") or {}), "seams_block": "never"}
    monkeypatch.setitem(CONFIG, "automod", automod)
    path = write_item(isolated, 7, clauses=["the thing happens once"])
    (tmp_path / "app").mkdir(); (tmp_path / "app" / "x.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir(); (tmp_path / "tests" / "test_x.py").write_text("def test_it():\n    pass\n")
    obj = {"premise": "sound", "summary": "good", "amendments_ok": True, "amendments_note": "",
           "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 1,
                        "test_node_id": "tests/test_x.py::test_it", "how_verified": "ran", "note": "ok"}],
           "test_honesty": [],
           "seams_unverified": [{"seam": "loopback POST to /api/message/stream",
                                 "testable_before_landing": True, "actionable_in_round": True,
                                 "same_as_prior": False}]}
    events = _arm(monkeypatch, tmp_path, grade=_grader(obj), head="",
                  contract={"id": 7, "title": "t", "body": "b", "clauses": ["the thing happens once"],
                            "path": str(path), "amendments": [], "human_clauses": []})
    ok, detail, data = _Gate(7, ["app/x.py", "tests/test_x.py"], tmp_path).rung_review()
    assert ok is True, detail
    assert data["review_attempt"] == 1
    assert data["advisory_seams"] == ["loopback POST to /api/message/stream"]
    review = [e for e in events if e["event"] == "review"][-1]
    assert review["kind"] == "pass"
    assert ("seam unverified (advisory under seams_block=never): loopback POST"
            in review["findings"])
    assert _fm(path)["post_landing_seams"] == ["loopback POST to /api/message/stream"]


def test_the_grader_sees_an_earlier_rounds_review_but_attempts_count_this_round_only(
        monkeypatch, tmp_path):
    """A re-offered round's first grader saw no history, so it could not call
    a finding it had already made in the last round a repeat."""
    grade = _grader(UNMET)
    earlier = {"event": "review", "round_id": "SM_OLD", "item_id": 7, "ok": True, "blocking": True,
               "attempt": 2, "head": "o" * 40, "findings": "seam unverified: X",
               "clauses": [{"clause": 1, "verdict": "partial"}]}
    other_item = {**earlier, "item_id": 8, "round_id": "SM_OTHER"}
    ungraded = {**earlier, "ok": False, "round_id": "SM_OLD2"}
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40, prior=[earlier, other_item, ungraded])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1
    assert [e["round_id"] for e in grade.calls[0]["prior_reviews"]] == ["SM_OLD"]
    assert data["review_attempt"] == 1 and "1/2" in detail


def test_the_grader_is_not_shown_reviews_of_the_contract_before_a_retriage(monkeypatch, tmp_path):
    """Re-triage writes a new contract. A review of the old one numbered its
    clauses differently, so showing it invites a `same_as_prior` on a clause
    that is not the same clause."""
    grade = _grader(UNMET)
    old = {"event": "review", "round_id": "SM_OLD", "item_id": 7, "ok": True, "blocking": True,
           "attempt": 2, "head": "o" * 40, "findings": "clause 2 unmet", "ts": 1000.0,
           "clauses": [{"clause": 2, "verdict": "unmet"}]}
    new = {**old, "round_id": "SM_NEW", "ts": 3000.0, "findings": "clause 1 partial"}
    S.append_event({"event": "backlog_retriage", "item_id": 7, "ts": 2000.0}, path=S.LEDGER_PATH)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40, prior=[old, new])
    _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert [e["round_id"] for e in grade.calls[0]["prior_reviews"]] == ["SM_NEW"]


def test_an_identical_diff_that_already_passed_is_reused(monkeypatch, tmp_path):
    """The patch-id reuse branch read `attempt` before assigning it, so the
    first rebase re-gate after a pass would have raised UnboundLocalError. It
    had never fired on the live ledger."""
    grade = _grader(UNMET)
    passed = {"event": "review", "round_id": "SM_REV", "ok": True, "blocking": False,
              "head": "a" * 40, "patch_id": "p" * 40, "clauses": [{"clause": 1, "verdict": "met"}]}
    _arm(monkeypatch, tmp_path, grade=grade, head="b" * 40, prior=[passed])
    monkeypatch.setattr(G.Gate, "_patch_id", lambda self: "p" * 40)
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is True and data["review_reused"] and data["review_attempt"] == 1
    assert grade.calls == []


# ── the citation void: a grading turn that charged nothing (#3619) ─────────
#
# SM_20261030_035050 is the ledger's own account of the hole. Two `review` rows, both
# head 961f2465, both `ok: false, blocking: false` with a non-empty `unreliable` and no
# `review_attempt` key at all, `seconds` 190.2 and 497.7 — 687.9 s of primary-model
# grading on ONE unchanged head. `graded_total` skipped every `ok: false` row, so the
# hard cap saw 0 grading turns; `spent` rises only behind `ok && blocking`, so
# REVIEW_MAX_PER_ROUND saw 0 refusals; `refused_by_head` is filled from `ok` rows only,
# so the same-head ledger answer was unreachable too. The round stopped because an
# AGENT decided to — its `round_aborted` reason is prose.

PAST_EOF = ("evidence_line 5120 is past EOF of scripts/automod/gate.py (4412 lines at "
            "the graded head)")
# #3579's pair: the file the number was bounded against WITH its length, and the
# changed files long enough to hold it. `citation_unresolved` already carries it, so
# the per-head refusal reuses the string rather than rebuilding it. Rendered the way
# `_changed_paths_admitting` renders it (`review.py`: every candidate is
# `f"{p} ({n_lines} lines)"`), so the fixture is the real shape and not a paraphrase.
MISBOUND = ("evidence_line 5120 is not in scripts/automod/gate.py (4412 lines at the "
            "graded head); 2 changed path(s) at the graded head are long enough to hold "
            "it: scripts/automod/review.py (5188 lines), "
            "tests/test_review_transport.py (1345 lines)")


def _void_row(head: str, *, clause: int = 1) -> dict:
    """One `review` row in the shape the citation rail writes from `rung_review`'s
    `if parsed and parsed.get("unreliable"):` branch: the grader cited evidence that is
    not in the tree it was handed, so nothing on this diff was graded. Not blocking,
    and no `review_attempt` key — it spends no attempt, and that part is right."""
    return {"event": "review", "round_id": "SM_REV", "ok": False, "blocking": False,
            "head": head,
            "unreliable": [f"clause {clause}: {PAST_EOF} ({MISBOUND}) — a line past EOF "
                           f"of a file whose path resolved is the grader's own citation, "
                           f"not a finding about the diff, so the clause is re-asked and "
                           f"nothing on this diff was graded from it"],
            "clauses": [{"clause": clause, "verdict": "met", "citation_only": True,
                         "citation_unresolved": [PAST_EOF, MISBOUND]}],
            "error": f"review unreliable: clause {clause}: {PAST_EOF}"[:400],
            "seconds": 190.2}


def _outage_row(head: str, reason: str) -> dict:
    """An `ok: false, blocking: false` row the ENGINE earns — grader unreachable,
    unusable object, unreadable clause entries. Identical to a voided grade except for
    the absent `unreliable` key, which is the whole difference: an outage must not
    exhaust a round, so it is charged nothing."""
    return {"event": "review", "round_id": "SM_REV", "ok": False, "blocking": False,
            "head": head, "error": reason}


def test_a_citation_void_counts_toward_the_hard_cap_and_buys_no_more_grading(
        monkeypatch, tmp_path):
    """Clause 1: the void is a grading TURN. Five of them over five distinct heads now
    answer from the ledger with no grading turn, where at #3619's filing they each
    bought a fresh full grading pass — `graded_total` counted 0 of them."""
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="f" * 40,
         prior=[_void_row(f"{i:040d}") for i in range(RV.REVIEW_HARD_CAP)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and data["review_exhausted"] is True, detail
    assert grade.calls == [], "the ceiling must answer without asking the model again"
    assert "ceiling" in detail and str(RV.REVIEW_HARD_CAP) in detail


def test_two_citation_voids_and_no_graded_refusal_still_report_attempt_one(
        monkeypatch, tmp_path):
    """Clause 1's other half: counting the turn must not charge the attempt. Two voids
    on two heads and zero graded refusals is still attempt 1 of 2 — the diff has never
    been judged, and `spent` rises only on a graded refusal."""
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="f" * 40,
         prior=[_void_row("a" * 40), _void_row("b" * 40)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_attempt"] == 1 and "1/2" in detail
    assert len(grade.calls) == 1, "a round with two voids and no refusal is graded"
    assert data.get("review_exhausted") is None


def test_an_engine_outage_row_costs_the_round_no_ceiling_and_no_void(
        monkeypatch, tmp_path):
    """Clause 2, the ceiling arm. Grader unreachable, unusable object and unreadable
    clause entries all write the same `ok: false, blocking: false` shape a void does,
    and none of them carries `unreliable`. Six such rows — more than REVIEW_HARD_CAP —
    still buy a grading turn: an engine outage is not a reason to end a round."""
    grade = _grader(UNMET)
    reasons = ["review could not run: 503 Service Unavailable",
               "review returned an unusable object",
               "review clause entries unreadable: 2 entries, no usable 1-based index"]
    _arm(monkeypatch, tmp_path, grade=grade, head="f" * 40,
         prior=[_outage_row(f"{i:040d}", reasons[i % 3]) for i in range(6)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1, "an outage may not exhaust a round"
    assert data.get("review_exhausted") is None and data["review_attempt"] == 1


def test_outage_rows_on_one_head_do_not_fill_the_per_head_void_ceiling(
        monkeypatch, tmp_path):
    """Clause 2, the per-head arm. Four outage rows on the head about to be gated are
    more than REVIEW_VOIDS_PER_HEAD: were the count keyed on `ok` being false instead of
    on `unreliable` being present, this round would be refused a grading turn by a
    grader that was down."""
    grade = _grader(UNMET)
    head = "a" * 40
    _arm(monkeypatch, tmp_path, grade=grade, head=head,
         prior=[_outage_row(head, "review could not run: connection refused")
                for _ in range(RV.REVIEW_VOIDS_PER_HEAD + 2)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1, "an outage on this head is not a void on this head"
    assert data.get("review_exhausted") is None and data.get("review_voids_on_head") is None


def test_a_third_citation_void_on_one_head_is_refused_without_a_grading_turn(
        monkeypatch, tmp_path):
    """Clause 3: SM_20261030_035050's third gate on head 961f2465 is refused in code.
    No grading turn is bought; the row is not an `external_blocker`, because
    `automod_gate_wait._report` turns that key into "wait and gate again, do NOT abort"
    and publishes a `retry_after_s` of its own — the opposite of this instruction; and
    the detail names the pair #3579 put on the row, which is the one fact that made
    those three gate runs unanswerable."""
    grade = _grader(UNMET)
    head = "9" * 39 + "1"          # stands for 961f2465: the unchanged head
    _arm(monkeypatch, tmp_path, grade=grade, head=head,
         prior=[_void_row(head), _void_row(head)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False and grade.calls == [], "no grading turn for the third void"
    assert data["review_exhausted"] is True and data["review_retry"] is True
    assert data["review_voids_on_head"] == RV.REVIEW_VOIDS_PER_HEAD
    assert data["review_attempt"] == 1, "the void still spends no attempt"
    assert "retry_after_s" not in data and data.get("external_blocker") is not True
    assert "abort and report" in detail
    # The whole pair, not a word about "a bad citation": the length the number was
    # bounded against, and the length of a changed file that DOES admit it — the two
    # numbers #3565's three gate runs could not recover, and the reason a refusal that
    # names only the path is not enough to act on.
    assert "long enough to hold it" in detail and "4412 lines" in detail, detail
    assert "scripts/automod/gate.py" in detail
    assert "scripts/automod/review.py (5188 lines)" in detail, detail
    assert str(RV.REVIEW_VOIDS_PER_HEAD) in detail, "the ceiling it hit is named"


def test_a_new_commit_resets_the_per_head_void_ceiling(monkeypatch, tmp_path):
    """Clause 4, the commit arm: a void belongs to the head it was bought on. Two voids
    on `a…` say nothing about a commit made since, so the next gate grades."""
    grade = _grader(UNMET)
    _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40,
         prior=[_void_row("a" * 40), _void_row("a" * 40)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1, "a new head is a different question"
    assert data.get("review_exhausted") is None


def test_a_pending_amendment_resets_the_per_head_void_ceiling(monkeypatch, tmp_path):
    """Clause 4, the amendment arm: an unratified amendment from THIS round changes the
    contract, so the same head is a different question — the same reason
    `refused_by_head` and the per-round cap both yield to it."""
    grade = _grader(UNMET)
    monkeypatch.setattr(B, "settle_amendments", lambda *a, **k: [1])
    head = "a" * 40
    contract = {"id": 7, "title": "t", "body": "b", "clauses": ["the thing happens once"],
                "path": "", "human_clauses": [],
                "amendments": [{"clause": 1, "was": "the old thing", "now": "the thing",
                                "reason": "unsatisfiable as written", "round_id": "SM_REV"}]}
    _arm(monkeypatch, tmp_path, grade=grade, head=head, contract=contract,
         prior=[_void_row(head), _void_row(head)])
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert len(grade.calls) == 1, "the amended contract has never been judged"
    assert data.get("review_exhausted") is None
