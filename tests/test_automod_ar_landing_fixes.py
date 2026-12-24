"""Landing correctness fixes from the 2026-12-23 landing review (findings 6, 7,
8, 9, 10, 11, 12) and the gate review's finding 8 complement.

  * 7  — undoing a land-train merge moves the tree only: nothing running had
         loaded the merged code, so no service is stopped or restarted;
  * 8  — the guardian pause lease is never shortened and only its writer
         clears it (12-21, twice: a 1800 s hand lease overwritten with 120 s);
  * 9  — a dirty worktree no longer stops the squash or the reword (#5339);
  * 10 — a stranded landing whose commit reached `main` gets its `promoted`
         row, once;
  * 11 — an inline rollback of a service-definition change re-applies the
         reverted definition;
  * 12 — a landing that touched only docs or tests is not regression-checked;
  * 6  — a natural-gap flush refuses a busy pool and caps its idle wait;
  * red set — the landing round's pre-existing failures become the red set of
    the commit it put on `main`.
"""
from __future__ import annotations

import subprocess as _sp
import time
from pathlib import Path

import pytest

from scripts.automod import promote as P, state as S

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
    monkeypatch.setattr(S, "_PAUSE_WRITTEN", {"text": None})
    return state


def _rows(event):
    return [e for e in S.read_events(path=S.LEDGER_PATH, limit=1000) if e.get("event") == event]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(live))
    _git(live, "config", "user.email", "t@e.com")
    _git(live, "config", "user.name", "t")
    (live / "app" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(live, "add", "-A")
    _git(live, "commit", "-q", "-m", "base")
    w = {"live": live, "tmp": tmp_path, "svc": [], "lifecycle": [], "frontend": (True, "ok")}
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {"defer_restart": True})
    monkeypatch.setattr(S, "guardian_batch_aware", lambda bin_dir=None: True)
    monkeypatch.setattr(P, "LIVE_ROOT", live)
    monkeypatch.setattr(P, "vault_commits_for", lambda rid: [])
    monkeypatch.setattr(P, "count_kg_rows", lambda: 1)
    monkeypatch.setattr(P, "count_vault_files", lambda: 1)
    monkeypatch.setattr(P, "announce", lambda *a, **k: None)
    monkeypatch.setattr(P, "_start_regression_runner", lambda: "stubbed")
    monkeypatch.setattr(P, "restart_needed", lambda changed, **k: (False, "nothing loaded"))
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (200, {"boot_id": "b", "commit": ""}))
    monkeypatch.setattr(P, "_frontend_alive", lambda *a, **k: w["frontend"])
    monkeypatch.setattr(P, "stop_process",
                        lambda p, wait=True: w["lifecycle"].append(("stop", p)) or (True, "ok"))
    monkeypatch.setattr(P, "restart_process",
                        lambda p: w["lifecycle"].append(("restart", p)) or (True, "ok"))
    monkeypatch.setattr(P, "start_process",
                        lambda p, wait=False: w["lifecycle"].append(("start", p)) or (True, "ok"))
    monkeypatch.setattr(P, "_wait_health", lambda url, budget: True)
    monkeypatch.setattr(P, "_apply_service_changes", lambda changed: w["svc"].append(list(changed))
                        or ["applied"])
    # The guardian's own route rule, from this tree (the fixture repo has none).
    real = P._guardian_rollback_module
    monkeypatch.setattr(P, "_guardian_rollback_module", lambda live_: real(ROOT))
    return w


def _round(w, rid, files, n_commits=1):
    live = w["live"]
    base = _git(live, "rev-parse", "HEAD").stdout.strip()
    wt = w["tmp"] / f"wt_{rid}"
    _git(live, "worktree", "add", "-q", "-b", f"automod/{rid}", str(wt), base)
    for i in range(n_commits):
        for rel in files:
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(f"# {rid} {i}\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", f"round {rid} {i}\n\nCo-Authored-By: Lloyd <lloyd@local>")
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    return {"rid": rid, "wt": wt, "base": base, "head": head,
            "report": {"ok": True, "head": head, "base": base, "changed_paths": list(files),
                       "rungs": []}}


def _land(rd):
    return P.promote(rd["rid"], rd["wt"], rd["base"], gate_report=rd["report"])


# ── 7: a train merge is undone in the tree only ────────────────────────────

def test_undoing_a_train_merge_moves_the_tree_and_touches_no_service(world):
    rd = _round(world, "SM_W", ["web/src/x.ts"])
    world["frontend"] = (False, "connection refused")
    with pytest.raises(P.PromoteError, match="frontend unreachable"):
        _land(rd)
    assert _git(world["live"], "rev-parse", "HEAD").stdout.strip() == rd["base"]
    assert world["lifecycle"] == [], "no stop, no restart: every turn in flight survives"
    ok = _rows("rollback_succeeded")[-1]
    assert ok["tree_only"] is True and ok["route"] == "reset"
    assert not S.PAUSE_PATH.exists(), "no lease taken for a stop that never happened"
    assert _rows("land_failed")[-1]["rolled_back"] is True


def test_an_eager_rollback_still_restarts_both_services(world):
    rd = _round(world, "SM_V", ["app/v.py"])
    _git(world["live"], "merge", "-q", "--ff-only", f"automod/{rd['rid']}")
    ev = P._rollback_inline(world["live"], rd["base"], [rd["head"]])
    assert ev["route"] == "reset"
    assert [x for x in world["lifecycle"] if x[0] == "stop"] == [("stop", "lloyd-backend"),
                                                               ("stop", "lloyd-mcp")]
    assert ("restart", "lloyd-mcp") in world["lifecycle"]


# ── 11: a reverted service definition is applied again ─────────────────────

def test_rolling_back_a_guardian_change_reapplies_the_reverted_definition(world):
    rd = _round(world, "SM_G", ["agent-services/guardian/x.py", "app/y.py"])
    _git(world["live"], "merge", "-q", "--ff-only", f"automod/{rd['rid']}")
    ev = P._rollback_inline(world["live"], rd["base"], [rd["head"]])
    assert world["svc"] == [["agent-services/guardian/x.py"]]
    assert ev["service_changes"] == ["applied"]


def test_rolling_back_plain_code_applies_no_service_change(world):
    rd = _round(world, "SM_P", ["app/z.py", "agent-services/bin/tool.sh"])
    _git(world["live"], "merge", "-q", "--ff-only", f"automod/{rd['rid']}")
    P._rollback_inline(world["live"], rd["base"], [rd["head"]])
    assert world["svc"] == []


# ── 9: a dirty worktree lands squashed ─────────────────────────────────────

def test_a_dirty_worktree_lands_squashed_and_its_dirt_stays_out(world):
    rd = _round(world, "SM_D", ["app/d.py"], n_commits=2)
    (rd["wt"] / "app" / "d.py").write_text("NOT GATED\n", encoding="utf-8")
    out = _land(rd)
    assert out["promoted"] is True and out.get("squashed_from") == rd["head"]
    assert _git(world["live"], "show", "HEAD:app/d.py").stdout == "# SM_D 1\n"
    assert _git(world["live"], "rev-list", "--count", f"{rd['base']}..HEAD").stdout.strip() == "1"


# ── 8: the pause lease has an owner ────────────────────────────────────────

def test_a_longer_lease_is_never_shortened_and_never_cleared_by_another(isolated):
    foreign = time.time() + 1800
    S.PAUSE_PATH.write_text(str(foreign), encoding="utf-8")     # a hand session's lease
    got = S.set_pause(P.RESTART_LEASE)
    assert abs(got - foreign) < 1 and float(S.PAUSE_PATH.read_text()) == foreign
    assert _rows("pause_set")[-1]["kept_longer_lease"] is True
    assert S.clear_pause() is False, "not this process's lease"
    assert float(S.PAUSE_PATH.read_text()) == foreign


def test_a_lease_this_process_wrote_is_cleared_and_a_later_foreign_one_is_not(isolated):
    S.set_pause(60)
    assert S.clear_pause() is True and not S.PAUSE_PATH.exists()
    S.set_pause(60)
    S.PAUSE_PATH.write_text(str(time.time() + 900), encoding="utf-8")   # overwritten by another
    assert S.clear_pause() is False and S.PAUSE_PATH.exists()


def test_a_shorter_or_expired_lease_is_extended_as_before(isolated):
    S.PAUSE_PATH.write_text(str(time.time() + 5), encoding="utf-8")
    got = S.set_pause(120)
    assert got > time.time() + 100 and _rows("pause_set")[-1]["refreshed"] is True
    assert S.clear_pause() is True


# ── 10: a stranded landing gets its promoted row, once ─────────────────────

def test_a_released_stranded_landing_backfills_one_promoted_row(world, monkeypatch):
    rd = _round(world, "SM_K", ["app/k.py"])
    _git(world["live"], "merge", "-q", "--ff-only", f"automod/{rd['rid']}")
    S.write_json(S.CURRENT_PATH, {"state": "landing", "round_id": "SM_K", "commit": rd["head"],
                                  "parent": rd["base"], "changed_paths": ["app/k.py"],
                                  "title": "k"})
    out = P.release_stranded_landing(by="test")
    assert out["requeued"] == [rd["head"]]
    row = _rows("promoted")[-1]
    assert row["commit"] == rd["head"] and row["backfilled"] is True
    assert row["round_id"] == "SM_K" and row["parent"] == rd["base"]
    # Idempotent: a second stranded record naming the same commit writes nothing.
    S.write_json(S.CURRENT_PATH, {"state": "landing", "round_id": "SM_K", "commit": rd["head"]})
    P.release_stranded_landing(by="test")
    assert len(_rows("promoted")) == 1


def test_a_stranded_flush_whose_merges_have_rows_backfills_nothing(world):
    rd = _round(world, "SM_J", ["app/j.py"])
    _git(world["live"], "merge", "-q", "--ff-only", f"automod/{rd['rid']}")
    S.append_event({"event": "promoted", "round_id": "SM_J", "commit": rd["head"]})
    S.write_json(S.CURRENT_PATH, {"state": "landing", "commit": rd["head"],
                                  "entries": [{"commit": rd["head"], "round_id": "SM_J"}]})
    P.release_stranded_landing(by="test")
    assert len(_rows("promoted")) == 1


# ── red set: the landing round's pre-existing failures carry to main ───────

def test_a_merge_carries_the_rounds_pre_existing_failures_as_the_new_heads_red_set(world):
    rd = _round(world, "SM_R", ["app/r.py"])
    rd["report"]["rungs"] = [{"name": "tests", "ok": True,
                              "data": {"pre_existing_failures": ["tests/test_a.py::test_x"]}}]
    out = _land(rd)
    entry = S.read_red_set(out["commit"])
    assert entry["nodes"] == ["tests/test_a.py::test_x"] and entry["by"] == "SM_R"


def test_a_merge_with_no_pre_existing_failures_writes_no_red_set(world):
    out = _land(_round(world, "SM_S", ["app/s.py"]))
    assert S.read_red_set(out["commit"]) is None


# ── 12: docs- and tests-only landings are not regression-checked ───────────

@pytest.mark.parametrize("paths,inert", [
    (["architecture/automod.md"], True),
    (["tests/test_x.py", "README.md"], True),
    (["eval/corpus.jsonl"], False),
    (["app/x.py", "tests/test_x.py"], False),
    ([], False),
])
def test_what_cannot_move_the_measurement(paths, inert):
    from workers.sources import automod_regression as AR
    assert AR.regression_not_applicable(paths) is inert


def test_the_runner_records_not_applicable_and_runs_no_check(monkeypatch):
    from workers.sources import automod_regression as AR
    now = time.time()
    S.append_event({"event": "promoted", "commit": "a" * 40, "parent": "p" * 40,
                    "round_id": "SM_1", "changed_paths": ["architecture/x.md"]})
    S.append_event({"event": "promoted", "commit": "b" * 40, "parent": "a" * 40,
                    "round_id": "SM_2", "changed_paths": ["app/x.py"]})
    checked = []
    monkeypatch.setattr(AR, "check_promotion",
                        lambda subject, stage: checked.append(subject["commit"])
                        or S.append_event({"event": "regression_check", "commit": subject["commit"],
                                           "regressed": False}) or {"status": "ok"})
    monkeypatch.setattr(AR, "_arm_watchdog", lambda c: None)
    monkeypatch.setattr(AR, "_disarm_watchdog", lambda: None)
    monkeypatch.setattr(AR, "sweep_stale_scratch", lambda: [])
    monkeypatch.setattr(AR, "refresh_stale_floor", lambda: None)
    done = AR.run_pending()
    assert checked == ["b" * 40]
    assert [d["status"] for d in done] == ["not_applicable", "ok"]
    na = _rows("regression_not_applicable")
    assert [r["commit"] for r in na] == ["a" * 40]
    assert AR.pending_promotions(now=now + 1) == [], "both answered"


# ── 6: a natural gap is a gap only with the pool empty ─────────────────────

def test_a_gap_flush_refuses_a_busy_pool_without_pausing_it(world, monkeypatch):
    S.append_pending({"round_id": "SM_F", "commit": "c" * 40, "restart": True,
                      "merged_ts": time.time()})
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {"defer_restart": True,
                                                             "gap_flush_idle_max_s": 300})
    monkeypatch.setattr(P, "pool_in_flight", lambda: [{"source": "scheduled-task"}])
    paused = []
    monkeypatch.setattr(P, "set_pool_paused", lambda p: paused.append(p) or True)
    with pytest.raises(P.FlushNotStarted, match="worker pool is busy: scheduled-task"):
        P._flush(P.GAP_FLUSH_REASON, kill_turns=False, by="test", force_restart=False, gap=True)
    assert paused == [] and _rows("flush_gap_declined")
    assert P.flush_due(0) == (False, P.flush_due(0)[1]) and "natural gap" not in P.flush_due(0)[1]
    # Past the quiet period the gap trigger is back.
    assert P.flush_due(0, now=time.time() + P.GAP_FLUSH_RETRY_S + 1) == (True, P.GAP_FLUSH_REASON)


def test_the_gap_rule_off_is_the_gap_flush_as_before(world, monkeypatch):
    S.append_pending({"round_id": "SM_F", "commit": "c" * 40, "restart": True,
                      "merged_ts": time.time()})
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {"defer_restart": True,
                                                             "gap_flush_idle_max_s": 0})
    S.write_json(P._gap_declined_path(), {"ts": time.time()})
    assert P.flush_due(0) == (True, P.GAP_FLUSH_REASON)


def test_a_gap_flush_caps_its_whole_idle_wait(world, monkeypatch):
    seen = {}

    def wait_idle(*a, **k):
        seen.update(k)
        return False, "backend never went idle"
    monkeypatch.setattr(P, "wait_idle", wait_idle)
    monkeypatch.setattr(P, "pool_in_flight", lambda: [])
    monkeypatch.setattr(S, "landing_cfg", lambda repo=None: {"defer_restart": True,
                                                             "gap_flush_idle_max_s": 120})
    monkeypatch.setattr(P, "wait_for_rounds", lambda *a, **k: (True, "none"))
    monkeypatch.setattr(P, "release_pool_pause", lambda: None)
    monkeypatch.setattr(P, "set_drain", lambda on, ttl=0: True)
    head = _git(world["live"], "rev-parse", "HEAD").stdout.strip()
    S.append_pending({"round_id": "SM_F", "commit": head, "parent": "", "restart": True,
                      "title": "f", "merged_ts": time.time()})
    with pytest.raises(P.FlushNotStarted):
        P._flush(P.GAP_FLUSH_REASON, kill_turns=False, by="test", force_restart=False, gap=True)
    assert seen == {"hard_cap": 120.0}
    assert _rows("flush_gap_declined") and _rows("flush_failed")


def test_wait_idle_hard_cap_bounds_a_wait_on_a_pool_job(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(P.time, "time", lambda: clock["t"])
    monkeypatch.setattr(P.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(P, "pool_paused", lambda: True)
    monkeypatch.setattr(P, "refresh_pool_pause", lambda *a, **k: None)
    monkeypatch.setattr(P, "release_pool_pause", lambda: None)
    monkeypatch.setattr(P, "set_drain", lambda on, ttl=0: True)
    monkeypatch.setattr(P, "pool_in_flight", lambda: [{"source": "scheduled-task"}])
    monkeypatch.setattr(P, "_get", lambda url, timeout=5.0: (
        200, {"turns": {"active": 0, "queued": 0, "harness_runs": 1}}))
    ok, why = P.wait_idle(hard_cap=60.0)
    assert ok is False and clock["t"] - 1000.0 <= 62.0
