"""A `met` stands on a test node that exists and passed (2026-12-24, finding 7).

Only the file part of `test_node_id` was checked, so a node no `def` defines, in a
changed test file, stood as `met` (read-only replay: the reviewer's own probe
`::test_this_node_does_not_exist_anywhere_zzz` passed). These nodes pin the two new
checks: the `def` at the graded head, and a pass in the tests rung's junit results
for that file where the gate has them.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts.automod import review as RV


@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.setattr(RV, "REVIEW_EVIDENCE_ROOTS", ())
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text("1\n2\n3\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "def test_it():\n    assert 1\n\n\nclass TestK:\n    async def test_m(self):\n"
        "        assert 1\n\n\n@pytest.mark.parametrize('v', [1])\ndef test_p(v):\n    pass\n")
    return tmp_path


def _met(node, how="ran"):
    return {"premise": "sound", "summary": "", "test_honesty": [], "seams_unverified": [],
            "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "app/x.py",
                         "evidence_line": 1, "test_node_id": node, "how_verified": how,
                         "note": "ok"}]}


def _grade(tree, node, **kw):
    parsed = RV.parse_review(_met(node), worktree=tree, changed_tests=["tests/test_x.py"],
                             n_clauses=1, tests_passed=True,
                             changed_paths=["app/x.py", "tests/test_x.py"], **kw)
    return parsed["clauses"][0]


@pytest.mark.parametrize("node", [
    "tests/test_x.py::test_it", "tests/test_x.py::TestK::test_m",
    "tests/test_x.py::test_p[1]", "test_it",
    "tests/test_x.py::test_it, tests/test_x.py::test_p"])
def test_a_defined_node_still_stands(tree, node):
    assert _grade(tree, node)["verdict"] == "met"


def test_a_node_no_def_defines_is_not_met(tree):
    c = _grade(tree, "tests/test_x.py::test_this_node_does_not_exist_anywhere_zzz")
    assert c["verdict"] == "partial"
    assert "which no `def` defines at the graded head" in c["downgraded"][0]


def test_one_phantom_among_several_is_enough(tree):
    c = _grade(tree, "tests/test_x.py::test_it, tests/test_x.py::test_gone")
    assert c["verdict"] == "partial" and "test_gone" in c["downgraded"][0]


def test_switched_off_only_the_file_is_checked(tree, monkeypatch):
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    automod["review"] = {**(automod.get("review") or {}), "node_rail_strict": False}
    monkeypatch.setitem(CONFIG, "automod", automod)
    assert _grade(tree, "tests/test_x.py::test_gone")["verdict"] == "met"


# ── the tests rung's per-node results ────────────────────────────────────

JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">
<testcase classname="tests.test_x" name="test_it" file="tests/test_x.py" time="0.1"/>
<testcase classname="tests.test_x.TestK" name="test_m" file="tests/test_x.py" time="0.1">
<failure message="boom">boom</failure></testcase>
<testcase classname="tests.test_x" name="test_p[1]" file="tests/test_x.py" time="0.1">
<skipped message="no"/></testcase>
</testsuite></testsuites>"""


@pytest.fixture
def results(tmp_path):
    p = tmp_path / "junit.xml"
    p.write_text(JUNIT)
    return RV.junit_node_results([p, tmp_path / "missing.xml"])


def test_the_junit_reader_keys_nodes_by_file_and_name(results):
    assert results == {"tests/test_x.py": {"test_it": {"passed"}, "test_m": {"failed"},
                                           "test_p[1]": {"skipped"}}}


def test_a_node_that_passed_in_the_rung_stands(tree, results):
    assert _grade(tree, "tests/test_x.py::test_it", node_results=results)["verdict"] == "met"


@pytest.mark.parametrize("node,said", [
    ("tests/test_x.py::TestK::test_m", "failed"),
    ("tests/test_x.py::test_p", "skipped"),
])
def test_a_node_that_did_not_pass_in_the_rung_is_not_met(tree, results, node, said):
    c = _grade(tree, node, node_results=results)
    assert c["verdict"] == "partial"
    assert f"did not pass in the tests rung ({said})" in c["downgraded"][0]


def test_a_file_the_rung_did_not_run_is_not_judged(tree, results):
    (tree / "tests" / "test_y.py").write_text("def test_y():\n    pass\n")
    parsed = RV.parse_review(_met("tests/test_y.py::test_y"), worktree=tree,
                             changed_tests=["tests/test_y.py"], n_clauses=1,
                             tests_passed=True, changed_paths=["app/x.py", "tests/test_y.py"],
                             node_results=results)
    assert parsed["clauses"][0]["verdict"] == "met"


def test_a_torn_report_is_no_evidence(tmp_path):
    p = tmp_path / "torn.xml"
    p.write_text("<testsuites><testcase name='x'")
    assert RV.junit_node_results([p]) == {}
