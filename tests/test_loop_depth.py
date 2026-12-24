"""Two rounds and two triage turns at once, and the three things that cost
#1199 and #1204 their night (2026-09-17).

#1204 passed all nine rungs on its fifth attempt. Three earlier gates had
every clause graded `met` and were refused by a regex that reads any new
`pytest.skip` as a test that cannot fail; the landing then gave up at 900 s,
112 seconds before the 37-minute scheduled task it was waiting on finished;
and because the item's attempts were already spent on those refusals, the
external landing failure read as `spent` and a finished change went back to
triage. The depth work is pinned here too because it leans on the same
landing wait: with two rounds, a landing's idle wait IS the other round's turn.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, gate as G, promote as P, review as RV, round as R
from scripts.automod import state as S
from scripts.automod import worktree as W
from workers.sources import autocode as I
from workers.sources import autotriage as M

ROOT = Path(__file__).resolve().parent.parent


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    B._TRIAGE_CLAIMS.clear()
    B._IMPLEMENT_CLAIMS.clear()
    yield d
    B._TRIAGE_CLAIMS.clear()
    B._IMPLEMENT_CLAIMS.clear()


def write_item(d: Path, item_id, *, status="draft", days_old=100, tags=()):
    created = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    fm = {"status": status, "priority": "medium", "created": created, "board": "lloyd",
          "id": item_id, "name": f"Thing {item_id}", "tags": list(tags)}
    path = d / f"{item_id}-thing.md"
    path.write_text("---\n" + yaml.safe_dump(fm) + "---\nDo the thing.\n", encoding="utf-8")
    return path


# ── the skip precheck ──────────────────────────────────────────────────────

@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com"); git(r, "config", "user.name", "t")
    (r / "tests" / "test_a.py").write_text("def test_old():\n    assert 1\n")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def _prechecks(repo, body):
    r, base = repo
    (r / "tests" / "test_a.py").write_text(body)
    git(r, "commit", "-qam", "round")
    return RV.honesty_prechecks(r, base, ["tests/test_a.py"])


def test_a_skip_behind_a_condition_is_advisory(repo):
    """#1204's shape: the test skips when the machine lacks what it measures."""
    out = _prechecks(repo, (
        "import pytest\n\ndef test_new(tmp_path):\n"
        "    if not (tmp_path / 'vault').exists():\n"
        "        pytest.skip('no vault on this box')\n"
        "    assert 1\n"))
    assert [o["severity"] for o in out] == ["advisory"], out
    assert "conditional" in out[0]["problem"] and out[0]["line"] == 5


def test_a_skipif_marker_is_advisory_and_a_bare_skip_marker_still_blocks(repo):
    out = _prechecks(repo, (
        "import pytest, yaml\n\n"
        "@pytest.mark.skipif(not hasattr(yaml, 'CSafeLoader'), reason='no libyaml')\n"
        "def test_new():\n    assert 1\n"))
    assert [o["severity"] for o in out] == ["advisory"], out


def test_an_unconditional_skip_still_blocks(repo):
    """The pattern's reason for existing: a test that cannot fail."""
    marker = _prechecks(repo, "import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_new():\n    assert 0\n")
    assert [o["severity"] for o in marker] == ["blocking"], marker


def test_a_skip_as_the_first_statement_of_a_test_blocks(repo):
    out = _prechecks(repo, "import pytest\n\ndef test_new():\n    pytest.skip('todo')\n    assert 0\n")
    assert [o["severity"] for o in out] == ["blocking"], out


def test_an_advisory_precheck_does_not_refuse_under_either_policy():
    parsed = {"premise": "sound", "summary": "", "clauses": [
        {"clause": 1, "verdict": "met", "note": "", "downgraded": []}],
        "test_honesty": [], "seams_unverified": [], "amendments_ok": True}
    pre = [{"file": "tests/t.py", "line": 5, "problem": "a new pytest.skip (conditional)",
            "severity": "advisory"}]
    assert RV.decide_by_grader(parsed, pre)[0] != "retry"
    assert RV.decide(parsed, pre)[0] != "retry"
    pre[0]["severity"] = "blocking"
    assert RV.decide_by_grader(parsed, pre)[0] == "retry"


# ── the landing's idle wait ────────────────────────────────────────────────

def _backend(monkeypatch, *, turns, jobs):
    """`turns` and `jobs` are callables of the poll number."""
    n = {"health": 0}

    def fake_get(url, timeout=5.0):
        if url.endswith("/api/workers/status"):
            return 200, {"pool": {"paused": True, "in_flight": jobs(n["health"])}}
        n["health"] += 1
        return 200, {"turns": turns(n["health"])}
    monkeypatch.setattr(P, "_get", fake_get)
    monkeypatch.setattr(P, "set_drain", lambda on, ttl=P.DRAIN_TTL: True)
    monkeypatch.setattr(P, "pool_paused", lambda: True)
    return n


def test_the_idle_budget_does_not_burn_while_a_pool_job_is_what_holds_the_backend(monkeypatch):
    """#1204: scheduled task #74 outlasted a 900 s budget by 112 s. With the
    pool paused that job is a bounded wait, so the budget stands still."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(P.time, "time", lambda: clock["t"])
    monkeypatch.setattr(P.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + 60))
    busy_until = 40   # polls: 40 min, far past the 900 s budget
    _backend(monkeypatch,
             turns=lambda i: {"active": 0, "queued": 0, "harness_runs": 1 if i <= busy_until else 0},
             jobs=lambda i: {"7": {"source": "scheduled-task"}} if i <= busy_until else {})
    ok, why = P.wait_idle(max_wait=900)
    assert ok, why


def test_the_idle_budget_still_burns_when_nothing_of_the_pools_is_in_flight(monkeypatch):
    """A chat turn or a leaked counter: nothing bounds it, so the budget does."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(P.time, "time", lambda: clock["t"])
    monkeypatch.setattr(P.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + 60))
    _backend(monkeypatch, turns=lambda i: {"active": 0, "queued": 0, "harness_runs": 1},
             jobs=lambda i: {})
    ok, why = P.wait_idle(max_wait=900)
    assert not ok and "never went idle" in why
    assert clock["t"] - 1000.0 < 1200, "gave up at the budget, not the ceiling"


def test_the_hard_ceiling_bounds_a_job_that_never_ends(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(P.time, "time", lambda: clock["t"])
    monkeypatch.setattr(P.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + 60))
    monkeypatch.setattr(P.S, "landing_cfg", lambda repo=None: {"idle_hard_max_wait_s": 3000})
    _backend(monkeypatch, turns=lambda i: {"active": 0, "queued": 0, "harness_runs": 1},
             jobs=lambda i: {"7": {"source": "scheduled-task"}})
    ok, why = P.wait_idle(max_wait=900)
    assert not ok and 2900 <= clock["t"] - 1000.0 <= 3200


def test_a_landing_waits_for_the_other_rounds_turn_without_pausing_anything(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(P.time, "time", lambda: clock["t"])
    monkeypatch.setattr(P.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    paused = []
    monkeypatch.setattr(P, "set_pool_paused", lambda on: paused.append(on) or True)
    polls = {"n": 0}

    def fake_get(url, timeout=5.0):
        polls["n"] += 1
        jobs = {"1": {"source": "autocode"}, "2": {"source": "autotriage"}} if polls["n"] < 5 \
            else {"2": {"source": "autotriage"}}
        return 200, {"pool": {"in_flight": jobs}}
    monkeypatch.setattr(P, "_get", fake_get)
    ok, why = P.wait_for_rounds(4500)
    assert ok and polls["n"] == 5 and paused == [], "triage keeps running; only the round is waited on"
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (200, {"pool": {"in_flight": {"1": {"source": "autocode"}}}}))
    ok, why = P.wait_for_rounds(120)
    assert not ok and "still in flight" in why
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (None, None))
    assert P.wait_for_rounds(120)[0], "an unreadable pool goes straight to the drain"


def test_the_landing_config_is_read_and_promote_waits_for_rounds_before_the_drain():
    cfg = S.landing_cfg(ROOT)
    import yaml
    cap = yaml.safe_load((ROOT / "config.yaml").read_text())["workers"]["sources"][
        "autocode"]["max_duration_seconds"]
    assert float(cfg["idle_hard_max_wait_s"]) >= cap + 600, "above the longest worker max_duration"
    # The wait for the other round's turn happens in `round.land`, BEFORE the
    # automod lock: under it, the turn being waited for gets `LockHeld` from
    # `automod_start` and the two block each other (#1215, the first
    # concurrent landing).
    land = (ROOT / "scripts/automod/round.py").read_text()
    assert land.index("P.wait_for_rounds(") < land.index("lock = _land_lock(round_id")
    import inspect
    assert "wait_for_rounds(" not in inspect.getsource(P.promote), \
        "never inside promote, which runs under the lock"
    # The land train's flush waits for rounds too, and the same rule holds:
    # before it takes the lock, never under it.
    assert "wait_for_rounds(" not in inspect.getsource(P._flush_locked)
    flush = inspect.getsource(P._flush)
    assert flush.index("wait_for_rounds(") < flush.index("S.Lock(owner=\"flush\")")


# ── an external landing failure keeps its own count ────────────────────────

def _implement(item_id, rid, phase="finished", **kw):
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": phase,
                    "round_id": rid, "stop_reason": "stop", "num_turns": 50, **kw}, path=S.LEDGER_PATH)


def test_a_gate_passed_round_whose_landing_failed_externally_is_not_spent_by_earlier_attempts(isolated):
    """#1204's row: five attempts in, all nine rungs green, landing lost to
    someone else's job. `attempts > EXTERNAL_RETRY_CAP` used to say spent."""
    write_item(isolated, 7, status="up_next")
    S.append_event({"event": "backlog_triage", "item_id": 7, "verdict": "confirmed",
                    "acceptance": "it works"}, path=S.LEDGER_PATH)
    for n in range(B.EXTERNAL_RETRY_CAP + 1):
        _implement(7, f"SM_{n}", phase="started")
        _implement(7, f"SM_{n}")
    rid = "SM_LAST"
    _implement(7, rid, phase="started")
    S.append_event({"event": "gate", "round_id": rid, "rung": "drill", "ok": True}, path=S.LEDGER_PATH)
    _implement(7, rid)
    S.append_event({"event": "land_failed", "round_id": rid, "ok": False, "external_blocker": True,
                    "detail": "backend never went idle"}, path=S.LEDGER_PATH)
    verdict, why = B.implement_outcomes(S.LEDGER_PATH)[7]
    assert verdict == "external" and rid in why

    # …and it is still bounded: the landing's OWN failures count.
    for n in range(B.EXTERNAL_RETRY_CAP):
        r2 = f"SM_L{n}"
        _implement(7, r2, phase="started"); _implement(7, r2)
        S.append_event({"event": "land_failed", "round_id": r2, "ok": False,
                        "external_blocker": True}, path=S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "spent"


def test_a_red_tree_is_still_capped_on_attempts(isolated):
    write_item(isolated, 8, status="up_next")
    for n in range(B.EXTERNAL_RETRY_CAP + 1):
        rid = f"SM_T{n}"
        _implement(8, rid, phase="started")
        S.append_event({"event": "gate", "round_id": rid, "rung": "tests", "ok": False,
                        "external_blocker": True}, path=S.LEDGER_PATH)
        _implement(8, rid)
    assert B.implement_outcomes(S.LEDGER_PATH)[8][0] == "spent"


# ── depth: autocode ────────────────────────────────────────────────────────

def test_depth_comes_from_max_inflight_and_defaults_to_one():
    assert I.round_depth({}) == 1 and I.round_depth({"max_inflight": 2}) == 2
    assert I.round_depth({"max_inflight": "junk"}) == 1 and I.round_depth({"max_inflight": 0}) == 1
    assert M.triage_depth({}) == 1 and M.triage_depth({"max_inflight": 2}) == 2
    live = yaml.safe_load((ROOT / "config.yaml").read_text())["workers"]
    rounds = int(live["sources"]["autocode"]["max_inflight"])
    triages = int(live["sources"]["autotriage"]["max_inflight"])
    assert int(live["slots"]) >= rounds + triages + 1, \
        "a slot beyond the long-lived turns, or a scheduled task queues behind them"


def _no_interlocks(monkeypatch):
    """The guards that are not the subject: automod switched on, nothing
    halted or broken, no rollback pending. A test about one read must not be
    answering about the other four."""
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: True)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "read_rollback_request", lambda: None)


def _free_loop(monkeypatch, worktrees):
    """Everything free but the thing under test. The automod lock needs no
    patch here: conftest's `_isolate_automod_lock` points it at a scratch file
    for every test, which is what keeps a real landing on this machine from
    answering 'not free' inside an assertion about something else."""
    _no_interlocks(monkeypatch)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(W, "prune_orphans", lambda repo: list(worktrees))


def test_the_loop_is_free_until_depth_rounds_are_open(monkeypatch):
    one = [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")]
    _free_loop(monkeypatch, one)
    assert I._loop_is_free(1)[0] is False
    assert I._loop_is_free(2) == (True, "free")
    _free_loop(monkeypatch, one + [str(I._LOOP_WORKTREE_ROOT / "SM_B" / "home" / "lloyd")])
    free, why = I._loop_is_free(2)
    assert free is False and "depth 2" in why


def test_a_scratch_checkout_under_the_loop_root_is_not_an_open_round(monkeypatch):
    """2026-10-01: four worker scratch checkouts under `~/lloyd-work` read as
    "4 round(s) open, depth 2" and no round started for 5 h 44 min."""
    root = I._LOOP_WORKTREE_ROOT
    scratch = [str(root / n) for n in ("1858-base", "base1961", "check-1919-owed",
                                       "check-1929-owed")]
    _free_loop(monkeypatch, scratch)
    assert I._loop_is_free(2) == (True, "free")
    assert I._loop_is_free(1) == (True, "free")
    owned, stray = I._loop_worktrees(scratch + [str(root / "SM_A" / "home" / "lloyd"),
                                                str(root / "SM_A-drill"),
                                                str(root / "review_cal" / "home" / "lloyd"),
                                                "/tmp/wt484"])
    assert [Path(p).relative_to(root).parts[0] for p in owned] == ["SM_A", "SM_A-drill", "review_cal"]
    assert stray == scratch + ["/tmp/wt484"]


def test_a_round_in_review_is_one_open_round_not_two(monkeypatch):
    """The review rung's snapshot is a worktree registered inside the round's own
    directory. Counted per registration, one round in review filled both slots of
    a depth-2 loop for as long as the grader ran (2026-11-22)."""
    root = I._LOOP_WORKTREE_ROOT
    one_round = [str(root / "SM_A" / "home" / "lloyd"),
                 str(root / "SM_A" / "gate-state" / "review-c4da82ec0b90-prefetch"),
                 str(root / "SM_A" / "gate-state" / "review-c4da82ec0b90")]
    owned, stray = I._loop_worktrees(one_round)
    assert owned == [one_round[0]] and stray == []
    _free_loop(monkeypatch, one_round)
    assert I._loop_is_free(2) == (True, "free")
    assert I._loop_is_free(1)[0] is False
    two_rounds = one_round + [str(root / "SM_B" / "home" / "lloyd")]
    _free_loop(monkeypatch, two_rounds)
    assert I._loop_is_free(2)[0] is False


def test_a_standing_decline_is_said_again_after_the_relog_interval(monkeypatch, caplog):
    import logging
    clock = {"t": 1000.0}
    monkeypatch.setattr(I.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(I, "_last_decline", {"why": "", "at": 0.0})
    caplog.set_level(logging.DEBUG, logger=I.logger.name)

    def said(level):
        return [r for r in caplog.records if r.levelno == level and "not queueing" in r.getMessage()]
    I._log_decline("2 round(s) open, depth 2")
    clock["t"] += 60
    I._log_decline("2 round(s) open, depth 2")
    assert len(said(logging.INFO)) == 1 and len(said(logging.DEBUG)) == 1
    clock["t"] += I.DECLINE_RELOG_SECONDS
    I._log_decline("2 round(s) open, depth 2")
    assert len(said(logging.INFO)) == 2
    I._log_decline("promotions are halted")
    assert len(said(logging.INFO)) == 3, "a new reason is said at once"


def test_a_landing_promotion_holds_every_new_round_whatever_the_depth(monkeypatch):
    """What lets a landing wait out the other round's turn: nothing new starts."""
    _free_loop(monkeypatch, [])
    monkeypatch.setattr(S, "read_current", lambda: {"state": "landing", "commit": "abc"})
    monkeypatch.setattr(S, "chamber_enabled", lambda repo=None: True)
    assert I._loop_is_free(2)[0] is False


def test_two_slots_queue_two_rows_and_no_more(isolated, monkeypatch, tmp_path):
    from workers.queue import WorkQueue
    from workers.sources import DECLINED
    q = WorkQueue(tmp_path / "workers.db")
    monkeypatch.setattr(I, "_housekeeping_due", lambda queue, cfg: False)
    monkeypatch.setattr(I, "_boot_settled", {"done": True})
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    monkeypatch.setattr(B, "select_confirmed", lambda ledger: (object(), {}))
    cfg = {"interval_seconds": 900, "retry_seconds": 60, "max_inflight": 2}
    assert asyncio.run(I.enqueue_if_due(q, cfg)) == DECLINED, "a slot is still empty: look again soon"
    assert asyncio.run(I.enqueue_if_due(q, cfg)) is None
    assert asyncio.run(I.enqueue_if_due(q, cfg)) == DECLINED
    keys = sorted(i.dedup_key for i in q.list_items(source=I.NAME))
    assert keys == [I.DEDUP_KEY, f"{I.DEDUP_KEY}:1"]
    # Depth 1 is the old behaviour exactly, on the old key.
    q1 = WorkQueue(tmp_path / "w1.db")
    assert asyncio.run(I.enqueue_if_due(q1, {"interval_seconds": 900})) is None
    assert asyncio.run(I.enqueue_if_due(q1, {"interval_seconds": 900, "retry_seconds": 60})) == DECLINED
    assert [i.dedup_key for i in q1.list_items(source=I.NAME)] == [I.DEDUP_KEY]


def test_a_turn_is_credited_with_its_own_round_not_the_latest_one():
    """By time alone, turn A's `finished` row names round B, and the reaper is
    handed a round that is still being worked on."""
    ev = [{"event": "round_start", "ts": 10.0, "round_id": "SM_A", "item_id": 1, "session_id": "sA"},
          {"event": "round_start", "ts": 20.0, "round_id": "SM_B", "item_id": 2, "session_id": "sB"}]
    assert I._round_opened_since(ev, 5.0) == "SM_B", "unfiltered: the old rule"
    assert I._round_opened_since(ev, 5.0, item_id=1, session_id="sA") == "SM_A"
    assert I._round_opened_since(ev, 5.0, item_id=1) == "SM_A", "the timeout path has no session"
    assert I._round_opened_since(ev, 5.0, item_id=3, session_id="sC") is None
    old = [{"event": "round_start", "ts": 10.0, "round_id": "SM_OLD"}]
    assert I._round_opened_since(old, 5.0, item_id=1, session_id="sA") == "SM_OLD", \
        "a row from before the fields existed matches as it always did"


# ── depth: triage claims ───────────────────────────────────────────────────

def test_a_claimed_item_leaves_every_triage_pool_until_released(isolated):
    for i in (1, 2, 3):
        write_item(isolated, i)
    assert B.select_candidate(S.LEDGER_PATH).id == 1
    B.claim_for_triage("run-a", [1])
    assert B.select_candidate(S.LEDGER_PATH).id == 2
    assert 1 not in {i.id for i in B.sweep_pool(S.LEDGER_PATH)}
    B.claim_for_triage("run-b", [2])
    assert B.select_candidate(S.LEDGER_PATH).id == 3
    B.release_triage_claim("run-a")
    assert B.select_candidate(S.LEDGER_PATH).id == 1 and B.triage_claimed_ids() == {2}


def test_a_cluster_with_a_claimed_member_is_skipped_whole(isolated):
    for i in (1, 2, 3, 4, 5):
        write_item(isolated, i)
    clusters = {"clusters": [{"id": "c1", "item_ids": [1, 2, 3]}, {"id": "c2", "item_ids": [4, 5]}]}
    assert B.select_cluster(S.LEDGER_PATH, clusters, min_size=2)[0]["id"] == "c1"
    B.claim_for_triage("run-a", [1])
    assert B.select_cluster(S.LEDGER_PATH, clusters, min_size=2)[0]["id"] == "c2", \
        "not a second group over what is left of c1"


def test_two_triage_runs_started_together_take_different_items(isolated, monkeypatch):
    for i in (1, 2):
        write_item(isolated, i)
    taken: list[int] = []
    both_in = asyncio.Event()

    async def fake_turn(prompt, **kw):
        taken.append(int(kw["title"].split("#")[1].split(":")[0]))
        if len(taken) == 2:
            both_in.set()
        await asyncio.wait_for(both_in.wait(), 5)   # both turns are in flight at once
        return {"text": "", "session_id": f"s{len(taken)}", "stop_reason": "max_turns",
                "num_turns": 1, "errors": [], "structured": None, "structured_error": ""}
    from workers.sources import _common as C
    monkeypatch.setattr(C, "run_prompt_in_session", fake_turn)
    monkeypatch.setattr(B, "implement_pool_full", lambda ledger, floor=20: {
        "full": False, "ready": 0, "bound": 20, "landed_items_7d": 0, "floor": 20})

    class _Q:
        def __init__(self, i): self.id, self.payload = i, {"group_triage": False}

    async def both():
        return await asyncio.gather(M.execute(_Q(101)), M.execute(_Q(102)))
    asyncio.run(both())
    assert sorted(taken) == [1, 2]
    assert B.triage_claimed_ids() == set(), "released however the turn ended"


def test_triage_queues_a_row_per_free_slot(tmp_path):
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "workers.db")
    asyncio.run(M.enqueue_if_due(q, {"max_inflight": 2}))
    asyncio.run(M.enqueue_if_due(q, {"max_inflight": 2}))
    assert sorted(i.dedup_key for i in q.list_items(source=M.NAME)) == [M.DEDUP_KEY, f"{M.DEDUP_KEY}:1"]
    q1 = WorkQueue(tmp_path / "w1.db")
    asyncio.run(M.enqueue_if_due(q1, {}))
    asyncio.run(M.enqueue_if_due(q1, {}))
    assert [i.dedup_key for i in q1.list_items(source=M.NAME)] == [M.DEDUP_KEY]


# ── two gates, one machine ─────────────────────────────────────────────────

def test_a_second_gate_queues_for_the_suite_and_the_canary_ports(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", tmp_path / "t.lock")
    monkeypatch.setattr(S, "GATE_CANARY_LOCK_PATH", tmp_path / "c.lock")
    order: list[str] = []

    def gate(name, hold):
        g = G.Gate.__new__(G.Gate)
        g.round_id, g._canary_lock = name, None
        g.SERIAL_MAX_WAIT = 10.0

        def tests():
            order.append(f"{name}:in"); time.sleep(hold); order.append(f"{name}:out")
            return True, "ok", {}
        ok, _, data = g._serialized("tests", tests)()
        assert ok and "lock_wait_s" in data
        boot = g._serialized("canary_boot", lambda: (True, "booted", {}))
        assert boot()[0] and g._canary_lock is not None
        # smoke and the drill reuse the lock the boot took; a reused boot never ran.
        assert g._serialized("drill", lambda: (True, "ok", {}))()[0]
        g._canary_lock.release()

    a = threading.Thread(target=gate, args=("A", 0.4)); b = threading.Thread(target=gate, args=("B", 0.0))
    a.start(); time.sleep(0.1); b.start(); a.join(); b.join()
    assert order == ["A:in", "A:out", "B:in", "B:out"], order
    assert G.Gate._serialized(G.Gate.__new__(G.Gate), "review", len) is len, "the long rung overlaps"


def test_a_landing_queues_for_the_lock_and_rechecks_the_chamber_after_taking_it(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "LOCK_PATH", tmp_path / "lock")
    monkeypatch.setattr(S, "chamber_enabled", lambda repo=None: True)
    monkeypatch.setattr(R, "LAND_LOCK_POLL", 0.02)
    # The winner's promotion is written while we queue, and clears when waited out.
    world = {"released": False, "settled": False}

    def current():
        if world["released"] and not world["settled"]:
            return {"state": "observing", "commit": "abc"}
        return None
    monkeypatch.setattr(S, "read_current", current)
    waited: list = []

    def settle(**kw):
        waited.append(kw["observed"]["commit"])
        world["settled"] = True
    monkeypatch.setattr(P, "wait_for_settle", settle)
    winner = S.Lock(owner="land-SM_A").acquire()
    threading.Timer(0.1, lambda: (world.__setitem__("released", True), winner.release())).start()
    lock = R._land_lock("SM_B")
    try:
        assert waited == ["abc"], "released and waited out the window written while it queued"
    finally:
        lock.release()
    held = S.Lock(owner="x").acquire()
    try:
        with pytest.raises(S.LockHeld):
            R._land_lock("SM_C", dry_run=True)
    finally:
        held.release()


def test_a_round_that_passed_its_gate_holds_the_other_slot(monkeypatch, tmp_path):
    """#1204's gate passed at 17:03:34 and the free slot was claimed at
    17:03:53, before `current.json` read `landing`: the landing then had a
    whole fresh turn to wait out."""
    import json as _json
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    wt = [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")]
    _free_loop(monkeypatch, wt)
    assert I._loop_is_free(2) == (True, "free"), "an open round that has not gated holds nothing"
    (tmp_path / "SM_A").mkdir()
    (tmp_path / "SM_A" / "gate.json").write_text(_json.dumps({"ok": False}))
    assert I._loop_is_free(2)[0] is True, "a refused gate is a round still being worked on"
    (tmp_path / "SM_A" / "gate.json").write_text(_json.dumps({"ok": True}))
    free, why = I._loop_is_free(2)
    assert free is False and "SM_A passed its gate" in why
    monkeypatch.setattr(S, "gate_in_progress", lambda rid: {"pid": 1})
    assert I._loop_is_free(2)[0] is True, "re-gating after an edit: the old pass no longer speaks"


def _gated(tmp_path, rid, changed, head="a" * 40):
    import json as _json
    (tmp_path / rid).mkdir(exist_ok=True)
    (tmp_path / rid / "gate.json").write_text(_json.dumps(
        {"ok": True, "head": head, "changed_paths": changed}))


def test_a_gated_round_whose_landing_restarts_nothing_holds_nobody(monkeypatch, tmp_path):
    """The hold exists so a freed slot does not start a turn the restart would
    kill. 10 of the 19 promotions on the night of 2026-09-18 restarted nothing
    — and each kept every slot empty from its gate's pass until it landed, up
    to a whole observation window behind the promotion before it."""
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})
    wt = [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")]
    _free_loop(monkeypatch, wt)
    asked: list = []

    def verdict(changed, *, in_backend=False):
        asked.append((list(changed), in_backend))
        return (any(p.startswith("app/") for p in changed), "stub")
    monkeypatch.setattr(P, "restart_needed", verdict)

    _gated(tmp_path, "SM_A", ["tests/test_x.py", "scripts/report.py"])
    assert I._loop_is_free(2) == (True, "free")
    assert asked == [(["tests/test_x.py", "scripts/report.py"], True)], \
        "asked as the backend: a request to itself from its own event loop is never answered"
    # ...and the same when its landing is already running, waiting for a settle.
    monkeypatch.setattr(S, "land_in_progress", lambda rid: {"pid": 1})
    assert I._loop_is_free(2)[0] is True
    assert len(asked) == 1, "one commit, one question: this runs on every declined look"

    _gated(tmp_path, "SM_A", ["app/paths.py"], head="b" * 40)
    free, why = I._loop_is_free(2)
    assert free is False and "SM_A passed its gate" in why


@pytest.mark.parametrize("report", [
    {"ok": True, "head": "a" * 40},                                   # names no paths
    {"ok": True, "head": "a" * 40, "changed_paths": []},
    {"ok": True, "changed_paths": ["tests/test_x.py"]},               # names no commit
    {"ok": True, "head": "a" * 40, "changed_paths": "tests/x.py"},
])
def test_a_report_that_cannot_be_judged_holds_as_before(monkeypatch, tmp_path, report):
    import json as _json
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})
    monkeypatch.setattr(P, "restart_needed", lambda changed, **k: (False, "stub"))
    _free_loop(monkeypatch, [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")])
    (tmp_path / "SM_A").mkdir()
    (tmp_path / "SM_A" / "gate.json").write_text(_json.dumps(report))
    assert I._loop_is_free(2)[0] is False


def test_a_verdict_that_raises_holds(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})

    def boom(changed, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(P, "restart_needed", boom)
    _free_loop(monkeypatch, [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")])
    _gated(tmp_path, "SM_A", ["tests/test_x.py"])
    assert I._loop_is_free(2)[0] is False


def test_a_landing_with_no_readable_report_holds(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})
    _free_loop(monkeypatch, [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")])
    monkeypatch.setattr(S, "land_in_progress", lambda rid: {"pid": 1})
    assert I._loop_is_free(2)[0] is False


def test_in_the_backend_the_verdict_reads_its_own_modules(monkeypatch):
    """No HTTP to itself, and the aggregator gets two seconds, not ten."""
    import app.paths  # noqa: F401
    calls: list = []

    def post(url, payload, *, headers=None, timeout=10.0):
        calls.append((url, timeout))
        return 200, {"loaded": []}
    monkeypatch.setattr(P, "_post_json", post)
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {})
    assert P.restart_needed(["scripts/nope_not_a_module.py"], in_backend=True)[0] is False
    assert [(u.rsplit("/", 1)[-1], t) for u, t in calls] == [("loaded", 2.0)]
    assert calls[0][0].endswith(":9/loaded"), "only the aggregator was asked over HTTP"
    restart, why = P.restart_needed(["app/paths.py"], in_backend=True)
    assert restart is True and "the backend has loaded app/paths.py" in why


# ── the landing lock: the one landing read that may not fail open (#1218) ──

def _bare_repo(tmp_path: Path, name: str = "repo") -> Path:
    """A real git repo whose only registered worktree is itself. Point
    `autocode.LIVE_ROOT` at it and the registered-worktree read runs for real
    and comes back with nothing the loop owns — the state the machine was in
    during the incident, produced rather than stubbed."""
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    return repo


def _real_landing_holder(tmp_path: Path, owner: str = "land-SM_LANDING"):
    """A **second process** taking the automod lock the way `round.land` does:
    `state.Lock(...).acquire()`, so the bytes the gate reads are written by the
    class under test across a process boundary, not typed by the reader.

    Returns the child and its lock file. Spins until the payload names the
    child's pid, so the test never races the holder; the child then sits in
    `sleep` until killed, which is the shape of a landing holding the lock
    across a re-gate.
    """
    path = tmp_path / "lock"
    src = ("import sys, time\n"
           "sys.path.insert(0, sys.argv[3])\n"
           "from pathlib import Path\n"
           "from scripts.automod import state as S\n"
           "S.Lock(Path(sys.argv[1]), owner=sys.argv[2]).acquire()\n"
           "time.sleep(60)\n")
    # #3926: a `land-` lock only holds the loop while the pid at it is an automod
    # process, so the holder is launched the way `round land` is — a file inside
    # `scripts/automod/` — rather than as `python -c`, which is argv that names
    # nothing. Still a second real process writing the payload through `Lock`.
    holder = tmp_path / "scripts" / "automod" / "holder.py"
    holder.parent.mkdir(parents=True, exist_ok=True)
    holder.parent.parent.joinpath("__init__.py").write_text("", encoding="utf-8")
    holder.parent.joinpath("__init__.py").write_text("", encoding="utf-8")
    holder.write_text(src, encoding="utf-8")
    child = subprocess.Popen([sys.executable, str(holder), str(path), owner, str(ROOT)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(200):
            if (S.read_lock_payload(path) or {}).get("pid") == child.pid:
                return child, path
            if child.poll() is not None:
                raise AssertionError(
                    f"the lock holder exited instead of holding: {child.stdout.read()!r}")
            time.sleep(0.05)
    except Exception:
        child.kill(); child.wait(); raise
    child.kill(); child.wait()
    raise AssertionError(f"the child never took the lock at {path}")


def _no_state_and_no_owned_round(monkeypatch, tmp_path):
    """Both of the reads that failed during the incident, made genuinely
    empty: no `current.json` on disk at all, and a real registered-worktree
    read that names no round the loop owns."""
    monkeypatch.setattr(S, "CURRENT_PATH", tmp_path / "absent-current.json")
    monkeypatch.setattr(I, "LIVE_ROOT", _bare_repo(tmp_path))


def test_a_live_landing_lock_holds_the_loop_with_no_state_file_and_no_worktrees(monkeypatch,
                                                                                tmp_path):
    """2026-09-17 18:21:38Z: `round.land` took the automod lock, and 27 seconds
    later the implement loop dispatched #1210 anyway. `current.json` was still
    absent — the promoter writes it `landing` only after the re-gate — and the
    registered-worktree read owned no round. The turn that let start was then
    the turn that landing's `wait_idle` had to wait out, on a budget
    (`idle_hard_max_wait_s`, 4500 s) longer than the turn's own ceiling
    (`max_duration_seconds`, 3600 s): the round could neither open nor finish,
    and #1210 waited 8m35s to reach `round_start`."""
    _no_interlocks(monkeypatch)
    child, path = _real_landing_holder(tmp_path)
    try:
        assert child.poll() is None, "the holder is alive: a landing is in flight"
        monkeypatch.setattr(S, "LOCK_PATH", path)     # the landing's own lock file
        _no_state_and_no_owned_round(monkeypatch, tmp_path)
        free, why = I._loop_is_free(2)
        assert free is False, (
            f"a land- lock held for real by live pid {child.pid} still freed the loop: {why}")
        assert "SM_LANDING" in why, why
        assert str(child.pid) in why, why
    finally:
        child.kill()
        child.wait()


def test_a_landing_lock_whose_pid_is_gone_does_not_hold_the_loop(monkeypatch, tmp_path):
    """The opposite case over one variable: same payload, pid no longer alive.
    `acquire` writes the payload and `release` never clears it, so after a
    landing is killed the bytes stay naming a pid that is gone while the flock
    itself went with the process — a dead pid is a leftover, not a landing.
    Parking the loop on one would strand the board until a human deleted a
    file."""
    _no_interlocks(monkeypatch)
    child, path = _real_landing_holder(tmp_path)
    dead_pid = child.pid
    child.kill()
    child.wait()                                     # reaped: nothing of it is left
    assert S.pid_alive(dead_pid) is False
    assert (S.read_lock_payload(path) or {}).get("pid") == dead_pid, (
        "the payload outlived its holder, as it does after a killed landing")
    monkeypatch.setattr(S, "LOCK_PATH", path)
    _no_state_and_no_owned_round(monkeypatch, tmp_path)
    assert I._loop_is_free(2) == (True, "free")


def test_a_failed_worktree_list_read_is_not_read_as_no_rounds_open(monkeypatch):
    """`worktree.git()` runs with `check=False`, so a failed
    `git worktree list --porcelain` returns exit 128 with empty stdout, and
    `prune_orphans` handed back `[]` — measured on 2026-09-17 against a path
    that is not a repo. `_loop_is_free` consumed that as "no round is open",
    which switched off the depth guard and the landing guard in the same
    breath. An unreadable list is not a list of nothing: the loop must not be
    freed on it. `LIVE_ROOT` points at a real path git cannot operate on, so
    the failing read is git's own, not a stand-in for it."""
    _no_interlocks(monkeypatch)
    probe = subprocess.run(["git", "-C", "/etc/hostname", "worktree", "list", "--porcelain"],
                           capture_output=True, text=True)
    assert probe.returncode == 128 and probe.stdout == "", (
        "the probe stopped failing the way the bug needs it to fail")
    monkeypatch.setattr(I, "LIVE_ROOT", Path("/etc/hostname"))
    free, why = I._loop_is_free(2)
    assert free is False, "a failed `git worktree list` read as a free loop"
    assert "cannot list round worktrees" in why, why


def test_listing_worktrees_raises_rather_than_answering_empty(tmp_path):
    """The seam one level down: `git()` is `check=False`, so the only thing
    between a failed read and an empty list is this raise. Real git both ways —
    a path that is not a repo raises, a repo that exists still reads."""
    with pytest.raises(W.WorktreeListUnavailable):
        W.list_registered(Path("/etc/hostname"))
    with pytest.raises(W.WorktreeListUnavailable):
        W.prune_orphans(Path("/etc/hostname"))
    repo = _bare_repo(tmp_path, name="good-repo")
    assert W.prune_orphans(repo) == [str(repo)], "a good read still reads"


def test_preflight_does_not_call_the_other_gates_canary_a_stale_one(tmp_path, monkeypatch):
    """SM_20260917_184334 was refused at preflight, two seconds in, because the
    other round's canary was up: the port check ran before anything queued
    for the canary lock."""
    monkeypatch.setattr(S, "GATE_CANARY_LOCK_PATH", tmp_path / "c.lock")
    assert G._canary_lock_held() is False
    other = S.Lock(S.GATE_CANARY_LOCK_PATH, owner="gate-SM_A").acquire()
    try:
        assert G._canary_lock_held() is True
    finally:
        other.release()
    assert G._canary_lock_held() is False, "the probe itself must not leave the lock taken"
    src = (ROOT / "scripts/automod/gate.py").read_text()
    assert src.index("if not _canary_lock_held():") < src.index("is in use (stale canary?)")


# ── the land train: what holds a slot, and who starts the flush ────────────

def test_a_gated_round_the_train_will_only_merge_holds_no_slot(monkeypatch, tmp_path):
    """Its landing restarts nothing now — the flush does, later, at a gap —
    so a freed slot may start a turn. An eager one (a venv, agent-services/)
    still restarts inline and still holds."""
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})
    _free_loop(monkeypatch, [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")])
    monkeypatch.setattr(P, "restart_needed", lambda changed, **k: (True, "loaded"))
    eager: list = []
    monkeypatch.setattr(P, "landing_is_eager", lambda changed, report: list(eager))
    _gated(tmp_path, "SM_A", ["app/paths.py"])
    assert I._loop_is_free(2) == (True, "free")
    eager.append("the gate built a candidate venv")
    I._RESTART_VERDICTS.clear()
    free, why = I._loop_is_free(2)
    assert free is False and "SM_A passed its gate" in why


def test_with_the_train_off_a_restarting_round_holds_exactly_as_before(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    monkeypatch.setattr(I, "_RESTART_VERDICTS", {})
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {"defer_restart": False})
    _free_loop(monkeypatch, [str(I._LOOP_WORKTREE_ROOT / "SM_A" / "home" / "lloyd")])
    monkeypatch.setattr(P, "restart_needed", lambda changed, **k: (True, "loaded"))
    _gated(tmp_path, "SM_A", ["app/paths.py"])
    assert I._loop_is_free(2)[0] is False


def test_a_running_flush_holds_every_slot(monkeypatch):
    _free_loop(monkeypatch, [])
    monkeypatch.setattr(S, "flush_in_progress", lambda: {"pid": 1})
    free, why = I._loop_is_free(2)
    assert free is False and "restart flush" in why


def test_the_pool_holds_for_a_flush_as_for_a_landing(monkeypatch):
    import types
    from workers.pool import WorkerPool
    monkeypatch.setattr(S, "rounds_landing", lambda: [])
    monkeypatch.setattr(S, "flush_in_progress", lambda: None)
    assert WorkerPool._landing_in_flight(types.SimpleNamespace()) is False
    monkeypatch.setattr(S, "flush_in_progress", lambda: {"pid": 1})
    assert WorkerPool._landing_in_flight(types.SimpleNamespace()) is True


class _Queue:
    def __init__(self, live):
        self.live = set(live)

    def has_live(self, key):
        return key in self.live


def test_maybe_flush_spawns_once_at_a_natural_gap(monkeypatch, tmp_path):
    for name, fn in (("PENDING_PATH", "pending_restart.json"),
                     ("FLUSH_MARKER_PATH", "flush.running"), ("CURRENT_PATH", "current.json"),
                     ("HALTED_PATH", "halted"), ("BROKEN_PATH", "BROKEN"),
                     ("ROLLBACK_REQUEST_PATH", "rr.json")):
        monkeypatch.setattr(S, name, tmp_path / fn)
    monkeypatch.setattr(S, "rounds_landing", lambda: [])
    monkeypatch.setattr(I, "round_depth", lambda src_cfg=None: 2)
    spawned: list = []

    def detached(*, by, now=False):
        spawned.append(by)
        S.write_flush_marker(pid=1, by=by)       # pid 1 is always alive
        return {"pid": 1, "log": "x"}
    # #3926: a *.running marker now counts as live only when the pid at it
    # is an automod process. These fixtures plant a live pid that is not one
    # (this pytest process, or pid 1), and identity is not their subject —
    # tests/test_automod_marker_identity.py pins that leg. Liveness here stays
    # what it was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    monkeypatch.setattr(R, "flush_detached", detached)

    I._maybe_flush(_Queue([]))
    assert spawned == [], "nothing pending: nothing to flush"
    S.append_pending({"round_id": "SM_A", "commit": "a" * 40, "restart": True,
                      "merged_ts": time.time()})
    I._maybe_flush(_Queue([I._slot_key(1)]))
    assert spawned == [], "a turn in flight and nothing old: not a gap"
    I._maybe_flush(_Queue([I._slot_key(0)]), exclude_key=I._slot_key(0))
    assert len(spawned) == 1 and "natural gap" in spawned[0], \
        "at turn end the asking turn's own row does not count"
    I._maybe_flush(_Queue([]))
    assert len(spawned) == 1, "a flush already running is not started twice"


def test_the_implement_source_asks_for_a_flush_before_the_free_check_and_at_turn_end():
    import inspect
    src = inspect.getsource(I.enqueue_if_due)
    assert src.index("_maybe_flush") < src.index("to_thread(_loop_is_free)")
    assert "_turn_end_passes, candidate.id, started,\n" in inspect.getsource(I.execute)
    assert "getattr(item, \"dedup_key\", None))" in inspect.getsource(I.execute)
    assert "_maybe_flush(exclude_key=exclude_key)" in inspect.getsource(I._turn_end_passes)


# ── one item, two slots: the implement claim (#3370) ───────────────────────
#
# `autocode` runs `max_inflight` slots per tick, and every one of them asks the
# same question — `B.select_confirmed` — over a board that the winner does not
# move until after it has written its `started` row. The gap is not a tie-break
# in microseconds: between the selection and that row sit a red-tree probe
# bounded by `gate.PICKUP_PROBE_TIMEOUT` (300 s) and a session warm-up, so two
# slots woken by one tick overlap for as long as that probe takes. Observed:
# item 3367 at 09:39:17Z/09:39:18Z on 2026-10-26, and item 3153 at
# 14:11:13Z/14:11:15Z on 2026-10-22, which then opened two rounds two minutes
# apart (`SM_20261022_141216`, `SM_20261022_141423`). Both sessions read the
# same acceptance clauses and both were entitled to close the item.

_3367_ROWS = (
    # promotions.jsonl line 21161, re-read from disk at 2026-10-26T10:4xZ.
    {"ts": 1793007557.6407309, "created_at": "2026-10-26T09:39:17Z",
     "event": "backlog_implement", "item_id": 3367, "phase": "started",
     "name": "Blocks #3366: a first-ever `## Measured in Lloyd` section can never "
             "pass the vault land's code-agreement probe",
     "budget": 250, "slot": "autocode:round"},
    # promotions.jsonl line 21162 — one second later, the other slot, and a WARM
    # CONTINUATION of the session that already held the item.
    {"ts": 1793007558.8161278, "created_at": "2026-10-26T09:39:18Z",
     "event": "backlog_implement", "item_id": 3367, "phase": "started",
     "name": "Blocks #3366: a first-ever `## Measured in Lloyd` section can never "
             "pass the vault land's code-agreement probe",
     "budget": 250, "slot": "autocode:round:1",
     "continues_session": "20261026_011713_autocode_d51c", "chain": 2,
     "history_tokens": 18067},
)


def _slot(key):
    """One implement slot: `dedup_key` is the only field the claim reads off it."""
    from types import SimpleNamespace
    return SimpleNamespace(dedup_key=key, payload={"max_turns": 40})


def _rows(event="backlog_implement"):
    if not S.LEDGER_PATH.exists():
        return []
    return [json.loads(l) for l in S.LEDGER_PATH.read_text(encoding="utf-8").splitlines()
            if l.strip() and json.loads(l).get("event") == event]


def _wait_for_row(item_id, phase, timeout=10.0):
    """Block until a `phase` row naming `item_id` is on the ledger; say whether it was.

    Called from inside the stubbed red-tree probe, which runs on a worker thread
    while the event loop is free to run the other slot, so waiting here is how
    the winner comes to see the ledger in the state a real probe sees it.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(r.get("item_id") == item_id and r.get("phase") == phase for r in _rows()):
            return True
        time.sleep(0.01)
    return False


def _ready(isolated, item_id, *, name="the thing"):
    """An item the loop may take: `up_next`, confirmed, with an acceptance clause."""
    (isolated / f"{item_id}-thing.md").write_text(
        "---\n" + yaml.safe_dump({
            "status": "up_next", "priority": "medium", "board": "lloyd", "id": item_id,
            "name": name, "tags": [],
            "created": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()})
        + "---\nDo the thing.\n", encoding="utf-8")
    S.append_event({"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
                    "acceptance": "a test pins it"}, path=S.LEDGER_PATH)


def _stub_the_turn(monkeypatch, seen):
    """Stub everything a real round would do; the claim, the rows and the release stay real.

    What is left running is the part under test: the selection, the claim, the
    `started` row, the board move and the `finally` that hands the item back. The
    red-tree probe is the one stub worth naming — the real one is a pytest run
    bounded by 300 s, and it is the reason the window between selecting and
    writing a row is minutes rather than microseconds. The probe's body records
    what a selector can still see at the moment the winner is mid-flight.
    """
    seen.setdefault("runs", [])
    seen.setdefault("probe", [])

    def probe(candidate):
        # The real `_red_tree_settled_at_pickup` is a pytest run bounded by
        # `gate.PICKUP_PROBE_TIMEOUT` (300 s), and the declining slot writes its
        # skip row a second into it. A stub that returns at once inverts that:
        # it lets the winner read a ledger no production probe ever saw. So the
        # stub waits for the decline first and records what the winner then sees.
        decline_seen = _wait_for_row(candidate.id, "declined")
        seen["probe"].append({
            "claimed": sorted(B.implement_claimed_ids()),
            "selector": B.select_confirmed(S.LEDGER_PATH),
            "ready_ignoring_the_claim": [i.id for i, _ in B.ready_confirmed(
                S.LEDGER_PATH, ignore_implement_claims=True)],
            "decline_seen": decline_seen,
            "rows_already_written": [r.get("phase") for r in _rows()
                                     if r.get("item_id") == candidate.id]})
        return {"action": "kept"}

    async def warm(slot):
        return None

    async def run(item, candidate, triage, budget, started, reoffer, *,
                  warm=None, slot=None):
        seen["runs"].append({"slot": slot, "item_id": candidate.id,
                             "claimed": sorted(B.implement_claimed_ids())})
        S.append_event({"event": "round_start", "round_id": f"SM_SEEN_{candidate.id}",
                        "item_id": candidate.id, "session_id": f"sess-{slot}"},
                       path=S.LEDGER_PATH)
        return {"outcome": "unnecessary", "session_id": f"sess-{slot}", "turns": 1,
                "stop_reason": "stop"}

    monkeypatch.setattr(I, "_loop_is_free", lambda depth=None: (True, "free"))
    monkeypatch.setattr(I, "_red_tree_settled_at_pickup", probe)
    monkeypatch.setattr(I, "_warm_session", warm)
    monkeypatch.setattr(I, "_run_and_record", run)
    monkeypatch.setattr(I, "_maybe_flush", lambda *a, **k: None)
    monkeypatch.setattr(B, "close_settled_items", lambda *a, **k: [])
    monkeypatch.setattr(B, "reconcile_statuses", lambda *a, **k: [])
    return seen


def _one_tick_two_slots():
    """Two slots woken by one tick, over one board: both of their results, in slot order."""
    async def go():
        return await asyncio.gather(I.execute(_slot("autocode:round")),
                                    I.execute(_slot("autocode:round:1")))
    return asyncio.run(go())


def test_two_slots_and_one_ready_item_give_one_started_row_and_one_decline(isolated, monkeypatch):
    """The tick that took #3367 twice: one winner, and the other slot says so.

    `autocode:round` and `autocode:round:1` are the two real slot keys, taken
    from the 2026-10-26 rows, and they start together because `enqueue_if_due`
    queues one row per free slot index — two concurrent turns over one candidate
    is the intended steady state, and only the missing per-item claim made them
    collide.
    """
    _ready(isolated, 40)
    seen = _stub_the_turn(monkeypatch, {})
    first, second = _one_tick_two_slots()

    started = [r for r in _rows() if r.get("phase") == "started" and r.get("item_id") == 40]
    assert len(started) == 1, f"two slots wrote two attempts: {started}"
    assert started[0]["slot"] == "autocode:round"
    assert len(seen["runs"]) == 1 and seen["runs"][0]["item_id"] == 40, \
        "one item gets one implement session"
    assert len([r for r in _rows("round_start") if r.get("item_id") == 40]) == 1
    assert second["status"] == "skipped" and "already in flight" in second["summary"], second
    assert first.get("outcome") == "unnecessary", first
    assert B.implement_claimed_ids() == set(), "both turns are over: nothing is held"


def test_the_item_is_claimed_before_its_started_row_and_a_selector_cannot_name_it(isolated,
                                                                                  monkeypatch):
    """The window #3370 is about, pinned with the other slot's decline already down.

    The probe runs after the claim and before the `started` row, so what it sees
    is what the second slot saw: no `started` row spending the attempt, the board
    still saying `up_next`, and — with the claim in the way — a pool that no
    longer names it. `ready_ignoring_the_claim` is the counterfactual in the same
    instant: the same pool with the claims dropped still offers the item, so the
    hold is doing the work and not some accident of ordering.

    The decline is waited for before the record is taken, and that is the state
    this node is about, not a tolerance. In production the probe is a pytest run
    bounded by `gate.PICKUP_PROBE_TIMEOUT` (300 s) and the declining slot writes
    its row a second into it, so a `skipped` row already on the ledger at probe
    time is the ordinary case. Asserting that NO row named the item asserted an
    ordering the claim never promised — it held only because the stub returned in
    microseconds, and it broke as soon as a loaded suite (`-n 8`, #3380 at base
    `7be3a413`) scheduled the stub's thread after the other slot. The claim is
    process memory, not a ledger row: what it guarantees is that no row of the
    winner's own precedes it — the `started` row, which `execute` reaches only
    after this probe and `_warm_session` have both returned.
    """
    _ready(isolated, 41)
    seen = _stub_the_turn(monkeypatch, {})
    _one_tick_two_slots()
    assert len(seen["probe"]) == 1, "the declining slot never reaches the probe"
    p = seen["probe"][0]
    assert p["decline_seen"] is True, \
        "the other slot never declined while the winner was in its probe: the " \
        "interleaving this node pins did not happen"
    assert p["claimed"] == [41], p
    assert p["rows_already_written"] == ["declined"], \
        f"the only row the item may have while the winner is mid-probe is the " \
        f"other slot's decline; a `started` row here is the claim taken too late: " \
        f"{p['rows_already_written']}"
    assert p["selector"] is None, p
    assert p["ready_ignoring_the_claim"] == [41], p


def test_the_decline_names_the_holder_and_is_not_the_no_candidate_skip(isolated, monkeypatch):
    """"Skipped, already in flight" and "no candidate" must be told apart from the ledger.

    The decline is a `phase: "declined"` row, and a reader a day later has only the row. The
    decline names the item and the holder — the other slot's queue key, the same
    string that appears in that slot's later `started` row — and writes no
    `started` row of its own, because a `started` row would make the item's
    outcome `spent` and retire an item because someone looked at it.
    """
    _ready(isolated, 42)
    _stub_the_turn(monkeypatch, {})
    _one_tick_two_slots()
    skipped = [r for r in _rows() if r.get("phase") == "declined"]
    assert len(skipped) == 1, skipped
    assert skipped[0]["item_id"] == 42 and skipped[0]["held_by"] == "autocode:round", skipped[0]
    assert skipped[0]["slot"] == "autocode:round:1", skipped[0]
    assert "already in flight" in skipped[0]["summary"], skipped[0]
    assert not [r for r in _rows() if r.get("phase") == "started"
                and r.get("slot") == "autocode:round:1"], "the decline spends no attempt"

    # …and the other sentence the loop can say, on a board with nothing on it.
    for path in isolated.glob("*.md"):
        path.unlink()
    idle = asyncio.run(I.execute(_slot("autocode:round:2")))
    assert idle["status"] == "skipped" and "in flight" not in idle["summary"], idle
    assert set(idle) == {"status", "slot", "summary"}, \
        "an idle tick names its slot and nothing else: no item, no holder"
    assert len([r for r in _rows() if "already in flight" in str(r.get("summary", ""))]) == 1, \
        "the idle tick wrote no in-flight row: the two states stay distinct"


# ── the two-claim decline: what `also_held` may put in a ledger row (#3487) ───
#
# `implement_held_confirmed` answers `(Item, holding slot)` pairs, and
# `_decline_in_flight` puts whatever it is handed for `also_held` straight into a
# row that `state.append_event` serialises with `json.dumps(payload,
# ensure_ascii=False)` and no `default=` (`scripts/automod/state.py`). `Item` is a
# plain dataclass, so handing it the Items raises `TypeError` inside
# `append_event` — which `_decline_in_flight` calls from `execute` *outside* that
# turn's `try/finally`, so it escapes `execute` — and the ledger keeps no row at
# all. That is the collapse #3370 was written to prevent: *"skipped, already in
# flight"* becoming *"nothing happened"*, indistinguishable from an idle tick.
#
# No node above reaches this. Both existing in-flight-decline nodes drive the
# SINGLE-claim shape, where `held[1:]` is empty, the kwarg is falsy, and
# `_decline_in_flight` drops the key — a green suite over an unexercised line.


_HOLD_SLOTS = ("autocode:round", "autocode:round:1")


def _items_held_on_slots(isolated, monkeypatch, ids):
    """`ids` as ready items, each claimed by a DISTINCT slot key, with the turn stubbed.

    The claims are seeded through the real `claim_for_implement` because that dict
    is the only thing that empties the pool while the board still says `up_next`,
    and it cannot be produced from a test by dispatching two turns: the third tick
    only reaches the empty-pool branch once a reaped or settled queue row has
    freed the in-flight budget (`max_inflight: 2` on the autocode source) that the
    two holders' own rows still occupy. `_stub_the_turn` is what answers
    `_loop_is_free` as free for that tick.
    """
    for item_id in ids:
        _ready(isolated, item_id)
    for key, item_id in zip(_HOLD_SLOTS, ids):
        assert B.claim_for_implement(key, item_id) is None, \
            f"slot {key} was refused item {item_id} before anything held it"
    seen: dict = {}
    _stub_the_turn(monkeypatch, seen)
    return seen


def test_a_two_claim_decline_returns_skipped_and_writes_one_row_without_raising(isolated,
                                                                                monkeypatch):
    """The two-slot steady state, entered by a third tick: a skip row, not a crash.

    Items 100 and 101 are held by two distinct slot keys, so `select_confirmed`
    answers `None` and the empty pool is asked who holds it — and gets TWO
    answers. Calling `execute` here is the assertion for the exception clause:
    before the fix the `TypeError` propagates out of `execute` and this node
    errors with `Object of type Item is not JSON serializable`, writing nothing.
    """
    _items_held_on_slots(isolated, monkeypatch, (100, 101))
    res = asyncio.run(I.execute(_slot("autocode:round:2")))

    assert res["status"] == "skipped", res
    assert "already in flight" in res["summary"], res
    skipped = [r for r in _rows() if r.get("phase") == "declined"]
    assert len(skipped) == 1, f"exactly one decline row, got: {skipped}"
    assert skipped[0]["event"] == "backlog_implement", skipped[0]
    assert skipped[0]["item_id"] == 100, \
        f"the row names the lowest held item: {skipped[0]}"
    assert skipped[0]["slot"] == "autocode:round:2", skipped[0]
    assert not [r for r in _rows() if r.get("phase") == "started"], \
        "a decline spends no attempt: no `started` row"


def test_the_two_claim_decline_row_carries_also_held_as_item_ids_beside_held_by(isolated,
                                                                               monkeypatch):
    """One row says both things: who holds the named item, and who holds the other.

    `held_by` is the FIRST holder's queue key — the same string that slot's later
    `started` row will carry — and `also_held` is the second held item's ID. The
    id, not the `Item`: a scheduler reading the row a day later has json, and
    `append_event` has no encoder for a dataclass.
    """
    _items_held_on_slots(isolated, monkeypatch, (100, 101))
    asyncio.run(I.execute(_slot("autocode:round:2")))

    skipped = [r for r in _rows() if r.get("phase") == "declined"]
    assert len(skipped) == 1, skipped
    row = skipped[0]
    assert row["held_by"] == "autocode:round", row
    assert row["also_held"] == [101], \
        f"also_held names the SECOND held item, not the row's own: {row}"
    assert all(type(i) is int for i in row["also_held"]), \
        f"the ledger holds ids, not Items: {row['also_held']!r}"
    assert row["held_by"] in _HOLD_SLOTS and row["slot"] not in row["also_held"], row


def test_a_single_claim_decline_writes_held_by_and_never_an_also_held_key(isolated, monkeypatch):
    """One holder means one holder: the row must not grow an empty `also_held`.

    Both single-claim shapes, because the key has two ways to go missing and only
    one of them is the fix. (a) The pool is empty with exactly one item held, so
    `held[1:]` is empty and the kwarg arrives falsy — the shape every pre-#3487
    node drove, and the reason the serialisation bug stayed green. (b) The
    candidate itself is already held by another slot, which passes no `also_held`
    kwarg at all. An empty list would be written as `"also_held": []` by a
    `if also_held is not None` guard, and a reader would not be able to tell a
    one-holder decline from a two-holder one whose second id was lost.
    """
    # (a) pool empty, exactly one item (200) held by `autocode:round`.
    _items_held_on_slots(isolated, monkeypatch, (200,))
    res_a = asyncio.run(I.execute(_slot("autocode:round:1")))
    assert res_a["status"] == "skipped", res_a
    rows_a = [r for r in _rows() if r.get("phase") == "declined"]
    assert len(rows_a) == 1, rows_a
    assert rows_a[0]["item_id"] == 200 and rows_a[0]["held_by"] == "autocode:round", rows_a[0]
    assert "also_held" not in rows_a[0], \
        f"a one-holder decline carries no also_held key: {rows_a[0]}"

    # (b) the candidate is already claimed by the other slot.
    for path in isolated.glob("*.md"):
        path.unlink()
    _ready(isolated, 210)
    _stub_the_turn(monkeypatch, {})
    _one_tick_two_slots()
    rows_b = [r for r in _rows() if r.get("phase") == "declined" and r.get("item_id") == 210]
    assert len(rows_b) == 1, rows_b
    assert rows_b[0]["item_id"] == 210 and rows_b[0]["held_by"] == "autocode:round", rows_b[0]
    assert rows_b[0]["slot"] == "autocode:round:1", rows_b[0]
    assert "also_held" not in rows_b[0], \
        f"the claim-refused decline carries no also_held key: {rows_b[0]}"


def test_the_two_claim_decline_consumes_nothing_from_the_ready_pool(isolated, monkeypatch):
    """A decline that refuses two items must leave both of them takeable.

    The declining slot wrote a row but claimed, spent and moved nothing: both
    items are still `up_next` and confirmed with no `started` row, so with the
    claims dropped `ready_confirmed` still offers both, and once the first
    holder's turn is over `select_confirmed` names that item again. The selector
    that answers at the moment of the decline answers `None` only because the two
    in-memory claims are in the way — which is the whole point of #3370's
    distinction, and the reason the decline must not be the thing that consumes.
    """
    _items_held_on_slots(isolated, monkeypatch, (100, 101))
    res = asyncio.run(I.execute(_slot("autocode:round:2")))
    assert res["status"] == "skipped", res
    assert B.select_confirmed(S.LEDGER_PATH) is None, \
        "while both claims stand the pool is empty: that is the state declined"

    assert sorted(i.id for i, _ in B.ready_confirmed(
            S.LEDGER_PATH, ignore_implement_claims=True)) == [100, 101], \
        "both items are still ready: the decline consumed neither"
    B.release_implement_claim("autocode:round")
    after = B.select_confirmed(S.LEDGER_PATH)
    assert after is not None and after[0].id == 100, \
        f"the released item is takeable again: {after and after[0].id}"
    assert sorted(r.get("phase") for r in _rows()) == ["declined"], \
        "no started row: nothing here made either item spent"


def test_the_two_3367_rows_replayed_one_second_apart_answer_already_in_flight():
    """The real ledger rows, replayed through the predicate that would have refused them.

    Copied verbatim from `~/.local/state/lloyd-automod/promotions.jsonl` lines
    21161-21162. Feeding each row's `(slot, item_id)` to `claim_for_implement` in
    ledger order is the replay: the first slot's claim is granted, the second
    second later is refused and names the first.

    The rows themselves are NOT the predicate. A `started` row reads `spent`, so
    the ledger only protects an item once a slot has written something — and the
    second slot chose before the first row existed. That is why the hold lives in
    memory, above `_warm_session`: the second row is a warm CONTINUATION of the
    session that already held the item, so a check that only asked whether the
    SESSION was busy could never have seen this.
    """
    for row in _3367_ROWS:
        S.append_event(dict(row), path=S.LEDGER_PATH)
    taken = [B.claim_for_implement(r["slot"], r["item_id"]) for r in _3367_ROWS]
    assert taken == [None, "autocode:round"], taken
    assert B.implement_claimed_ids() == {3367}
    B.release_implement_claim("autocode:round")
    assert B.claim_for_implement("autocode:round:2", 3367) is None


def test_the_hold_is_released_at_turn_end_and_an_item_whose_round_settled_dispatches_again(
        isolated, monkeypatch):
    """The re-offer path stays open: a hold that outlived its turn would be a worse bug.

    Item 43 is the shape a turn ends in when the landing was lost to someone
    else's job — `finished` beside a `land_failed` with an external blocker, which
    `implement_outcomes` reads as `external`, not `spent`. Item 44 is what a slot
    just released. Both must still be selectable, or the claim has quietly
    replaced the ledger as the thing that parks an item forever.
    """
    _ready(isolated, 44)
    _stub_the_turn(monkeypatch, {})
    asyncio.run(I.execute(_slot("autocode:round")))
    assert B.implement_claimed_ids() == set(), "the turn ended; the hold ended"
    assert B.claim_for_implement("autocode:round:1", 44) is None, \
        "the next slot may take an item the last turn released"

    _ready(isolated, 43)
    _implement(43, "SM_EXT", phase="started")
    _implement(43, "SM_EXT")
    S.append_event({"event": "land_failed", "round_id": "SM_EXT", "ok": False,
                    "external_blocker": True, "detail": "backend never went idle"},
                   path=S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[43][0] == "external"
    seen = _stub_the_turn(monkeypatch, {})
    out = asyncio.run(I.execute(_slot("autocode:round")))
    assert out.get("outcome") == "unnecessary", out
    assert [r for r in _rows("round_start") if r.get("item_id") == 43], \
        "an item whose attempt closed and whose round settled must dispatch again"
    assert len(seen["runs"]) == 1 and seen["runs"][0]["item_id"] == 43


def test_the_claim_lives_on_the_dispatch_side_and_round_start_still_cuts_any_second_round():
    """Which of the two checks this diff adds, said out loud rather than discovered later.

    #3370 lists `round.start` refusing a second open round as OUT OF SCOPE and
    owes the ruling on it, so this node pins the scope from the code: the guard is
    in the dispatcher, and `round.start` remains item-blind. If the owed-check job
    rules for defence in depth, the second half of this node is the one that
    changes — which is the point of pinning it.
    """
    import inspect
    src = inspect.getsource(I.execute)
    assert "B.claim_for_implement(slot" in inspect.getsource(I._select_and_claim)
    claim = src.index("to_thread(_select_and_claim, slot)")
    for after, what in (("_red_tree_settled_at_pickup, candidate)", "the red-tree probe"),
                        ("_warm_session(slot)", "the warm-session load"),
                        ("_record_start, candidate", "the `started` row"),
                        ("_run_and_record(", "the turn itself")):
        assert claim < src.index(after), f"the claim must precede {what}"
    assert src.index("B.release_implement_claim(slot)") > src.index("_run_and_record("), \
        "the release is at the end of the turn, not before it"
    # Identifier-level, not word-level: `round.py` has the word "claim" in an
    # unrelated comment, and a check that matched prose would pass for the wrong
    # reason the day someone writes about the claim there.
    for banned in ("claim_for_implement", "implement_claimed_ids",
                   "release_implement_claim"):
        assert banned not in inspect.getsource(R), (
            f"scripts/automod/round.py now reads the implement claim ({banned}): the "
            "guard was meant to stay on the dispatch side (#3370)")
