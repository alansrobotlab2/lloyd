"""A round's gate ladder must come from that round's worktree (#4729).

`gate_detached` preserves `cwd=LIVE_ROOT` and the live interpreter because a
worktree has no `.venvs`. With `python -m scripts.automod.round gate`, that cwd
also made the module-level live `gate as G` binding select the live ladder.
The in-process `run_gate`/`_run_gate` route had the same binding. These tests
exercise the actual loader and runner, not a copy of its implementation.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import yaml

from scripts.automod import round as R
from scripts.automod import state as S


def _candidate(worktree: Path, body: str) -> Path:
    path = worktree / "scripts" / "automod" / "gate.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _arm_runner(monkeypatch, tmp_path: Path, candidate_body: str):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    candidate = _candidate(worktree, candidate_body)
    rounds = tmp_path / "rounds" / "SM_provenance"
    rounds.mkdir(parents=True)
    (rounds / "run_spec.yaml").write_text(yaml.safe_dump({
        "code": {"base_commit": "b" * 40},
        "item": {"id": 4729},
    }), encoding="utf-8")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "gate_in_progress", lambda rid: None)
    monkeypatch.setattr(S, "write_gate_marker", lambda *args, **kwargs: None)
    monkeypatch.setattr(S, "clear_gate_marker", lambda rid: None)
    monkeypatch.setattr(R.W, "worktree_path", lambda rid: worktree)
    monkeypatch.setattr(R.W, "head", lambda path: "h" * 40)
    return worktree, candidate


def test_run_gate_constructs_the_sentinel_from_the_worktree_gate(monkeypatch, tmp_path):
    """A class that exists only in the candidate file must be constructed.

    The live module cannot produce this class or this report value. Hashing the
    candidate bytes also binds the report to the exact file that was executed.
    """
    worktree, candidate = _arm_runner(
        monkeypatch, tmp_path,
        "class Gate:\n"
        "    SENTINEL = 'candidate-only-4729'\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        return type('Report', (), {\n"
        "            'base': 'b' * 40,\n"
        "            'to_dict': lambda self: {\n"
        "                'ok': True, 'base': self.base,\n"
        "                'sentinel': Gate.SENTINEL, 'rungs': []},\n"
        "        })()\n")
    monkeypatch.setattr(R.G, "Gate", None)

    report = R._run_gate("SM_provenance")

    assert report["sentinel"] == "candidate-only-4729"
    assert report["gate_module"]["path"] == str(candidate)
    assert report["gate_module"]["sha256"] == hashlib.sha256(
        candidate.read_bytes()).hexdigest()
    assert report["gate_module"]["live_root"] == str(R.LIVE_ROOT)
    assert json.loads((S.ROUNDS_DIR / "SM_provenance" / "gate.json").read_text()
                      )["gate_module"]["path"] == str(candidate)
    assert worktree.is_dir()


def test_candidate_must_remain_registered_during_lazy_imports(monkeypatch, tmp_path):
    """Rungs can import `scripts.automod.gate` after the module is loaded.

    Restoring the live registry immediately after `exec_module` would make a
    later lazy import grade with live code again. The candidate's own `run`
    performs that import and returns whether it saw its own sentinel.
    """
    _arm_runner(
        monkeypatch, tmp_path,
        "import sys\n"
        "class Gate:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        from scripts.automod import gate as lazy\n"
        "        return type('Report', (), {\n"
        "            'base': 'b' * 40,\n"
        "            'to_dict': lambda self: {\n"
        "                'ok': lazy is sys.modules['scripts.automod.gate'],\n"
        "                'base': self.base, 'rungs': []},\n"
        "        })()\n")

    report = R._run_gate("SM_provenance")

    assert report["ok"] is True, "lazy gate import escaped the candidate registry"
    assert sys.modules["scripts.automod.gate"] is R.G


def test_candidate_refusal_is_not_overridden_by_the_live_gate(monkeypatch, tmp_path):
    """A tightening change is graded by its own refusing ladder.

    The live `R.G.Gate` is made to pass unconditionally. If `_run_gate` uses it,
    this report is `ok=True`; the candidate alone returns `ok=False` with the
    sentinel detail, and that refusal is what gets persisted.
    """
    _arm_runner(
        monkeypatch, tmp_path,
        "class Gate:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        return type('Report', (), {\n"
        "            'base': 'b' * 40,\n"
        "            'to_dict': lambda self: {\n"
        "                'ok': False, 'base': self.base,\n"
        "                'rungs': [{'name': 'tests', 'ok': False,\n"
        "                           'detail': 'candidate-only-refusal'}]},\n"
        "        })()\n")

    class LiveGateWouldPass:
        def __init__(self, *args, **kwargs):
            pass

        def run(self):
            return type("Report", (), {
                "base": "b" * 40,
                "to_dict": lambda self: {"ok": True, "base": self.base, "rungs": []},
            })()

    monkeypatch.setattr(R.G, "Gate", LiveGateWouldPass)
    report = R.run_gate("SM_provenance")

    assert report["ok"] is False
    assert report["rungs"][0]["detail"] == "candidate-only-refusal"
    persisted = json.loads((S.ROUNDS_DIR / "SM_provenance" / "gate.json").read_text())
    assert persisted["ok"] is False
    assert persisted["rungs"][0]["detail"] == "candidate-only-refusal"


def test_public_run_gate_route_uses_the_same_candidate_loader(monkeypatch, tmp_path):
    """The in-process CLI/reaper route cannot bypass `_run_gate`.

    This calls the public `run_gate`, not the private helper used by the first
    test. A candidate-only sentinel proves both public and private entry points
    construct the Gate from the same worktree module.
    """
    _arm_runner(
        monkeypatch, tmp_path,
        "class Gate:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        return type('Report', (), {\n"
        "            'base': 'b' * 40,\n"
        "            'to_dict': lambda self: {\n"
        "                'ok': True, 'base': self.base,\n"
        "                'route': 'public-run_gate-candidate', 'rungs': []},\n"
        "        })()\n")

    report = R.run_gate("SM_provenance")

    assert report["route"] == "public-run_gate-candidate"
    assert report["gate_module"]["path"].endswith(
        "wt/scripts/automod/gate.py")
