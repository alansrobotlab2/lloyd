"""A retryable landing failure keeps the round; the chase runs outside the
automod lock (the 2026-12-23 landing review, findings 1, 2 and 4).

In the 14 days to 2026-12-23 eight gate-passed rounds were thrown away by a
landing failure that was not theirs (4 fast-forward races after the chase, 4
tests-lock timeouts inside it), and the chase ran the whole gate holding the
automod lock that `round start` refuses on: 754 lock-held minutes in a week, 471
of them the loop at zero turns.

What these pin:
  * the chase repeats while `main` keeps moving, bounded by `max_chases`, and
    a race just before the fast-forward goes back to the chase;
  * any pre-merge failure leaves the branch on the head `gate.json` names,
    even after the squash rewrote it;
  * every retryable failure is an external `land_failed` with a `blocker_kind`;
  * with `chase_outside_lock` the chase holds the landing queue and NOT the
    automod lock, HEAD is re-checked under the automod lock, and a move there
    is chased again outside it;
  * the one lock order (land-queue, automod, gate-tests, gate-canary) holds for
    a landing, a flush and an arch-review commit;
  * an arch-review commit waits for a round whose gate runs or passed unlanded.
"""
from __future__ import annotations

import json
import subprocess as _sp
from pathlib import Path

import pytest

from scripts.automod import promote as P, round as R, state as S, worktree as W

ROOT = Path(__file__).resolve().parent.parent


def _git(repo, *args):
    return _sp.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "rounds").mkdir(parents=True)
    monkeypatch.setattr(S, "STATE_DIR", state)
    monkeypatch.setattr(S, "BROKEN_DIR", state / "broken")
    monkeypatch.setattr(S, "ROUNDS_DIR", state / "rounds")
    for name, fn in (("CURRENT_PATH", "current.json"), ("LEDGER_PATH", "promotions.jsonl"),
                     ("LKG_PATH", "last_known_good.json"), ("HALTED_PATH", "promotions-halted"),
                     ("BROKEN_PATH", "BROKEN"), ("DENIED_PATH", "denied.json"),
                     ("PAUSE_PATH", "pause"), ("LOCK_PATH", "lock"),
                     ("PENDING_PATH", "pending_restart.json"),
                     ("FLUSH_MARKER_PATH", "flush.running"), ("RED_SET_PATH", "red_set.json"),
                     ("ROLLBACK_REQUEST_PATH", "rollback_request.json")):
        monkeypatch.setattr(S, name, state / fn)
    monkeypatch.setattr(S, "marker_pid_is_live", lambda pid, started_at=None: S.pid_alive(pid))
    return state


def _cfg(monkeypatch, **cfg):
    base = {"defer_restart": True, "chase_outside_lock": True, "max_chases": 3}
    base.update(cfg)
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: dict(base))
    monkeypatch.setattr(S, "guardian_batch_aware", lambda bin_dir=None: True)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """A live repo, a round on a branch, a stack that is a dict, and a chase
    that does what the gate's preflight does (a real rebase) without a gate."""
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(live))
    _git(live, "config", "user.email", "t@e.com")
    _git(live, "config", "user.name", "t")
    (live / "app" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(live, "add", "-A")
    _git(live, "commit", "-q", "-m", "base")
    w = {"live": live, "tmp": tmp_path, "chases": [], "on_chase": None, "calls": [],
         "restart": []}
    monkeypatch.setattr(P, "LIVE_ROOT", live)
    monkeypatch.setattr(R, "LIVE_ROOT", live)
    monkeypatch.setattr(P, "vault_commits_for", lambda rid: [])
    monkeypatch.setattr(P, "count_kg_rows", lambda: 1)
    monkeypatch.setattr(P, "count_vault_files", lambda: 1)
    monkeypatch.setattr(P, "announce", lambda *a, **k: None)
    monkeypatch.setattr(P, "_announce_promoted", lambda *a, **k: None)
    monkeypatch.setattr(P, "_start_regression_runner", lambda: "stubbed")
    monkeypatch.setattr(P, "restart_needed", lambda changed, **k: (True, "loaded"))
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (
        200, {"boot_id": "b", "commit": "", "turns": {"active": 0, "queued": 0,
                                                       "harness_runs": 0}}))
    monkeypatch.setattr(P, "wait_for_rounds", lambda *a, **k: (True, "none"))
    monkeypatch.setattr(P, "wait_for_settle", lambda **k: None)
    monkeypatch.setattr(P, "set_drain", lambda on, ttl=0: True)
    monkeypatch.setattr(P, "restart_process", lambda p: w["restart"].append(p) or (True, "ok"))
    monkeypatch.setattr(P, "stop_process", lambda p, wait=True: w["restart"].append(("stop", p))
                        or (True, "ok"))
    monkeypatch.setattr(P, "start_process", lambda p, wait=False: (True, "ok"))
    monkeypatch.setattr(S, "require_enabled", lambda *a, **k: None)
    monkeypatch.setattr(R, "maybe_flush", lambda **k: None)
    monkeypatch.setattr(W, "remove", lambda *a, **k: None)

    def regate(round_id, wt, live_, base, live_head):
        w["chases"].append(live_head)
        assert W.rebase_onto(Path(wt), live_head, upstream=base)[0]
        head = W.head(Path(wt))
        rep = {"ok": True, "head": head, "base": live_head,
               "changed_paths": W.changed_paths(Path(wt), live_head), "rungs": []}
        S.write_gate_report(round_id, rep)
        S.append_event({"event": "land_rebased", "round_id": round_id, "ok": True,
                        "head": head, "to_base": live_head})
        if w["on_chase"]:
            w["on_chase"](len(w["chases"]))
        return live_head, head, rep
    monkeypatch.setattr(P, "_regate_after_move", regate)
    return w


def _human_commit(w, name):
    (w["live"] / f"{name}.md").write_text(f"{name}\n", encoding="utf-8")
    _git(w["live"], "add", "-A")
    _git(w["live"], "commit", "-q", "-m", f"human {name}")
    return _git(w["live"], "rev-parse", "HEAD").stdout.strip()


def _round(w, rid, n_commits=1, monkeypatch=None):
    live = w["live"]
    base = _git(live, "rev-parse", "HEAD").stdout.strip()
    wt = w["tmp"] / f"wt_{rid}"
    _git(live, "worktree", "add", "-q", "-b", f"automod/{rid}", str(wt), base)
    for i in range(n_commits):
        (wt / "app" / "mod.py").write_text(f"X = {i}\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", f"round {rid} {i}\n\nCo-Authored-By: Lloyd <lloyd@local>")
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    report = {"ok": True, "head": head, "base": base, "changed_paths": ["app/mod.py"],
              "rungs": []}
    S.write_gate_report(rid, report)
    if monkeypatch is not None:
        monkeypatch.setattr(W, "worktree_path", lambda r: wt)
    return {"rid": rid, "wt": wt, "base": base, "head": head, "report": report}


def _rows(event):
    return [e for e in S.read_events(path=S.LEDGER_PATH, limit=1000) if e.get("event") == event]


def _gated_head(rid):
    return json.loads((S.ROUNDS_DIR / rid / "gate.json").read_text())["head"]


# ── finding 2: the chase repeats, a race goes back to it ───────────────────

def test_a_main_that_moves_during_the_squash_is_chased_again_not_failed(world, monkeypatch):
    """The 12-09/12-14/12-21 shape: a commit lands between the chase and the
    fast-forward. It used to fail the landing and throw the round away."""
    _cfg(monkeypatch)
    rd = _round(world, "SM_A", n_commits=2)
    _human_commit(world, "first")
    real_squash, moved = W.squash_onto, []

    def squash_then_race(*a, **k):
        out = real_squash(*a, **k)
        if not moved:
            moved.append(_human_commit(world, "race"))
        return out
    monkeypatch.setattr(W, "squash_onto", squash_then_race)
    out = P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])
    assert out["promoted"] is True
    assert len(world["chases"]) == 2 and world["chases"][-1] == moved[0]
    assert _git(world["live"], "rev-parse", "HEAD").stdout.strip() == out["commit"]
    assert _rows("land_failed") == []
    assert [e["commit"] for e in S.read_pending()] == [out["commit"]]


def test_a_main_that_keeps_moving_stops_at_max_chases_external_with_the_branch_gated(
        world, monkeypatch):
    _cfg(monkeypatch, max_chases=2)
    rd = _round(world, "SM_B", n_commits=2)
    _human_commit(world, "first")
    world["on_chase"] = lambda n: _human_commit(world, f"again{n}")
    with pytest.raises(P.PromoteError, match="kept moving"):
        P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])
    row = _rows("land_failed")[-1]
    assert row["external_blocker"] is True and row["blocker_kind"] == "ff_race"
    assert len(world["chases"]) == 2
    assert W.head(rd["wt"]) == _gated_head("SM_B"), "the branch is what gate.json names"
    assert S.read_pending() == []


def test_a_failure_after_the_squash_puts_the_branch_back_on_the_gated_head(world, monkeypatch):
    """Squash and reword run before the merge; a failure after them used to
    leave the branch on a sha no gate.json names, which the reaper reads as
    never judged."""
    _cfg(monkeypatch)
    rd = _round(world, "SM_C", n_commits=3)

    def refuse(*a, **k):
        assert W.head(rd["wt"]) != rd["head"], "the squash did rewrite the branch"
        P._land_failed("SM_C", "refused after the squash", external=True)
    monkeypatch.setattr(P, "settle_attribution", refuse)
    with pytest.raises(P.PromoteError):
        P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])
    assert W.head(rd["wt"]) == rd["head"] == _gated_head("SM_C")
    assert _git(rd["wt"], "status", "--porcelain").stdout.strip() == ""
    assert S.read_pending() == []


def test_an_eager_landings_pre_merge_failure_restores_the_branch_too(world, monkeypatch):
    _cfg(monkeypatch, defer_restart=False)
    rd = _round(world, "SM_E", n_commits=2)
    monkeypatch.setattr(P, "wait_idle", lambda *a, **k: (True, "idle"))
    monkeypatch.setattr(P, "settle_attribution",
                        lambda *a, **k: P._land_failed("SM_E", "no", external=True))
    monkeypatch.setattr(P, "release_pool_pause", lambda: None)
    with pytest.raises(P.PromoteError):
        P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])
    assert W.head(rd["wt"]) == rd["head"]
    assert not S.CURRENT_PATH.exists()


def test_a_drain_handshake_failure_is_an_external_landing_failure(world, monkeypatch):
    _cfg(monkeypatch, defer_restart=False)
    rd = _round(world, "SM_D")
    monkeypatch.setattr(P, "wait_idle", lambda *a, **k: (True, "idle"))
    monkeypatch.setattr(P, "release_pool_pause", lambda: None)
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (
        200, {"boot_id": "b", "turns": {"active": 1, "queued": 0, "harness_runs": 0}}))
    with pytest.raises(P.PromoteError, match="drain handshake"):
        P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])
    row = _rows("land_failed")[-1]
    assert row["external_blocker"] is True and row["blocker_kind"] == "drain_handshake"


@pytest.mark.parametrize("failed,kind", [
    ({"name": "tests", "detail": "self-modification lock held: gate-SM_X", "data": {}},
     "tests_lock_timeout"),
    ({"name": "tests", "detail": "x", "data": {"blocker_kind": "suite_infra"}}, "suite_infra"),
    ({"name": "preflight", "detail": "worktree has uncommitted changes — …", "data": {}},
     "dirty_worktree"),
    ({"name": "preflight", "detail": "conflicts", "data": {"conflicts": ["a.py"]}},
     "rebase_conflict"),
    ({"name": "tests", "detail": "2 new failures", "data": {}}, None),
])
def test_a_failed_chase_names_its_blocker_kind(failed, kind):
    assert P._chase_blocker(failed).get("blocker_kind") == kind


# ── finding 1: the chase outside the automod lock ──────────────────────────

def test_the_chase_holds_the_landing_queue_and_leaves_the_automod_lock_free(world, monkeypatch):
    _cfg(monkeypatch)
    _round(world, "SM_Q", monkeypatch=monkeypatch)
    _human_commit(world, "moved")
    seen = {}

    def during(n):
        try:
            S.Lock(owner="round-start").acquire().release()
            seen["automod_free"] = True
        except S.LockHeld:
            seen["automod_free"] = False
        try:
            S.Lock(S.land_queue_lock_path(), owner="probe").acquire().release()
            seen["queue_free"] = True
        except S.LockHeld:
            seen["queue_free"] = False
    world["on_chase"] = during
    out = R.land("SM_Q")
    assert out["promoted"] is True
    assert seen == {"automod_free": True, "queue_free": False}, (
        "a round may start while a landing retests; another landing may not chase")


def test_with_the_switch_off_the_chase_runs_under_the_automod_lock_as_before(world, monkeypatch):
    _cfg(monkeypatch, chase_outside_lock=False)
    _round(world, "SM_O", monkeypatch=monkeypatch)
    _human_commit(world, "moved")
    seen = {}

    def during(n):
        try:
            S.Lock(owner="round-start").acquire().release()
            seen["automod_free"] = True
        except S.LockHeld:
            seen["automod_free"] = False
    world["on_chase"] = during
    assert R.land("SM_O")["promoted"] is True
    assert seen == {"automod_free": False}


def test_a_head_that_moves_before_the_automod_lock_is_chased_again_outside_it(world,
                                                                              monkeypatch):
    """The HEAD re-check under the lock: `promote(chase=False)` raises
    `HeadMoved`, the landing releases the lock, chases outside it, and lands."""
    _cfg(monkeypatch)
    _round(world, "SM_H", monkeypatch=monkeypatch)
    _human_commit(world, "moved")
    real_lock, raced, calls = R._land_lock, [], []

    def lock_after_a_race(round_id, **k):
        calls.append(1)
        if len(calls) == 2:     # after the first chase, before the merge's lock
            raced.append(_human_commit(world, "raced"))
        return real_lock(round_id, **k)
    monkeypatch.setattr(R, "_land_lock", lock_after_a_race)
    under_lock_chases = []
    real_promote = P.promote

    def promote(*a, **k):
        assert k.get("chase") is False, "under the lock the promoter never chases"
        under_lock_chases.append(len(world["chases"]))
        return real_promote(*a, **k)
    monkeypatch.setattr(P, "promote", promote)
    out = R.land("SM_H")
    assert out["promoted"] is True
    assert world["chases"] == [world["chases"][0], raced[0]]
    assert len(_rows("land_head_moved")) == 1 and _rows("land_failed") == []
    assert _git(world["live"], "rev-parse", "HEAD").stdout.strip() == out["commit"]


def test_a_head_that_never_holds_still_is_an_external_ff_race_after_max_chases(world,
                                                                               monkeypatch):
    _cfg(monkeypatch, max_chases=2)
    rd = _round(world, "SM_X", monkeypatch=monkeypatch)
    real_lock = R._land_lock
    n = []

    def lock_after_a_race(round_id, **k):
        n.append(1)
        _human_commit(world, f"race{len(n)}")
        return real_lock(round_id, **k)
    monkeypatch.setattr(R, "_land_lock", lock_after_a_race)
    with pytest.raises(P.PromoteError, match="kept moving"):
        R.land("SM_X")
    row = _rows("land_failed")[-1]
    assert row["external_blocker"] is True and row["blocker_kind"] == "ff_race"
    assert W.head(rd["wt"]) == _gated_head("SM_X")
    assert len(world["chases"]) <= 2


# ── the one lock order ─────────────────────────────────────────────────────

_RANK = {"land-queue.lock": 0, "lock": 1, "gate-tests.lock": 2, "gate-canary.lock": 3}


def _record_locks(monkeypatch):
    held: list[str] = []
    violations: list[tuple] = []
    real_acquire, real_release = S.Lock.acquire, S.Lock.release

    def acquire(self):
        out = real_acquire(self)     # raises LockHeld for a non-blocking miss: never held
        name = Path(self.path).name
        if name in _RANK:
            worse = [h for h in held if _RANK[h] > _RANK[name]]
            if worse:
                violations.append((name, tuple(held)))
            held.append(name)
        return out

    def release(self):
        name = Path(self.path).name
        if self._fd is not None and name in held:
            held.remove(name)
        return real_release(self)
    monkeypatch.setattr(S.Lock, "acquire", acquire)
    monkeypatch.setattr(S.Lock, "release", release)
    return held, violations


def test_a_landing_and_its_chase_take_locks_only_in_the_one_order(world, monkeypatch):
    """land-queue → (chase: gate-tests → gate-canary, released) → automod.
    Taking an earlier lock while holding a later one is the only way to build a
    wait-for cycle; none is taken."""
    _cfg(monkeypatch)
    _round(world, "SM_L", monkeypatch=monkeypatch)
    _human_commit(world, "moved")
    held, violations = _record_locks(monkeypatch)
    order = []

    def gate_like(n):        # what the chase's gate does: tests, then canary
        t = S.Lock(S.STATE_DIR / "gate-tests.lock", owner="g").acquire()
        c = S.Lock(S.STATE_DIR / "gate-canary.lock", owner="g").acquire()
        order.append(tuple(held))
        c.release()
        t.release()
    world["on_chase"] = gate_like
    assert R.land("SM_L")["promoted"] is True
    assert violations == []
    assert order == [("land-queue.lock", "gate-tests.lock", "gate-canary.lock")]
    assert held == []


def test_a_flush_takes_the_landing_queue_before_the_automod_lock(world, monkeypatch):
    _cfg(monkeypatch)
    held, violations = _record_locks(monkeypatch)
    S.append_pending({"round_id": "SM_F", "commit": _git(world["live"], "rev-parse",
                                                          "HEAD").stdout.strip(),
                      "parent": "", "restart": False, "queued_ts": 1.0})
    seen = []
    monkeypatch.setattr(P, "_flush_locked", lambda *a, **k: seen.append(tuple(held)) or {})
    P.flush_pending("test", by="test")
    assert seen == [("land-queue.lock", "lock")] and violations == []


def test_a_flush_waits_for_a_landing_that_holds_the_queue(world, monkeypatch):
    _cfg(monkeypatch)
    monkeypatch.setattr(P, "FLUSH_LOCK_MAX_WAIT", 0.0)
    S.append_pending({"round_id": "SM_F", "commit": "a" * 40, "parent": "", "restart": False})
    with S.Lock(S.land_queue_lock_path(), owner="land-SM_Z"):
        with pytest.raises(P.FlushNotStarted, match="land-SM_Z"):
            P._flush("test", kill_turns=False, by="test", force_restart=False)
    assert "the landing queue stayed held" in _rows("flush_failed")[-1]["detail"]


def test_the_lock_order_is_written_where_every_holder_can_read_it():
    src = (ROOT / "scripts/automod/state.py").read_text(encoding="utf-8")
    assert "land-queue, then automod, then gate-tests, then\n# gate-canary" in src


def test_the_config_ships_the_queue_on_and_three_chases():
    cfg = S.landing_cfg(ROOT)
    assert cfg.get("chase_outside_lock") is True and cfg.get("max_chases") == 3


# ── finding 4 and the queue: an arch-review commit waits ───────────────────

@pytest.fixture()
def doc_repo(tmp_path):
    repo = tmp_path / "docs"
    (repo / "architecture").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "t")
    (repo / "architecture" / "x.md").write_text("old\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    blob = _git(repo, "rev-parse", "HEAD:architecture/x.md").stdout.strip()
    return repo, blob


def test_an_arch_review_commit_defers_while_a_landing_holds_the_queue(doc_repo):
    from workers.sources import arch_review as A
    repo, blob = doc_repo
    with S.Lock(S.land_queue_lock_path(), owner="land-SM_Z"):
        out, why = A.commit_reviewed(repo, "architecture/x.md", b"new\n", blob, "m")
    assert out == "deferred" and "land-SM_Z" in why
    out, sha = A.commit_reviewed(repo, "architecture/x.md", b"new\n", blob, "m")
    assert out == "committed" and sha


def test_an_arch_review_commit_defers_while_a_round_is_gated_and_unlanded(doc_repo, tmp_path,
                                                                          monkeypatch):
    from workers.sources import arch_review as A
    repo, blob = doc_repo
    work = tmp_path / "lloyd-work"
    wt = work / "SM_G" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    S.write_gate_report("SM_G", {"ok": True, "head": W.head(wt)})
    monkeypatch.setattr(W, "WORK_ROOT", work)
    assert S.round_gates_unlanded() == ["SM_G"]
    out, why = A.commit_reviewed(repo, "architecture/x.md", b"new\n", blob, "m")
    assert out == "deferred" and "SM_G" in why
    # A stored commit past the bound no longer waits for gates.
    pending = {"stored_ts": 1.0}
    assert A._deferred_too_long(pending) is True
    out, _ = A.commit_reviewed(repo, "architecture/x.md", b"new\n", blob, "m",
                               defer_for_gates=False)
    assert out == "committed"


def test_a_failed_or_moved_gate_does_not_hold_a_doc_commit(tmp_path, monkeypatch):
    work = tmp_path / "lloyd-work"
    (work / "SM_R" / "home" / "lloyd").mkdir(parents=True)
    S.write_gate_report("SM_R", {"ok": False, "head": "a" * 40})
    (work / "SM_M" / "home" / "lloyd").mkdir(parents=True)
    S.write_gate_report("SM_M", {"ok": True, "head": "b" * 40})   # worktree is not on it
    monkeypatch.setattr(W, "WORK_ROOT", work)
    assert S.round_gates_unlanded() == []
