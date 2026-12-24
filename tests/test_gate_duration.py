"""Regression coverage for the avoidable suite-lock hold measured for #5381.

The 2026-12-22 ledger replay found lock waits in 12 of the last 20 full gates,
totaling 13470.5 s, and `_serialized("tests", ...)` held the lock around verdict
work as well as pytest. These tests use real `flock` ownership, not a sleep or a
wall-clock assertion: suite execution stays serialized, while a green full run
releases the lock before verdict bookkeeping. A red run keeps it through
attribution because that path can start more pytest.
"""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

from scripts.automod import gate as G
from scripts.automod import spec
from scripts.automod import state as S


_ROOT = Path(__file__).resolve().parents[1]


def _probe_lock(path):
    """Try to acquire the real lock from a second process, without waiting."""
    script = """
import sys
from pathlib import Path
from scripts.automod.state import Lock, LockHeld
try:
    lock = Lock(Path(sys.argv[1]), owner="second-gate-probe")
    lock.acquire()
except LockHeld:
    raise SystemExit(1)
except Exception as exc:
    print(f"probe error: {exc}", file=sys.stderr)
    raise SystemExit(2)
else:
    lock.release()
"""
    return subprocess.run(
        [sys.executable, "-c", script, str(path)], cwd=_ROOT,
        capture_output=True, text=True, timeout=10, check=False,
    )


def _assert_lock_probe(path, *, held):
    result = _probe_lock(path)
    expected = 1 if held else 0
    assert result.returncode == expected, (
        f"lock probe returned {result.returncode}, expected {expected}: {result.stderr}"
    )


def _gate_without_init(round_id):
    gate = G.Gate.__new__(G.Gate)
    gate.round_id = round_id
    gate.base = "b" * 40
    gate._tests_delta_only = lambda: None  # force the full-suite path
    return gate


def test_green_full_suite_releases_lock_before_verdict_bookkeeping(tmp_path, monkeypatch):
    """The suite is locked, but green verdict work no longer waits for it.

    On the old path the probe in ``verdict_pass`` could not acquire the lock,
    because `_serialized` released it only after the whole rung returned. The
    fake pass result is the rung's normal successful verdict shape, so the test
    also pins that the early release does not change the verdict or drop
    ``lock_wait_s``.
    """
    lock_path = tmp_path / "gate-tests.lock"
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", lock_path)
    gate = _gate_without_init("SM_TEST_DURATION_GREEN")
    phases = []

    def run_suite(only):
        assert only is None
        _assert_lock_probe(lock_path, held=True)
        phases.append("suite_locked")
        return SimpleNamespace(returncode=0), "suite output", {}

    def verdict_pass(counts, only, extra):
        assert counts == {}
        assert only is None
        _assert_lock_probe(lock_path, held=False)
        phases.append("verdict_unlocked")
        return True, "ok", {"passed": 1}

    def write_red_set(*args, **kwargs):
        _assert_lock_probe(lock_path, held=False)
        phases.append("red_set_unlocked")

    def close_healed_red_tree():
        _assert_lock_probe(lock_path, held=False)
        phases.append("red_tree_unlocked")
        return []

    monkeypatch.setattr(S, "write_red_set", write_red_set)
    gate._close_healed_red_tree = close_healed_red_tree

    gate._run_suite = run_suite
    gate._tests_pass = verdict_pass
    serialized = gate._serialized(
        "tests", lambda: gate.rung_tests()
    )
    ok, _detail, data = serialized()

    assert ok is True
    assert phases == [
        "suite_locked", "verdict_unlocked", "red_set_unlocked", "red_tree_unlocked"
    ]
    assert data["passed"] == 1
    assert "lock_wait_s" in data
    _assert_lock_probe(lock_path, held=False)


def test_red_full_suite_keeps_lock_for_failure_attribution(tmp_path, monkeypatch):
    """Red attribution remains serialized because it can run more pytest."""
    lock_path = tmp_path / "gate-tests.lock"
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", lock_path)
    gate = _gate_without_init("SM_TEST_DURATION_RED")
    phases = []

    def run_suite(only):
        assert only is None
        _assert_lock_probe(lock_path, held=True)
        phases.append("suite_locked")
        return SimpleNamespace(returncode=1), "suite output", {}

    def tests_failed(text, counts, only, whole_suite_rerun_refused=None):
        assert text == "suite output"
        assert counts == {}
        assert only is None
        _assert_lock_probe(lock_path, held=True)
        phases.append("attribution_locked")
        return False, "red", {"failed": 1}

    gate._run_suite = run_suite
    gate._tests_failed = tests_failed
    serialized = gate._serialized(
        "tests", lambda: gate.rung_tests()
    )
    ok, _detail, data = serialized()

    assert ok is False
    assert phases == ["suite_locked", "attribution_locked"]
    assert data["failed"] == 1
    assert "lock_wait_s" in data
    _assert_lock_probe(lock_path, held=False)


def test_autocode_duration_fence_and_shipped_cap_remain_unchanged():
    """Clause 4: a round may not lengthen its own autocode clock.

    The shipped value is read from the candidate's real config: 9000 since the
    human edit #5363 owed (Alan, 2026-12-24) — a round could not make it, which
    is what the predicate check below proves still holds.
    """
    shipped = yaml.safe_load((_ROOT / "config.yaml").read_text())
    assert shipped["workers"]["sources"]["autocode"]["max_duration_seconds"] == 9000
    assert "max_duration_seconds" in spec.CONFIG_LOOP_SOURCE_LEAVES

    before = "workers:\n  sources:\n    autocode:\n      max_duration_seconds: 3600\n"
    after = before.replace("3600", "7200")
    ok, reason, paths = spec.config_value_change(before, after)
    assert not ok
    assert paths == ["workers.sources.autocode.max_duration_seconds"]
    assert "denied key" in reason
