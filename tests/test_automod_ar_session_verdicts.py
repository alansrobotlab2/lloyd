"""The in-session verdict hooks in `tests/conftest.py` (2026-12-24).

`test_architecture_coverage_doc_claims.py::test_the_gate_selection_drops_nothing_and_the_named_node_passes`
used to re-run its whole file in a child pytest to learn whether every other node passed.
It now reads the verdicts this session already produced, which is only honest if three
things hold, each pinned here on a synthetic module run in a child pytest with the real
conftest loaded as a plugin:

* an `after_its_file` node runs after every other node of its module, wherever it is
  defined, and the rest of the order is untouched;
* a failing, skipped or xfailed neighbour reaches it as exactly that, never as `passed`;
* a node that did not run is absent, so a partial run cannot be mistaken for a full one.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_MODULE = textwrap.dedent('''
    import json, os
    import pytest

    @pytest.mark.after_its_file
    def test_reader(session_node_verdicts, session_skip_reasons):
        mine = {k.split("::")[-1]: v for k, v in session_node_verdicts.items()
                if k.split("::")[0].endswith("test_synthetic.py")}
        reasons = {k.split("::")[-1]: v for k, v in session_skip_reasons.items()
                   if k.split("::")[0].endswith("test_synthetic.py")}
        with open(os.environ["VERDICT_OUT"], "w") as fh:
            json.dump(mine, fh)
        with open(os.environ["VERDICT_OUT"] + ".skips", "w") as fh:
            json.dump(reasons, fh)

    def test_ok():
        pass

    def test_bad():
        assert False

    def test_skipped():
        pytest.skip("named skip")

    @pytest.mark.xfail(reason="expected")
    def test_expected_failure():
        assert False

    def test_last_defined():
        pass
''')


def _run(tmp_path: Path, *extra: str) -> tuple[dict, str]:
    (tmp_path / "test_synthetic.py").write_text(_MODULE, encoding="utf-8")
    out = tmp_path / "verdicts.json"
    env = dict(os.environ, VERDICT_OUT=str(out))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-p", "no:cacheprovider",
         "-v", "--rootdir", str(tmp_path), "--basetemp", str(tmp_path / "bt"),
         str(tmp_path / "test_synthetic.py"), *extra],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    verdicts = json.loads(out.read_text()) if out.exists() else {}
    return verdicts, proc.stdout + proc.stderr


def test_the_marked_node_runs_last_and_reads_each_neighbour_as_it_ended(tmp_path):
    verdicts, out = _run(tmp_path)
    assert verdicts == {"test_ok": "passed", "test_bad": "failed",
                        "test_skipped": "skipped", "test_expected_failure": "xfailed",
                        "test_last_defined": "passed"}, out[-2000:]
    order = [ln.split("::")[1].split()[0] for ln in out.splitlines()
             if "test_synthetic.py::" in ln and (" PASSED" in ln or " FAILED" in ln
                                                 or " SKIPPED" in ln or " XFAIL" in ln)]
    assert order[-1] == "test_reader", order
    assert order[:-1] == ["test_ok", "test_bad", "test_skipped", "test_expected_failure",
                          "test_last_defined"], order


def test_a_node_that_did_not_run_is_absent_not_passed(tmp_path):
    verdicts, out = _run(tmp_path, "-k", "reader or ok")
    assert verdicts == {"test_ok": "passed"}, out[-2000:]


def test_a_skip_reaches_the_reader_with_its_own_message(tmp_path):
    """`session_skip_reasons` carries the skip's text, which the vllm rotation node grades
    in place of re-running an arm that already skipped in this process."""
    _run(tmp_path)
    reasons = json.loads((tmp_path / "verdicts.json.skips").read_text())
    assert set(reasons) >= {"test_skipped"}, reasons
    assert "named skip" in reasons["test_skipped"], reasons
    assert "test_ok" not in reasons and "test_bad" not in reasons, reasons
