"""Seeded regression tests for filing recurring parallel-only test nodes.

Each test drives the real full tests rung: a parallel failure is re-asked
serially and passes, then the green pass tail files or updates tracked owners.
The rounds ledger and backlog are temporary; Alan's real board is never written.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.automod import backlog as B
from scripts.automod import gate as G
from scripts.automod import state as S

RECURRING = "tests/test_recurring.py::test_flinches_twice"
SINGLE = "tests/test_single.py::test_flinches_once"


def _gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: list):
    """A Gate whose parallel and serial pytest invocations are scripted."""
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    gate = G.Gate("SM_CURRENT", wt, "b" * 40, live_root=tmp_path)
    gate._test_script = script
    gate.python = Path(sys.executable)
    monkeypatch.setattr(S, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default: 8 if key == "test_workers" else default)
    monkeypatch.setattr(gate, "_child_env", lambda root=None, *, isolate_home=False: {})
    monkeypatch.setattr(G, "_run", lambda cmd, **kwargs: _scripted_run(cmd, script))
    monkeypatch.setattr(G, "_pytest_floors", lambda round_id: (1, 1, 1, 1))
    monkeypatch.setattr(G, "_skip_ceiling", lambda round_id: (100, 0))
    monkeypatch.setattr(G, "_skip_ceiling_note", lambda ceiling, base: "skip ceiling")
    monkeypatch.setattr(G, "_pytest_floor_note", lambda *args: "pytest floors")
    monkeypatch.setattr(B, "BACKLOG_DIR", tmp_path / "backlog")
    # The production guard is pinned separately; this fixture uses a temp board.
    monkeypatch.setattr(gate, "_files_red_tree", lambda: True)
    return gate


def _scripted_run(cmd, script: list) -> subprocess.CompletedProcess:
    if cmd[1:3] == ["-c", "import xdist"]:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    rc, out = script.pop(0)
    return subprocess.CompletedProcess(cmd, rc, out, "")


def _seed_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node: str,
                  occurrences: int) -> None:
    """Seed twenty full tests rungs, with node in exactly occurrences of them."""
    rounds = tmp_path / "rounds"
    monkeypatch.setattr(S, "ROUNDS_DIR", rounds)
    for index in range(20):
        directory = rounds / f"SM_{index:02d}"
        directory.mkdir(parents=True)
        flinched = [node] if index >= 20 - occurrences else []
        report = {"rungs": [{"name": "tests", "ok": True,
                             "data": {"parallel_only_failures": flinched}}]}
        (directory / "gate.json").write_text(json.dumps(report), encoding="utf-8")


def _script_gate(gate: G.Gate, node: str, runs: int = 1) -> None:
    """Install parallel failure + serial pass scripts for later rung_tests calls."""
    # _run was closed over the script list by _gate; recover it through a marker.
    script = getattr(gate, "_test_script", None)
    if script is None:
        raise AssertionError("gate fixture did not retain its script")
    for _ in range(runs):
        script.extend([
            (1, f"FAILED {node} - x\n1 failed, 99 passed, 0 skipped in 1s\n"),
            (0, "100 passed in 1s\n"),
        ])


def _rung(gate: G.Gate, node: str) -> dict:
    ok, _detail, data = gate.rung_tests()
    assert ok is True
    assert data["parallel_only_failures"] == [node]
    return data


def _open_items(tmp_path: Path):
    return B.all_items(boards=("lloyd",), backlog_dir=tmp_path / "backlog")


def test_recurring_parallel_only_node_gets_one_item_after_serial_pass(
        tmp_path, monkeypatch):
    """Two occurrences in 20 full runs file at threshold two after serial re-ask."""
    script: list = []
    gate = _gate(tmp_path, monkeypatch, script)
    _script_gate(gate, RECURRING)
    _seed_history(tmp_path, monkeypatch, RECURRING, occurrences=2)

    data = _rung(gate, RECURRING)

    items = _open_items(tmp_path)
    assert len(items) == 1
    assert items[0].status in B.OPEN_STATUSES
    assert data["parallel_only_history"][RECURRING] == 2
    assert data["parallel_only_filed"] == [items[0].id]


def test_recurring_parallel_only_node_updates_without_duplicate(
        tmp_path, monkeypatch):
    """A later qualifying run updates that node's item instead of filing twice."""
    script: list = []
    gate = _gate(tmp_path, monkeypatch, script)
    _script_gate(gate, RECURRING, runs=2)
    _seed_history(tmp_path, monkeypatch, RECURRING, occurrences=2)
    existing = B.new_item(
        f"Recurring parallel-only failure: {RECURRING}",
        "Existing tracked owner for the recurring node.", status="up_next",
        tags=("parallel-only",), board="lloyd",
        backlog_dir=tmp_path / "backlog")
    B.update_frontmatter(existing.path, {"parallel_only_node": RECURRING})

    first = _rung(gate, RECURRING)
    gate.round_id = "SM_LATER"
    second = _rung(gate, RECURRING)

    items = _open_items(tmp_path)
    assert len(items) == 1
    assert items[0].id == existing.id
    fm, _body = B._split_frontmatter(items[0].path.read_text(encoding="utf-8"))
    assert fm["parallel_only_node"] == RECURRING
    assert fm["parallel_only_last_round"] == "SM_LATER"
    assert first["parallel_only_filed"] == [existing.id]
    assert second["parallel_only_filed"] == [existing.id]


def test_single_flinch_stays_history_without_tracked_item(
        tmp_path, monkeypatch):
    """One occurrence in 20 is visible in history but is below threshold two."""
    script: list = []
    gate = _gate(tmp_path, monkeypatch, script)
    _script_gate(gate, SINGLE)
    _seed_history(tmp_path, monkeypatch, SINGLE, occurrences=1)

    data = _rung(gate, SINGLE)

    assert _open_items(tmp_path) == []
    assert data["parallel_only_history"] == {SINGLE: 1}
    assert data["parallel_only_history_runs"] == 20
    assert data["parallel_only_filed"] == []
