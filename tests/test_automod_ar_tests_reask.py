"""The `tests` rung's serial re-ask: red set first, by node id, one wall budget.

Gate-tests review findings 1 and 10 (2026-12-23). The re-ask re-ran every failing
FILE whole and only afterwards consulted the red set: rung p50 1,063 s with no
doc-claims file re-run against 2,224 s with both. And any non-zero exit took the
re-ask, so a session that died early after one FAILED line could be laundered to
green by re-asking only that line.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.automod import gate as G

FLAKE = "tests/test_a.py::test_flaky_under_load"
RED = "tests/test_b.py::test_really_red"
KNOWN = "tests/test_c.py::test_red_at_base"
FULL = "1 failed, 30000 passed, 10 skipped in 900s\n"


def _gate(tmp_path, monkeypatch, *, red_set=(), median=None):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(G.S, "RED_SET_PATH", tmp_path / "red_set.json")
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None:
                        8 if key == "test_workers" else default)
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: [])
    monkeypatch.setattr(G, "_fresh_red_set_nodes", lambda gate, **k: set(red_set))
    monkeypatch.setattr(G, "_pytest_base_median", lambda field, exclude=None: median)
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    for f in ("test_a.py", "test_b.py", "test_c.py"):
        (wt / "tests" / f).write_text("")
    g = G.Gate("SM_T", wt, "b" * 40, live_root=tmp_path)
    g.python = Path(sys.executable)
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
        rc, out = item
        return subprocess.CompletedProcess(cmd, rc, out, "")
    monkeypatch.setattr(G, "_run", run)
    return g, calls, script


def _targets(call):
    return [a for a in call if a.startswith("tests/")]


def test_the_re_ask_is_by_node_and_one_invocation_per_file(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    sib = "tests/test_a.py::test_other_flake"
    script += [(1, f"FAILED {FLAKE} - x\nFAILED {sib} - x\nFAILED {RED} - y\n"
                   "3 failed, 30000 passed in 900s\n"),
               (0, "2 passed in 1s\n"),
               (1, f"FAILED {RED} - y\n1 failed in 1s\n")]
    r, _text, counts = g._run_suite(None)
    assert _targets(calls[1]) == [FLAKE, sib], "both nodes of one file, by id, one call"
    assert _targets(calls[2]) == [RED]
    assert r.returncode == 1 and counts["reask_red_nodes"] == [RED]
    assert counts["parallel_only_failures"] == [FLAKE, sib]
    assert counts["serial_rerun"] == "by node"


def test_a_red_set_node_is_not_re_asked_and_stays_red_for_attribution(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch, red_set={KNOWN})
    script += [(1, f"FAILED {KNOWN} - z\nFAILED {FLAKE} - x\n2 failed, 30000 passed\n"),
               (0, "1 passed in 1s\n")]
    r, text, counts = g._run_suite(None)
    assert len(calls) == 2 and _targets(calls[1]) == [FLAKE], "the known node was asked"
    assert r.returncode == 1 and counts["reask_red_nodes"] == [KNOWN]
    assert counts["red_set_preexisting"] == [KNOWN]
    assert f"FAILED {KNOWN}" in text, "its parallel body rides for the excerpt store"


def test_a_collection_error_is_re_asked_as_its_whole_file(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    script += [(1, "ERROR tests/test_b.py - ImportError\n1 error, 30000 passed\n"),
               (1, "ERROR tests/test_b.py - ImportError\n1 error in 0.1s\n")]
    g._run_suite(None)
    assert _targets(calls[1]) == ["tests/test_b.py"]


def test_an_unresolvable_node_id_falls_back_to_the_whole_file(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    script += [(1, f"FAILED {RED} - y\n{FULL}"),
               (4, f"ERROR: not found: {RED}\nno tests ran in 0.01s\n"),
               (0, "12 passed in 2s\n")]
    r, _t, counts = g._run_suite(None)
    assert _targets(calls[1]) == [RED] and _targets(calls[2]) == ["tests/test_b.py"]
    assert r.returncode == 0 and counts["serial_retry_whole_file"] == ["tests/test_b.py"]


def test_only_exit_one_takes_the_re_ask(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    script.append((2, f"FAILED {FLAKE} - x\n!!! Interrupted: session ended !!!\n"
                      "1 failed, 900 passed in 30s\n"))
    r, _t, counts = g._run_suite(None)
    assert len(calls) == 1, "an interrupted session is not re-asked into green"
    assert r.returncode == 2 and counts["reask_red_nodes"] == [FLAKE]
    assert counts["serial_rerun"] == "skipped: pytest exit 2"


def test_a_short_session_is_not_laundered_to_green(tmp_path, monkeypatch):
    g, _calls, script = _gate(tmp_path, monkeypatch, median=30000)
    script += [(1, f"FAILED {FLAKE} - x\n1 failed, 2000 passed in 60s\n"),
               (0, "1 passed in 1s\n")]
    ok, detail, data = g.rung_tests()
    assert ok is False and data["external_blocker"] is True
    assert data["blocker_kind"] == "suite_infra" and data["early_end"] is True
    assert detail.startswith(G.EARLY_END_REFUSED)


def test_a_full_length_session_still_clears_a_load_flake(tmp_path, monkeypatch):
    g, _calls, script = _gate(tmp_path, monkeypatch, median=30000)
    script += [(1, f"FAILED {FLAKE} - x\n{FULL}"), (0, "1 passed in 1s\n")]
    r, _t, counts = g._run_suite(None)
    assert r.returncode == 0 and counts["parallel_only_failures"] == [FLAKE]


def test_a_re_ask_that_runs_out_of_budget_keeps_its_nodes_red(tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G, "_reask_budget", lambda: 0.0)
    script.append((1, f"FAILED {FLAKE} - x\n{FULL}"))
    r, _t, counts = g._run_suite(None)
    assert len(calls) == 1, "no call is started with the budget spent"
    assert r.returncode == 1 and counts["reask_red_nodes"] == [FLAKE]
    assert counts["serial_retry_timed_out"] == ["tests/test_a.py"]


def test_a_timed_out_re_ask_call_keeps_its_file_red_and_the_rest_are_asked(
        tmp_path, monkeypatch):
    g, calls, script = _gate(tmp_path, monkeypatch)
    script += [(1, f"FAILED {FLAKE} - x\nFAILED {RED} - y\n2 failed, 30000 passed\n"),
               subprocess.TimeoutExpired(["pytest"], 10),
               (0, "1 passed in 1s\n")]
    r, _t, counts = g._run_suite(None)
    assert _targets(calls[2]) == [RED]
    assert counts["reask_red_nodes"] == [FLAKE]
    assert counts["serial_retry_timed_out"] == ["tests/test_a.py"]


def test_the_reconfirm_is_skipped_when_the_shared_budget_is_spent(tmp_path, monkeypatch):
    g, _calls, _script = _gate(tmp_path, monkeypatch)
    g._reask_deadline = 0.0                            # long spent
    asked: list = []
    monkeypatch.setattr(G, "_reconfirm_candidate_failures",
                        lambda *a, **k: asked.append(1) or ([], "x"))
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (set(), "probed 1 node(s) at base"))
    g._touched_paths = lambda: set()
    ok, _detail, data = g._tests_failed(f"FAILED {RED} - y\n", {"failed": 1, "errors": 0,
                                                               "passed": 0, "collected": 1},
                                        None, node_ids=[RED])
    assert not asked and data["reconfirm_skipped"] is True
    assert ok is False and data["new_failures"] == [RED], "fail closed, as with repeats off"
