"""The `tests` rung's fast tier: a tripwire run before the full suite and its queue.

Gate-tests review finding 7 and autocode finding 4 (2026-12-23): a red result took
the whole 22-52 minute suite plus up to 40 minutes of queue. Replayed against the
week's shadow rows, the direct selection plus two always-run rails caught a blamed
node in 35 of 47 red rungs at <= 160 files. The full suite stays the verdict: only a
CONCLUSIVE new failure in the tier fails the rung; everything else proceeds.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.automod import affected_tests as AT
from scripts.automod import gate as G

RED = "tests/test_mod.py::test_broken_by_the_diff"


def _tier_gate(tmp_path, monkeypatch, *, cfg=None, changed=("app/mod.py",)):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(G.S, "RED_SET_PATH", tmp_path / "red_set.json")
    tier_cfg = {"enabled": True, "workers": 4, "max_files": 160, "timeout_s": 900,
                "rails": ["tests/test_rail.py"], **(cfg or {})}
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None:
                        tier_cfg if key == "fast_tier" else
                        (8 if key == "test_workers" else default))
    monkeypatch.setattr(G, "_fresh_red_set_nodes", lambda gate, **k: set())
    monkeypatch.setattr(G.S, "landing_lock", lambda *a: None)
    wt = tmp_path / "wt"
    (wt / "app").mkdir(parents=True)
    (wt / "tests").mkdir()
    (wt / "app" / "mod.py").write_text("X = 1\n")
    (wt / "tests" / "test_mod.py").write_text("from app import mod\n")
    (wt / "tests" / "test_rail.py").write_text("\n")
    (wt / "tests" / "test_other.py").write_text("\n")
    g = G.Gate("SM_T", wt, "b" * 40, live_root=tmp_path)
    g.python = Path(sys.executable)
    g.report.changed_paths = list(changed)
    g._tests_delta_only = lambda: None
    monkeypatch.setattr(g, "_child_env", lambda root=None, *, isolate_home=False: {})
    calls: list[list[str]] = []
    script: list = []

    def run(cmd, cwd=None, env=None, timeout=900.0):
        if cmd[1:3] == ["-c", "import xdist"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        calls.append([str(c) for c in cmd])
        item = script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return subprocess.CompletedProcess(cmd, item[0], item[1], "")
    monkeypatch.setattr(G, "_run", run)
    return g, calls, script


def test_the_tier_runs_the_direct_selection_plus_the_rails_in_parallel(tmp_path, monkeypatch):
    g, calls, script = _tier_gate(tmp_path, monkeypatch)
    script.append((0, "5 passed in 2s\n"))
    tier = G._fast_tier(g)
    assert tier["outcome"] == "green" and tier["files"] == 2 and tier["rails"] == 1
    assert [a for a in calls[0] if a.startswith("tests/")] == ["tests/test_mod.py",
                                                               "tests/test_rail.py"]
    assert calls[0][calls[0].index("-n") + 1] == "2", "workers never exceed the file count"
    assert "verdict" not in tier


def test_a_conclusive_new_failure_fails_fast(tmp_path, monkeypatch):
    g, calls, script = _tier_gate(tmp_path, monkeypatch)
    script += [(1, f"FAILED {RED} - assert 1 == 2\n1 failed, 4 passed in 3s\n"),
               (1, f"FAILED {RED} - assert 1 == 2\n1 failed in 1s\n")]
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (
        set(), "probed 1 node(s) at base bbbbbbbb: 0 already failing"))
    monkeypatch.setattr(G, "_reconfirm_candidate_failures",
                        lambda *a, **k: ([], "0 of 1 passed a repeat run; 1 failed all 3"))
    tier = G._fast_tier(g)
    ok, detail, data = tier["verdict"]
    assert ok is False and data["new_failures"] == [RED]
    assert data["fast_tier_verdict"] is True and tier["outcome"] == "failed fast"
    assert detail.startswith("fast tier (2 affected test file(s)")
    assert [a for a in calls[1] if a.startswith("tests/")] == [RED], "re-asked by node"


def test_a_fail_fast_never_takes_the_lock_or_runs_the_suite(tmp_path, monkeypatch):
    g, _calls, _script = _tier_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G.S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    monkeypatch.setattr(G, "_fast_tier", lambda gate: {
        "ran": True, "outcome": "failed fast",
        "verdict": (False, "fast tier: red", {"new_failures": [RED]})})
    suite: list = []
    ok, _d, data = g._serialized("tests", lambda: suite.append(1))()
    assert ok is False and not suite and data["lock_wait_s"] == 0.0
    assert data["fast_tier"]["outcome"] == "failed fast" and "verdict" not in data["fast_tier"]


def test_a_failure_that_reproduces_at_base_proceeds_to_the_full_suite(tmp_path, monkeypatch):
    g, _calls, script = _tier_gate(tmp_path, monkeypatch)
    script += [(1, f"FAILED {RED} - x\n1 failed, 4 passed in 2s\n"), (1, f"FAILED {RED} - x\n1 failed in 1s\n")]
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (
        {RED}, "probed 1 node(s) at base bbbbbbbb: 1 already failing"))
    filed: list = []
    monkeypatch.setattr(g, "_file_red_tree", lambda nodes: filed.append(nodes))
    tier = G._fast_tier(g)
    assert "verdict" not in tier and tier["outcome"] == "pre-existing or flaky only"
    assert not filed, "the tier never files a red-tree item; the full run decides that"


def test_a_load_flinch_or_an_unattributable_failure_proceeds(tmp_path, monkeypatch):
    g, _calls, script = _tier_gate(tmp_path, monkeypatch)
    script += [(1, f"FAILED {RED} - x\n1 failed in 2s\n"), (0, "1 passed in 1s\n")]
    assert G._fast_tier(g)["outcome"] == "flinched under load, passed serially"
    g, _calls, script = _tier_gate(tmp_path / "b", monkeypatch)
    script += [(1, f"FAILED {RED} - x\n1 failed in 2s\n"), (1, f"FAILED {RED} - x\n1 failed in 1s\n")]
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (set(), "baseline probe timed out after 600s"))
    tier = G._fast_tier(g)
    assert "verdict" not in tier and tier["outcome"] == "not conclusive"


def test_a_tier_timeout_proceeds(tmp_path, monkeypatch):
    g, _calls, script = _tier_gate(tmp_path, monkeypatch)
    script.append(subprocess.TimeoutExpired(["pytest"], 900))
    assert G._fast_tier(g)["outcome"] == "timeout"


def test_the_tier_is_skipped_when_it_cannot_save_time(tmp_path, monkeypatch):
    g, calls, _s = _tier_gate(tmp_path, monkeypatch, cfg={"enabled": False})
    assert G._fast_tier(g) == {"ran": False, "skipped": "off"}
    g, calls, _s = _tier_gate(tmp_path / "f", monkeypatch, changed=("config.yaml",))
    assert G._fast_tier(g)["skipped"].startswith("forced full run")
    g, calls, _s = _tier_gate(tmp_path / "m", monkeypatch, cfg={"max_files": 1})
    assert "max_files" in G._fast_tier(g)["skipped"]
    g, calls, _s = _tier_gate(tmp_path / "d", monkeypatch)
    g._tests_delta_only = lambda: ["tests/test_mod.py"]
    assert G._fast_tier(g)["skipped"] == "delta-only partial run"
    g, calls, _s = _tier_gate(tmp_path / "n", monkeypatch, changed=())
    assert G._fast_tier(g)["skipped"] == "no changed paths recorded"
    g, calls, _s = _tier_gate(tmp_path / "l", monkeypatch)
    monkeypatch.setattr(G.S, "landing_lock", lambda *a: {"owner": "land-SM_T", "pid": 1})
    assert G._fast_tier(g)["skipped"] == "landing re-gate"
    assert calls == []


def test_the_shipped_config_names_the_cheap_rail_and_not_the_six_minute_one():
    rails = G.FAST_TIER_DEFAULTS["rails"]
    assert "tests/test_skill_lint_size.py" in rails
    assert "tests/test_architecture_coverage_doc_claims.py" not in rails
    import yaml
    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    shipped = cfg["automod"]["gate"]["fast_tier"]
    assert shipped["enabled"] is True and set(rails) <= set(shipped["rails"])


def test_the_shadow_counts_the_rails_under_accounting_2(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "mod.py").write_text("X = 1\n")
    (tmp_path / "tests" / "test_mod.py").write_text("from app import mod\n")
    (tmp_path / "tests" / "test_rail.py").write_text("\n")
    data = {"failed_node_ids": ["tests/test_rail.py::test_reads_the_diff"]}
    row = AT.shadow(tmp_path, ["app/mod.py"], data, ["tests/test_rail.py"])
    assert row["accounting"] == AT.ACCOUNTING == 2 and row["rails"] == 1
    assert row["missed_direct"] == ["tests/test_rail.py::test_reads_the_diff"]
    assert row["missed_tier"] == [], "the rail covers it, so the tier did not miss it"
    rep = AT.report([{"event": AT.EVENT, **row, "round_id": "SM_NEW"},
                     {"event": AT.EVENT, "round_id": "SM_OLD", "missed_direct": ["x::y"],
                      "missed_tier": ["x::y"]}])
    assert rep["tier"]["rungs"] == 1 and rep["tier"]["misses"] == []
