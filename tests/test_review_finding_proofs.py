from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.automod import review as RV


def _finding(node: str, *, proof=None, severity="blocking"):
    return {
        "file": node.split("::")[0],
        "line": 1,
        "severity": severity,
        "problem": "seeded proof finding",
        "actionable_in_round": True,
        "same_as_prior": False,
        **({"proof": proof} if proof is not None else {}),
    }


def _review(entries):
    return {
        "premise": "sound",
        "clauses": [],
        "test_honesty": entries,
        "seams_unverified": [],
        "amendments_ok": True,
        "summary": "",
    }


def _make_gate(tmp_path, worktree=None):
    """A bare Gate with the fields _run_finding_proofs touches.

    Uses object.__new__ to skip __init__ (which needs a real repo), then
    sets only the attributes the method reads. _child_env is stubbed because
    it needs W.round_dir which needs the real round infrastructure.
    """
    from scripts.automod.gate import Gate
    gate = object.__new__(Gate)
    gate.round_id = "SM_PROOF_TEST"
    gate.worktree = Path(worktree) if worktree else tmp_path
    gate.python = Path(sys.executable)
    gate._child_env = lambda *a, **kw: {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    return gate


# ── Clause 2: proof execution runs in the graded tree ───────────────────


def test_proof_runs_in_grade_root_not_worktree(tmp_path):
    """Clause 2 + review finding 1: proofs must execute in grade_root (the
    snapshot the grader parsed against), not self.worktree. A proof that
    passes in one tree and fails in the other proves nothing about the
    graded diff."""
    grade_root = tmp_path / "grade_root"
    worktree = tmp_path / "worktree"
    grade_root.mkdir()
    worktree.mkdir()
    # A failing test exists ONLY in grade_root, not in worktree.
    (grade_root / "test_seed.py").write_text(
        "def test_seed_failure():\n    assert 1 == 2\n", encoding="utf-8")
    gate = _make_gate(tmp_path, worktree=worktree)
    outcome = gate._run_finding_proofs(
        [_finding("test_seed.py::test_seed_failure", proof={
            "kind": "test", "ref": "test_seed.py::test_seed_failure", "expects": "fail",
        })],
        grade_root=grade_root,
    )
    assert outcome[0]["status"] == "failed_as_expected"
    assert outcome[0]["returncode"] != 0
    assert outcome[0]["cwd"] == str(grade_root)
    assert outcome[0]["grade_root"] == str(grade_root)
    assert outcome[0]["worktree"] == str(worktree)


def test_proof_defaults_to_worktree_when_no_grade_root(tmp_path):
    """When grade_root is not passed (e.g. no snapshot was taken), proofs
    run in self.worktree — the same tree the grader parsed."""
    (tmp_path / "test_seed.py").write_text(
        "def test_seed_failure():\n    assert 1 == 2\n", encoding="utf-8")
    gate = _make_gate(tmp_path)
    outcome = gate._run_finding_proofs(
        [_finding("test_seed.py::test_seed_failure", proof={
            "kind": "test", "ref": "test_seed.py::test_seed_failure", "expects": "fail",
        })]
    )
    assert outcome[0]["status"] == "failed_as_expected"
    assert outcome[0]["cwd"] == str(tmp_path)
    assert outcome[0]["grade_root"] == str(tmp_path)


# ── Clause 2: returncode-0 (passed_unexpectedly) branch ─────────────────


def test_proof_that_passes_is_demoted(tmp_path, monkeypatch):
    """Clause 3: a proof that runs and PASSES (returncode 0) when it was
    expected to fail does not reproduce the claimed failure — demote."""
    gate = _make_gate(tmp_path)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "all passed", ""),
    )
    entry = _finding("tests/test_seed.py::test_passes", proof={
        "kind": "command", "ref": "true", "expects": "fail",
    })
    outcomes = gate._run_finding_proofs([entry])
    assert outcomes[0]["status"] == "passed_unexpectedly"
    assert outcomes[0]["returncode"] == 0
    assert entry["severity"] == "advisory"
    assert "passed" in entry["proof_demotion_reason"]
    assert "expected failure" in entry["proof_demotion_reason"]


# ── Clause 2/3: OSError (unexecutable) branch ───────────────────────────


def test_proof_oserror_is_unexecutable_and_demoted(tmp_path, monkeypatch):
    """Clause 3: a proof whose command cannot be spawned at all (OSError,
    e.g. binary not found) is unexecutable — demote with the OS error named."""
    gate = _make_gate(tmp_path)

    def raise_oserror(*a, **kw):
        raise FileNotFoundError("no such file: /nonexistent/binary")

    monkeypatch.setattr(subprocess, "run", raise_oserror)
    entry = _finding("tests/test_seed.py::test_unexecutable", proof={
        "kind": "command", "ref": "/nonexistent/binary", "expects": "fail",
    })
    outcomes = gate._run_finding_proofs([entry])
    assert outcomes[0]["status"] == "unexecutable"
    assert outcomes[0]["executed"] is True
    assert "no such file" in outcomes[0].get("error", "")
    assert entry["severity"] == "advisory"
    assert "could not execute" in entry["proof_demotion_reason"]


# ── Clause 3: timeout demotion ──────────────────────────────────────────


def test_command_proof_timeout_is_demoted(tmp_path, monkeypatch):
    gate = _make_gate(tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(
        subprocess.TimeoutExpired("proof", 1)))
    entry = _finding("tests/test_seed.py::test_missing", proof={
        "kind": "command", "ref": "sleep 2", "expects": "fail",
    })
    outcomes = gate._run_finding_proofs([entry])
    assert outcomes[0]["status"] == "timed_out"
    assert entry["severity"] == "advisory"
    assert "timed out" in entry["proof_demotion_reason"]
    kind, blocking, advisory = RV._grade_entries(_review([entry]), [])
    assert kind == "pass" and not blocking


# ── Clause 3/4: missing, over-cap, and non-reproducing proofs ───────────


def test_missing_nonreproducing_and_overcap_proofs_demote(tmp_path, monkeypatch):
    gate = _make_gate(tmp_path)
    calls = []

    def completed(*args, **kwargs):
        calls.append(args[0])
        return subprocess.CompletedProcess(args[0], 1, "seeded failure", "")

    monkeypatch.setattr(subprocess, "run", completed)
    proofs = [{"kind": "command", "ref": f"proof-{i}", "expects": "fail"}
              for i in range(5)]
    entries = [_finding(f"tests/test_seed.py::test_{i}", proof=proofs[i])
               for i in range(5)]
    entries.append(_finding("tests/test_seed.py::test_missing"))
    outcomes = gate._run_finding_proofs(entries)
    assert len(calls) == 3  # cap enforced
    assert len(outcomes) == 6
    assert all(o["executed"] for o in outcomes[:3])
    assert all(not o["executed"] for o in outcomes[3:5])
    assert all(e["severity"] == "advisory" for e in entries[3:])
    assert entries[0]["severity"] == "blocking"  # first 3 with failing proofs stay blocking
    assert entries[4]["proof_demotion_reason"].startswith("proof execution cap")
    assert entries[5]["proof_demotion_reason"] == "proof missing"


# ── Clause 5: demotion never overrides a red tests rung ─────────────────


def test_demotion_does_not_override_red_tests_rung():
    """Clause 5 + review finding 3: the proof runner is demote-only. It
    never reads or mutates the tests rung's report. The tests rung's
    refusal stands independently."""
    # Simulate a GateReport with a red tests rung.
    from scripts.automod.gate import GateReport, RungResult
    report = GateReport(round_id="SM_TEST", base="a" * 40, head="b" * 40)
    report.rungs.append(RungResult(name="tests", ok=False, detail="red"))
    assert report.rungs[0].ok is False

    entry = _finding("tests/test_seed.py::test_missing")
    entry["severity"] = "advisory"
    entry["proof_demotion_reason"] = "proof missing"
    kind, blocking, advisory = RV._grade_entries(_review([entry]), [])
    assert kind == "pass" and not blocking
    # The tests rung is still red — demotion did not touch it.
    assert report.rungs[0].ok is False


def test_gate_driven_red_tests_rung_survives_demotion(tmp_path, monkeypatch):
    """Clause 5 + review finding 3: a Gate-driven test. Drive _run_finding_proofs
    on a gate whose report already carries a red tests rung, then verify the
    red rung is untouched after demotion."""
    from scripts.automod.gate import GateReport, RungResult

    gate = _make_gate(tmp_path)
    gate.report = GateReport(round_id="SM_PROOF_TEST", base="a" * 40, head="b" * 40)
    gate.report.rungs.append(RungResult(name="tests", ok=False, detail="red tests rung"))

    # A blocking finding with a missing proof gets demoted.
    entry = _finding("tests/test_seed.py::test_missing")
    gate._run_finding_proofs([entry])
    assert entry["severity"] == "advisory"
    assert entry["proof_demotion_reason"] == "proof missing"

    # The tests rung is still red — the demotion did not override it.
    tests_rung = next(r for r in gate.report.rungs if r.name == "tests")
    assert tests_rung.ok is False
    assert tests_rung.detail == "red tests rung"

    # And the decision still passes (demoted finding is advisory).
    kind, blocking, advisory = RV._grade_entries(_review([entry]), [])
    assert kind == "pass" and not blocking


# ── Clause 1: schema strictness with optional proof ─────────────────────


def test_proof_schema_is_optional_and_bounded():
    """Clause 1: proof is optional, bounded, and closed. Entries without
    proof remain schema-valid."""
    schema = RV.REVIEW_SCHEMA
    honesty = schema["properties"]["test_honesty"]["items"]
    props = honesty["properties"]
    assert "proof" in props
    proof_schema = props["proof"]
    assert proof_schema["additionalProperties"] is False
    assert proof_schema["required"] == ["kind", "ref", "expects"]
    kind_prop = proof_schema["properties"]["kind"]
    assert kind_prop["enum"] == ["test", "command"]
    expects_prop = proof_schema["properties"]["expects"]
    assert expects_prop["enum"] == ["fail"]
    ref_prop = proof_schema["properties"]["ref"]
    assert ref_prop["maxLength"] == RV.PROOF_REF_MAX
    # proof is NOT in required — entries without it are valid.
    assert "proof" not in honesty["required"]


def test_parse_review_preserves_proof_metadata(tmp_path):
    """Clause 1: parse_review carries proof through to the honesty entry."""
    raw = {
        "premise": "sound",
        "clauses": [],
        "test_honesty": [{
            "file": "tests/test_seed.py",
            "line": 1,
            "severity": "blocking",
            "problem": "a real defect",
            "actionable_in_round": True,
            "same_as_prior": False,
            "proof": {"kind": "test", "ref": "tests/test_seed.py::test_x", "expects": "fail"},
        }],
        "seams_unverified": [],
        "amendments_ok": True,
        "summary": "",
    }
    parsed = RV.parse_review(raw, worktree=tmp_path, changed_tests=[], n_clauses=0)
    entry = parsed["test_honesty"][0]
    assert entry["proof"] == {"kind": "test", "ref": "tests/test_seed.py::test_x", "expects": "fail"}
