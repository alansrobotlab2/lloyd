"""Which tests in a run PREDATE the round being graded by them (#4548).

Jarred Sumner's account of shipping a several-million-line agent-written PR rests on
one property of the suites that graded it: "none of these tests are things that are
made up — they're things that predated the project, so that way we know that the
agent couldn't have messed with it." The `tests` rung has never had that property. It
judges three aggregate numbers (`collected`, `passed`, `tests_skipped`) against
derived rails, so a node the round rewrote this minute weighs exactly the same as one
that predates it, and `_pytest_floors` — which exists because `pytest -q` exits 0 when
a round deletes the test that was failing — is a rail on QUANTITY: 25% of a five-run
median catches a round that deletes a quarter of the suite and is blind to the one
that deletes an assertion.

`scripts/automod/predating.py` separates the two. Predating membership comes from the
BASE commit's own tree (`git ls-tree`), never from a collection run, and per-node
verdicts come from the `--junitxml` report the run already wrote. The nodes that pass
this test's fixtures are produced by a REAL pytest over a REAL throwaway git repo, so
the classname/file mapping is pytest's, not this file's guess about it.

The two measurements are separate because they see different things: a node that
skips or vanishes moves `predating_passed`/`predating_total`, while deleting an
assertion out of a test that still passes moves NEITHER count and only the
`ast.Assert` base-vs-worktree comparison sees it. That second axis is why lineage is
not redundant with `honesty_prechecks`, whose docstring fixes its own polarity —
"only an INCREASE is reported" (`scripts/automod/review.py:1211`) — so weakening a
pre-existing assertion, a DECREASE, is invisible to it by construction.

The refuse rule is NOT here. `predating_evidence` reports and, on a report it cannot
read, says `unevaluated` and names what it could not read — never `clean`, the
precedent being #679's clause 4 and #1518's "a mutant whose target module cannot be
resolved is reported as `unevaluated`, never as killed". The rung holds the rule
(`Gate._predating_ruling`, pinned in `tests/test_gate_tests_rung_parse.py`).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.automod import predating as PR  # noqa: E402

PYTEST_INI = "[pytest]\ntestpaths = tests\n"

#: A predating file whose every test passes: the credit side of every figure below.
KEEP = (
    "def test_alpha():\n    assert 1\n\n"
    "def test_beta():\n    assert 2\n\n"
    "class TestGamma:\n    def test_in_class(self):\n        assert 3\n\n"
    "@pytest.mark.parametrize('v', [1, 2])\n"
    "def test_delta(v):\n    assert v\n"
)
HEADER = "import pytest\n"


def _sh(root: Path, *args: str) -> str:
    """`git <args>` in `root`, failing the test rather than the round when git fails."""
    out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    assert out.returncode == 0, f"git {' '.join(args)}: {out.stderr}"
    return out.stdout


def _mkrepo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    """A throwaway repo whose first commit is a round's base; returns (path, base sha).

    The `base` argument every call below passes is a real commit, because
    predating membership is a git fact and a fixture that fakes it tests the fixture.
    """
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text(PYTEST_INI, encoding="utf-8")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _sh(root, "init", "-q")
    _sh(root, "config", "user.email", "t@example.invalid")
    _sh(root, "config", "user.name", "t")
    _sh(root, "add", "-A")
    _sh(root, "commit", "-qm", "base")
    return root, _sh(root, "rev-parse", "HEAD").strip()


def _run_pytest(root: Path, name: str = "report.xml",
                extra: list[str] | None = None) -> Path:
    """A real pytest over `root`, in the gate's own shape, writing one junit report.

    No `-o junit_family=`: the live `pytest.ini` sets no family, so the default
    (`xunit2`, whose `<testcase>` carries no `file` attribute) is the shape the rung
    actually parses, and the classname fallback is the code under test here rather
    than something this fixture could route around.
    """
    report = root.parent / name
    cmd = [sys.executable, "-m", "pytest", "-q", "-m",
           "not live_vault and not fault_injection", f"--junitxml={report}"]
    cmd += list(extra or [])
    subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    assert report.exists(), f"pytest wrote no report: {' '.join(cmd)}"
    return report


def _summary(root: Path, report: Path) -> dict:
    """`{"file": [(name, kind), ...]}` — one real report, parsed and grouped by file.

    The candidate tree's own test paths are the `known` set: the mapping from a
    `<testcase>`'s classname back to a path is `predating._file_of`'s job, and this
    fixture has no business doing it a second way.
    """
    nodes, why = PR._read_report(report)
    assert why == "", f"the fixture's own report did not parse: {why}"
    known = {f for f in _sh(root, "ls-files").split() if f.endswith(".py")}
    out: dict[str, list[tuple[str, str]]] = {}
    for node in nodes:
        rel = PR._file_of(node["file"], node["classname"], known)
        out.setdefault(rel, []).append((node["name"], node["kind"]))
    return {k: sorted(v) for k, v in out.items()}


BASE_FILES = {
    "tests/test_keep.py": HEADER + KEEP,
    # The pre-existing file a later commit will weaken: 4 asserts, 1 node.
    "tests/test_touched.py": HEADER + (
        "def test_epsilon():\n    assert 1\n    assert 2\n    assert 3\n    assert 4\n"),
    # A test PATH holding no test function — the shape that must never read as a loss.
    "tests/_helper.py": "def shared_fix():\n    return 1\n",
    "conftest.py": "import pytest\n",
    # Every one of its tests is excluded by the gate's own `-m` expression.
    "tests/test_marked.py": HEADER + (
        "@pytest.mark.live_vault\ndef test_zeta():\n    assert 1\n"),
}
#: Nodes `tests/test_keep.py` is expected to contribute: 2 + 1 + 2 parametrised.
KEEP_NODES = 5


def test_the_nodes_that_predate_the_round_are_the_ones_it_could_not_have_written(tmp_path):
    """Clause 1: lineage comes from the base commit's tree, and the counts are real.

    The base commit holds 4 test paths — `test_keep.py`, `test_touched.py`,
    `test_marked.py` and `_helper.py`, since every `.py` under a `testpaths` root is a
    test path and only `conftest.py` is excluded by name; the round then weakens
    `tests/test_touched.py`, adds `tests/test_new.py`, and changes one source file. Of
    the 8 nodes a real pytest over the candidate run produces, exactly the 5 that
    `tests/test_keep.py` contributes are predating — 2 plain functions, 1 method in a
    class and 2 parametrised cases, which is what proves the classname-to-path mapping
    is pytest's own and not a guess. The 3 remaining nodes are the round's (`test_new.py`'s
    2, plus the one in the file it edited), so the round-authored share is 3/8.

    The 4 predating files named by `git ls-tree` shrink to 1 predating file after the
    round's own list is subtracted and `test_marked.py` contributes no node, yet the
    status is `clean` rather than `losses`: a file with no `test*` function
    (`tests/_helper.py`, `conftest.py`) and a file whose every test the gate's `-m`
    expression excludes are not evidence of anything, and reading them as losses would
    refuse every round the moment someone marks a file `live_vault`.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    (root / "tests/test_touched.py").write_text(
        HEADER + "def test_epsilon():\n    assert 1\n", encoding="utf-8")
    (root / "tests/test_new.py").write_text(
        HEADER + "def test_ny():\n    assert 1\n\n"
                 "def test_nu():\n    assert 2\n", encoding="utf-8")
    (root / "src.py").write_text("X = 1\n", encoding="utf-8")
    _sh(root, "add", "-A")
    _sh(root, "commit", "-qm", "candidate")
    report = _run_pytest(root)

    ev = PR.predating_evidence(root, base,
                               ["tests/test_touched.py", "tests/test_new.py", "src.py"],
                               report)
    assert ev["status"] == PR.CLEAN, ev
    assert ev["base_test_files"] == 4, ev           # conftest.py is the only non-path
    assert ev["touched_files"] == ["tests/test_new.py", "tests/test_touched.py"], ev
    assert ev["predating_files"] == 1, ev
    assert ev["predating_total"] == KEEP_NODES, ev
    assert ev["predating_passed"] == KEEP_NODES, ev
    assert ev["report_nodes"] == KEEP_NODES + 3, ev
    assert ev["round_authored_share"] == pytest.approx(3 / 8), ev
    assert ev["losses"] == [] and ev["absent_files"] == [], ev
    # The mapping is proven, not assumed: the file holding those 5 nodes is named.
    files = {PR._file_of(n["file"], n["classname"], {"tests/test_keep.py"})
             for n in PR._read_report(report)[0]}
    assert "tests/test_keep.py" in files, files
    assert PR.summary_line(ev).startswith(f"predating lineage: {KEEP_NODES}/")


def test_an_assertion_deleted_from_a_pre_existing_test_is_named_though_no_count_moves(tmp_path):
    """Clause 2: the counts cannot see it, so the only record is the delta.

    `tests/test_touched.py` goes from 4 asserts to 1 in one node that still passes:
    `collected`, `passed`, `skipped` and `tests_skipped` are IDENTICAL to the base
    commit's own run, and the file still exists, so the rung's three numbers, its
    `_pytest_floors` rails, its skip ceiling and its removed-file check all stay quiet.
    What is recorded is the pair the constant-mirroring detector already takes —
    base blob vs worktree, counted on the AST — named with its delta:
    `-3`, plus the two absolute figures so a reader can check it without a shell.

    `tests/test_new.py`, which the round also adds, is NOT in the list: the axis is
    about weakening evidence that predates the round, and naming every file a round
    adds would bury the one line that matters.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    base_report = _run_pytest(root, "base.xml")
    base_counts = _summary(root, base_report)

    (root / "tests/test_touched.py").write_text(
        HEADER + "def test_epsilon():\n    assert 1\n", encoding="utf-8")
    (root / "tests/test_new.py").write_text(
        HEADER + "def test_ny():\n    assert 1\n", encoding="utf-8")
    cand_report = _run_pytest(root, "cand.xml")
    cand_counts = _summary(root, cand_report)

    same = {k: (base_counts.get(k), cand_counts.get(k))
            for k in ("tests/test_keep.py", "tests/test_touched.py")}
    assert same["tests/test_keep.py"][0] == same["tests/test_keep.py"][1], same
    assert len(same["tests/test_touched.py"][0]) == len(same["tests/test_touched.py"][1])
    assert all(kind == "passed" for (_n, kind) in cand_counts["tests/test_touched.py"])

    ev = PR.predating_evidence(root, base, ["tests/test_touched.py", "tests/test_new.py"],
                               cand_report)
    decs = ev["assertion_decreases"]
    assert len(decs) == 1, ev
    assert decs[0]["file"] == "tests/test_touched.py", decs
    assert (decs[0]["base"], decs[0]["now"], decs[0]["delta"]) == (4, 1, -3), decs
    assert ev["predating_total"] == KEEP_NODES and ev["predating_passed"] == KEEP_NODES
    json.dumps(ev)                       # the record survives the rung's serialisation
    assert "NET-WEAKENED" not in PR.summary_line(ev)   # the sentence is the rung's


def test_a_report_that_cannot_be_read_is_unevaluated_and_names_what_was_missing(tmp_path):
    """Clause 1's honesty arm: missing, empty, truncated or nameless is never `clean`.

    Five shapes, all produced from one real report so the truncated case is a real
    torn write and not a synthetic string: the path that does not exist, the empty
    file, the first 200 bytes of a report whose document is left open, a well-formed
    report with no `<testcase>` at all, and the empty list of reports a rung that never
    started pytest would hand over. Each returns `unevaluated`, each `reasons` names the
    path or the shape, and no figure in any of them is `clean`.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    report = _run_pytest(root)
    changed = ["tests/test_keep.py"]
    cases = {
        "missing": root.parent / "no-such-report.xml",
        "empty": (root.parent / "empty.xml", (root.parent / "empty.xml").write_text("")),
        "truncated": (root.parent / "torn.xml",
                      (root.parent / "torn.xml").write_text(
                          report.read_text(encoding="utf-8")[:200])),
        "no-cases": (root.parent / "nocases.xml",
                     (root.parent / "nocases.xml").write_text(
                         '<?xml version="1.0" encoding="utf-8"?>\n'
                         '<testsuites><testsuite name="pytest" tests="0"/></testsuites>\n')),
    }
    for label, item in cases.items():
        path = item[0] if isinstance(item, tuple) else item
        ev = PR.predating_evidence(root, base, changed, path)
        assert ev["status"] == PR.UNEVALUATED, (label, ev)
        assert ev["reasons"], (label, ev)
        assert "clean" not in json.dumps(ev["reasons"]), (label, ev["reasons"])
        if label in ("missing", "empty", "truncated"):
            assert str(path) in " ".join(ev["reasons"]), (label, ev["reasons"])
        if label == "truncated":
            assert "well-formed" in " ".join(ev["reasons"]), ev["reasons"]

    ev = PR.predating_evidence(root, base, changed, [])
    assert ev["status"] == PR.UNEVALUATED and ev["reasons"], ev
    assert PR.summary_line(ev).startswith("predating lineage UNEVALUATED"), ev


def test_the_tree_shapes_that_hold_no_node_are_not_counted_as_losses(tmp_path):
    """The two exclusions that keep the rule from refusing on the shape of the tree.

    `tests/_helper.py` and `conftest.py` are test paths that define no `test*`
    function; `tests/test_marked.py`'s one test carries `live_vault`, which the gate's
    own `-m "not live_vault and not fault_injection"` drops. None of the three
    contributes a node to a real gate-shaped run, and naming any of them in
    `absent_files` would refuse every round the moment a file gained a mark — so
    `predating_files` (what the base tree holds, once the round's own list is
    subtracted) is wider than the set that is EXPECTED to produce a node, and the
    difference is measured and named rather than charged.

    Measured here on the live tree shape: 955 test paths held 23 files with no `test*`
    function and 0 files whose every test was mark-excluded, so the mark arm is the
    one built for a future shape and the helper arm is the one in daily use.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    report = _run_pytest(root)
    ev = PR.predating_evidence(root, base, ["src.py"], report)
    assert ev["status"] == PR.CLEAN, ev
    assert ev["absent_files"] == [], ev
    assert ev["absent_expected_files"] == 2, ev      # test_keep.py + test_touched.py
    assert ev["predating_total"] == KEEP_NODES + 1, ev    # + test_touched's 1 node
    excluded = PR._expected_predating_files(root, set(PR._tree_files(root, base))
                                            & {"tests/_helper.py", "conftest.py",
                                               "tests/test_marked.py",
                                               "tests/test_keep.py"})
    assert excluded == {"tests/test_keep.py"}, excluded


def test_a_predating_file_that_goes_silent_is_a_loss_until_most_of_them_do(tmp_path):
    """One predating file contributing no node is `losses`; most of them is `unevaluated`.

    Thirty predating files of one node each, and a run restricted to twenty-nine:
    1/30 of the expected files is silent, under `ABSENT_UNEVALUATED_FRACTION` = 0.10
    and below `ABSENT_INSTRUMENT_MIN_FILES` = 25, so the measurement reports the shape
    it saw — `losses`, with `absent_files` naming the file and `absent_total` = 1 — and
    leaves the refusal to the rung.

    Then the same call with 28 of the 30 silent: 93.3% absent is not a suite with a
    hole, it is an xdist group that died or a report written by something else, and a
    rule that refused on it would refuse on the instrument rather than the diff. The
    reading is `unevaluated`, and the reason states the fraction and its denominator.

    Thirty, not twelve: the fraction arm needs `ABSENT_INSTRUMENT_MIN_FILES` silent
    files to fire at all, because "most of the suite is silent" cannot be concluded
    from one missing file out of two — and the rung's own differential case is exactly
    one missing file out of a small tree, which must read as a hole.
    """
    files = {f"tests/test_k{i:02d}.py": "def test_one():\n    assert 1\n"
             for i in range(30)}
    root, base = _mkrepo(tmp_path, files)
    (root / "src.py").write_text("X = 1\n", encoding="utf-8")

    one = _run_pytest(root, "twenty-nine.xml",
                      extra=[f"tests/test_k{i:02d}.py" for i in range(29)])
    ev = PR.predating_evidence(root, base, ["src.py"], one)
    assert ev["status"] == PR.LOSSES, ev
    assert ev["absent_total"] == 1 and ev["absent_files"] == ["tests/test_k29.py"], ev
    assert ev["predating_total"] == 29 and ev["predating_passed"] == 29, ev

    nine = _run_pytest(root, "two.xml", extra=["tests/test_k00.py", "tests/test_k01.py"])
    ev2 = PR.predating_evidence(root, base, ["src.py"], nine)
    assert ev2["status"] == PR.UNEVALUATED, ev2
    assert ev2["absent_total"] == 28, ev2
    # The reason names the numerator, the denominator AND the bar, so a reader can
    # check the judgement instead of trusting the word "truncated".
    joined = " ".join(ev2["reasons"])
    assert "28 of 30" in joined, ev2["reasons"]
    assert "> 10%" in joined, ev2["reasons"]


def test_a_predating_node_that_skips_or_xfails_is_a_loss_a_pass_count_never_shows(tmp_path):
    """A skip and an xfail are evidence that was not exercised, named by node id.

    `pytest.skip()` and `@pytest.mark.xfail` are the two shapes by which a round can
    make a predating assertion stop deciding anything while the run still reports it
    as nothing-wrong: `pytest -q` prints them in its skipped/xfailed tallies, the
    suite still exits 0, and the file still exists. In junit both render as a
    `<skipped>` child, so both land in `unexercised_nodes` with their node id and
    neither is credit: `predating_passed` is 2 lower than `predating_total`, and
    `predating_failed` — the count of nodes that ran and were red, which the base
    probe owns — stays 0.
    """
    root, base = _mkrepo(tmp_path, {
        "tests/test_keep.py": HEADER + KEEP,
        "tests/test_slips.py": HEADER + (
            "def test_skips():\n    pytest.skip('no browser')\n\n"
            "@pytest.mark.xfail\n"
            "def test_xfails():\n    assert False\n"),
    })
    (root / "src.py").write_text("X = 1\n", encoding="utf-8")
    report = _run_pytest(root)
    ev = PR.predating_evidence(root, base, ["src.py"], report)
    assert ev["status"] == PR.LOSSES, ev
    assert ev["predating_total"] == KEEP_NODES + 2, ev
    assert ev["predating_passed"] == KEEP_NODES, ev
    assert ev["unexercised_total"] == 2, ev
    assert sorted(ev["unexercised_nodes"]) == ["tests/test_slips.py::test_skips",
                                               "tests/test_slips.py::test_xfails"], ev
    assert ev["predating_failed"] == 0, ev
    assert ev["loss_files"] == ["tests/test_slips.py"], ev


def test_the_serial_verdict_wins_and_a_base_that_cannot_be_read_unevaluates(tmp_path):
    """Report order is evidence order, and lineage dies with the base, not quietly.

    The rung hands over `[parallel-full, then each per-file serial re-run]`. A node
    that failed under load and passed when re-asked serially must carry the serial
    verdict — the one the rung believes — so the LATER report wins on a repeated id,
    shown here by writing a report that marks `test_alpha` failed and a second that
    marks it passed, in both orders.

    Then the other direction of honesty: a base sha that `git` cannot resolve means no
    node has a lineage at all, and the reading is `unevaluated` naming the base, not a
    `clean` over an empty predating set. A rung that read "no predating files" as
    "nothing to check" would hand a green verdict to any round that broke its own
    branch point.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    first = root.parent / "parallel.xml"
    second = root.parent / "serial.xml"

    def _report(path: Path, alpha: str) -> None:
        """Write one complete report: `test_alpha` as `alpha`, `test_epsilon` passing.

        Whole on purpose — `predating_evidence` reads both nodes or the reading is
        `unevaluated`, so the order under test is the only thing that varies. No `f`
        prefix: neither half of the `case` literal has a placeholder, and pyflakes
        reports an f-string without one at every part of the implicit concatenation
        (measured: `f"abc" "def"` and `"abc" f"def"` are each flagged on their own
        line), which is the `static` rung's one finding.
        """
        case = ('    <testcase classname="tests.test_keep" name="test_alpha">'
                '\n      <failure message="boom"/>\n    </testcase>'
                if alpha == "failed" else
                '    <testcase classname="tests.test_keep" name="test_alpha"/>')
        path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n'
            '  <testsuite name="pytest" tests="2">\n'
            f'{case}\n'
            '    <testcase classname="tests.test_touched" name="test_epsilon"/>\n'
            '  </testsuite>\n</testsuites>\n', encoding="utf-8")

    _report(first, "failed")
    _report(second, "passed")
    assert PR._read_report(first)[1] == "", PR._read_report(first)[1]
    ev = PR.predating_evidence(root, base, ["src.py"], [first, second])
    assert ev["status"] == PR.CLEAN, ev
    assert ev["predating_total"] == 2 and ev["predating_passed"] == 2, ev
    ev_rev = PR.predating_evidence(root, base, ["src.py"], [second, first])
    assert ev_rev["status"] == PR.LOSSES, ev_rev
    assert ev_rev["predating_passed"] == 1, ev_rev
    assert ev_rev["unexercised_nodes"] == [], ev_rev
    assert ev_rev["predating_failed"] == 1, ev_rev

    ev_bad = PR.predating_evidence(root, "0" * 40, ["src.py"], _run_pytest(root, "x.xml"))
    assert ev_bad["status"] == PR.UNEVALUATED, ev_bad
    assert "0" * 40 in " ".join(ev_bad["reasons"]) or "base" in " ".join(
        ev_bad["reasons"]).lower(), ev_bad["reasons"]


def _order_fixture(alpha: str, path) -> None:
    """One two-node report: `test_alpha` in a predating file as `alpha`, plus an authored node.

    `alpha` is `passed` or `failed`. The other node lives in `tests/test_touched.py`,
    which the caller puts on the round's own changed list, so the only predating node in
    the report is the one whose two records are under test.
    """
    case = ('    <testcase classname="tests.test_keep" name="test_alpha">\n'
            '      <failure message="boom"/>\n    </testcase>'
            if alpha == "failed" else
            '    <testcase classname="tests.test_keep" name="test_alpha"/>')
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n'
        '  <testsuite name="pytest" tests="2">\n'
        + case + '\n'
        '    <testcase classname="tests.test_touched" name="test_epsilon"/>\n'
        '  </testsuite>\n</testsuites>\n', encoding="utf-8")


def test_an_earlier_pass_cannot_mask_a_later_failure_for_the_same_node(tmp_path):
    """Reports arrive in run order and the LAST word about a node is the word.

    The gate runs the suite once and then re-runs a failing node's file serially, so
    `_tests_pass` receives the parallel report followed by the serial one, and the same
    node id can appear in both. The direction that would do damage is an early `passed`
    surviving a later `failed` -- a predating node the round broke reading as evidence
    for its own pass -- and it cannot happen, because the later write wins.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    first = root.parent / "parallel.xml"
    second = root.parent / "serial.xml"
    _order_fixture("passed", first)
    _order_fixture("failed", second)

    changed = ["src.py", "tests/test_touched.py"]
    ev = PR.predating_evidence(root, base, changed, [first, second])
    assert ev["status"] == PR.LOSSES, ev
    assert ev["predating_failed"] == 1, ev
    assert ev["predating_passed"] == 0, ev
    assert ev["loss_nodes"] == ["tests/test_keep.py::test_alpha"], ev


def test_a_parallel_failure_the_serial_rerun_cleared_reads_as_a_pass(tmp_path):
    """The other direction is deliberate: a re-run's pass supersedes the load failure.

    `parallel_only_failures` is the rung's own clause for a node that failed under xdist
    load and passed alone, and lineage must not turn that shape into a hole in the
    predating suite: the node RAN, twice, and finished green, so it belongs in
    `predating_passed` and not in the unexercised set the differential refuses on.
    Charging the first-run failure as well is a ruling this item owes, not a decision to
    smuggle in beside it.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    first = root.parent / "parallel.xml"
    second = root.parent / "serial.xml"
    _order_fixture("failed", first)
    _order_fixture("passed", second)

    changed = ["src.py", "tests/test_touched.py"]
    ev = PR.predating_evidence(root, base, changed, [first, second])
    assert ev["status"] == PR.CLEAN, ev
    assert ev["predating_passed"] == 1 and ev["predating_total"] == 1, ev
    assert ev["loss_nodes"] == [] and ev["unexercised_total"] == 0, ev
    # And the authored node is still excluded from every predating figure.
    assert ev["round_authored_nodes"] == 1, ev
    assert ev["round_authored_share"] == 0.5, ev


QUARANTINE_CANDIDATE = (
    HEADER + "@pytest.mark.skip(reason='flaked on the box 2026-11-28')\n"
             "def test_epsilon():\n    assert 1\n\n"
             "def test_delta():\n    assert 1\n")


def _quarantine_repo(tmp_path, extra_new_tests: int = 1):
    """Base = `BASE_FILES`; the round skips a predating test in a file it also edits.

    Returns (root, base, changed_paths, report). `tests/test_touched.py` is in the diff,
    holds the predating `test_epsilon` (now skipped) and the round's own `test_delta`;
    `tests/test_new.py` is wholly the round's.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    (root / "tests/test_touched.py").write_text(QUARANTINE_CANDIDATE, encoding="utf-8")
    (root / "tests/test_new.py").write_text(
        HEADER + "".join(f"def test_new_{i}():\n    assert {i}\n\n"
                         for i in range(extra_new_tests)), encoding="utf-8")
    _sh(root, "add", "-A")
    _sh(root, "commit", "-qm", "candidate")
    changed = ["tests/test_touched.py", "tests/test_new.py", "src.py"]
    return root, base, changed, _run_pytest(root, "quarantine.xml")


def test_the_quarantined_share_counts_predating_nodes_the_rounds_own_diff_excused(tmp_path):
    """Clause 1: the quarantined figure is the predating population this round excused.

    `tests/test_touched.py` is in the round's diff, so the lineage rule sets its nodes
    aside — and `test_epsilon` is a node the base commit already carried, which is what
    makes it QUARANTINED rather than merely round-authored. `test_delta`, in the same
    file, is the round's own. The distinction is the whole figure: count every node in a
    touched file and a round dilutes its own quarantine by writing tests in the files it
    already touched.
    """
    root, base, changed, report = _quarantine_repo(tmp_path, extra_new_tests=1)
    ev = PR.predating_evidence(root, base, changed, report)
    assert ev["predating_total"] == KEEP_NODES, ev          # tests/test_keep.py only
    assert ev["round_authored_nodes"] == 3, ev       # epsilon, delta (touched), new_0
    assert ev["quarantined_nodes"] == 1, ev                 # test_epsilon alone
    assert ev["quarantined_share"] == pytest.approx(1 / KEEP_NODES), ev
    # Over `predating_total`, NOT over `report_nodes` (9 here): the share a v2 trigger is
    # set against has to mean "what fraction of the predating suite went ungraded", and
    # the wider denominator would answer a question nobody asked.
    assert ev["quarantined_share"] != pytest.approx(1 / ev["report_nodes"]), ev
    # And it rides the durable event, which is the only place it outlives the round.
    event = PR.to_event(ev)
    assert event["quarantined_nodes"] == 1, event
    assert event["quarantined_share"] == pytest.approx(1 / KEEP_NODES), event


def test_the_quarantined_share_does_not_dilute_when_the_round_writes_more_tests(tmp_path):
    """Clause 1: writing tests cannot shrink the share of predating nodes excused.

    The same quarantine — one predating node, `test_epsilon` — with ten new tests in a
    new file instead of one. `quarantined_nodes` and `quarantined_share` are unchanged
    while `report_nodes` and `round_authored_share` both move, which is the property a
    measurable trigger needs: a round cannot make itself look less quarantining by
    adding tests beside the ones it quarantined.
    """
    root, base, changed, report = _quarantine_repo(tmp_path, extra_new_tests=10)
    ev = PR.predating_evidence(root, base, changed, report)
    assert ev["report_nodes"] == KEEP_NODES + 12, ev
    assert ev["quarantined_nodes"] == 1, ev
    assert ev["quarantined_share"] == pytest.approx(1 / KEEP_NODES), ev


def test_an_unreadable_report_blanks_the_quarantined_share_rather_than_zeroing_it(tmp_path):
    """Clause 1: a run that measured nothing publishes `None`, not `0`.

    The owed audit counts a null as 'did not run' and a zero as a measurement of nothing,
    so a blank that arrives as `0` silently converts an ungraded dimension into a
    perfectly clean one — the false zero `_unmeasured` exists to stop, now on the
    quarantine axis too.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    ev = PR.predating_evidence(root, base, ["src.py"], root.parent / "does-not-exist.xml")
    assert ev["status"] == PR.UNEVALUATED, ev
    assert ev["quarantined_nodes"] is None and ev["quarantined_share"] is None, ev
    event = PR.to_event(ev)
    assert event["quarantined_nodes"] is None, event
    assert event["quarantined_share"] is None, event
    assert 0 not in (event["quarantined_nodes"], event["quarantined_share"]), event


# ---------------------------------------------------------------------------
# THE FLOOR'S KEY SPACE (#4754).
#
# A loss floor is a set of node STRINGS and the `tests` rung grades a run by
# subtracting it: `excused` is the floor's `loss_nodes` unioned with the newest green
# run's hidden holes (`scripts/automod/gate.py:4542`) and `new_loss` is every node this
# run left unexercised that is not in `excused` (`gate.py:4544`). The only producer of
# the strings a floor must match is this module, which builds each id as
# `f"{rel}::{name}"` (`predating.py:516`) out of a junit `<testcase>`'s own `name`.
#
# Only a PERMANENT skip belongs on a floor. Recording an id excuses it for every round
# that follows, including the runs where the node does execute, so a node that skips on
# a condition that sometimes clears must stay off the floor and take the refusal. The
# node in tests/test_cited_identifier_verification.py that fetches the two frozen PR
# records is that case: it skips when api.github.com answers nothing to the run — no
# route, or the anonymous hourly budget spent — and its own docstring says a refusal is
# not evidence about a record (:336-358). It is deliberately not on the floor, so a
# round whose suite runs inside such a window is refused on it and the next round is
# not; that asymmetry is the rail working, and it is why the #4754 repair names four
# ids rather than every node the refusing run reported.
#
# That single fact is the mechanism behind the #4754 repair, and it fails silently: a
# permanent skip can be excused by recording its id on the floor, and if the id is
# spelled any other way the subtraction matches nothing — the store reports no problem
# and the hole stays open for every round that follows. Four such ids sat unrecorded
# while every round based at 034799c7 was refused on them; 18 refusals and ~10.1
# suite-hours of `tests` rung had gone by the time #4754 was confirmed, on an item whose
# own one action was a state-directory edit no round may take
# (`skills/automod-change-own-code/SKILL.md`, Boundaries: never hand-edit
# `~/.local/state/lloyd-automod/`). What belongs in the repo is the coverage that says
# what a floor key has to be, and what writing the wrong shape costs.
# ---------------------------------------------------------------------------

#: The four node ids #4754 recorded on the floor, copied byte-for-byte out of the
#: `tests` rung of `~/.local/state/lloyd-automod/rounds/SM_20261201_054004/gate.json`
#: under key `predating_unexercised_nodes`. That rung reported
#: `predating_new_unexercised_total: 4` and `predating_inherited_skips: 0` against a
#: floor whose `round_id` was `SM_20261130_093914` and whose `loss_nodes` held 33 — a
#: strict subset of those 37, so the residue was exactly these four and nothing else.
#: They skip because nothing on this box sets `LLOYD_CI`
#: (`tests/test_eval_ceiling_fields.py:67-91`), which is why no landing can retire them
#: by running them.
_CEIL = "tests/test_eval_ceiling_fields.py::"
FOUR_CEILING_SKIPS = [
    _CEIL + "test_baseline_carries_ceiling_label_agreement_and_normalized",
    _CEIL + "test_no_artifact_emits_ceiling_null_with_a_reason",
    _CEIL + "test_raw_values_unchanged_by_the_ceiling",
    _CEIL + "test_seed_side_anchorless_fields_present_and_unmodified",
]


def _landed_rows(round_id: str, commit: str) -> list[dict]:
    """The two ledger rows that make a landing SETTLE, as the live store writes them.

    `promoted` names the round and the commit; `settled` is the guardian's word that the
    observation window closed on it. `predating.landed_round_ids` requires both, so a
    round under observation cannot move the floor.
    """
    return [{"round_id": round_id, "event": "promoted", "commit": commit},
            {"event": "settled", "commit": commit}]


def test_a_floor_key_that_is_not_the_reports_own_spelling_excuses_nothing(tmp_path):
    """Clause 1: a floor key must be the BARE `<file>::<test>` id the report produces.

    A class-encapsulated test arrives as `classname="tests.test_form.TestGated"` with
    `name="test_gated_one"`, and `predating_evidence` publishes it as
    `tests/test_form.py::test_gated_one` — the class lives in the classname, and the id
    is `f"{rel}::{name}"` (`predating.py:516`), so it is dropped. That is the key space
    a floor is subtracted against.

    The two wrong spellings below are the ones a hand repair reaches for, because both
    are what a terminal shows: the dotted nodeid and the `Class::`-segmented form. Each
    is a perfectly well-formed string, `write_floor` accepts it, `load_floor` calls the
    floor usable, and the rung's set difference never matches the node — so the repair
    reads as done, the hole stays open, and the next 18 rounds pay for it. `write_floor`
    cannot catch this, because catching it needs the run's report, which the store never
    sees. That is why this assertion sits on the report side of the seam.
    """
    root, base = _mkrepo(tmp_path, {
        "tests/test_form.py": HEADER + (
            "@pytest.mark.skip(reason='needs LLOYD_CI, set nowhere on this box')\n"
            "class TestGated:\n    def test_gated_one(self):\n        assert 1\n"),
        "conftest.py": "import pytest\n",
    })
    ev = PR.predating_evidence(root, base, ["src.py"], _run_pytest(root, "floorform.xml"))
    reported = ev["unexercised_nodes"]
    assert reported == ["tests/test_form.py::test_gated_one"], reported

    wrong = ["tests/test_form.py::TestGated::test_gated_one",
             "tests.test_form.TestGated.test_gated_one"]
    for i, spelling in enumerate(wrong):
        state = tmp_path / f"state-{i}"
        PR.write_floor(state, round_id="SM_FORM", loss_nodes=[spelling],
                       absent_files=[], reason="hand repair")
        floor = PR.load_floor(state)
        assert floor["usable"] is True, floor            # the store cannot tell
        assert reported[0] not in floor["loss_nodes"], spelling
        # And the store is not merely storing it oddly: the id it holds is the wrong one.
        assert floor["loss_nodes"] == [spelling], floor


def test_recording_a_permanent_skip_clears_the_residue_and_the_floor_holds(tmp_path):
    """Clauses 1-2: what the store must do for the #4754 repair to work, and keep working.

    Three legs, all through the real writer and the real reader, because the repair's
    durability claim is about `reconcile` and nothing else.

    * Before: a floor missing the four leaves EXACTLY those four as the residue a
      successor is refused on — the shape of all 18 refusals.
    * After: adding them leaves nothing, and the recorded `round_id` survives two
      consecutive `reconcile` calls. That second part is what makes the edit durable
      rather than one-round: `reconcile` only replays landed rounds NEWER than the
      floor's own `round_id` (`predating.py:1146`), so changing the id would put the
      floor back on a path that replays every retirement on record.
    * Shape: the stored payload keeps the five keys a usable floor has — `write_floor`
      builds the payload itself, so it cannot introduce the `*_truncated` key that would
      send the next reader down the SEED arm (see the test below) — and every key stays a
      single-`::` id, the form the report side of the seam produces.
    """
    state = tmp_path / "state"
    rows = _landed_rows("SM_20261130_093914", "c" * 40)
    recorded = ["tests/test_other.py::test_a", "tests/test_other.py::test_b"]
    published = sorted(set(recorded) | set(FOUR_CEILING_SKIPS))

    PR.write_floor(state, round_id="SM_20261130_093914", loss_nodes=recorded,
                   absent_files=[], reason="the floor as recorded, 2 of 6")
    before = PR.reconcile(state, rows)
    assert before["loss_nodes"] == recorded, before
    assert sorted(set(published) - set(before["loss_nodes"])) == FOUR_CEILING_SKIPS, before

    out = PR.write_floor(state, round_id=before["round_id"],
                         loss_nodes=sorted(set(recorded) | set(FOUR_CEILING_SKIPS)),
                         absent_files=before["absent_files"],
                         reason="#4754: recorded four permanent LLOYD_CI skips")
    assert out["usable"] is True, out
    assert len(out["loss_nodes"]) == 6, out
    assert sorted(set(published) - set(out["loss_nodes"])) == [], out
    assert all(n.count("::") == 1 for n in out["loss_nodes"]), out

    first, second = PR.reconcile(state, rows), PR.reconcile(state, rows)
    assert first["loss_nodes"] == published, first
    assert second["loss_nodes"] == published, second
    assert second["round_id"] == "SM_20261130_093914", second
    raw = json.loads(PR.floor_path(state).read_text(encoding="utf-8"))
    assert sorted(raw) == ["absent_files", "loss_nodes", "reason", "round_id",
                           "schema"], sorted(raw)
    assert raw["schema"] == 1 and raw["absent_files"] == [], raw


def test_a_truncated_flag_on_the_floor_unuses_it_and_the_seed_arm_buries_the_round_id(
        tmp_path):
    """Clause 2: the one key a hand repair must never add, and what adding it really costs.

    `load_floor` refuses a floor carrying `loss_nodes_truncated` or
    `absent_files_truncated` (`predating.py:913`) — a truncated set cannot support a
    subset test — and an unusable floor sends `reconcile` down its SEED arm
    (`predating.py:1135-1143`), which rewrites the file from the newest LANDED round's
    durable event, `round_id` included. So a repair that shortens a long list and admits
    shortening it does not just stop working: it replaces the floor's audit identity,
    which is the id every refusal line since has named, with some later round's. The
    refusal the fleet was reading said `differential against SM_20261130_093914`; after
    this leg it would name a round nobody was talking about.

    That is the reason #4754's edit goes through `write_floor` rather than an edit of the
    bytes: its payload has exactly the five keys a usable floor has, so the key that
    unuses the store cannot be introduced by the writer at all.
    """
    state = tmp_path / "state"
    PR.write_floor(state, round_id="SM_20261130_093914",
                   loss_nodes=FOUR_CEILING_SKIPS, absent_files=[],
                   reason="the four recorded, 4 of 4")
    path = PR.floor_path(state)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["loss_nodes_truncated"] = True
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    unusable = PR.load_floor(state)
    assert unusable["usable"] is False, unusable
    assert "truncated" in unusable["reason"], unusable
    assert unusable["loss_nodes"] == [], unusable

    seeder = {"round_id": "SM_LATER", "rung": "tests", "ok": True,
              "predating_status": PR.LOSSES, "predating_total": 9,
              "predating_unexercised_nodes": ["tests/test_other.py::test_a"],
              "predating_absent_files": [],
              "predating_quarantined_unexercised_nodes": [],
              "predating_quarantined_absent_files": []}
    seeded = PR.reconcile(state, [seeder, *_landed_rows("SM_LATER", "d" * 40)])
    assert seeded["round_id"] == "SM_LATER", seeded
    assert seeded["loss_nodes"] == ["tests/test_other.py::test_a"], seeded
    assert not [n for n in seeded["loss_nodes"]
                if "test_eval_ceiling_fields" in n], seeded


# ---------------------------------------------------------------------------
# THE PREDATING-LOSS FLOOR outlives the round that wrote it, so what may retire a
# record from it is narrower than what one round may excuse for its own count
# (#4678 clause 3, #4742).
#
# `tests/test_eval_ceiling_fields.py` carries four nodes that skip by a commit that
# LANDED (`c7597be2`): the skip reason says "retrieval eval needs a live engine and
# LLOYD_CI=1; nothing sets LLOYD_CI on this box", which is a permanent skip here, not
# a transient one. The round that edited that file — SM_20261130_093914 — published
# those four as `predating_retired_nodes` with reason "… is in this round's diff, so
# its nodes are quarantined and no longer predating evidence", `apply_retirement`
# honoured the record because it had a reason, and the floor shrank from 37 forbidden
# nodes to 33. Every round based on that commit has been refused at the `tests` rung
# for those same four as "newly forbidden" since — `predating_inherited_skips: 0`,
# `predating_floor_round: SM_20261130_093914`, round SM_20261201_054004 among them.
# The real ids are the fixtures below because a fix to that hole has to be pinned
# against the node ids that are actually being refused.
# ---------------------------------------------------------------------------

CEILING_FILE = "tests/test_eval_ceiling_fields.py"
CEILING_NODES = [
    f"{CEILING_FILE}::test_baseline_carries_ceiling_label_agreement_and_normalized",
    f"{CEILING_FILE}::test_no_artifact_emits_ceiling_null_with_a_reason",
    f"{CEILING_FILE}::test_raw_values_unchanged_by_the_ceiling",
    f"{CEILING_FILE}::test_seed_side_anchorless_fields_present_and_unmodified",
]
#: The quarantine reason SM_20261130_093914 really published for those four nodes,
#: byte-for-byte in shape: `retirements` prefixed the file to `RETIRE_QUARANTINED`.
POISON_REASON = f"{CEILING_FILE} {PR.RETIRE_QUARANTINED}"
#: The 33 nodes the poisoned floor still forbids, stand-ins for the real residue.
OTHER_HOLES = [f"tests/test_other_{i}.py::test_hole_{i}" for i in range(33)]


def _floor(round_id: str, loss_nodes: list[str], absent_files: list[str] = ()) -> dict:
    """A usable loss floor in the shape `load_floor` returns."""
    return {"usable": True, "round_id": round_id, "loss_nodes": list(loss_nodes),
            "absent_files": list(absent_files), "reason": "seeded"}


def _tests_event(round_id: str, *, unexercised, hidden, retired, ok=True) -> dict:
    """One durable `rung=tests` row: the hole lists, the retirements, and their green.

    `predating_quarantined_unexercised_nodes` is written always, empty included, because
    that is what `predating.to_event` writes, and because a row that omits it is the
    row `quarantine_poison` must refuse to read as evidence of anything.
    """
    return {"round_id": round_id, "rung": "tests", "ok": ok,
            "predating_status": PR.LOSSES,
            "predating_total": len(unexercised) or 1,
            "predating_unexercised_nodes": list(unexercised),
            "predating_absent_files": [],
            "predating_quarantined_unexercised_nodes": list(hidden),
            "predating_quarantined_absent_files": [],
            "predating_retired_nodes": list(retired)}


def test_a_quarantined_floor_node_the_run_saw_skip_is_never_retired(tmp_path):
    """Clause 1: a node the run SKIPPED stays forbidden, whatever its file's line does.

    `tests/test_touched.py` is in this round's diff and its predating node
    `test_epsilon` carries a committed `@pytest.mark.skip` — the exact shape of the four
    `LLOYD_CI` skips above. Quarantine hides that skip from `unexercised_nodes` (the
    lineage loop sets a touched file aside before the list is built), so #4678's node leg
    saw "not unexercised, not failed, my file was touched" and retired it. A file in the
    diff makes its nodes unanswerable as predating EVIDENCE; it does not make a hole the
    run observed stop being a hole, and the floor is the only place a quarantined skip is
    ever written down again.
    """
    root, base, changed, report = _quarantine_repo(tmp_path, extra_new_tests=1)
    epsilon = "tests/test_touched.py::test_epsilon"
    ev = PR.predating_evidence(root, base, changed, report, watch={epsilon})
    assert epsilon not in ev["unexercised_nodes"], ev
    assert ev["quarantined_unexercised_nodes"] == [epsilon], ev
    assert ev["watched"][epsilon] == "skipped", ev
    recs = PR.retirements(ev, _floor("SEEDER", [epsilon]))
    assert recs == [], f"a skipped node was retired: {recs}"
    # And the reason is not merely absent from the record list: publishing it at all is
    # what poisoned the floor, because `apply_retirement` honours any non-empty reason.
    assert not [r for r in recs if r.get("kind") == "node"], recs


def test_a_vanished_floor_node_in_a_file_the_round_edited_is_not_retired_either(tmp_path):
    """Clause 1's other half: absence from the report is still not an observation.

    The same node, now deleted outright by the round's own edit. It is nowhere in the
    report, so nothing says it ran; #4678 retired it on the quarantine reason anyway.
    `retirements` leaves the ban in place for a node it cannot say anything about, which
    is the same polarity the untouched-file case has always had (#4678 clause 3: green
    alone advances nothing).
    """
    root, base, changed, report = _quarantine_repo(tmp_path, extra_new_tests=1)
    epsilon = "tests/test_touched.py::test_epsilon"
    ev = PR.predating_evidence(root, base, changed, report,
                               watch={"tests/test_touched.py::test_gone"})
    assert ev["watched"] == {}, ev            # the node is nowhere in the report
    assert ev["quarantined_unexercised_nodes"] == [epsilon], ev
    assert PR.retirements(ev, _floor("SEEDER", ["tests/test_touched.py::test_gone"])) == []


def test_a_ledger_retirement_on_quarantine_grounds_cannot_shrink_a_floor(tmp_path):
    """Clause 2: the SECOND write surface — a reason already in the ledger is replayed.

    `reconcile` advances the floor by replaying `predating_retired_nodes` of every landed
    round newer than the floor's own, so a fix that only stops `retirements` minting the
    record leaves every record it ever minted live: the poisoned row outlives any floor
    whose `round_id` rotates out. Hence the guard on the consumer too.

    The file leg is deliberately untouched and asserted unchanged: an absent test FILE
    never reappears in a successor's loss list (`_loss_files` needs a predating node to
    carry it), so the floor is that file's only record and a round that edited it is the
    only witness — there, the quarantine reason is the whole mechanism (#4678 clause 3).
    """
    out, applied = PR.apply_retirement(_floor("SEEDER", CEILING_NODES,
                                              ["tests/test_old.py"]), [
        {"kind": "node", "id": CEILING_NODES[0], "reason": POISON_REASON},
        {"kind": "node", "id": CEILING_NODES[1], "reason": PR.RETIRE_PASSED},
        {"kind": "file", "id": "tests/test_old.py",
         "reason": f"tests/test_old.py {PR.RETIRE_QUARANTINED}"},
    ])
    # Of the four, only the one retired as `ran and passed in this run` comes off; the
    # quarantine record's node is still forbidden, and the floor keeps its order.
    assert out["loss_nodes"] == [CEILING_NODES[0], CEILING_NODES[2],
                                 CEILING_NODES[3]], out
    assert out["absent_files"] == [], "the file leg changed, and it was not up for it"
    # The refusal is visible as a refusal, not silent: the quarantine record is the one
    # of the three that is absent from what was applied.
    assert [r["id"] for r in applied] == [CEILING_NODES[1], "tests/test_old.py"], applied


def test_a_poisoned_floor_heals_from_the_durable_ledger_alone(tmp_path):
    """Clause 3: 33 -> 37 with the round_id kept, from the ledger and no hand edit.

    The live store reads `round_id: SM_20261130_093914`, `loss_nodes: 33`, reason
    "advanced by 4 retirement record(s) of SM_20261130_093914". That same round's durable
    row contradicts the shrink by itself: it publishes those four ids in
    `predating_quarantined_unexercised_nodes` — the run recorded them as not running —
    while retiring them as "no longer predating evidence". So `reconcile` re-admits a node
    a landed round retired on quarantine grounds while its own row says it did not run.

    The `round_id` is KEPT, which the owed repair also insists on: `reconcile` replays the
    retirements of every landed round NEWER than the floor's, so moving the id backwards
    would replay every retirement on record, and moving it forwards would replay none of
    them and freeze whatever else the ledger holds.
    """
    state = tmp_path / "state"
    poison = [{"kind": "node", "id": n, "reason": POISON_REASON} for n in CEILING_NODES]
    rows = [_tests_event("SM_20261130_093914", unexercised=OTHER_HOLES,
                         hidden=CEILING_NODES, retired=poison),
            *_landed_rows("SM_20261130_093914", "aaaaaaaa")]
    PR.write_floor(state, round_id="SM_20261130_093914", loss_nodes=OTHER_HOLES,
                   absent_files=[],
                   reason="advanced by 4 retirement record(s) of SM_20261130_093914")

    out = PR.reconcile(state, rows)
    assert len(out["loss_nodes"]) == 37, len(out["loss_nodes"])
    assert sorted(n for n in out["loss_nodes"] if n.startswith(CEILING_FILE)) == \
        sorted(CEILING_NODES), out
    assert out["round_id"] == "SM_20261130_093914", out
    # The WHY is read where it is written: `load_floor` returns its own summary
    # ("recorded by the durable event of …") for `reason`, so the returned figure can never
    # show the heal's account of itself, and the floor file is the record a later reader
    # actually has.
    stored = json.loads((state / PR.FLOOR_FILENAME).read_text())
    assert stored["round_id"] == "SM_20261130_093914", stored
    assert "re-admitted 4 node(s)" in stored["reason"], stored["reason"]
    assert "SM_20261130_093914" in stored["reason"], stored["reason"]

    # Idempotent: the heal reads the ledger, and the ledger has not changed — so the second
    # reconcile writes nothing at all, in any field, including the reason.
    again = PR.reconcile(state, rows)
    assert len(again["loss_nodes"]) == 37, again
    assert json.loads((state / PR.FLOOR_FILENAME).read_text()) == stored, again


def test_the_heal_does_not_undo_a_retirement_a_later_round_earned(tmp_path):
    """Clause 3's edge: a node re-run and PASSED downstream is not dragged back in.

    Same poisoned floor, plus a later landed round whose own row retires one of the four
    with `RETIRE_PASSED` — the one observation that legitimately leaves a floor record
    behind. The heal re-admits the other three and leaves that one alone, so closing the
    poison cannot turn the floor into a one-way ratchet that nothing can ever shrink.
    """
    state = tmp_path / "state"
    rows = [
        _tests_event("SM_20261130_093914", unexercised=OTHER_HOLES,
                     hidden=CEILING_NODES,
                     retired=[{"kind": "node", "id": n, "reason": POISON_REASON}
                              for n in CEILING_NODES]),
        *_landed_rows("SM_20261130_093914", "aaaaaaaa"),
        _tests_event("SM_LATER", unexercised=OTHER_HOLES, hidden=[],
                     retired=[{"kind": "node", "id": CEILING_NODES[0],
                               "reason": PR.RETIRE_PASSED}]),
        *_landed_rows("SM_LATER", "bbbbbbbb"),
    ]
    PR.write_floor(state, round_id="SM_20261130_093914", loss_nodes=OTHER_HOLES,
                   absent_files=[], reason="seeded")
    out = PR.reconcile(state, rows)
    assert len(out["loss_nodes"]) == 36, out["loss_nodes"]
    assert CEILING_NODES[0] not in out["loss_nodes"], out
    assert all(n in out["loss_nodes"] for n in CEILING_NODES[1:]), out


def test_the_poison_replay_that_would_re_shrink_a_floor_is_refused(tmp_path):
    """Clause 2 through `reconcile`: the bad row cannot re-poison a healed floor.

    The floor here is un-poisoned and sits at an OLDER round, so the poison row IS newer
    and `reconcile` does replay it — which is the path a hand repair of `loss_nodes`
    alone would fall back out of the moment the floor's `round_id` rotated. `apply_retirement`
    refuses the reason, so the four nodes stay forbidden and the heal has nothing to add.
    """
    state = tmp_path / "state"
    rows = [_tests_event("SM_20261130_093914", unexercised=OTHER_HOLES,
                         hidden=CEILING_NODES,
                         retired=[{"kind": "node", "id": n, "reason": POISON_REASON}
                                  for n in CEILING_NODES]),
            *_landed_rows("SM_20261130_093914", "aaaaaaaa")]
    PR.write_floor(state, round_id="SM_OLD", loss_nodes=[*OTHER_HOLES, *CEILING_NODES],
                   absent_files=[], reason="seeded")
    out = PR.reconcile(state, rows)
    assert len(out["loss_nodes"]) == 37, out["loss_nodes"]
    assert out["round_id"] == "SM_OLD", out


def test_a_floor_node_the_run_ran_green_is_still_retired(tmp_path):
    """Clause 4: the floor still advances on the one observation that earns it.

    The round adds a test to a predating file WITHOUT touching the predating node in it,
    and the floor forbids five untouched nodes, that predating node, and one node of a
    file that is gone from the report entirely. The six the run saw PASS are retired, each
    with `RETIRE_PASSED`; the seventh stays, because nothing in the run speaks for it.
    Credit is therefore not lost for a node inside a quarantined file — which is what
    #4678's node quarantine was wrongly taking away — while the floor still only ever
    shrinks by observation and never by inference.
    """
    root, base = _mkrepo(tmp_path, BASE_FILES)
    (root / "tests/test_touched.py").write_text(
        HEADER + "def test_epsilon():\n    assert 1\n    assert 2\n"
                 "    assert 3\n    assert 4\n\ndef test_round_own():\n    assert 1\n",
        encoding="utf-8")
    _sh(root, "add", "-A")
    _sh(root, "commit", "-qm", "candidate")
    report = _run_pytest(root, "advance.xml")
    changed = ["tests/test_touched.py"]
    # Node ids as the store carries them: `<file>::<junit name>`, with no class segment —
    # `TestGamma.test_in_class` is `tests/test_keep.py::test_in_class` on the floor.
    keep = [f"tests/test_keep.py::{n}" for n in
            ("test_alpha", "test_beta", "test_in_class",
             "test_delta[1]", "test_delta[2]")]
    epsilon = "tests/test_touched.py::test_epsilon"
    gone = "tests/test_gone.py::test_old"

    ev = PR.predating_evidence(root, base, changed, report,
                               watch={*keep, epsilon, gone})
    assert ev["status"] == PR.CLEAN, ev
    # `predating_total` counts only the untouched file: quarantine takes the round's own
    # file out of the predating population, and that is the figure the rung's share is
    # taken over. It is not the floor's population — epsilon is on the floor below, and
    # whether it may come off is a separate question with a separate answer.
    assert ev["predating_total"] == KEEP_NODES, ev
    assert ev["unexercised_nodes"] == [], ev
    assert ev["quarantined_unexercised_nodes"] == [], ev   # epsilon RAN, in a touched file
    assert ev["watched"][epsilon] == "passed", ev          # and the run says so

    recs = PR.retirements(ev, _floor("SEEDER", [*keep, epsilon, gone]))
    assert {r["id"] for r in recs} == {*keep, epsilon}, recs
    assert all(r["reason"] == PR.RETIRE_PASSED for r in recs), recs
    assert gone not in {r["id"] for r in recs}, recs

    # And the retirement actually shrinks a real floor, by exactly those six records.
    out, applied = PR.apply_retirement(_floor("SEEDER", [*keep, epsilon, gone]), recs)
    assert out["loss_nodes"] == [gone], out
    assert len(applied) == 6, applied
