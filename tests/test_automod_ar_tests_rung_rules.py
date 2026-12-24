"""Smaller `tests`-rung rules from the 2026-12-23 gate-tests review.

Finding 3  — a zero-history parallel-only node in a touched file is named the round's.
Finding 4  — a red-tree item is filed only on a second base sample.
Finding 9  — the delta-only partial run falls back to the full suite for a helper or
             a test file another test imports or names.
Finding 11 — the lineage baseline is a round that landed.
Finding 12 — the lock is released after the red path's last pytest.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts.automod import gate as G

NODE = "tests/test_x.py::test_red"
OTHER = "tests/test_y.py::test_red_too"


def _bare_gate(tmp_path, monkeypatch, **cfg):
    monkeypatch.setattr(G.S, "RED_SET_PATH", tmp_path / "red_set.json")
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: cfg.get(key, default))
    g = G.Gate("SM_T", tmp_path, "b" * 40, live_root=tmp_path)
    g.python = Path(sys.executable)
    monkeypatch.setattr(g, "_child_env", lambda root=None, *, isolate_home=False: {})
    return g


# ── finding 4 ──────────────────────────────────────────────────────────────

def test_a_first_sample_node_is_filed_only_when_a_second_base_sample_agrees(
        tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    g._files_red_tree = lambda: True
    asked: list = []

    def at_base(python, live, base, ids, scratch, env, **kw):
        asked.append((list(ids), kw.get("by_node")))
        return {NODE}, "probed 2 node(s) at base bbbbbbbb: 1 already failing"
    monkeypatch.setattr(G, "_failures_at_base", at_base)
    to_file, unconfirmed, note = g._confirm_for_filing([NODE, OTHER], known_red=set())
    assert asked == [([NODE, OTHER], True)]
    assert to_file == [NODE] and unconfirmed == [OTHER] and "second base sample" in note


def test_a_node_an_earlier_round_already_recorded_needs_no_second_sample(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    g._files_red_tree = lambda: True
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no probe for a known node")))
    assert g._confirm_for_filing([NODE], known_red={NODE}) == ([NODE], [], "")


def test_an_inconclusive_second_sample_files_nothing_new(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    g._files_red_tree = lambda: True
    monkeypatch.setattr(G, "_failures_at_base",
                        lambda *a, **k: (set(), "baseline probe timed out after 600s"))
    assert g._confirm_for_filing([NODE], set())[:2] == ([], [NODE])


def test_off_the_production_tree_or_switched_off_it_files_on_one_sample(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    g._files_red_tree = lambda: False
    assert g._confirm_for_filing([NODE], set()) == ([NODE], [], "")
    g = _bare_gate(tmp_path, monkeypatch, red_tree_second_sample=False)
    g._files_red_tree = lambda: True
    assert g._confirm_for_filing([NODE], set()) == ([NODE], [], "")


def test_an_own_rounds_red_set_entry_is_not_independent_evidence(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    G.S.write_red_set(g.base, [NODE], by=g.round_id, merge=False)
    assert G._fresh_red_set_nodes(g) == {NODE}
    assert G._fresh_red_set_nodes(g, exclude_own=True) == set()
    G.S.write_red_set(g.base, [NODE], by="SM_EARLIER", merge=False)
    assert G._fresh_red_set_nodes(g, exclude_own=True) == {NODE}


# ── finding 12 (with 4 on the same path) ───────────────────────────────────

def test_the_lock_is_released_before_the_red_tree_filing(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    released: list = []

    class _L:
        def release(self):
            released.append("lock")
    g._tests_lock = _L()
    g._touched_paths = lambda: set()
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (
        {NODE}, "probed 1 node(s) at base bbbbbbbb: 1 already failing"))
    g._confirm_for_filing = lambda nodes, known: (list(nodes), [], "")
    seen: list = []
    g._file_red_tree = lambda nodes: seen.append((list(nodes), list(released))) or 77
    g._tests_pass = lambda counts, only, extra: (True, "pass", dict(extra))
    ok, _d, data = g._tests_failed(f"FAILED {NODE} - x\n", {"failed": 1}, None,
                                   node_ids=[NODE])
    assert ok is True and seen == [([NODE], ["lock"])], "filed after the lock went"
    assert g._tests_lock is None


# ── finding 9 ──────────────────────────────────────────────────────────────

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _delta_gate(tmp_path, monkeypatch, files: dict[str, str], edit: dict[str, str]):
    repo = tmp_path / "wt"
    (repo / "tests").mkdir(parents=True)
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "config", "user.email", "t@e")
    _git(repo, "config", "user.name", "t")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c1")
    old = _git(repo, "rev-parse", "HEAD")
    for rel, text in edit.items():
        (repo / rel).write_text(text)
    _git(repo, "commit", "-qam", "c2")
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: default)
    g = G.Gate("SM_T", repo, "b" * 40, live_root=tmp_path)
    g._reuse_load = lambda: {"tests": {"base": g.base, "head": old,
                                       "ts": __import__("time").time()}}
    return g


def test_a_lone_test_file_still_gets_the_partial_run(tmp_path, monkeypatch):
    g = _delta_gate(tmp_path, monkeypatch,
                    {"tests/test_a.py": "def test_a(): pass\n",
                     "tests/test_b.py": "def test_b(): pass\n"},
                    {"tests/test_a.py": "def test_a(): assert 1\n"})
    assert g._tests_delta_only() == ["tests/test_a.py"]


def test_a_shared_helper_under_tests_forces_the_full_run(tmp_path, monkeypatch):
    g = _delta_gate(tmp_path, monkeypatch,
                    {"tests/dashboard_pins.py": "X = 1\n",
                     "tests/test_b.py": "from tests import dashboard_pins\n"},
                    {"tests/dashboard_pins.py": "X = 2\n"})
    assert g._tests_delta_only() is None


def test_a_test_file_another_test_imports_forces_the_full_run(tmp_path, monkeypatch):
    g = _delta_gate(tmp_path, monkeypatch,
                    {"tests/test_a.py": "def helper(): return 1\n",
                     "tests/test_b.py": "from tests.test_a import helper\n"},
                    {"tests/test_a.py": "def helper(): return 2\n"})
    assert g._tests_delta_only() is None


# ── finding 11 ─────────────────────────────────────────────────────────────

def _round(rounds, rid):
    d = rounds / rid
    d.mkdir(parents=True)
    data = {"predating_status": "losses", "predating_unexercised_nodes": [f"{rid}::n"],
            "predating_absent_files": []}
    (d / "gate.json").write_text(json.dumps(
        {"round_id": rid, "rungs": [{"name": "tests", "ok": True, "data": data}]}))


def test_the_lineage_baseline_skips_a_green_round_that_never_landed(tmp_path, monkeypatch):
    rounds = tmp_path / "rounds"
    _round(rounds, "SM_20261201_000000")          # older, landed
    _round(rounds, "SM_20261202_000000")          # newer, never landed
    ledger = tmp_path / "promotions.jsonl"
    ledger.write_text(json.dumps({"event": "promoted", "round_id": "SM_20261201_000000"})
                      + "\n" + json.dumps({"event": "gate", "round_id": "SM_20261202_000000",
                                           "note": "promoted"}) + "\n")
    monkeypatch.setattr(G.S, "ROUNDS_DIR", rounds)
    monkeypatch.setattr(G.S, "LEDGER_PATH", ledger)
    base = G._predating_baseline()
    assert base["round"] == "SM_20261201_000000"
    assert base["unexercised"] == {"SM_20261201_000000::n"}
    assert base["skipped_unlanded"] == 1


def test_promoted_ids_come_from_promoted_rows_only(tmp_path):
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join(json.dumps(r) for r in (
        {"event": "promoted", "round_id": "SM_A"},
        {"event": "land_failed", "round_id": "SM_B", "why": "promoted? no"},
        {"event": "promoted"})) + "\n{torn")
    assert G._promoted_round_ids(ledger) == {"SM_A"}
    assert G._promoted_round_ids(tmp_path / "absent") == set()


# ── finding 3 ──────────────────────────────────────────────────────────────

def test_a_zero_history_flinch_in_a_touched_file_is_named_the_rounds(tmp_path, monkeypatch):
    g = _bare_gate(tmp_path, monkeypatch)
    g._touched_paths = lambda: {"tests/test_x.py"}
    owned, mode = G._owned_flinches(g, [NODE, OTHER], {NODE: 0, OTHER: 0}, 20)
    assert (owned, mode) == ([NODE], "advisory")
    assert G._owned_flinches(g, [NODE], {NODE: 3}, 20)[0] == [], "a known flincher"
    assert G._owned_flinches(g, [NODE], {NODE: 0}, 3)[0] == [], "too little history"
    g2 = _bare_gate(tmp_path, monkeypatch, own_parallel_flinch="off")
    g2._touched_paths = lambda: {"tests/test_x.py"}
    assert G._owned_flinches(g2, [NODE], {NODE: 0}, 20)[0] == []


def test_advisory_ownership_passes_and_enforce_fails(tmp_path, monkeypatch):
    for mode, want_ok in (("advisory", True), ("enforce", False)):
        g = _bare_gate(tmp_path, monkeypatch, own_parallel_flinch=mode)
        g._touched_paths = lambda: {"tests/test_x.py"}
        g._predating_ruling = lambda counts, only: ("", "")
        monkeypatch.setattr(G, "_pytest_floors", lambda rid: (1, 1, None, None))
        monkeypatch.setattr(G, "_skip_ceiling", lambda rid: (40, None))
        monkeypatch.setattr(G, "_parallel_only_history",
                            lambda ids, rid: ({n: 0 for n in ids}, 20))
        counts = {"collected": 10, "passed": 10, "failed": 0, "errors": 0, "xfailed": 0,
                  "tests_skipped": 0, "workers": 8, "parallel_only_failures": [NODE]}
        ok, detail, data = g._tests_pass(counts, None, {})
        assert ok is want_ok, (mode, detail)
        assert data["parallel_only_owned"] == [NODE]
        if want_ok:
            assert "this round's own" in detail
        else:
            assert data["new_failures"] == [NODE]
