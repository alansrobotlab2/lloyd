"""Whose run is the `tests` rung reading? The parser that answered "a child's" (#2251).

`rung_tests` gets its counts from `_parse_pytest_summary(run's whole output)`, and
until #2251 those were five independent `re.search` calls over that text — FIRST
match wins, anywhere in it. A red test can put ANOTHER pytest run's summary line in
that output: 56 test files spawn a child pytest and 35 assertions across 8 of them
interpolate the child's tail (`{text[-1500:]}`), which pytest then echoes verbatim
under `Captured stdout call` — at LINE START, looking exactly like a summary line.
Round `SM_20261005_175752`'s first gate was refused with
`only 24 tests collected (floor 1000) — did the round delete tests?` for that reason:
24 was `12 passed + 1 failed + 1 xfailed + 10 skipped`, the CHILD's totals, and its
sibling rounds on the same base recorded collected in the 16,000s.

So the property this file pins is not "the numbers are right" but "the numbers are
from ONE run — the one the rung started". The anchor is the last summary-shaped line
(`_PYTEST_SUMMARY_LINE_RE`), and all five counts are read out of that one line,
because a rung holding `passed 16200 / tests_skipped 10` is holding two runs and no
floor check can see it.

Four nodes cross the real seam instead of describing it: `test_the_real_serial_run_and_a_child_summary_inside_it`
and `test_the_real_parallel_run_the_rung_actually_uses` spawn a real pytest over a real
throwaway tree whose red node runs a real child pytest, and parse the parent's actual
bytes; `test_a_nested_child_that_prints_its_own_collection_report` does the same with
the child NOT run under `-q`, which is the one shape the summary-line anchor cannot
defuse alone; and
`test_the_vault_guard_probe_derives_its_denominator_from_the_same_one_line` parses the
same output through the parser `scripts/automod/vault_guards.py` shares by reference
(`_gate_tools`, :190-192) and recomputes the `ran` denominator that file derives at
:585 — the one consumer outside the gate a mis-parse can turn into "this probe ran two
tests" when it ran none. The rest are fixture text, whose shape was copied out of that
measured output rather than invented — see `_collision_text`.

The last node is #2251 clause 6 and is not about parsing: it re-derives the refusal
this item was filed from out of committed vault bytes, because the state file those
numbers were read out of is rewritten by the next gate run.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

from app import paths
from scripts.automod import gate as G
from scripts.automod import predating as PR

#: The witness's own dated name, and the mirror it must not overwrite — the same
#: route tests/test_failure_ledger_witness.py uses for two other witnesses, so the
#: node runs wherever the real vault is readable, including under the gate's round
#: home (whose `obsidian` is a symlink to it) and with no `skipif` to hide behind.
WITNESS_MIRROR_NAME = "gate.json"


def _vault_data() -> "Path":
    return paths.VAULT_ROOT / "backlog" / "data"


# ---------------------------------------------------------------------------
# The collision, as the real run prints it
# ---------------------------------------------------------------------------

#: The child's own summary — the numbers that must never reach the rung. Verbatim
#: from #2251's clause 1, and smaller than the parent's on every count the rung
#: reads but one, so a leak shows up as a floor refusal rather than as a number that
#: happens to look plausible. (`xfailed` is 1 on both sides, which is why the node
#: for clause 1 asserts four counts and not one.)
CHILD_SUMMARY = "12 passed, 1 xfailed, 1 failed, 10 skipped in 31.20s"

#: The parent's own summary, and the line that must win. `5 + 16200 + 1 + 34` is the
#: `collected` this fixture has to produce; note the counts are in pytest's own order
#: (failed, passed, xfailed, skipped), not the order the old code searched them in.
PARENT_SUMMARY = "5 failed, 16200 passed, 1 xfailed, 34 skipped in 745.26s"


def _collision_text(child: str = CHILD_SUMMARY, parent: str = PARENT_SUMMARY,
                    tail: str = "") -> str:
    """A whole `-q` run's output: CHILD printed inside the failure report, PARENT last.

    Not an invented shape. Measured from a real run of a real test that spawns a
    child pytest and prints its tail: pytest renders the assertion's continuation
    lines with an `E   ` prefix, but a failing test's CAPTURED STDOUT is echoed
    unprefixed, so the child's summary stands at column 0 — which is exactly the
    position the old unanchored `re.search` could not tell from the parent's.
    """
    return (
        "....................                                             [100%]\n"
        "=================================== FAILURES ===================\n"
        "_______________ test_the_parallel_rung_reports_the_pins ______________\n"
        "\n"
        "    def test_the_parallel_rung_reports_the_pins():\n"
        "        res = subprocess.run(_link_probe_command(True), ...)\n"
        "        print((res.stdout + res.stderr)[-1500:])\n"
        ">       assert link.is_symlink(), f\"no link was created:\\n{text[-1500:]}\"\n"
        "E       AssertionError: no link was created:\n"
        "E       assert False\n"
        "\n"
        "tests/test_gate_parallel_tests.py:804: AssertionError\n"
        "----------------------------- Captured stdout call -------------------\n"
        f"{child}\n"
        f"{tail}"
        "=========================== short test summary info ====================\n"
        "FAILED tests/test_gate_parallel_tests.py::test_the_parallel_rung_reports_the_"
        "pins - AssertionError\n"
        f"{parent}\n")


def test_the_fixture_is_the_shape_that_actually_bites():
    """The negative control for every fixture-based node below: read the SAME text the
    way the rung used to, and it reports the child.

    Without this, a green parse of a friendly fixture would prove nothing, so the
    first assertion here is that the adversarial part is present — the FIRST
    `N passed` in the text belongs to the child, and the child's totals differ from
    the parent's on all five counts the rung reads.
    """
    text = _collision_text()
    assert G._pytest_summary_block(text) == PARENT_SUMMARY, (
        "the anchor has to land on the LAST summary-shaped line, which is the "
        "parent's; the child's line is above it in the same text")
    for pattern, child_value in ((r"(\d+) passed", "12"), (r"(\d+) failed", "1"),
                                 (r"(\d+) xfailed", "1"), (r"(\d+) skipped", "10")):
        assert re.search(pattern, text).group(1) == child_value, (
            f"{pattern}: the fixture stopped being adversarial — the first match in "
            f"it is no longer the child's, so the nodes below prove nothing")


def test_the_parent_run_wins_over_a_child_summary_in_its_failure_text():
    """Clause 1. The clause-1 fixture, parsed the way `rung_tests` parses it."""
    got = G._parse_pytest_summary(_collision_text())
    assert got["passed"] == 16200, got
    assert got["failed"] == 5, got
    assert got["xfailed"] == 1, got
    assert got["tests_skipped"] == 34, got
    assert got["errors"] == 0, got


def test_every_count_comes_from_that_one_block_not_from_an_earlier_one():
    """Clause 2. A leak does not have to be all five counts: the danger is a dict that
    mixes runs, because `passed 9000 / errors 3` from two runs still clears every
    floor. So the child here disagrees with the parent on ALL FIVE counts the rung
    reads — errors, failed, passed, xfailed, skipped — and each key is asserted
    separately.
    """
    child = "3 errors, 2 failed, 9 passed, 2 xfailed, 7 skipped in 4.10s"
    parent = "1 error, 4 failed, 9000 passed, 9 xfailed, 34 skipped in 61.00s (0:01:01)"
    got = G._parse_pytest_summary(_collision_text(child=child, parent=parent))
    assert (got["failed"], got["errors"], got["passed"], got["xfailed"],
            got["tests_skipped"]) == (4, 1, 9000, 9, 34), got
    for key, child_value in (("errors", 3), ("failed", 2), ("passed", 9),
                             ("xfailed", 2), ("tests_skipped", 7)):
        assert got[key] != child_value, f"{key}: read {child_value} from the child run"
    # The ` (0:01:01)` wall-clock tail is not decoration in this node: pytest's
    # `format_session_duration` only prints it past 60 seconds, and a real suite run
    # here takes ~750 s, so an anchor that cannot read it matches NOTHING and every
    # round is refused for having collected zero tests.
    assert got["collected"] == 1 + 4 + 9000 + 9 + 34, got


def test_the_duration_form_pytest_actually_writes_is_recognised():
    """The ` in <duration>` tail is the anchor, so it is pinned against pytest's own
    formatter rather than against a hand-typed string: under a minute it is
    `745.26s`, past a minute `745.26s (0:12:25)`, past an hour `3725.00s (1:02:05)`.
    A summary line the anchor misses is read as a run that collected nothing.
    """
    from _pytest.terminal import format_session_duration

    for seconds in (0.5, 59.0, 61.0, 745.26, 3725.0):
        duration = format_session_duration(seconds)
        line = f"5 failed, 16200 passed, 1 xfailed, 34 skipped in {duration}"
        assert G._pytest_summary_block(line) == line, (
            f"{duration}: pytest's own summary line at {seconds}s is not recognised "
            f"as a summary line by _PYTEST_SUMMARY_LINE_RE")
        got = G._parse_pytest_summary(line)
        assert (got["passed"], got["failed"], got["tests_skipped"]) == (16200, 5, 34)


def test_collected_is_a_figure_pytest_emitted_never_a_sum_of_failure_prose():
    """Clause 3. Three cases, in the order the parser tries them.

    1. A run whose output has a collection report (`collected N items` — `-q`, the
       shape this rung uses, prints none, and that absence is the reason the prose
       sum was the only live path for as long as the floor existed): pytest's own
       figure wins, and it is the FIRST one, because pytest writes it in its header
       before any test has echoed anything. A child's `collected 7 items`, echoed in
       a captured section afterwards, cannot answer for the parent.
    2. No collection report at all (`-q`): `collected` is derived from the run's own
       summary line, and clearing `PYTEST_MIN_COLLECTED` is that derivation's job.
    3. Numbers that exist ONLY in failure prose, with no summary line and no
       collection report: `collected` stays 0. That is the case the old fallback
       turned into a number, and it is the one the floor must not be able to pass.
    """
    header = ("============================= test session starts =================\n"
              "collected 16300 items\n\n")
    assert G._parse_pytest_summary(header + _collision_text())["collected"] == 16300

    with_child_report = header + _collision_text(tail="collected 7 items\n")
    assert G._parse_pytest_summary(with_child_report)["collected"] == 16300, (
        "the child's collection report is echoed after the parent's header, so the "
        "parent's is the FIRST figure in the text and the only one that is its own")

    derived = G._parse_pytest_summary(_collision_text())
    assert derived["collected"] == 5 + 16200 + 1 + 34, derived
    assert derived["collected"] >= G.PYTEST_MIN_COLLECTED, (
        f"the floor is {G.PYTEST_MIN_COLLECTED}; a real suite run must clear it from "
        f"its own summary line, and 24 (the child's sum) must not be able to")

    prose_only = ("FAILED tests/test_gate_parallel_tests.py::test_pins - "
                  "AssertionError: the child reported\n"
                  "12 passed, 1 xfailed, 1 failed, 10 skipped\n")
    assert G._parse_pytest_summary(prose_only) == {
        "passed": 0, "failed": 0, "errors": 0, "xfailed": 0, "tests_skipped": 0,
        "collected": 0, "pin_findings": []}, (
        "counts quoted in failure prose are a quotation, not a run — summing them is "
        "what let a child's 24 satisfy a 1000-test floor")


def _throwaway_tree(root: Path, *, child_quiet: bool = True) -> Path:
    """A tree with 6 tests: one red node that RUNS a real child pytest over
    `tests/test_child.py` (2 tests) and prints its tail, 3 green neighbours.

    The parent therefore really reports `1 failed, 5 passed` while its captured
    stdout carries a real child `2 passed in ...` — the same two-run collision,
    produced by pytest rather than written by me, and with the child's `passed`
    (2) below the parent's (5) so a leak cannot hide behind a matching number.

    `child_quiet=False` drops `-q` from the CHILD's command, which is what a test
    that wants to read a child's report actually does: that child then prints a
    header with its own `collected 2 items`, and it is the one shape the
    summary-line anchor cannot defuse on its own. Both forms are spawned here, so
    neither seam is described rather than exercised.
    """
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_child.py").write_text(
        "def test_child_one():\n    assert True\n\n"
        "def test_child_two():\n    assert True\n", encoding="utf-8")
    quiet = "'-q'," if child_quiet else ""
    (root / "tests" / "test_parent.py").write_text(
        "import pathlib\nimport subprocess\nimport sys\n\n"
        "def test_a_pin_did_not_run():\n"
        "    d = pathlib.Path(__file__).parent\n"
        "    res = subprocess.run(\n"
        f"        [sys.executable, '-m', 'pytest', {quiet}\n"
        "         '-p', 'no:cacheprovider',\n"
        "         str(d / 'test_child.py')], capture_output=True, text=True,\n"
        "        timeout=300)\n"
        "    print((res.stdout + res.stderr)[-1500:])\n"
        "    assert False, 'the pin did not run'\n\n"
        "def test_green_one():\n    assert True\n\n"
        "def test_green_two():\n    assert True\n\n"
        "def test_green_three():\n    assert True\n", encoding="utf-8")
    return root


def _run_pytest(tree: Path, *extra: str, quiet: bool = True,
                mark: str | None = None) -> str:
    """Run pytest the way the rungs invoke it: `-q`, plus `-m <mark expr>`.

    `quiet=False` drops the parent's own `-q`, which is how a caller that wants
    pytest's header (and its `collected N items` line) asks for one.
    """
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *(["-q"] if quiet else []),
         "-m", mark if mark is not None else G.TESTS_MARK_EXPR,
         "-p", "no:cacheprovider", *extra, "tests/"],
        cwd=str(tree), capture_output=True, text=True, timeout=600, check=False)
    assert done.returncode != 0, (
        "the fixture tree was supposed to have a red node:\n"
        + done.stdout + done.stderr)
    return done.stdout + done.stderr


def test_the_real_serial_run_and_a_child_summary_inside_it(tmp_path):
    """The seam, end to end: a real `-q` run of a real tree whose red node spawns a
    real child pytest, parsed by the rung's own function.

    Three things are asserted, and the third is the one the #2251 triage measured
    and the item asked to be written down: `pytest -q` prints NO
    `collected N items` line, so the only figure available to the parser is the one
    on its own summary line. `collected` has to come to 6, which is the number of
    tests that exist here — a parser that read the child would say 2.
    """
    tree = _throwaway_tree(tmp_path)
    text = _run_pytest(tree)

    assert re.search(r"collected \d+ item", text) is None, (
        "`pytest -q` was expected to print no collection report — if that changed, "
        "the emitted-figure branch is the live one and the fallback's scope here is "
        "no longer what this node pins:\n" + text[-800:])
    assert re.search(r"(\d+) passed", text).group(1) == "2", (
        "the first `N passed` in the parent's output is the CHILD's `2 passed`; if "
        "that is no longer true the tree stopped producing the collision")

    got = G._parse_pytest_summary(text)
    assert got["failed"] == 1, got
    assert got["passed"] == 5, got
    assert got["collected"] == 6, (
        f"6 tests exist in the tree; {got['collected']} is what the parser claims ran")
    assert got["tests_skipped"] == 0 and got["errors"] == 0, got


def test_the_real_parallel_run_the_rung_actually_uses(tmp_path):
    """Same tree, same parse, one layer down: the full-suite rung command is
    `-q -m <TESTS_MARK_EXPR> -n 8 --dist loadfile`, and under `xdist` the summary
    line is written by the controller, not by the terminal reporter this file's
    fixture imitates. If the anchor only matched a serial run's line, every real
    round would be refused.
    """
    tree = _throwaway_tree(tmp_path)
    text = _run_pytest(tree, "-n", "2", "--dist", "loadfile")

    got = G._parse_pytest_summary(text)
    assert got["failed"] == 1, got
    assert got["passed"] == 5, got
    assert got["collected"] == 6, got


def test_a_nested_child_that_prints_its_own_collection_report(tmp_path):
    """The seam the first review named, now exercised rather than described: a
    NON-`-q` child inside the `-q` parent this rung actually runs.

    A child invoked without `-q` prints a header carrying its own
    `collected 2 items`, and the parent echoes that into a Captured-stdout section.
    Because the parent runs with `-q` and prints no collection report of its own,
    the child's is the ONLY such figure anywhere in the text — so searching the
    whole text for it hands `collected` to the child and lets a 2-test child answer
    for a 6-test parent. That is #2251 again in the one shape the summary-line
    anchor cannot defuse on its own, and the guard is positional: a collection
    figure ABOVE the first piece of test output is the run's own, because pytest
    writes its header before any test can echo; one below it is somebody else's.

    `collected` has to come to 6, the tests that exist here, and never to 2.
    """
    tree = _throwaway_tree(tmp_path, child_quiet=False)
    text = _run_pytest(tree)

    assert re.search(r"collected \d+ item", text) is not None, (
        "the nested child was expected to print its own collection report; if it no "
        "longer does, this node describes the seam instead of crossing it:\n"
        + text[-800:])
    assert G._pytest_collection_figure(text) is None, (
        "the only collection figure in this text sits below the first piece of test "
        "output, so the header region must find none — if it finds one, the echo has "
        "moved and the cut is no longer what this node pins")

    got = G._parse_pytest_summary(text)
    assert (got["failed"], got["passed"]) == (1, 5), got
    assert got["collected"] == 6, (
        f"6 tests exist in the parent run; {got['collected']} is the nested child's "
        "own collection report")


def test_the_vault_guard_probe_derives_its_denominator_from_the_same_one_line(
        tmp_path):
    """The second reader of this parser, named by the review as an unexercised seam.

    `scripts/automod/vault_guards.py` is the vault-land agreement probe. It takes the
    parser by reference from `gate` (`_gate_tools`, :190-192 — no second copy), runs
    its selection with `-q --no-header` (:524), and at :585 computes its own `ran`
    denominator as `collected - tests_skipped`. That denominator is the probe's whole
    claim to have executed something, so the class #2251 fixed — a child's number read
    as the run's — would silently turn a probe that ran nothing into a probe that
    appears to have run two tests.

    Two facts are asserted, both measured on a real run: `-q --no-header` emits NO
    collection figure either (`collected` therefore comes from the summary line), and
    the header-region guard means a nested non-`-q` child's `collected 2 items` cannot
    become the probe's denominator.
    """
    from scripts.automod import vault_guards as VG
    mark, _failed_ids, summary = VG._gate_tools()
    assert summary is G._parse_pytest_summary, (
        "the probe was expected to share this parser by reference; a second reader "
        "of pytest's summary line is a second way to count a denominator wrong")

    tree = _throwaway_tree(tmp_path / "vg", child_quiet=False)
    text = _run_pytest(tree, "--no-header", mark=mark)
    assert re.search(r"collected \d+ item", text[:text.find("[100%]")]) is None, (
        "`-q --no-header` was expected to print no collection figure of its own; if "
        "that changed, the header region is the live path here and not the summary "
        "line:\n" + text[-600:])

    counts = summary(text)
    ran = int(counts["collected"]) - int(counts["tests_skipped"])
    assert ran == 6, (
        f"the probe's denominator is {ran}; 6 tests exist in the run, and 2 is what a "
        f"nested child's collection report would have handed it: {counts}")


def test_a_run_that_printed_no_summary_at_all_is_read_as_no_run(tmp_path):
    """Fail closed when the run never got to a summary line — the class
    `PYTEST_MIN_COLLECTED` exists to catch (#1837), and the class the old fallback
    could quietly satisfy with a quotation's arithmetic.

    The first half is measured, not invented: a `-q` run whose `conftest.py` raises
    on import prints `ImportError while loading conftest ...` and NOTHING else — no
    counts, no summary — so it parses to zeros and the floor refuses it. The second
    half is the quotation case: counts in prose with no ` in <duration>` tail are not
    a summary line.

    What the anchor cannot do, stated rather than glossed: if the parent printed no
    summary of its own but a CHILD's survived in the text, the child's line is what
    `_pytest_summary_block` returns — the two are indistinguishable by shape. That
    case is caught one rung-adjacent step away, by the exit code `rung_tests` also
    reads (a session that dies is never rc 0), which is why this node checks the
    zeros and not a verdict.
    """
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(
        "raise RuntimeError('conftest died')\n", encoding="utf-8")
    (tmp_path / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/"],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode != 0
    text = done.stdout + done.stderr
    assert "conftest" in text, text
    assert G._parse_pytest_summary(text)["collected"] == 0, text

    quoted = ("INTERNALERROR> RuntimeError: worker crashed\n"
              "INTERNALERROR> after 12 passed, 3 skipped\n")
    assert G._pytest_summary_block(quoted) == ""
    assert G._parse_pytest_summary(quoted)["collected"] == 0


# ---------------------------------------------------------------------------
# clause 6 — the refusal's bytes have a home in the repo
# ---------------------------------------------------------------------------

#: The witness, committed in the vault: the real `gate.json` of the SECOND round
#: #2251 records as refused by this defect (`SM_20261005_115114`, head `5309e38e`).
#: Its path is a dated sibling, not `backlog/data/gate.json`, which already holds
#: #1883's witness (`cfe9a113`) — and its source is a state file the next gate run
#: rewrites in place, which is the whole reason the bytes are copied here.
WITNESS_2251_NAME = "2026-10-05.2251-gate-refusal-witness.json"


def test_the_refusal_this_item_was_filed_from_is_committed_and_re_derivable():
    """#2251 clause 6, and the reason it cannot be satisfied by the clause's own
    named path.

    `wc -l < backlog/data/2026-10-05.2251-gate-refusal-witness.json` is 150, the
    figure this node checks. The refusal is re-derived from those committed bytes
    rather than from `~/.local/state/lloyd-automod/rounds/<id>/gate.json`, which
    lives under a round id and is rewritten by the next gate: the source #2251's
    triage cited had already been overwritten at 12:08Z to `collected 106`, a green
    partial run, reproducing neither the quoted refusal nor the 16,294 the triage
    measured.

    What is checked is what the item quotes, field for field: the rung order that
    stopped at `tests`, `passed 12 / failed 1 / errors 0 / xfailed 1 / skipped 10 /
    collected 24 / workers 8`, the detail's refusal text, and that
    `tests/test_gate_parallel_tests.py` is in the serial retry list — the file whose
    base-red node quotes a child pytest's summary and so is the mechanism. And that
    `backlog/data/gate.json` is still 34 newline characters and still round
    `SM_20260930_063800`'s, because overwriting it is what the named path would have
    done.
    """
    witness = _vault_data() / WITNESS_2251_NAME
    assert witness.is_file(), (
        f"{WITNESS_2251_NAME} is not in the vault: the refusal this item was filed "
        "from has no committed bytes")
    text = witness.read_text(encoding="utf-8")
    # `wc -l` counts newline CHARACTERS, which is the figure the clause quotes.
    assert text.count("\n") == 150, (
        f"wc -l on the witness is {text.count(chr(10))}, not the 150 the clause "
        "quotes — the committed bytes are not the report that was measured")
    report = json.loads(text)

    rung = [r for r in report["rungs"] if r["name"] == "tests"]
    assert len(rung) == 1 and rung[0]["ok"] is False, rung
    assert [r["name"] for r in report["rungs"]] == [
        "preflight", "vet", "static", "frontend", "tests"], (
        "the ladder stopped at `tests`, which is what 'the gate refused the round' "
        "means here: no review ran, so no clause was ever graded on that commit")

    data = rung[0]["data"]
    assert (data["passed"], data["failed"], data["errors"], data["xfailed"],
            data["tests_skipped"], data["collected"], data["workers"]) == (
        12, 1, 0, 1, 10, 24, 8), data
    assert rung[0]["detail"].startswith("only 24 tests collected (floor 1000)"), (
        rung[0]["detail"])
    assert "did the round delete tests?" in rung[0]["detail"], rung[0]["detail"]
    assert "tests/test_gate_parallel_tests.py" in data["serial_retry_files"], (
        "without the file whose red node quotes a child pytest's tail in the retry "
        "list, these bytes are not an instance of the mechanism this item is about")
    assert report["head"] == "5309e38e8394d27a4a4833bde0424c4d20ad7255", report["head"]

    mirror = _vault_data() / WITNESS_MIRROR_NAME
    assert mirror.read_text(encoding="utf-8").count("\n") == 34, (
        "backlog/data/gate.json is #1883's witness at `wc -l` 34; a second witness "
        "written over it is the hazard this clause's named path had")
    assert json.loads(mirror.read_text(encoding="utf-8"))["round_id"] == \
        "SM_20260930_063800", mirror


# ---------------------------------------------------------------------------
# The `tests` rung's lineage rule (#4548 clause 4)
#
# The seam is deliberate: these tests hand `_tests_pass` junit documents of the
# shape pytest writes (verified against a real pytest 9.0.3 run in
# tests/test_automod_predating.py, which runs pytest for real) and grade the
# RULE. What pytest was actually invoked with -- the `--junitxml=` flag, one per
# invocation, outside the worktree -- is pinned in
# tests/test_gate_parallel_tests.py.
# ---------------------------------------------------------------------------

BASE_TEST_FILES = {
    "tests/test_untouched.py": (
        "def test_alpha():\n    assert 1\n\n"
        "def test_beta():\n    assert 2\n"),
    "tests/test_touched.py": (
        "def test_gamma():\n    assert 1\n"),
}


def _lineage_repo(tmp_path):
    """A real git repo at a real base commit, so lineage reads a real base tree."""
    import subprocess

    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    for rel, body in BASE_TEST_FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(root),
                              capture_output=True, text=True)

    for args in (("init", "-q"), ("config", "user.email", "t@t"),
                 ("config", "user.name", "t"), ("add", "-A"),
                 ("commit", "-qm", "base")):
        done = git(*args)
        assert done.returncode == 0, done.stderr
    return root, git("rev-parse", "HEAD").stdout.strip()


def _junit(path: Path, cases: list[tuple[str, str, str]]) -> Path:
    """One whole junit document: `cases` is `[(classname, name, kind)]`.

    `kind` is `passed`, `skipped` (pytest's own tag for a skip AND an xfail) or
    `failed`; anything else is written as a bare `<testcase/>`, which is what a pass
    looks like on disk.
    """
    body = []
    for classname, name, kind in cases:
        if kind == "passed":
            body.append(f'    <testcase classname="{classname}" name="{name}"/>')
        else:
            body.append(f'    <testcase classname="{classname}" name="{name}">\n'
                        f'      <{kind} message="{kind}"/>\n    </testcase>')
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n'
        f'  <testsuite name="pytest" tests="{len(cases)}">\n'
        + "\n".join(body) + "\n  </testsuite>\n</testsuites>\n", encoding="utf-8")
    return path


def _prior_full_run(state: Path, unexercised: list[str], absent: list[str],
                    round_id: str = "SM_PRIOR_FULL",
                    changed_paths: list[str] | None = None,
                    hidden: list[str] | None = None,
                    hidden_absent: list[str] | None = None,
                    unex_truncated: bool = False) -> Path:
    """A previous round's `gate.json`, holding the last full run's lineage block.

    `changed_paths` is that round's own diff, which the report carries at its top level
    (#4711): it is the only trace a pre-#4711 baseline leaves of the files its quarantine
    excused, and therefore the only thing its successor can subtract on that baseline's
    behalf. Left `None`, the report carries no `changed_paths` key at all — the state
    `_predating_baseline` reads as "no quarantine to excuse".

    `_predating_baseline` reads exactly this file from `STATE_DIR/rounds/<round>/`, and
    the differential it enables is what makes "an untouched predating node did not run"
    a REFUSAL rather than a refusal of every round on a box that is missing chromium:
    a node that was already not running before this round is not this round's doing, and
    only the previous run's own recorded list can say so.

    `hidden`/`hidden_absent` are that round's #4711 quarantine lists. Written as a PAIR or
    not at all, because the pair is what `predating.to_event` writes and what
    `_predating_baseline` reads: their presence is what makes the row `quarantine_precise`,
    and leaving them out is the pre-#4711 shape that forces the coarser file-granular arm.
    `hidden=[], hidden_absent=[]` is therefore a distinct fixture from omitting them -- it is
    the state that retired the coarse arm on 2026-11-30 and re-opened the four `LLOYD_CI`
    skips, so a test that means that state has to write those two empty lists.
    `unex_truncated` is the row's own admission that `predating_unexercised_nodes` was capped,
    which makes the set unusable as a subtraction.
    """
    out = state / "rounds" / round_id
    out.mkdir(parents=True, exist_ok=True)
    data: dict = {
        "predating_status": "losses",
        "predating_unexercised_nodes": list(unexercised),
        "predating_absent_files": list(absent)}
    if unex_truncated:
        data["predating_unexercised_truncated"] = True
    if hidden is not None and hidden_absent is not None:
        data["predating_quarantined_unexercised_nodes"] = list(hidden)
        data["predating_quarantined_absent_files"] = list(hidden_absent)
    report = {
        "round_id": round_id,
        "rungs": [{"name": "tests", "ok": True, "data": data}],
    }
    if changed_paths is not None:
        # Written only when asked for: a report with no `changed_paths` key is the state
        # every pre-#4711 round's report is in, and the tests that grade the differential
        # with no quarantine to excuse depend on reading exactly that.
        report["changed_paths"] = list(changed_paths)
    (out / "gate.json").write_text(json.dumps(report), encoding="utf-8")
    # The baseline round LANDED: since 2026-12-24 (gate-tests review finding 11) only a
    # round with a `promoted` ledger row is a lineage baseline.
    with open(state / "promotions.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "promoted", "round_id": round_id}) + "\n")
    return out


def _ready_lineage_gate(tmp_path, monkeypatch, *, changed, reports, only=None,
                        baseline: tuple[list[str], list[str]] | None = None,
                        baseline_diff: list[str] | None = None,
                        baseline_round: str = "SM_PRIOR_FULL",
                        baseline_hidden: tuple[list[str], list[str]] | None = None,
                        baseline_unex_truncated: bool = False,
                        floor: dict | None = None,
                        ceiling: int = 40):
    """A `Gate` ready for `_tests_pass`, with the two pytest rails held still.

    `_pytest_floors` and `_skip_ceiling` read the real five-newest-green-run history,
    which a temp tree does not have; both are pinned over in
    tests/test_gate_tests_floors.py and tests/test_gate_skip_ceiling.py, so they are
    held at permissive values here to keep this file grading ONE thing -- the lineage
    rule. `only` is the delta-only flag the partial arm keys on.
    """
    root, base = _lineage_repo(tmp_path)
    monkeypatch.setattr(G, "_pytest_floors", lambda exclude_round=None: (1, 1, None, None))
    # The count rail the lineage rule falls back to when it has no differential to
    # read. Default 40 is permissive so every other test here grades the differential
    # alone; the two fallback tests pass a number the fixture actually crosses.
    monkeypatch.setattr(G, "_skip_ceiling",
                        lambda exclude_round=None: (ceiling, None))

    g = object.__new__(G.Gate)
    g.round_id = "SM_LINEAGE_RUNG"
    g.worktree = root
    g.base = base
    g.python = Path(sys.executable)
    g.junit_reports = list(reports)
    g._junit_seq = 0
    # Read by the rung's OTHER clause (`_base_failures`' child probe env), not by
    # lineage; `object.__new__` skips `__init__`, so the two fields the pass tail
    # touches are set here. `home_isolation` is the flag the probe would pass through.
    g.home_isolation = None
    g.started = 0.0
    rep = G.GateReport(round_id=g.round_id, base=base, head="1" * 40,
                       changed_paths=list(changed))
    g.report = rep
    g._touched_paths = lambda: set(changed)
    # The differential's ledger. Redirected per test so the real five-newest history
    # of this box cannot decide what these tests conclude; `baseline=None` leaves the
    # directory EMPTY, which is the "no full run of this dimension on record" state.
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "promotions.jsonl").touch()
    # All THREE module-level paths, not just `STATE_DIR`: `ROUNDS_DIR` and `LEDGER_PATH`
    # are computed from it at import, so steering only the parent leaves the reader on
    # the real box -- which is exactly the interference that made these four tests grade
    # the live five-run history instead of the fixture's own.
    monkeypatch.setattr(G.S, "STATE_DIR", state)
    monkeypatch.setattr(G.S, "ROUNDS_DIR", state / "rounds")
    monkeypatch.setattr(G.S, "LEDGER_PATH", state / "promotions.jsonl")
    if floor is not None:
        # A usable loss floor, given as the dict `_predating_floor` returns. Patched rather
        # than written because what these tests grade is WHICH record the subtraction reads
        # (the floor, or the newest green row's own lists) — the store's own lifecycle is
        # driven through the real reader by the floor tests above. An empty `loss_nodes`
        # list is the shape that bites here: a hole the floor does not hold is precisely the
        # hole it can never absorb, because `reconcile` only ever removes ids.
        monkeypatch.setattr(G, "_predating_floor", lambda: dict(floor))
    if baseline is not None:
        # `baseline_diff` is that prior round's own diff (#4711) -- the only trace a
        # pre-#4711 report leaves of what its quarantine excused -- and `baseline_round`
        # names it, so a test can put the real round id from a live refusal in the note
        # it then asserts on. `baseline_hidden` is its #4711 pair, and
        # `baseline_unex_truncated` its admission that the hole list was capped (#4728).
        _prior_full_run(state, baseline[0], baseline[1],
                        changed_paths=baseline_diff, round_id=baseline_round,
                        hidden=None if baseline_hidden is None else baseline_hidden[0],
                        hidden_absent=None if baseline_hidden is None
                        else baseline_hidden[1],
                        unex_truncated=baseline_unex_truncated)
    return g


def _lineage_gate(tmp_path, monkeypatch, *, changed, reports, only=None,
                  baseline: tuple[list[str], list[str]] | None = None,
                  baseline_diff: list[str] | None = None,
                  baseline_round: str = "SM_PRIOR_FULL",
                  baseline_hidden: tuple[list[str], list[str]] | None = None,
                  baseline_unex_truncated: bool = False,
                  floor: dict | None = None,
                  ceiling: int = 40):
    """Run the rung over a `_ready_lineage_gate` and return `(ok, detail, data)`.

    The builder is a separate function because one test grades `_predating_ruling` on
    its own, over a measurement it hands in, and needs the `Gate` and not its verdict.
    """
    g = _ready_lineage_gate(tmp_path, monkeypatch, changed=changed, reports=reports,
                            only=only, baseline=baseline, baseline_diff=baseline_diff,
                            baseline_round=baseline_round,
                            baseline_hidden=baseline_hidden,
                            baseline_unex_truncated=baseline_unex_truncated,
                            floor=floor, ceiling=ceiling)
    counts = {"collected": 3 + len(reports), "passed": 3, "tests_skipped": 0,
              "failed": 0, "errors": 0, "xfailed": 0, "skipped": 0}
    return g._tests_pass(counts, only, {})


def test_a_node_of_an_untouched_test_file_that_did_not_run_refuses_the_rung(tmp_path, monkeypatch):
    """Clause 4: a skipped predating node refuses, and the message names the count and files.

    This is the shape nothing else in the ladder can see. `tests/test_untouched.py` is
    not in the round's diff, so the removed-file check has nothing to say about it; the
    run reports `3 passed, 1 skipped`, inside `PYTEST_SKIP_HEADROOM = 14`, so the skip
    rail has nothing to say either; and `honesty_prechecks` counts only INCREASES, so
    converting a pre-existing assertion into a skip reports nothing. The counts the
    rung has always graded are IDENTICAL to a clean run's. Only lineage can name it.

    The round's own list names `tests/test_touched.py` (unchanged in the report, but
    edited by the round, which is what makes it not predating): with only `src/core.py`
    on the list BOTH fixture files would be predating, and the figures the assertions
    below quote -- 2 predating nodes, 1 passed -- would be 3 and 2 for a reason the
    test is not about.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py", "tests/test_touched.py"],
        reports=[report],
        baseline=([], []))            # the last full run left NOTHING unexercised
    assert ok is False, detail
    assert "1 predating test node(s) did not run" in detail, detail
    assert "tests/test_untouched.py" in detail, detail
    assert data["predating_unexercised"] == 1, data
    assert data["predating_new_unexercised"] == ["tests/test_untouched.py::test_beta"], data
    assert data["predating_status"] == "losses", data
    assert data["predating_total"] == 2 and data["predating_passed"] == 1, data


def test_a_pass_whose_only_losses_are_in_files_the_round_touched_is_accepted(tmp_path, monkeypatch):
    """Clause 4: losses in round-touched files pass, and the note says who authored them.

    The round rewrites one of `tests/test_touched.py`'s tests into a skip. That node is
    the round's own to do what it likes with -- clause 2 counts it as evidence the
    round edited a pre-existing file, and clause 4 refuses it as a lineage loss, which
    would mean a round may not touch a test file at all. So the pass stands, and the
    sentence states the split: every node in an UNTOUCHED predating file passed, and
    the one that did not is in a file the round itself edited.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "passed"),
        ("tests.test_touched", "test_gamma", "skipped"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["tests/test_touched.py"], reports=[report],
        baseline=([], []))
    assert ok is True, detail
    assert data["predating_status"] == "clean", data
    assert data["predating_total"] == 2 and data["predating_passed"] == 2, data
    assert data["round_authored_share"] == 0.333333, data
    assert "round-authored share 33.33%" in detail, detail
    assert data["assertion_decreases"] == [], data


def test_a_predating_file_that_produced_no_node_at_all_refuses_the_rung(tmp_path, monkeypatch):
    """Clause 4's `absent` arm: a predating file that contributed nothing is named too.

    `tests/test_untouched.py` defines two tests and appears in the report ZERO times --
    the on-disk shape of a module-level `pytest.importorskip` or a collection-side skip
    of the whole file. Nothing in the counts distinguishes it from a file that does not
    exist, which is why the removed-file check could never see it.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=([], []))            # and every predating file produced nodes then
    assert ok is False, detail
    assert "predating test file(s) produced no node at all" in detail, detail
    assert "tests/test_untouched.py" in detail, detail
    assert data["predating_absent_files"] == ["tests/test_untouched.py"], data


def test_a_report_that_cannot_be_read_passes_but_says_unevaluated_and_why(tmp_path, monkeypatch):
    """Clause 4's honesty arm: `unevaluated` passes, and the word plus its reason are in the sentence.

    The junit file is 200 bytes of a document whose last element never closes -- what a
    killed or disk-full run leaves. Refusing the gate for it would make the rung's
    reliability a function of a filesystem (#1630's lesson, the reason `base_probe_error`
    passes with its cause in the sentence); reading it as a clean pass would be worse.
    So the verdict is a pass that carries the word `unevaluated` AND the reason, and the
    figures are `None` rather than a zero that would read as a full predating suite.
    """
    torn = tmp_path / "01-parallel-full.xml"
    torn.write_text('<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n'
                    '  <testsuite name="pytest" tests="3">\n'
                    '    <testcase classname="tests.test_untouched" name="test_alpha"',
                    encoding="utf-8")
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[torn],
        baseline=([], []))
    assert ok is True, detail
    assert "unevaluated" in detail.lower(), detail   # the heading is caps
    assert "not well-formed junit" in detail, detail
    assert str(torn) in detail, detail
    assert data["predating_status"] == "unevaluated", data
    assert data["predating_total"] is None and data["predating_passed"] is None, data


def test_a_missing_report_says_unevaluated_rather_than_nothing_at_all(tmp_path, monkeypatch):
    """Clause 4: the absence of the evidence is itself named, never silently skipped.

    `junit_reports` empty is the state a rung reaches if pytest was started by a code
    path that never got the flag, or if the process died before writing. A verdict with
    no lineage clause at all is indistinguishable, in the ledger, from a lineage check
    that ran and found nothing -- so the sentence says it could not read a report.
    """
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[])
    assert ok is True, detail
    assert "unevaluated" in detail.lower(), detail   # the heading is caps
    # The named thing is the ABSENT ARTIFACT, not a claim about whether pytest ran:
    # the rung reaches this state both when no path was handed over and when the
    # process died before writing one, and the sentence cannot tell those apart.
    assert "no junit report was named" in detail, detail
    assert data["predating_status"] == "unevaluated", data


def test_a_partial_run_carries_the_figures_and_names_the_run_they_came_from(tmp_path, monkeypatch):
    """Clause 4's partial arm: the figure is carried, and its provenance is in the sentence.

    A delta-only run never re-exercises the predating suite, so nothing is refused --
    and the honest version says where the numbers came from. With no prior full run of
    this dimension on the ledger (this box's own state is redirected by the test
    session), the only true statement available is that there is no predating evidence,
    and that is what the detail must say rather than a number.
    """
    report = _junit(tmp_path / "01-partial-run.xml", [
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["tests/test_touched.py"],
        reports=[report], only=["tests/test_touched.py"])
    assert ok is True, detail
    assert data.get("partial") is True, data
    # With no prior FULL run of this dimension on record there is nothing to carry, and
    # the sentence says exactly that and refuses the stronger reading out loud. A detail
    # that went silent here would read, in the ledger, like a lineage check that passed.
    assert "predating lineage UNEVALUATED" in detail, detail
    assert "a delta-only run cannot grade the predating suite" in detail, detail
    assert "no full run is on record to carry" in detail, detail
    assert "no claim of a clean predating suite is being made" in detail, detail
    assert data["predating_status"] == "unevaluated", data
    # And the FIGURES are blank, not zero. `to_event` copies whatever is in the data dict,
    # so a `predating_total: 0` written here would reach `promotions.jsonl` as a
    # measurement — "this suite holds no predating nodes" — from an arm that ran a handful
    # of changed files and carried nothing. The clause-5 audit asks a rate question of
    # every rung=tests row, and a hole counted as a denominator is how that audit comes
    # back saying the wrong thing with a straight face.
    assert data["predating_total"] is None and data["predating_passed"] is None, data
    assert data["round_authored_share"] is None, data
    from scripts.automod import predating as _PR
    assert _PR.to_event(data)["predating_total"] is None, _PR.to_event(data)


def test_a_loss_the_baseline_already_recorded_is_not_this_rounds_and_passes(tmp_path, monkeypatch):
    """Clause 4's differential arm, other side: a pre-existing hole is not a new hole.

    `tests/test_untouched.py::test_beta` is skipped here AND was recorded as unexercised
    by the newest green full run, so this round did not open the hole and refusing it
    would refuse every round for the box's own missing chromium. The pass says which
    run's list it subtracted, because "no new losses" is only checkable if the sentence
    names the thing it was compared against.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py", "tests/test_touched.py"],
        reports=[report],
        baseline=(["tests/test_untouched.py::test_beta"], []))
    assert ok is True, detail
    assert data["predating_new_unexercised"] == [], data
    assert data["predating_unexercised"] == 1, data
    assert "already so in SM_PRIOR_FULL" in detail, detail
    assert "differential against the full run of SM_PRIOR_FULL" in detail, detail


def test_with_no_baseline_the_derived_skip_ceiling_grades_it_and_says_so(tmp_path, monkeypatch):
    """Clause 4's fallback, pass side: no baseline means the COUNT rail grades the run.

    The state directory is empty, so there is no newest green full run to subtract and
    the rule cannot ask "new to what?". It then borrows the rail the rung already
    enforces on skips -- `_skip_ceiling`, held at 1 here so the fixture actually crosses
    the number rather than sitting under a permissive 40 -- and the verdict sentence
    states which rail graded it. A pass that silently substituted a different rail for
    the differential is the shape #721 exists to catch.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "skipped"),
        ("tests.test_untouched", "test_beta", "passed"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py", "tests/test_touched.py"],
        reports=[report], baseline=None, ceiling=1)
    assert ok is True, detail
    assert data["predating_losses"] == 1, data
    assert "no predating baseline on record" in detail, detail
    assert "count rail was applied" in detail, detail
    assert "derived skip ceiling" in detail, detail


def test_with_no_baseline_losses_past_the_count_rail_refuse_and_name_the_files(tmp_path,
                                                                              monkeypatch):
    """Clause 4's fallback, refusal side: past the rail, the count alone is enough.

    Two predating nodes skipped and the count rail sits at 1, so with no baseline to
    compare against the run is refused -- the rule will not grade a hole it cannot
    prove predates the round. The message names the count, the rail's number and the
    file, which is what makes the refusal actionable rather than mysterious.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "skipped"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py", "tests/test_touched.py"],
        reports=[report], baseline=None, ceiling=1)
    assert ok is False, detail
    assert "no earlier full run" in detail, detail
    assert "past the rail" in detail, detail
    assert "tests/test_untouched.py" in detail, detail
    assert data["predating_losses"] == 2, data


# --- THE LOSS FLOOR (#4678 clause 3) -----------------------------------------
# Clause: the rung refuses a round whose current predating-loss set is not a subset of
# the floor recorded under the state dir, and that floor advances only on a LANDED round
# whose durable event names the retired nodes and the reason — never on a green run.
#
# The store is `STATE_DIR/predating-loss-floor.json`, a sibling of `rounds/` and
# `promotions.jsonl`, and `predating.reconcile` rebuilds it from the durable events when
# the file is absent. So these tests drive the real store through the reader the rung
# calls (`gate._predating_floor`) and hand it rows in the shape the ledger really has.

def _tests_row(round_id: str, *, nodes, absent=(), hidden=(), hidden_absent=(),
               status=PR.LOSSES, ok=True, partial=False, retired=None):
    """One `rung=tests` durable event, in the shape `predating.loss_set_of` accepts.

    `predating_status` plus the hole lists are what make a row readable as a measurement:
    a row without them is the instrument saying 'did not run', and `loss_set_of` returns
    None for it rather than an empty loss set — which is the difference between a floor
    that forbids the holes a round left and a floor that forbids nothing.

    `hidden` and `hidden_absent` are the #4711 lists: the holes this round's own
    quarantine hid from the two lists above. They are written ALWAYS, empty included,
    because that is what `predating.to_event` writes now, and because `loss_set_of`
    reads their absence as "this row cannot say what it hid" — a floor seeded without
    them would freeze the hidden holes out of the floor permanently, since the floor
    only ever shrinks.
    """
    row = {"round_id": round_id, "rung": "tests", "ok": ok,
           "predating_status": status, "predating_total": len(nodes) or 1,
           "predating_unexercised_nodes": list(nodes),
           "predating_absent_files": list(absent),
           "predating_quarantined_unexercised_nodes": list(hidden),
           "predating_quarantined_absent_files": list(hidden_absent)}
    if partial:
        row["partial"] = True
    if retired is not None:
        row["predating_retired_nodes"] = retired
    return row


def _landed(round_id: str, commit: str) -> list[dict]:
    """The two rows that make a landing, as the live ledger writes them.

    `promoted` names the round AND the commit; `settled` is the guardian's word that the
    observation window closed on that commit. `landed_round_ids` requires both, because a
    landing under observation can still come back off `main` — and it is exactly what a
    test must not be able to fake by writing one line.
    """
    return [{"round_id": round_id, "event": "promoted", "commit": commit},
            {"event": "settled", "commit": commit}]


FLOOR_ROWS = [_tests_row("SEEDER", nodes=["tests/test_a.py::test_skip_one"]),
              *_landed("SEEDER", "aaaaaaaa")]


def _state(tmp_path, monkeypatch, rows):
    """Point the state dir and the bounded ledger tail at our own rows.

    Re-callable on the same `tmp_path`: the three-leg test re-points the ledger between
    legs, and the FLOOR FILE is deliberately not cleared — re-pointing the ledger is the
    only thing that changes a round's landing status, exactly as on the live store.
    """
    state_dir = tmp_path / "state"
    (state_dir / "rounds").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("scripts.automod.state.STATE_DIR", state_dir)
    monkeypatch.setattr("scripts.automod.state.ROUNDS_DIR", state_dir / "rounds")
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: list(rows))
    return state_dir


def test_the_floor_seeds_only_from_a_landed_green_full_run(tmp_path, monkeypatch):
    """Clause 3: what may create the floor — and the two shapes that may not.

    A round that never promoted seeds nothing: its `gate.json` goes when the worktree
    does, and the floor would be a reference to a tree that no longer exists. A PARTIAL
    run seeds nothing either — a delta run grades its own files only, so the predating
    tests it does not report are outside the run, not absent from the suite, and a floor
    seeded from one would forbid whatever nobody happened to run.
    """
    good = _state(tmp_path, monkeypatch, FLOOR_ROWS)
    floor = G._predating_floor()
    assert floor["usable"] is True, floor
    assert floor["loss_nodes"] == ["tests/test_a.py::test_skip_one"], floor
    assert floor["round_id"] == "SEEDER", floor
    assert PR.floor_path(good).exists(), "the rebuild must write what it derived"

    _state(tmp_path / "u", monkeypatch, [
        _tests_row("UNLANDED", nodes=["tests/test_b.py::test_x"])])
    assert G._predating_floor()["usable"] is False, "an unlanded round seeded nothing"

    _state(tmp_path / "p", monkeypatch, [
        _tests_row("PARTIAL", nodes=["tests/test_c.py::test_x"], partial=True),
        *_landed("PARTIAL", "cccccccc")])
    assert G._predating_floor()["usable"] is False, "a delta run seeded nothing"


def test_the_rung_refuses_a_loss_set_that_is_not_a_subset_of_the_floor(tmp_path,
                                                                       monkeypatch):
    """Clause 3: a predating test newly not-running against the FLOOR is a refusal.

    The floor already carries `test_skip_one`. This run's loss set is that node PLUS
    `test_skip_two` — not a subset — and the refusal has to be actionable from the rung
    line alone: it names the rail that caught the run (the FLOOR, not the moving
    newest-green baseline, which is never consulted once a floor exists), the round id
    that recorded that floor, and the node id that is newly forbidden. A blame that said
    only "a predating test did not run" could not be acted on without re-deriving which
    of the two rules fired and against what record — and `predating_floor_round` and
    `predating_new_unexercised` put the same two facts on the durable event, where a
    reader without this round's `gate.json` can still ask for them.
    """
    monkeypatch.setattr(G, "_predating_floor", lambda: {
        "usable": True, "round_id": "SEEDER",
        "loss_nodes": ["tests/test_a.py::test_skip_one"], "absent_files": [],
        "reason": "seeded", "source": "durable"})
    refusal, note, counts = _ruling_over(tmp_path, monkeypatch, {
        "status": PR.LOSSES,
        "unexercised_nodes": ["tests/test_a.py::test_skip_one",
                              "tests/test_a.py::test_skip_two"],
        "unexercised_total": 2, "absent_files": [], "absent_total": 0,
        "predating_failed": 0, "reasons": []})
    assert refusal, "a loss set that is not a subset of the floor must refuse the rung"
    assert "1 predating test node(s) did not run" in refusal, refusal
    assert "differential against SEEDER" in refusal, refusal
    assert "tests/test_a.py::test_skip_two" in refusal, refusal
    assert "newly forbidden node(s) (1)" in refusal, refusal
    assert "tests/test_a.py" in refusal, refusal
    assert counts["predating_floor_round"] == "SEEDER", counts
    assert counts["predating_new_unexercised"] == ["tests/test_a.py::test_skip_two"], counts
    assert counts["predating_new_unexercised_total"] == 1, counts
    # The note names which of the two rails graded the run: a row that does not say
    # so cannot be read afterwards, and the two can disagree about the same set.
    assert "loss floor recorded by SEEDER" in note, note


def test_the_floor_advances_only_on_a_landed_record_that_names_node_and_reason(
        tmp_path, monkeypatch):
    """Clause 3: green alone moves nothing; a landing plus a reason is what moves it.

    `test_zombie` has been forbidden since #3069. A round passed it and its durable event
    carries the retirement — but until the ledger says that round LANDED, `reconcile`
    applies nothing, because a refused round is not a round that retired anything.
    Afterwards exactly that one record is applied and the other forbidden node stays,
    because nothing was said about it. The third leg is the shape a `skip`-the-test round
    ships: the forbidden node is nowhere in the report, the run is green, no reason
    exists, and the floor is unchanged.
    """
    state_dir = _state(tmp_path, monkeypatch, FLOOR_ROWS)
    PR.write_floor(state_dir, round_id="SEEDER",
                   loss_nodes=["tests/test_zombie.py::test_old",
                               "tests/test_a.py::test_skip_one"],
                   absent_files=[], reason="seeded")
    rows = FLOOR_ROWS + [
        _tests_row("CUR", nodes=["tests/test_a.py::test_skip_one"], status=PR.CLEAN,
                   retired=[{"kind": "node", "id": "tests/test_zombie.py::test_old",
                             "reason": PR.RETIRE_PASSED}]),
        *_landed("CUR", "bbbbbbbb")]
    both = ["tests/test_a.py::test_skip_one", "tests/test_zombie.py::test_old"]

    # Leg 1 — the retiring round has not landed: drop its promotion rows, keep its event.
    _state(tmp_path, monkeypatch,
           [r for r in rows if not (r.get("commit") == "bbbbbbbb"
                                    or r.get("round_id") == "CUR"
                                    and r.get("rung") == "tests"
                                    and False)])
    _state(tmp_path, monkeypatch,
           [r for r in rows if r.get("commit") != "bbbbbbbb"])
    assert G._predating_floor()["loss_nodes"] == both, "an unlanded advance applied"

    # Leg 2 — it landed, so its record is applied and only its record.
    _state(tmp_path, monkeypatch, rows)
    assert G._predating_floor()["loss_nodes"] == ["tests/test_a.py::test_skip_one"]

    # Leg 3 — green and silent, AND landed: the forbidden node is nowhere in this
    # round's report, so `retirements` finds no reason, so the round's landing applies
    # nothing. A fresh store because leg 2 wrote its advance into the first one's floor
    # file; seeding this store with `both` is what makes the leg grade the rule rather
    # than the residue of the leg before it.
    assert PR.retirements({"watched": {}},
                          {"usable": True, "loss_nodes": ["x::y"], "absent_files": [],
                           "round_id": "SEEDER"}) == []
    silent_state = _state(tmp_path / "s", monkeypatch, FLOOR_ROWS + [
        _tests_row("CUR", nodes=[], status=PR.CLEAN),
        *_landed("CUR", "cccccccc")])
    PR.write_floor(silent_state, round_id="SEEDER", loss_nodes=both,
                   absent_files=[], reason="seeded")
    assert G._predating_floor()["loss_nodes"] == both, \
        "a green run with no reason must not lift a ban"


def _ruling_over(tmp_path, monkeypatch, ev: dict):
    """Grade `_predating_ruling` over a stubbed measurement of a run.

    The evidence dict is what `predating_evidence` reads out of a real junit report — that
    reader runs for real, over real pytest invocations, in tests/test_automod_predating.py.
    What is graded here is the RULE and the store it consults, so the measurement is handed
    in and the prior-run baseline is the empty one `_ready_lineage_gate` already stubs. The
    caller patches `G._predating_floor`, which is what separates this rule from the
    differential the rest of the file grades.

    Returns `(refusal, note, counts)`: the rung's own two values plus the `counts` dict it
    writes its figures into, because that dict is what rides onto the durable event — the
    floor's round id and the newly-forbidden ids are readable from there and nowhere else.
    """
    monkeypatch.setattr(PR, "predating_evidence", lambda *a, **k: dict(ev))
    gate = _ready_lineage_gate(tmp_path, monkeypatch, changed=[], reports=[], only=None)
    counts: dict = {"workers": 8}
    refusal, note = gate._predating_ruling(counts, None)
    return refusal, note, counts



# ---------------------------------------------------------------------------
# #4711: the hole set has to reach the durable event at NODE level, and the
# differential must stop calling a hole the baseline round never exercised
# "newly forbidden".
#
# Filed from the rounds refused at base d274f23c -- including #4695's
# SM_20261129_172505 and the unrelated SM_20261129_170904 -- on four node ids in
# tests/test_eval_ceiling_fields.py whose skip reason states it is permanent on
# this box (`LLOYD_CI=1` is set nowhere in scripts/, app/, workers/ or eval/).
# The baseline that landing produced, SM_20261129_164309, was green BECAUSE its
# own diff included that file: its 36 skipped nodes sat inside a 172-node
# quarantine, which the lineage loop sets aside before `unexercised_nodes` is
# built. So the round published `quarantined_nodes: 172` -- a COUNT, and a count
# cannot be subtracted -- and every successor, touching nothing of the kind, was
# refused on those four as "newly forbidden". A refusal writes no green run, and
# only a green run moves the baseline, so the refusal had no undo. The four
# clauses below are the four parts of that: ids on the event, a floor that can
# seed from them, the excusal, and the refusal the excusal must not swallow.
# ---------------------------------------------------------------------------


def test_the_durable_event_carries_the_hole_set_at_node_level(tmp_path, monkeypatch):
    """Clause 1: `to_event` publishes the hole ids, and a clipped set reads unusable.

    One run, two holes: `tests/test_untouched.py::test_alpha` and `::test_beta` skip in a
    file this round did not touch, so the lineage reader has always named them;
    `tests/test_touched.py::test_gamma` skips too, but that file IS in this round's diff,
    so it is quarantined and no pre-#4711 list could see it -- `predating_unexercised`
    stays at 2 while `quarantined_nodes` says 1. That asymmetry is the bug. It is why the
    row now carries `predating_quarantined_unexercised_nodes` beside the counts, and why
    `predating.loss_set_of` on the row returns the three-node pair instead of None: the
    floor is seeded from that pair, and a floor that cannot see a hole forbids it forever.
    A clipped list must read as UNUSABLE, not as a smaller set, because a floor seeded
    from it would omit the ids that did not fit and no later round could grow it back.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "skipped"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "skipped"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py", "tests/test_touched.py"],
        reports=[report])          # no prior run: the count rail, ceiling 40, not crossed
    assert ok is True, detail
    assert data["predating_unexercised"] == 2, data
    assert data["predating_unexercised_nodes"] == [
        "tests/test_untouched.py::test_alpha",
        "tests/test_untouched.py::test_beta"], data
    assert data["quarantined_nodes"] == 1, data
    assert data["predating_quarantined_unexercised_nodes"] == [
        "tests/test_touched.py::test_gamma"], data

    ev = PR.to_event(data)
    assert ev["predating_unexercised"] == 2 and ev["quarantined_nodes"] == 1, ev
    assert ev["predating_unexercised_nodes"] == [
        "tests/test_untouched.py::test_alpha",
        "tests/test_untouched.py::test_beta"], ev
    assert ev["predating_quarantined_unexercised_nodes"] == [
        "tests/test_touched.py::test_gamma"], ev
    assert ev["predating_quarantined_node_ids"] == [
        "tests/test_touched.py::test_gamma"], ev
    assert PR.loss_set_of(ev) == (
        ["tests/test_touched.py::test_gamma",
         "tests/test_untouched.py::test_alpha",
         "tests/test_untouched.py::test_beta"], []), ev
    # A set that did not fit the publication bound is no set at all.
    assert PR.loss_set_of({**ev, "predating_unexercised_truncated": True}) is None
    assert PR.loss_set_of({**ev, "predating_quarantined_unexercised_truncated":
                           True}) is None
    # And a row written before this revision, which recorded the quarantine as a count and
    # nothing else, still seeds nothing: 0 of the 653 `rung=tests` rows in this box's
    # `promotions.jsonl` (streamed 2026-11-29, never ordered whole) carry these lists,
    # which is why `predating-loss-floor.json` has never existed here.
    legacy = {k: v for k, v in ev.items() if "quarantined" not in k}
    assert PR.loss_set_of(legacy) is None


def test_a_landed_round_with_node_level_holes_seeds_the_loss_floor(tmp_path):
    """Clause 2: `reconcile` seeds the floor from those lists instead of reporting none.

    The state directory starts with no `predating-loss-floor.json`, which is the entire
    history of this box: `write_floor` has exactly two callers, both inside `reconcile`,
    and the seed arm needs `loss_set_of` to answer with a pair -- which it never has,
    because `to_event` wrote `predating_unexercised` as an int and no ids. So every run
    answered `no floor file at ...`, `gate._predating_floor()` reported unusable, and the
    rung graded each round against the moving newest-green baseline alone.
    """
    state = tmp_path / "state"
    state.mkdir()
    missing = PR.load_floor(state)
    assert missing["usable"] is False and "no floor file at" in missing["reason"], missing
    rows = [
        {"rung": "tests", "round_id": "SM_SEED", "predating_status": "losses",
         "predating_unexercised_nodes": ["tests/test_untouched.py::test_alpha"],
         "predating_absent_files": [],
         "predating_quarantined_unexercised_nodes": [
             "tests/test_touched.py::test_gamma"],
         "predating_quarantined_absent_files": []},
        {"event": "promoted", "commit": "c1", "round_id": "SM_SEED"},
        {"event": "settled", "commit": "c1"},
    ]
    out = PR.reconcile(state, rows)
    assert out["usable"] is True, out
    assert out["round_id"] == "SM_SEED", out
    assert out["loss_nodes"] == ["tests/test_touched.py::test_gamma",
                                 "tests/test_untouched.py::test_alpha"], out
    assert out["reason"] == "recorded by the durable event of SM_SEED", out
    assert PR.floor_path(state).is_file(), PR.floor_path(state)
    # The same rows without the node-level lists are the state of every row this box has
    # ever written, and they still seed nothing -- the seed is earned by publishing ids,
    # not by having promoted.
    pre = [{k: v for k, v in row.items() if "quarantined" not in k} for row in rows]
    assert PR.reconcile(tmp_path / "state2", pre)["usable"] is False


def test_a_hole_the_baseline_round_itself_left_unexercised_is_excused_not_forbidden(tmp_path, monkeypatch):
    """Clause 3: a hole the baseline did not exercise is not this round's, and is counted.

    Reproduces the refusal of #4695 and #4711 itself, in miniature. The baseline round
    edited `tests/test_touched.py` -- carried here as that report's `changed_paths`, the
    only trace a pre-#4711 report leaves of a quarantine whose ids it never published --
    and reported NO holes, because a quarantined node never entered its hole list. This
    round changes `src/core.py` and nothing else, so that file is predating again and its
    permanent skip surfaces as a hole nobody could have reported: the 37-versus-33 refusal,
    with no quarantine of this round's own to hide behind. It must be excused, and the
    note must say how many were, because the hole is still a hole -- it simply is not this
    round's doing.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "passed"),
        ("tests.test_touched", "test_gamma", "skipped"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=([], []), baseline_diff=["tests/test_touched.py"],
        baseline_round="SM_20261129_164309")
    assert ok is True, detail
    assert data["predating_inherited_skips"] == 1, data
    assert data["predating_new_unexercised_total"] == 0, data
    assert "excused 1 predating node(s)" in detail, detail
    assert "tests/test_touched.py::test_gamma" in detail, detail
    assert "SM_20261129_164309" in detail, detail
    assert "also left unexercised without recording" in detail, detail


def test_a_node_the_baseline_ran_green_still_refuses_however_wide_the_excusal_is(tmp_path, monkeypatch):
    """Clause 4: the excusal excuses a hole, never a loss the baseline can be shown to lack.

    The same baseline as the clause-3 case -- it quarantined `tests/test_touched.py` and
    reported no holes -- but this round also loses a node the baseline DID run:
    `tests/test_untouched.py::test_alpha`, in a file neither round edited, skipped where
    the baseline's record shows it passing. Nothing excuses it, so the rung still refuses
    and names it by id, while the quarantined skip beside it is excused in the same note.
    A second arm covers the file-level form: a predating file that produced no node at all
    here, and is in neither the baseline's hole list nor its quarantine, is still a refusal.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "skipped"),
        ("tests.test_untouched", "test_beta", "passed"),
        ("tests.test_touched", "test_gamma", "skipped"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=([], []), baseline_diff=["tests/test_touched.py"],
        baseline_round="SM_20261129_164309")
    assert ok is False, detail
    assert "1 predating test node(s) did not run" in detail, detail
    assert "tests/test_untouched.py::test_alpha" in detail, detail
    assert "tests/test_untouched.py::test_beta" not in detail, detail
    assert data["predating_inherited_skips"] == 1, data
    assert data["predating_new_unexercised_total"] == 1, data

    # The file-level arm: `tests/test_untouched.py` contributes no node at all, and the
    # baseline neither reported it silent nor quarantined it.
    other = tmp_path / "other"
    other.mkdir()
    silent = _junit(other / "01-parallel-full.xml", [
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        other, monkeypatch, changed=["src/core.py"], reports=[silent],
        baseline=([], []), baseline_diff=["tests/test_touched.py"],
        baseline_round="SM_20261129_164309")
    assert ok is False, detail
    assert "1 predating test file(s) produced no node at all" in detail, detail
    assert "tests/test_untouched.py" in detail, detail


# ---------------------------------------------------------------------------
# #4742 — THE FLOOR IS WHAT EXCUSES A PERMANENT SKIP, not the baseline.
#
# `tests/test_eval_ceiling_fields.py` carries four nodes that skip by a LANDED commit
# (`c7597be2`; the reason names `LLOYD_CI`, which nothing on this box sets). They were
# in the loss floor until the round that edited that file, SM_20261130_093914, retired
# them on quarantine grounds — `predating_retired_nodes`, reason "… is in this round's
# diff, so its nodes are quarantined and no longer predating evidence" — and
# `apply_retirement` honoured the record because it had a reason. Since then every round
# based on that commit is refused for them: SM_20261201_054004's `tests` rung reported
# `predating_new_unexercised_total: 4`, `predating_inherited_skips: 0`,
# `predating_floor_round: SM_20261130_093914`. The two tests below are that refusal and
# its fix, on the same run: the floor holding 33 nodes charges the round four holes it
# did not dig, the floor holding all 37 excuses them by name.
# ---------------------------------------------------------------------------

CEILING_FILE = "tests/test_eval_ceiling_fields.py"
CEILING_NODES = [
    f"{CEILING_FILE}::test_baseline_carries_ceiling_label_agreement_and_normalized",
    f"{CEILING_FILE}::test_no_artifact_emits_ceiling_null_with_a_reason",
    f"{CEILING_FILE}::test_raw_values_unchanged_by_the_ceiling",
    f"{CEILING_FILE}::test_seed_side_anchorless_fields_present_and_unmodified",
]
#: The four nodes as the base tree carries them, skipped at run time by `LLOYD_CI`.
CEILING_SOURCE = "import pytest\n" + "".join(
    f"@pytest.mark.skip(reason='retrieval eval needs LLOYD_CI=1')\n"
    f"def {n.split('::')[1]}():\n    assert 1\n\n" for n in CEILING_NODES)
#: The 33 holes the poisoned floor still forbids: stand-ins for the live residue.
OTHER_HOLES = [f"tests/test_other_{i}.py::test_hole_{i}" for i in range(33)]


#: The same four nodes with NO marker in the base blob: the skip is then something this
#: round's own run produced, which is the only hole the differential can charge (#4783).
CEILING_SOURCE_BARE = "import pytest\n" + "".join(
    f"def {n.split('::')[1]}():\n    assert 1\n\n" for n in CEILING_NODES)


def _ceiling_run(tmp_path, monkeypatch, *, floor_nodes: list[str],
                 base_marks: bool = True):
    """A whole-suite run that leaves the four ceiling nodes skipped, over a given floor.

    The round's diff is `src/core.py` alone, so nothing about that test file is this
    round's doing: the lineage rule sees the file untouched and puts all four skips into
    `predating_unexercised_nodes` — which is the honest report, and the one the floor has
    to be able to absorb. Returns `(ok, detail, data)`.

    `base_marks` says WHO owns the skip. True is the box's shape — what
    `tests/test_eval_ceiling_fields.py` really carries, a `@pytest.mark.skip` on each
    function IN THE BASE BLOB — and #4783 rules that no round is chargeable for a mark it
    inherited. False leaves the base blob unmarked, so a skip in this run is this round's
    own doing and the differential has something it is allowed to charge.
    """
    monkeypatch.setitem(BASE_TEST_FILES, CEILING_FILE,
                        CEILING_SOURCE if base_marks else CEILING_SOURCE_BARE)
    report = _junit(tmp_path / "ceiling.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "passed"),
        ("tests.test_touched", "test_gamma", "passed"),
    ] + [(f"tests.{CEILING_FILE.split('/')[1][:-3]}", n.split("::")[1], "skipped")
         for n in CEILING_NODES])
    g = _ready_lineage_gate(tmp_path, monkeypatch, changed=["src/core.py"],
                            reports=[report])
    PR.write_floor(tmp_path / "state", round_id="SM_20261130_093914",
                   loss_nodes=list(floor_nodes), absent_files=[],
                   reason="seeded")
    counts = {"collected": 7, "passed": 3, "tests_skipped": 4, "failed": 0,
              "errors": 0, "xfailed": 0, "skipped": 0}
    ok, detail, data = g._tests_pass(counts, None, {})
    return ok, detail, data


def test_a_ceiling_skip_the_floor_does_not_hold_is_charged_to_the_round(tmp_path,
                                                                       monkeypatch):
    """A floor that loses four holes is charged — when this round owns the skip.

    The refusal this node has pinned since #4742 is unchanged in shape and in every number:
    33 floor nodes, four of the suite's holes missing from it, `predating_inherited_skips:
    0`, the figures SM_20261201_054004 reported. What #4783 moved is WHOSE skip it is. The
    fixture used to seed the ceiling file's base blob with the very `@pytest.mark.skip` the
    real `tests/test_eval_ceiling_fields.py` carries, and asked for a refusal anyway —
    which is the reading that reddens a box forever: a refusal writes no green run, so the
    floor never advances past the landing that planted the mark, and every successor is
    charged for a decorator it cannot have written. So the base blob here is UNMARKED
    (`base_marks=False`): a run that skips these four has made them skip, and the guard
    fires with the same detail it always produced.

    The inherited-mark case is not left ungraded — it is the substance of #4783's own four
    nodes below, and the floor-holds-them half is the companion node after this one.
    """
    ok, detail, data = _ceiling_run(tmp_path, monkeypatch, floor_nodes=OTHER_HOLES,
                                    base_marks=False)
    assert ok is False, detail
    assert "4 predating test node(s) did not run" in detail, detail
    assert "differential against SM_20261130_093914" in detail, detail
    assert "newly forbidden node(s) (4)" in detail, detail
    assert data["predating_new_unexercised_total"] == 4, data
    assert data["predating_inherited_skips"] == 0, data
    assert data["predating_floor_round"] == "SM_20261130_093914", data
    # The prose matches the figure: a refusal that quietly excused while still charging the
    # round would be the same blindness one line quieter (#4711 clause 3).
    assert "excused" not in detail, detail


def test_a_ceiling_skip_the_floor_holds_is_inherited_and_passes_by_name(tmp_path,
                                                                       monkeypatch):
    """Clause 5: with the four holes back in the floor the residue is 0 and it passes.

    The same run, the same refusal-ready state of the box, one difference: the floor
    holds all 37 nodes. Then `predating_new_unexercised_total` is 0, the four ids are
    counted in `predating_inherited_skips` and named in the rung's own detail — the
    figures have to be readable off `gate.json`, because the round that has to act on
    them is not the round that can still open the floor file — and the rung passes.
    """
    ok, detail, data = _ceiling_run(tmp_path, monkeypatch,
                                    floor_nodes=[*OTHER_HOLES, *CEILING_NODES])
    assert ok is True, detail
    assert data["predating_new_unexercised_total"] == 0, data
    assert data["predating_new_unexercised"] == [], data
    assert data["predating_inherited_skips"] == 4, data
    assert sorted(data["predating_inherited_skip_nodes"]) == sorted(CEILING_NODES), data
    for node in CEILING_NODES:
        assert node in detail, f"{node} is not named in the rung note: {detail}"
    assert "loss floor recorded by SM_20261130_093914" in detail, detail
    # The ids are not merely listed beside a bare `0`: the note has to say WHY they are
    # excused, and say it as the floor's own record. #4711's sentence ("the baseline round
    # also left them unexercised without recording") is the wrong why here — a hole the
    # store names out loud is not a hole the baseline could not see, and a reader told the
    # wrong why goes looking in the wrong round (#4742).
    assert "already records as unexercised" in detail, detail
    assert "also left unexercised without recording" not in detail, detail


# ---------------------------------------------------------------------------
# #4783 — A SKIP A LANDED COMMIT WROTE IS NOT THIS ROUND'S LOSS EITHER.
#
# #4711 excused a hole the baseline round HID from its own lists; #4742 excused a hole the
# FLOOR already held. Neither term reaches the third case, and the third case is what
# stopped SM_20261202_112042 (#4778's round) dead:
#
#   1 predating test node(s) did not run in test files this round did NOT change …
#   tests/test_observation_compression_eval.py — newly forbidden node(s) (1):
#   tests/test_observation_compression_eval.py::test_the_corpus_the_published_note_names_still_has_that_size
#
# (copied verbatim from the `detail` of the `tests` rung in
# /home/alansrobotlab/.local/state/lloyd-automod/rounds/SM_20261202_112042/gate.json, for
# head 6d9b36f49c960c0f5d50fe208ecd94630db27823).
#
# That node was introduced ALREADY MARKED `@needs_frontier_artifacts` by the landed commit
# `32508176f` — which is that round's own base — and its marker always fires under a gate
# run, because `EVAL_OUT` is `Path.home()/"lloyd-data"/"eval-out"` while the rung runs the
# suite with `$HOME` pointed at the round's own home. The landing round therefore published
# a node that skips in every later gate run and, since `predating_evidence` counts a node as
# quarantined only when the name already existed at that round's base, recorded it in NO hole
# list at all: not `quarantined_node_ids`, not `predating_quarantined_unexercised_nodes`, not
# `predating_unexercised_nodes` — all three read out of SM_20261202_103442's own report. And
# every successor pays it forever, because a refusal writes no green run and only a green run
# moves the floor.
#
# The five nodes below are the four edges of a fourth term plus the seam it reads through:
# the base commit's own blob excuses a mark it already carries, and NOTHING ELSE does — not
# the working tree, not a file this round rewrote, not a name that only looks present, not a
# blob that cannot be parsed.
# ---------------------------------------------------------------------------

ARTIFACT_FILE = "tests/test_box_artifact_gated.py"
#: Marked the way the real file marks it: the decorator spelled out.
MARKED_EXPLICIT = f"{ARTIFACT_FILE}::test_the_store_the_note_names_still_has_that_size"
#: Marked through a module-level alias — the `needs_frontier_artifacts =
#: pytest.mark.skipif(...)` route, invisible to a probe that matched decorator TEXT against
#: `mark.skipif`, which is the shape the real node has and the one such a probe would miss.
MARKED_ALIAS = f"{ARTIFACT_FILE}::test_the_alias_gate_holds"
#: No marker anywhere: a node that skips because something moved underneath it.
UNMARKED = f"{ARTIFACT_FILE}::test_the_note_names_the_floor"
#: A name the base blob does not carry at all — #4685's rename, and #4711's dodge.
ABSENT_AT_BASE = f"{ARTIFACT_FILE}::test_the_size_moved"
ARTIFACT_SOURCE = (
    "import pytest\n"
    "needs_box_artifact = pytest.mark.skipif(True, reason='not from a round home')\n"
    "@pytest.mark.skipif(True, reason='no chromium from a round home')\n"
    "def test_the_store_the_note_names_still_has_that_size():\n    assert 1\n\n"
    "@needs_box_artifact\n"
    "def test_the_alias_gate_holds():\n    assert 1\n\n"
    "def test_the_note_names_the_floor():\n    assert 1\n")

#: A file whose base blob CANNOT be parsed, whose text nevertheless spells a marker.
UNPARSABLE_FILE = "tests/test_unparsable_at_base.py"
UNPARSABLE_NODE = f"{UNPARSABLE_FILE}::test_marked_but_unparsable"
UNPARSABLE_SOURCE = ("import pytest\n"
                     "@pytest.mark.skipif(True, reason='x')\n"
                     "def test_marked_but_unparsable(:\n    pass\n")
#: A file the base commit does not have at all.
NEVER_AT_BASE_FILE = "tests/test_never_at_base.py"
NEVER_AT_BASE = f"{NEVER_AT_BASE_FILE}::test_a_round_added_this_file"

#: The floor these tests grade against: usable, and it names NONE of these nodes. So the
#: floor's term (#4742) cannot be what excuses anything below, and an empty ledger directory
#: means there is no newest-green baseline for #4711's hidden-hole term to reach either.
EMPTY_FLOOR = {"usable": True, "round_id": "SM_FLOOR", "loss_nodes": [],
               "absent_files": [], "reason": "seeded", "source": "durable"}


def _base_ruling(tmp_path, monkeypatch, *, unexercised: list[str],
                 head_wrote: tuple[str, str] | None = None,
                 changed: list[str] | None = None):
    """Grade `_predating_ruling` over a run whose holes no EXISTING term holds.

    Three rails are held still so that only the new term can decide an outcome: the floor is
    usable and EMPTY (#4742's term excuses nothing), the ledger directory is empty (no
    newest-green baseline, so #4711's term excuses nothing), and the round's diff is
    `src/core.py` unless `changed` says otherwise (so a node named here is predating by
    construction — a file the round touched would be quarantined evidence instead).

    `head_wrote` is `(rel, new_source)`: a file whose WORKING TREE this round rewrote while
    its base blob stayed as it was — the marker that exists only at head.

    Returns `(refusal, note, counts, gate)`. The gate travels because the note names this
    round's base commit, and a test cannot assert on a sha it cannot read.
    """
    monkeypatch.setattr(G, "_predating_floor", lambda: dict(EMPTY_FLOOR))
    monkeypatch.setitem(BASE_TEST_FILES, ARTIFACT_FILE, ARTIFACT_SOURCE)
    monkeypatch.setitem(BASE_TEST_FILES, UNPARSABLE_FILE, UNPARSABLE_SOURCE)
    ev = {"status": PR.LOSSES, "unexercised_nodes": list(unexercised),
          "unexercised_total": len(unexercised), "absent_files": [], "absent_total": 0,
          "predating_failed": 0, "reasons": []}
    monkeypatch.setattr(PR, "predating_evidence", lambda *a, **k: dict(ev))
    gate = _ready_lineage_gate(tmp_path, monkeypatch,
                              changed=(["src/core.py"] if changed is None else changed),
                              reports=[], only=None)
    if head_wrote:
        (gate.worktree / head_wrote[0]).write_text(head_wrote[1], encoding="utf-8")
    counts: dict = {"workers": 8}
    refusal, note = gate._predating_ruling(counts, None)
    return refusal, note, counts, gate


def test_a_predating_skip_the_base_commit_already_marks_is_not_this_round_s_loss(
        tmp_path, monkeypatch):
    """Clause 1: a mark the base blob carries is inherited, and the residue is zero.

    The node that started this item, in miniature. Both fixture nodes carry their marker IN
    THE BASE BLOB — one spelled out, one through a module alias, the two forms the real file
    uses — and the floor names neither, so neither existing term can reach them. Before
    #4783 the rung refused right here, and that is the trap: a refusal writes no green run,
    the floor never advances past the landing that planted the mark, and every later round is
    refused for a marker it cannot have written.

    `predating_new_unexercised` has to be the EMPTY list and its total the EXACT zero the
    item asks the same head to publish, and the two nodes have to appear in the published
    excuse list — a term that quietly dropped them would satisfy the pass and fail the
    audit, which is the shape #4711 clause 3 and #4742 clause 5 both refused.
    """
    refusal, note, counts, _gate = _base_ruling(
        tmp_path, monkeypatch, unexercised=[MARKED_EXPLICIT, MARKED_ALIAS])
    assert refusal == "", f"a predating mark at base must not be charged: {refusal}"
    assert counts["predating_new_unexercised"] == [], counts
    assert counts["predating_new_unexercised_total"] == 0, counts
    assert counts["predating_base_inherited_skips"] == 2, counts
    assert sorted(counts["predating_base_inherited_skip_nodes"]) == sorted(
        [MARKED_EXPLICIT, MARKED_ALIAS]), counts
    # Folded into the headline figure as well, so a reader of the old key still sees every
    # node the run did not run for a reason outside this round.
    assert counts["predating_inherited_skips"] == 2, counts
    assert counts["predating_unexercised"] == 2, counts
    assert "excused 2 predating node(s)" in note, note
    assert MARKED_EXPLICIT in note and MARKED_ALIAS in note, note


def test_a_predating_skip_the_base_commit_does_not_mark_is_still_forbidden(
        tmp_path, monkeypatch):
    """Clause 2: the three ways a mark can be this round's own, each still refused.

    Arm A — the node exists at base UNMARKED and skipped anyway. A hole this round dug, and
    the blame has to read the way it has always read, naming the one node:
    `newly forbidden node(s) (1)`.
    Arm B — the marker exists only in the WORKING TREE. The base blob governs, so a round
    that added a decorator to a predating file is charged although the text on disk now
    carries one. Reading head instead of base is how a round excuses itself into a permanent
    skip one commit at a time, and it is why this is a base-vs-head compare rather than a
    wider allowance.
    Arm C — the marker IS at base, but the round edited that very file. The term is offered
    only nodes from files the diff does not name: in a file the round touched, a mark is
    evidence the round could have moved, and `predating.py` already treats that file's nodes
    as round-authored. This is the arm that keeps the fix from becoming #4685's exit.

    Each arm also has to publish `predating_base_inherited_skips == 0`, so the clause cannot
    be satisfied by a refusal that merely happens to be worded right: the reader needs the
    zero that proves the new term ran over the node and excused nothing.
    """
    refusal, _note, counts, _gate = _base_ruling(
        tmp_path, monkeypatch, unexercised=[UNMARKED])
    assert refusal, "a predating node with no marker at base must still refuse"
    assert "newly forbidden node(s) (1)" in refusal, refusal
    assert UNMARKED in refusal, refusal
    assert counts["predating_new_unexercised"] == [UNMARKED], counts
    assert counts["predating_new_unexercised_total"] == 1, counts
    assert counts["predating_base_inherited_skips"] == 0, counts
    assert counts["predating_base_inherited_skip_nodes"] == [], counts

    marked_now = ARTIFACT_SOURCE.replace(
        "def test_the_note_names_the_floor():",
        "@pytest.mark.skip(reason='the round made it skip')\n"
        "def test_the_note_names_the_floor():")
    refusal_b, _note_b, counts_b, _gate_b = _base_ruling(
        tmp_path / "b", monkeypatch, unexercised=[UNMARKED],
        head_wrote=(ARTIFACT_FILE, marked_now))
    assert refusal_b, "a marker that exists only at head must not excuse the round"
    assert "newly forbidden node(s) (1)" in refusal_b, refusal_b
    assert counts_b["predating_base_inherited_skips"] == 0, counts_b

    refusal_c, _note_c, counts_c, _gate_c = _base_ruling(
        tmp_path / "c", monkeypatch, unexercised=[MARKED_EXPLICIT],
        changed=[ARTIFACT_FILE])
    assert refusal_c, ("a marker in a file this round edited is the round's own to fix"
                       f": {refusal_c}")
    assert MARKED_EXPLICIT in refusal_c, refusal_c
    assert counts_c["predating_base_inherited_skips"] == 0, counts_c


def test_the_base_inherited_excuse_names_its_count_its_ids_and_its_commit(
        tmp_path, monkeypatch):
    """Clause 3: the fourth term is published, and published with its own why.

    The figures go into `counts`, the dict the rung writes into its `data`, into this
    round's `gate.json`, and into the durable event — the route #4711 clause 3 and #4742
    clause 5 took, because the round that must act on this line is not a round that can
    still open the base commit's blob. The note carries the COUNT, the NODE IDS and the BASE
    COMMIT, as a sentence of its own: borrowing the floor's wording or the baseline's would
    send a reader to the wrong artifact, which is the error #4742 filed a clause about.
    """
    refusal, note, counts, gate = _base_ruling(
        tmp_path, monkeypatch, unexercised=[MARKED_EXPLICIT, MARKED_ALIAS])
    assert refusal == "", note
    assert f"this round's own base commit {gate.base[:10]}" in note, note
    assert "already carries on that function" in note, note
    # The other two whys are NOT borrowed, and asserting their absence is the point: a note
    # that reused either sentence would be indistinguishable from a run graded by the floor.
    assert "already records as unexercised" not in note, note
    assert "also left unexercised without recording" not in note, note
    assert counts["predating_floor_round"] == "SM_FLOOR", counts
    assert counts["predating_base_inherited_skips"] == 2, counts
    assert counts["predating_inherited_skips"] == 2, counts
    assert sorted(counts["predating_base_inherited_skip_nodes"]) == sorted(
        [MARKED_EXPLICIT, MARKED_ALIAS]), counts


def test_a_base_blob_that_cannot_be_read_excuses_nothing(tmp_path, monkeypatch):
    """Clause 4: where the base cannot SAY, the node is charged — three shapes of that.

    Renamed away — the name is not in the base blob, so no function of that name carried any
    marker (#4685's exit through this very rail).
    File absent at base — the blob does not exist; a round cannot inherit a mark from a
    commit that had no such file.
    Unparsable blob — the bytes are there and they SPELL a decorator, but `ast.parse` fails,
    and a term that excused on a reading it did not finish is how #4685 comes back wearing a
    syntax error. This is `predating_evidence`'s existing rule for the quarantine count —
    unreadable is not unreadable-in-a-favourable-way — applied to the new term.

    Each arm is refused and named, and each publishes the zero, so none of them is quietly
    absorbed into the inherited figure.
    """
    for arm, node in (("renamed away", ABSENT_AT_BASE),
                      ("absent at base", NEVER_AT_BASE),
                      ("unparsable at base", UNPARSABLE_NODE)):
        refusal, _note, counts, _gate = _base_ruling(
            tmp_path / arm.replace(" ", "_"), monkeypatch, unexercised=[node])
        assert refusal, f"a base that cannot show the name ({arm}) must be charged"
        assert node in refusal, refusal
        assert counts["predating_new_unexercised_total"] == 1, counts
        assert counts["predating_base_inherited_skips"] == 0, counts
        assert counts["predating_base_inherited_skip_nodes"] == [], counts


def test_the_probe_reads_a_real_base_blob_at_every_route_a_skip_marker_arrives_by(tmp_path):
    """The process boundary this term crosses: `git show <base>:<file>`, read as AST.

    A subprocess, so it gets a test across it and not a stub beside it. The fixture repo's
    base commit gets the artifact-gated file and the unparsable one, and `skip_marks_at_base`
    runs against that real sha with `git` really on PATH — node ids in, verdicts out. It
    pins the three recognition routes the differential depends on (decorator spelled out,
    decorator through a module alias, and a PARAMETRISED id whose marker sits on the bare
    function name, the third being what would otherwise newly refuse every parametrised
    predating skip on this box), and the three refusals it must never survive: unmarked,
    renamed, and a blob that cannot be parsed while the file demonstrably sits at that base.

    The last assertion is the recurrence's other half: at a base that PREDATES the file every
    node reports False, so a round based before the landing gets exactly what it got before
    #4783 — no excuse.
    """
    _ref, base = _lineage_repo(tmp_path)
    root = tmp_path / "repo"
    (root / ARTIFACT_FILE).parent.mkdir(parents=True, exist_ok=True)
    (root / ARTIFACT_FILE).write_text(
        ARTIFACT_SOURCE + "\n@pytest.mark.skipif(True, reason='no chromium here')\n"
                          "@pytest.mark.parametrize('x', [1])\n"
                          "def test_parametrised_skip(x):\n    assert 1\n",
        encoding="utf-8")
    (root / UNPARSABLE_FILE).write_text(UNPARSABLE_SOURCE, encoding="utf-8")
    import subprocess

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                              text=True, check=True)

    git("add", "-A")
    git("commit", "-qm", "add the artifact-gated and the unparsable file")
    new_base = git("rev-parse", "HEAD").stdout.strip()
    assert PR._blob(root, new_base, UNPARSABLE_FILE) == UNPARSABLE_SOURCE, (
        "the unparsable file has to be AT this base, or the False below would only prove "
        "a missing blob")
    assert PR._blob(root, new_base, NEVER_AT_BASE_FILE) is None, (
        "the absent file must really be absent, or that arm proves nothing either")
    out = PR.skip_marks_at_base(root, new_base, [
        MARKED_EXPLICIT, MARKED_ALIAS, UNMARKED, ABSENT_AT_BASE, NEVER_AT_BASE,
        UNPARSABLE_NODE, f"{ARTIFACT_FILE}::test_parametrised_skip[1]"])
    assert out[MARKED_EXPLICIT] is True, out
    assert out[MARKED_ALIAS] is True, out
    assert out[f"{ARTIFACT_FILE}::test_parametrised_skip[1]"] is True, out
    assert out[UNMARKED] is False, out
    assert out[ABSENT_AT_BASE] is False, out
    assert out[NEVER_AT_BASE] is False, out
    assert out[UNPARSABLE_NODE] is False, out
    early = PR.skip_marks_at_base(root, base, [MARKED_EXPLICIT])
    assert early == {MARKED_EXPLICIT: False}, early


# --- A SKIP WRITTEN IN A HELPER IN THE SAME FILE (#5348) ----------------------
# `b65dc4b50` ("Map late Thunderbird exports and probe live names", 2026-12-20) ADDED
# tests/test_mcp_layer.py::test_the_live_aggregator_serves_no_unmapped_tb_bridge_export and
# put its `pytest.skip("set LLOYD_LIVE_AGGREGATOR=1 to probe the running aggregator")` in the
# module-level helper `_live_served_tool_names` (tests/test_mcp_layer.py:1580); the test
# function only calls that helper. The landing settled, which made the node PREDATING for
# every successor, and the probe above walked only each test def's own subtree — so the base
# blob read as carrying no marker at all (measured at that commit: 0 of 62 test defs
# marked), `excused` held nothing for it, and the `tests` rung refused every round based at
# it. Two of them, unrelated diffs, identical detail (SM_20261221_022547 at 19:09,
# SM_20261221_042001 at 20:57, both read out of their own gate.json):
#
#   1 predating test node(s) did not run in test files this round did NOT change …
#   tests/test_mcp_layer.py — newly forbidden node(s) (1):
#   tests/test_mcp_layer.py::test_the_live_aggregator_serves_no_unmapped_tb_bridge_export
#
# A refusal writes no green row, so the floor never advances past the landing that planted
# the mark and nothing on the box could forgive it. The fixture is that shape in miniature,
# with the bounds that stop the hop from excusing a node a round really did darken.

HELPER_FILE = "tests/test_helper_gated.py"
#: The real node in miniature: no decorator on it, and the skip one call away in this file.
HELPER_GATED = f"{HELPER_FILE}::test_the_live_aggregator_serves_no_unmapped_tb_bridge_export"
#: A skipping helper is defined here; this node never calls it.
HELPER_UNCALLED = f"{HELPER_FILE}::test_never_calls_the_gating_helper"
#: The skip sits in a helper IMPORTED from another module — no def node in this tree.
HELPER_IMPORTED = f"{HELPER_FILE}::test_calls_a_helper_it_imported"
#: No marker by any route: the node skipped because something moved under it.
HELPER_UNMARKED = f"{HELPER_FILE}::test_no_marker_at_all"
#: #4685's exit through this rail: a name the base blob does not carry.
HELPER_RENAMED = f"{HELPER_FILE}::test_the_gate_was_renamed_away"
HELPER_SOURCE = (
    "import os\n"
    "import pytest\n"
    "from other_module import skip_unless_ready\n"
    "LIVE_SKIP = 'set LLOYD_LIVE_AGGREGATOR=1 to probe the running aggregator'\n"
    "def _live_served_tool_names():\n"
    "    if os.environ.get('LLOYD_LIVE_AGGREGATOR') != '1':\n"
    "        pytest.skip(LIVE_SKIP)\n"
    "    return []\n"
    "def test_the_live_aggregator_serves_no_unmapped_tb_bridge_export():\n"
    "    assert _live_served_tool_names() == []\n"
    "def test_never_calls_the_gating_helper():\n"
    "    assert 1\n"
    "def test_calls_a_helper_it_imported():\n"
    "    skip_unless_ready()\n"
    "def test_no_marker_at_all():\n"
    "    assert 1\n")


def _repo_with_files(tmp_path, files: dict[str, str]):
    """The lineage repo plus `files` COMMITTED at base; returns `(root, base_sha)`.

    The commit is the point: `skip_marks_at_base` shells out to `git show <base>:<file>`, so
    a fixture that only wrote the working tree would have the probe read the OLD base and
    report False for reasons that have nothing to do with what it is being asked.
    """
    import subprocess

    root, _early = _lineage_repo(tmp_path)
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                              text=True, check=True)

    git("add", "-A")
    git("commit", "-qm", "add the helper-gated file")
    return root, git("rev-parse", "HEAD").stdout.strip()


def test_the_base_blob_probe_follows_a_skip_into_a_helper_in_the_same_file(tmp_path):
    """Clause 1: the node whose skip is one call away is skip-marked AT BASE.

    Read from a real blob through `git show`, not a stubbed parse: the claim is about what a
    LATER ROUND sees when it shells out for the base commit's copy of a file it never
    touched. `skip_marks_at_base` is the only arm of `excused` that can reach a mark a
    landing planted, so a False here is the whole refusal.
    """
    root, base = _repo_with_files(tmp_path, {HELPER_FILE: HELPER_SOURCE})
    assert PR._blob(root, base, HELPER_FILE) == HELPER_SOURCE, (
        "the helper-gated file has to be AT this base, or a True below would be luck")
    out = PR.skip_marks_at_base(root, base, [HELPER_GATED])
    assert out == {HELPER_GATED: True}, out


def test_the_helper_hop_stays_bounded_so_the_rail_still_bites(tmp_path):
    """Clause 2: six arms the widened probe must still refuse, in one real read.

    The hop is what #4685 would exploit if it went anywhere: an excuse the round wrote is
    an unearned pass, so every route by which a mark is NOT this file's, is NOT this
    function's, or CANNOT be read stays False and stays charged. Skip only in a helper
    imported from a different module; skip in a function this node never calls (the hop
    follows calls, not file proximity); no marker at all; a renamed node, absent from the
    base blob by name; a file the base commit does not have; and a blob whose bytes spell a
    decorator but which `ast.parse` rejects — a term that excused on a reading it did not
    finish is how the rename rail comes back wearing a syntax error.
    """
    root, base = _repo_with_files(tmp_path, {HELPER_FILE: HELPER_SOURCE,
                                             UNPARSABLE_FILE: UNPARSABLE_SOURCE})
    assert PR._blob(root, base, UNPARSABLE_FILE) == UNPARSABLE_SOURCE, (
        "the unparsable file must be AT this base, or its False proves only a missing blob")
    assert PR._blob(root, base, NEVER_AT_BASE_FILE) is None, (
        "the absent file must really be absent, or that arm proves nothing either")
    out = PR.skip_marks_at_base(root, base, [
        HELPER_UNCALLED, HELPER_IMPORTED, HELPER_UNMARKED, HELPER_RENAMED,
        NEVER_AT_BASE, UNPARSABLE_NODE])
    assert out == {HELPER_UNCALLED: False, HELPER_IMPORTED: False, HELPER_UNMARKED: False,
                   HELPER_RENAMED: False, NEVER_AT_BASE: False, UNPARSABLE_NODE: False}, out
    # And the hop cannot reach backwards: at a base that predates the file the node that IS
    # helper-gated now reports False, which is what every round based BEFORE the landing got
    # before #5348 — no excuse, unchanged.
    early_root, early_base = _lineage_repo(tmp_path / "early")
    assert PR.skip_marks_at_base(early_root, early_base, [HELPER_GATED]) == {
        HELPER_GATED: False}


def test_a_helper_gated_predating_node_is_booked_not_charged(tmp_path, monkeypatch):
    """Clause 3: the rung passes on that node and NAMES it — booked, never dark.

    The live refusal in miniature. The base blob carries the file with the skip in its
    helper; this round's diff is `src/core.py`, so the node is predating by construction; the
    floor is usable and empty and the ledger holds no baseline, so no other term can be what
    forgives it. The residue has to be the exact zero the item asks the next head to publish
    AND the node has to appear in `predating_base_inherited_skip_nodes`: a pass that dropped
    the id would satisfy the rung and fail the audit, which is what #4711 clause 3 and
    #4742 clause 5 both refused.
    """
    monkeypatch.setitem(BASE_TEST_FILES, HELPER_FILE, HELPER_SOURCE)
    refusal, note, counts, gate = _base_ruling(
        tmp_path, monkeypatch, unexercised=[HELPER_GATED])
    assert refusal == "", f"a skip the base helper carries must not be charged: {refusal}"
    assert counts["predating_new_unexercised"] == [], counts
    assert counts["predating_new_unexercised_total"] == 0, counts
    assert counts["predating_base_inherited_skips"] == 1, counts
    assert counts["predating_base_inherited_skip_nodes"] == [HELPER_GATED], counts
    assert HELPER_GATED in note, note
    assert gate.base[:10] in note, f"the excuse has to name the commit that carries it: {note}"


def test_the_live_aggregator_probe_carries_a_base_visible_marker_on_the_function():
    """Clause 4: predating's own reading of the real file marks the node that jammed the loop.

    This is the term that lets ONE landing clear its own trap. The ruling is applied by the
    live checkout's code (`app/routers/workers.py` imports `scripts.automod.gate`; the runner
    only runs pytest with `cwd=worktree`), so a round that only fixed the probe would be
    refused by the unfixed rail during its own gate. Declaring the gate on the def instead
    makes the base blob spell a mark the rail ALREADY understands, and the file is in that
    round's diff, so its nodes are quarantined — which is why this test asserts the decorator
    route specifically, not just the widened hop. A change that only needed the hop would
    still leave every round based between `b65dc4b50` and this one refused.
    """
    src = Path(__file__).with_name("test_mcp_layer.py").read_text(encoding="utf-8")
    node = "test_the_live_aggregator_serves_no_unmapped_tb_bridge_export"
    marked = PR._skip_marked_functions(src)
    assert marked is not None, "the real file has to parse, or the probe sees nothing"
    assert marked.get(node) is True, (
        f"predating must read the live-aggregator gate off {node}")
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef) and n.name == node)
    assert any(PR._carries_skip(ast.unparse(d)) for d in fn.decorator_list), (
        "the node's marker has to sit on the def: the hop alone would leave every round "
        "based on the commit that planted the helper gated still refused")
# --- A HOLE THE FLOOR LACKS BUT THE BASELINE PUBLISHED (#4728) ----------------
# Clause: a predating hole that the newest green full row PUBLISHED in its own
# `predating_unexercised_nodes` / `predating_absent_files`, and which the loss floor does not
# hold, is excused as inherited instead of charged to the next round as newly forbidden.
#
# The trap is structural, not transient. `predating.reconcile` moves the floor by two routes
# only -- a seed from a landed round's full loss set, and an advance built from
# `predating_retired_nodes`, which only ever REMOVES ids -- so a hole the floor lacks can
# never enter it. A round cannot retire such a hole either (retiring needs the node to have
# run green, or the node's file in that round's diff), and a refusal writes no green row, so
# the baseline never moves either. Nothing on the box could ever forgive one.
#
# The live instance is SM_20261130_163350, refused at base e3698f1c on four `LLOYD_CI` skips
# in tests/test_eval_ceiling_fields.py (gate.json: `predating_new_unexercised_total: 4`,
# `predating_inherited_skips: 0`) 22 minutes after SM_20261130_160959 (#4723) landed past the
# same rail (`predating_inherited_skips: 4`, `predating_new_unexercised_total: 0`). That
# landing installed a PRECISE green full row whose empty #4711 quarantine lists retired the
# coarse `quarantine_files` arm which had been covering the four, and the floor
# (SM_20261130_093914, 33 nodes) names none of them.

FLOOR_WITHOUT_THE_HOLE = {
    "usable": True, "round_id": "SM_FLOOR",
    "loss_nodes": ["tests/test_legacy.py::test_old_skip"], "absent_files": [],
    "reason": "seeded", "source": "durable"}


def test_a_hole_the_floor_lacks_but_the_baseline_published_is_excused(tmp_path, monkeypatch):
    """Clause 1: the baseline's own published hole is folded, not charged to this round.

    The live refusal in miniature. `tests/test_untouched.py::test_beta` skips in a file this
    round did not change; the newest green full row PUBLISHES it in
    `predating_unexercised_nodes` and quarantines nothing (both #4711 lists present and empty,
    which is what retires the file-granular arm); the floor holds one unrelated node and not
    this one. As shipped, the rung subtracted the floor plus the quarantine-hidden lists and
    nothing else, so a hole the last landed round recorded -- and itself got excused for --
    came back as newly forbidden: 4 such nodes on the live box, 1 here. Folding the
    baseline's published list leaves the new-loss total at 0 and the rung green.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=(["tests/test_untouched.py::test_beta"], []),
        baseline_hidden=([], []),
        baseline_round="SM_20261130_160959",
        floor=FLOOR_WITHOUT_THE_HOLE)
    assert ok is True, detail
    assert data["predating_new_unexercised_total"] == 0, data
    assert data["predating_new_unexercised"] == [], data
    assert data["predating_new_absent_files"] == [], data
    # Graded against the floor, not the moving baseline: the fold is a third term in the
    # subtraction, not a substitute for the record the rail is measured against.
    assert "differential against the loss floor recorded by SM_FLOOR" in detail, detail
    assert ("already recorded as such by SM_FLOOR or by the newest green full run "
            "SM_20261130_160959") in detail, detail


def test_a_silent_predating_file_the_baseline_published_is_excused_too(tmp_path, monkeypatch):
    """Clause 2: the file arm folds the same way, or the rail reopens one arm over.

    `tests/test_untouched.py` contributed no node at all here -- the on-disk shape of a
    module-level `pytest.importorskip` -- the newest green row published exactly that in
    `predating_absent_files`, and the floor's absent list is empty. Zero such files exist on
    the live box today (`absent 0` in the live baseline), so this arm is latent rather than
    firing; a one-sided fix would leave the identical trap sitting one arm over, waiting for
    the first predating file to go silent behind a floor that never heard of it.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=([], ["tests/test_untouched.py"]),
        baseline_hidden=([], []),
        baseline_round="SM_20261130_160959",
        floor=FLOOR_WITHOUT_THE_HOLE)
    assert ok is True, detail
    assert data["predating_new_absent_files"] == [], data
    assert data["predating_new_unexercised_total"] == 0, data
    assert data["predating_inherited_skips"] == 1, data
    assert "excused 1 predating test file(s) (tests/test_untouched.py)" in detail, detail
    assert "SM_20261130_160959" in detail, detail


def test_a_node_the_baseline_ran_green_is_still_refused_beside_a_folded_hole(tmp_path,
                                                                            monkeypatch):
    """Clause 3: the fold excuses a recorded hole, never a node the baseline ran green.

    The clause-1 fixture with one change: `tests/test_untouched.py::test_alpha` is skipped
    where that row shows it passing. It is in no floor, in no hole list and in no quarantine,
    so nothing excuses it and the refusal still names it by id while the folded hole beside it
    is booked as inherited in the same note. A fold that swallowed this would leave the rail
    unable to fail, which is the whole purpose the differential exists for.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "skipped"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=(["tests/test_untouched.py::test_beta"], []),
        baseline_hidden=([], []),
        baseline_round="SM_20261130_160959",
        floor=FLOOR_WITHOUT_THE_HOLE)
    assert ok is False, detail
    assert data["predating_new_unexercised_total"] == 1, data
    assert data["predating_new_unexercised"] == [
        "tests/test_untouched.py::test_alpha"], data
    assert data["predating_inherited_skips"] == 1, data
    assert "1 predating test node(s) did not run" in detail, detail
    assert "newly forbidden node(s) (1): tests/test_untouched.py::test_alpha" in detail, detail
    # The folded hole is booked on the same row as the refusal it did not cause, so the
    # figures name both populations — one node this round lost, one it inherited. (A refusal
    # carries the blame line, not the pass note, so the booking is graded on the counts.)
    assert data["predating_inherited_skip_nodes"] == [
        "tests/test_untouched.py::test_beta"], data


def test_a_hole_folded_from_the_baseline_list_is_still_booked_and_named(tmp_path,
                                                                        monkeypatch):
    """Clause 4: the fold excuses the hole and never hides it.

    The same run as clause 1, graded on its reporting. `_inherited()` knows only the
    quarantine arms, so a hole excused solely by the baseline's published list falls out of
    `new_loss` and out of `inherited` both unless it has a population of its own: the count
    would stay 0 and the hole would go dark, which is the exact blindness #4711 clause 3
    exists to prevent. The note is graded too -- it must not attribute this excuse to that
    round's quarantine, because this baseline quarantined nothing and published the hole
    instead, and a reader sent to a diff that does not hold the skip learns nothing.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=(["tests/test_untouched.py::test_beta"], []),
        baseline_hidden=([], []),
        baseline_round="SM_20261130_160959",
        floor=FLOOR_WITHOUT_THE_HOLE)
    assert ok is True, detail
    assert data["predating_inherited_skips"] == 1, data
    assert data["predating_inherited_skip_nodes"] == [
        "tests/test_untouched.py::test_beta"], data
    assert "excused 1 predating node(s)" in detail, detail
    assert "tests/test_untouched.py::test_beta" in detail, detail
    assert "published in its own hole list" in detail, detail
    assert "SM_FLOOR never absorbed" in detail, detail
    assert "its own diff quarantined" not in detail, detail


def test_a_capped_baseline_hole_list_is_never_folded(tmp_path, monkeypatch):
    """Clause 5: a baseline that admits its own list was capped cannot be subtracted from.

    The clause-1 fixture with `predating_unexercised_truncated` on the row. A cap means the
    ids that did not fit are unlabelled, so folding the partial set forgives precisely the
    holes nobody can see -- the direction that lets a suite skip its way to green one batch of
    files at a time. The rung therefore applies no differential at all and falls to its own
    derived skip ceiling, and says which of its lists was capped rather than claiming there
    was no baseline to read.
    """
    report = _junit(tmp_path / "01-parallel-full.xml", [
        ("tests.test_untouched", "test_alpha", "passed"),
        ("tests.test_untouched", "test_beta", "skipped"),
        ("tests.test_touched", "test_gamma", "passed"),
    ])
    ok, detail, data = _lineage_gate(
        tmp_path, monkeypatch, changed=["src/core.py"], reports=[report],
        baseline=(["tests/test_untouched.py::test_beta"], []),
        baseline_hidden=([], []),
        baseline_round="SM_20261130_160959",
        baseline_unex_truncated=True,
        floor=FLOOR_WITHOUT_THE_HOLE)
    assert ok is True, detail
    assert "count rail was applied" in detail, detail
    assert ("the hole list published by the newest green full run SM_20261130_160959 was "
            "capped") in detail, detail
    # Nothing of the differential ran: no subtraction, so no new-loss total, and no fold
    # either -- the hole is graded by the count, not excused by a list it cannot trust.
    assert "differential against" not in detail, detail
    assert "predating_new_unexercised_total" not in data, data
    assert "predating_inherited_skips" not in data, data
