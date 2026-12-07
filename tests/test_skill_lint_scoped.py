"""`skill_lint`'s SCOPED_SKILL bucket: a migration skill's `ends_when`, executed.

Backlog **#4965**. A migration-scoped skill states a before-state, an end state and the
transition, exists for one job, and is meant to die when the job is done. Nothing in the
skill surface could say when: the loader's whole lifecycle policy is one string test
(`agent_mcp/skills.py:88` `_QUARANTINE_STATUSES`, read by `is_quarantined_skill_file` at
`:231`). At this round's base the library was 223 `skills/*/SKILL.md` files, 212 of them
parsed to `status: active`, and `git grep -l ends_when -- 'skills/*/SKILL.md'` returned no
file at all — measured 2026-12-07 through the loader's own YAML parse, not by grep.
So an instruction needed only for one multi-round job is written as a permanent skill and
stays loaded after the job — the source talk's own incident is a skill still naming Zod
three weeks after the move to Effect Schema, and #1580 is the same shape on this box, a
skill that outlived its own retirement banner while the index kept advertising it.

This bucket is the READ half: run each declared `ends_when: {command, expect}`, publish
one verdict per declaring skill, and name an `active` skill whose condition now passes as
due to retire. It is report-only, and
`tests/test_skill_lint_gates.py::test_the_scoped_skill_bucket_adds_no_finding_to_any_other_category`
is the node that proves it. The writer half — a nightly that flips `status: archived` — is
deliberately absent: #1580's repair could not be an archive because a bench asserts the
skill is still advertised, so an auto-archive keyed on a passing predicate can go red on
the library's own tests, and an archiving job would be a second vault writer able to
destroy a good skill's text. `check_stale`'s `status: active` exemption is also untouched,
per #1603's standing ruling of 2026-10-20, which forbids bulk re-marking the 212
`status: active` frontmatters: STALE stays where that ruling left it and the scoped case rides in its own
category instead of editing that one.

The three verdicts are `met` (stdout contains `expect`), `unmet` (it does not) and
`unrunnable` (the predicate is malformed, or the command could not be executed).
`unrunnable` is the load-bearing one: #4965's clause 2 is that a vague predicate must read
as broken rather than as a lifecycle that passed, and the shape that would do the most
damage is `expect: ""`, which every string contains.
"""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "skill_lint.py"

_SPEC = importlib.util.spec_from_file_location("skill_lint", SCRIPT)
assert _SPEC and _SPEC.loader
sl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sl)

#: A token no other file in this repo prints, so a `met` here cannot come from anywhere
#: but the fixture's own command.
PASSED = "SCOPED-END-CONDITION-SATISFIED"

#: Stands in for an `ends_when:` whose value is YAML null, which `None` cannot express
#: here because `None` is also the helper's "write no key at all".
NULL = object()


def _write_skill(root: Path, slug: str, *, status: str = "active",
                 ends_when=..., description: str = "Fixture scoped skill.",
                 tags: list[str] | None = None) -> Path:
    """One skill at `<root>/<slug>/SKILL.md`, with, without, or with a broken `ends_when`.

    `ends_when=...` writes no key. Any other value is written, including the shapes that
    are not a `{command, expect}` mapping, because those shapes are what clause 2 is about
    and they have to survive the round trip through the real front-matter parser.
    """
    d = root / slug
    d.mkdir(parents=True, exist_ok=True)
    fm = [f"name: {slug}", f"description: {description}", f"status: {status}"]
    if tags is not None:
        fm.append("tags: [" + ", ".join(tags) + "]")
    if ends_when is not ...:
        if isinstance(ends_when, dict) and ends_when:
            fm.append("ends_when:")
            for k, v in ends_when.items():
                fm.append(f"  {k}: {v!r}" if isinstance(v, str) else f"  {k}: {v}")
        elif ends_when is NULL:
            fm.append("ends_when: null")
        elif isinstance(ends_when, list):
            fm.append("ends_when: [" + ", ".join(ends_when) + "]")
        elif isinstance(ends_when, str):
            fm.append(f"ends_when: {ends_when}")
        else:
            fm.append(f"ends_when: {ends_when!r}")
    (d / "SKILL.md").write_text(
        "---\n" + "\n".join(fm) + "\n---\n"
        f"# {slug}\n\nBody.\n", encoding="utf-8")
    return d


def _records(skills_root: Path):
    from agent_mcp.skills import iter_active_skills
    return list(iter_active_skills(roots=[skills_root]))


def _corpus(root: Path) -> Path:
    """A six-skill library: clean, dead, and one skill per scoped state."""
    skills = root / "skills"
    _write_skill(skills, "plain")
    _write_skill(skills, "dead", description="", tags=[])
    _write_skill(skills, "scoped-done",
                 ends_when={"command": f"echo {PASSED}", "expect": PASSED})
    _write_skill(skills, "scoped-open",
                 ends_when={"command": "echo still-migrating", "expect": PASSED})
    _write_skill(skills, "scoped-scalar", ends_when="when the tests pass")
    _write_skill(skills, "scoped-empty-expect",
                 ends_when={"command": f"echo {PASSED}", "expect": ""})
    return skills


def _scoped_section(report: str) -> str:
    """The `### SCOPED_SKILL` block, so a row lookup cannot land in another table."""
    start = report.index("### SCOPED_SKILL")
    rest = report[start + 1:]
    nxt = rest.find("\n### ")
    end = start + 1 + (nxt if nxt != -1 else len(rest))
    nxt2 = rest.find("\n## ")
    if nxt2 != -1:
        end = min(end, start + 1 + nxt2)
    return report[start:end]


def _row(report: str, slug: str) -> str:
    return next(l for l in _scoped_section(report).splitlines()
                if l.startswith(f"| `{slug}` "))


@pytest.fixture()
def linted(tmp_path):
    """`lint()` over `_corpus`, plus the row lookups every node below reads."""
    result = sl.lint(skill_records=_records(_corpus(tmp_path)))
    rows = {r["name"]: r for r in result["scoped_skill"]}
    return result, rows


def test_a_declared_end_condition_gets_exactly_one_verdict_per_skill(linted):
    """#4965 clause 1: every declaring skill is executed and reported, once each.

    `plain` and `dead` state no end condition and have no row at all — a skill that
    declared nothing is not an unmet skill — and the four that declared one each carry
    their own verdict, so the report can never show a scoped skill with no verdict or
    with two of them.
    """
    result, rows = linted
    assert set(rows) == {"scoped-done", "scoped-open", "scoped-scalar",
                         "scoped-empty-expect"}
    assert {n: r["verdict"] for n, r in rows.items()} == {
        "scoped-done": "met",
        "scoped-open": "unmet",
        "scoped-scalar": "unrunnable",
        "scoped-empty-expect": "unrunnable",
    }
    ctx = result["scoped_skill_context"]
    assert (ctx["declared"], ctx["met"], ctx["unmet"], ctx["unrunnable"]) == (4, 1, 1, 2)
    assert ctx["findings"] == ctx["due_to_retire"] + ctx["unrunnable"]
    assert ctx["declared"] <= ctx["scanned"]


def test_a_malformed_predicate_is_unrunnable_and_can_never_be_met(tmp_path):
    """#4965 clause 2: a broken predicate reads as broken, never as a passed lifecycle.

    Each shape is linted on its own with a command that WOULD print the expect token, so
    a node passing here proves the verdict came from the shape and not from the run. The
    `expect: ''` row in particular would read `met` on any output at all if the empty
    string were allowed through, which is how a skill would look finished the night it was
    written; the scalar row is what `ends_when: when the tests pass` — the prose predicate
    the item's risk section calls worse than none — actually parses to.
    """
    shapes = {
        "scalar": "when the tests pass",
        "list": ["the tests pass"],
        "empty-mapping": {},
        "no-command": {"expect": PASSED},
        "blank-command": {"command": "   ", "expect": PASSED},
        "no-expect": {"command": f"echo {PASSED}"},
        "empty-expect": {"command": f"echo {PASSED}", "expect": ""},
        "integer-expect": {"command": f"echo {PASSED}", "expect": 0},
        "yaml-null": NULL,
    }
    for i, (label, spec) in enumerate(shapes.items()):
        skills = tmp_path / f"lib{i}" / "skills"
        _write_skill(skills, "broken", ends_when=spec)
        rows = {r["name"]: r
                for r in sl.lint(skill_records=_records(skills))["scoped_skill"]}
        assert "broken" in rows, f"{label}: no row at all for a declared key"
        row = rows["broken"]
        assert row["verdict"] == "unrunnable", f"{label}: {row}"
        assert row["due_to_retire"] is False, f"{label}: {row}"
        assert row["reasons"], f"{label}: unrunnable with no reason recorded: {row}"


def test_an_unrunnable_predicate_is_never_executed():
    """A malformed shape reaches no shell, so a broken `command` cannot run either.

    `{"command": "rm -rf …", "expect": ""}` is a plausible authoring mistake, and running
    it on the theory that the row might still be salvageable is the one thing a predicate
    runner must not do.
    """
    calls: list[str] = []
    row = sl.skill_end_condition(
        "x", {"status": "active",
              "ends_when": {"command": "echo RAN", "expect": ""}},
        run=lambda cmd, **kw: calls.append(cmd) or {
            "exit_code": 0, "stdout": "RAN", "stderr": "", "failure": ""})
    assert row["verdict"] == "unrunnable"
    assert calls == [], f"a malformed predicate ran a shell: {calls}"


def test_an_active_skill_whose_condition_passes_is_named_due_to_retire_with_its_output(linted):
    """#4965 clause 3: the report names the skill and prints that command's output beside it.

    Both halves are graded: a name with no output cannot be acted on, and an output with no
    name cannot be found. `scoped-open` is NOT named — an unmet condition is a scoped job
    still in progress, which is the whole reason that state is not a finding.
    """
    result, rows = linted
    assert rows["scoped-done"]["due_to_retire"] is True
    assert rows["scoped-open"]["due_to_retire"] is False

    report = sl.render_report(result)
    due = _row(report, "scoped-done")
    assert "DUE TO RETIRE" in due, due
    assert PASSED in due, f"the measured output is not beside the name: {due}"
    open_row = _row(report, "scoped-open")
    assert "DUE TO RETIRE" not in open_row, open_row
    assert "still-migrating" in open_row, open_row
    assert "DUE TO RETIRE" not in _row(report, "scoped-scalar"), "a broken predicate"

    table = next(l for l in report.splitlines() if l.startswith("| SCOPED_SKILL "))
    assert table.split("|")[2].strip().strip("*") == "3", (
        "the category count is findings only — the one due-to-retire skill plus the two "
        f"unrunnable predicates, and never the unmet one: {table}")
    assert "due to retire: **1**" in _scoped_section(report)


def test_a_met_condition_on_a_non_active_skill_is_met_but_not_due_to_retire():
    """The `active` half of due-to-retire, at the resolver.

    `iter_active_skills` quarantines `archived`/`retired`/`inactive` before `lint()` ever
    sees them, so this state is unreachable through a corpus walk and is pinned here
    instead: the flag is `met AND status == active`, and a skill someone already closed
    must not be named as due to retire every night until they delete it.
    """
    for status in ("archived", "retired", "draft", ""):
        row = sl.skill_end_condition(
            "done-already", {"status": status,
                             "ends_when": {"command": "x", "expect": PASSED}},
            run=lambda c, **kw: {"exit_code": 0, "stdout": PASSED, "stderr": "",
                                 "failure": ""})
        assert row["verdict"] == "met", status
        assert row["due_to_retire"] is False, status
    assert sl.skill_end_condition("n", {"status": "active"}) is None, (
        "a skill with no `ends_when` key must produce no row at all")


def test_met_is_decided_on_stdout_and_the_exit_code_is_published_alongside():
    """What `met` reads, and what it refuses to read.

    `grep -c` exits 1 when it counts zero, and `git grep -l old-api` exits 1 when the
    pattern is gone — which is exactly the passing answer for a migration predicate. So the
    exit cannot decide the verdict; it is published in the same row and named in the
    reasons. The mirror case is the one to fear: a command that crashes while printing the
    token to stdout reads met, and says so in its reasons rather than hiding the exit.
    Stderr is a diagnostic, never evidence — a token that appears only there is `unmet`,
    with a reason naming the fix.
    """
    def run(stdout="", stderr="", exit_code=0, failure=""):
        return lambda c, **kw: {"exit_code": exit_code, "stdout": stdout,
                                "stderr": stderr, "failure": failure}

    fm = {"status": "active", "ends_when": {"command": "x", "expect": PASSED}}
    nonzero = sl.skill_end_condition("x", fm, run=run(stdout=PASSED + "\n", exit_code=1))
    assert nonzero["verdict"] == "met"
    assert nonzero["exit_code"] == 1
    assert "1" in " ".join(nonzero["reasons"]), nonzero["reasons"]
    assert nonzero["due_to_retire"] is True, (
        "the exit code is published, not obeyed: the verdict still stands")

    stderr_only = sl.skill_end_condition("x", fm, run=run(stderr=PASSED + "\n"))
    assert stderr_only["verdict"] == "unmet", stderr_only
    assert "stderr" in " ".join(stderr_only["reasons"]), stderr_only["reasons"]

    timeout = sl.skill_end_condition("x", fm, run=run(failure="timed out after 20s"))
    assert timeout["verdict"] == "unrunnable", timeout
    assert timeout["due_to_retire"] is False


def test_production_defaults_really_execute_the_command():
    """The wiring, not the resolver: the defaults spawn a real bounded subprocess.

    Every node above injects `run`, which is how each verdict got named without a shell —
    and the same reason they would all stay green if `lint()` ever passed the wrong thing or
    stopped calling the resolver at all. Same shape as
    `tests/test_skill_lint_capability.py`'s default half. These assertions are the only ones
    here that spawn anything.
    """
    met = sl.skill_end_condition(
        "live", {"status": "active",
                 "ends_when": {"command": f"echo {PASSED}", "expect": PASSED}})
    assert met["verdict"] == "met" and met["due_to_retire"] is True, met
    assert met["exit_code"] == 0

    unmet = sl.skill_end_condition(
        "live", {"status": "active",
                 "ends_when": {"command": "true", "expect": PASSED}})
    assert unmet["verdict"] == "unmet", unmet

    # The ceiling really bounds the child: `sleep` is asked for far longer than it and the
    # call comes back `unrunnable` in about that ceiling, not never.
    assert sl.SCOPED_COMMAND_TIMEOUT_SECONDS <= 20
    started = time.monotonic()
    slow = sl.skill_end_condition(
        "live", {"status": "active",
                 "ends_when": {"command": "sleep 30", "expect": PASSED}},
        timeout=2)
    took = time.monotonic() - started
    assert slow["verdict"] == "unrunnable", slow
    assert took < 10, f"a predicate outlived its ceiling by {took - 2:.1f}s"


def test_the_command_runs_in_the_checkout_and_not_in_the_skill_directory(tmp_path):
    """The cwd is the repo, because what a migration predicate names is the code.

    A predicate resolved against the skill's own directory would `git grep` nothing and
    return zero matches, which reads `met`: the migration would look finished the night it
    was authored. That is #4965's own named failure class — a command that passes for the
    wrong reason because the root moved — and the cwd is where it is decided.
    """
    assert sl.SCOPED_COMMAND_CWD == ROOT, (
        f"the default cwd drifted off the checkout: {sl.SCOPED_COMMAND_CWD}")
    row = sl.skill_end_condition(
        "cwd", {"status": "active",
                "ends_when": {"command": "pwd", "expect": str(tmp_path)}},
        cwd=tmp_path)
    assert row["verdict"] == "met", row
    assert Path(row["stdout"].strip()) in (tmp_path, tmp_path.resolve()), row["stdout"]
    repo = sl.skill_end_condition(
        "cwd", {"status": "active",
                "ends_when": {"command": "pwd", "expect": str(ROOT)}})
    assert repo["verdict"] == "met", repo


def test_the_bucket_is_in_the_trust_table_and_says_what_its_zero_cannot_rule_out(linted):
    """The count is a denominator twice over, so it cannot carry an unqualified zero.

    It counts only findings, and it can only ever see skills that declare a predicate. The
    trust reason therefore names the per-run field that resolves the ambiguity
    (`scoped_skill_context.declared`) instead of asserting a figure, and it names no skill,
    because in that column a name may appear only because the run's own scan produced it
    (#2451).
    """
    result, _ = linted
    verdict, reason = sl.CATEGORY_TRUST[sl.SCOPED_CATEGORY]
    assert verdict in sl.TRUST_VERDICTS
    assert verdict != "no", "a report-only bucket may not carry an untrustworthy count"
    assert "scoped_skill_context.declared" in reason, reason
    assert "declare" in reason.lower(), reason
    for line in _lines(result):
        assert line.split("|")[-2].strip().endswith(reason), line
    for slug in ("scoped-done", "scoped-open", "plain"):
        assert slug not in reason
    assert "1,700" not in reason and " line " not in reason, (
        "no line number of skill_lint.py belongs in a published cell: " + reason)


def _lines(result):
    report = sl.render_report(result)
    return [l for l in report.splitlines() if l.startswith("| SCOPED_SKILL ")]


def test_a_library_that_declares_nothing_says_so_instead_of_looking_clean(tmp_path):
    """The published 0 must not read as 'every scoped job is finished'.

    The corpus declares no `ends_when` today, so on most nights this is the only thing the
    section can say — and the reader who takes it as a clean bill is the reader the check
    exists for. The wording is pinned because the number alone cannot carry the difference
    between nothing-due and nothing-declared.
    """
    skills = tmp_path / "skills"
    _write_skill(skills, "plain")
    _write_skill(skills, "also-plain")
    result = sl.lint(skill_records=_records(skills))
    assert not result["scoped_skill"], result["scoped_skill"]
    section = _scoped_section(sl.render_report(result))
    assert "Declared: **0**" in section.splitlines()[2], section
    assert "no predicate to run" in section, section
    assert "never as" in section, section
    # And the empty render is not a section that vanished: the heading is there to be read.
    assert section.startswith("### SCOPED_SKILL")
