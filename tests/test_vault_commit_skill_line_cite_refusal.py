"""Tests for #4913: the wrapper refuses a bare line cite THIS commit writes into a served SKILL.md.

`scripts/skill_lint.py::check_line_cites` defines the class once. At this round's base its
only commit-time caller was `scripts/automod/vault_round.py::skill_line_cite_errors`
(#4806), whose subject is the path list a round hands `automod_vault_land`. The other
vault-landing surface — `scripts/util/vault-commit.sh`, which the nightly Knowledge Write
runbook tells its job to commit `… skills/ …` through — ran eight checks with no cite check
among them: `grep -in cite` over that 906-line script answered nothing, and
`git grep -n check_line_cites` reached the ban from exactly one door. So the only reader the
ban had on the nightly's own path was a pytest node over the live corpus, which speaks hours
after the write and hours after which nobody holding the commit is in the room. That is what
these fixtures refuse at commit time.

The class arrived unrefused three times in four days (#4805, #4832, #4911). The third,
vault `281f96324` ("nightly: knowledge write 2026-12-06"), is the one the replay node below
re-runs: it put a line cite for the autonomy module back into
`skills/nightly-reflection-signals/SKILL.md` three days after #4858 had moved that skill's
cites out, reddening four nodes of `tests/test_skill_lint_gates.py` at `main`, where the
gate's `base_probe` files them as not-the-round's and passes every later promotion over the
red tree. And `a9d39fad4` (2026-12-08) added one more cite that survives only because
`LINE_CITE_EXEMPT` already names it — the carry table, not any door, is what kept `main`
green on the day this file landed.

The clauses these nodes pin, in the order the item states them:

  1. the wrapper shells out to `scripts/util/skill_line_cite_findings.py` as a refusal rung
     and restates no rule; a staged fresh cite is refused with exit 1, the path leaves the
     index, and its bytes stay on disk;
  2. the judgement is DIFF-RELATIVE — a cite outside this commit's `+` ranges is context and
     commits, so a nightly re-stage of an untouched skill is never wedged;
  3. the decision is `check_line_cites`'s, exemptions and all: the carried cites of
     `LINE_CITE_EXEMPT` stage and commit green, and a non-`.py` cite is not this door's
     business because #4776's ruling keeps the graded ban `.py`-only;
  4. the scope is served `skills/<slug>/SKILL.md` and nothing else — a sibling `.md` and a
     nested folder are never refused — and the exit semantics are the family's: refusal is
     exit 1, a missing rung or missing interpreter prints `CHECK SKIPPED` and commits, and a
     rung exiting above 1 prints `CHECK FAILED` and commits what the index holds;
  5. replayed over the vault's own history, the rail refuses exactly one commit of the last
     25 that touched the governed shape, and it is `281f96324`.

These fixtures are real git repos with a `main` branch, because the wrapper exits on any
other branch and reads the INDEX, so a fixture that stopped at `git init` would be asserting
against a branch name and a check that never ran. The vault is always passed as
`--vault`/`LLOYD_VAULT`, never inferred.

Run from a throwaway checkout — `tests/conftest.py` refuses the production tree.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "util" / "vault-commit.sh"
MODULE = REPO / "scripts" / "util" / "skill_line_cite_findings.py"
RULE = REPO / "scripts" / "skill_lint.py"
GATE = REPO / "scripts" / "automod" / "vault_round.py"

sys.path.insert(0, str(REPO))
import scripts.skill_lint as sl  # noqa: E402  the one definition this rail decides through

#: The offence, in the shape the vault actually carries it: a served skill pointing at a
#: line of the autonomy module instead of a symbol. Chosen because it is the class the
#: #4911 incident shipped, and kept at a line number no exemption names — the exemption
#: table for that skill carries two cites into the same file, and a fixture that landed on
#: one of them would be asserting that the door is quiet because the table is loud.
FRESH_CITE = "app/autonomy.py:4321"
#: The remedy the refusal names, and the only edit that clears the same line.
REPOINTED = "app/autonomy.py::run_task_loop"
#: A cite of another extension. #4776's owed-check keeps the GRADED ban `.py`-only, and
#: `tests/test_skill_lint_gates.py` pins that `.conf` never reaches `LINE_CITE_RE`; this
#: fixture is how this door keeps the same ruling.
NON_PY_CITE = "agent-services/supervisor/supervisord.conf:2"

#: A real served slug, used as the fixture's slug so clause 3 asks the REAL exemption table
#: rather than a invented one. Its carries are read from `LINE_CITE_EXEMPT` at run time,
#: never copied here: a transcribed list is a second writer of the table and goes stale the
#: night a cite is re-pointed.
EXEMPT_SKILL = "nightly-reflection-knowledge-analysis"


def _exempt_cites() -> list[str]:
    """Every cite `LINE_CITE_EXEMPT` carries for `EXEMPT_SKILL`, sorted."""
    cites = sorted(sl.LINE_CITE_EXEMPT.get(EXEMPT_SKILL, {}))
    assert cites, (
        f"LINE_CITE_EXEMPT carries no cite for {EXEMPT_SKILL!r} any more, so this file's "
        "clause-3 fixture has nothing to carry — re-point the fixture at a slug the table "
        "still names rather than deleting the node")
    return cites


def _skill_body(slug: str = "nightly-reflection-signals", body_lines=(),
                extra: str = "Opening prose of the skill.") -> str:
    """A served `SKILL.md`: front matter, one prose line, then `body_lines`."""
    tail = "\n".join(body_lines)
    return ("---\ntype: note\nsegment: skills\n---\n"
            f"# {slug.replace('-', ' ').title()}\n\n"
            f"{extra}\n\n"
            f"{tail}\n")


def _cite_body(*cites: str, slug: str = "nightly-reflection-signals") -> str:
    """One served SKILL.md whose LAST lines are the cites, one per line."""
    return _skill_body(slug=slug,
                       body_lines=tuple(f"- see `{c}` for the gate." for c in cites))


def _line_of(body: str, needle: str) -> int:
    """The 1-based line `needle` sits on in `body`. Recomputed everywhere, never hardcoded:
    a refusal naming the wrong line is a refusal a writer cannot fix (#3455)."""
    return body.split("\n").index(needle) + 1


def _git(vault, *args, check=True):
    return subprocess.run(["git", "-C", str(vault), *args],
                          capture_output=True, text=True, check=check)


def _vault(tmp_path):
    """A scratch vault already on `main`, with one committed file."""
    vault = tmp_path / "vault"
    vault.mkdir()
    _git(vault, "init", "-q", "-b", "main")
    _git(vault, "config", "user.email", "test@example.invalid")
    _git(vault, "config", "user.name", "Test")
    _git(vault, "config", "commit.gpgsign", "false")
    (vault / "seed.md").write_text("# Seed\n\nCommitted before the run under test.\n")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "seed")
    return vault


def _env(vault, *, python=True, **extra):
    """The wrapper's environment for one fixture run.

    `LLOYD_PYTHON` is pinned to the interpreter running pytest, which is the checkout venv.
    The wrapper's own probe is `$SCRIPT_DIR/../../.venvs/lloyd/bin/python` and then
    `command -v python3`; a throwaway worktree has no `.venvs`, so the fallback is the
    system interpreter — and this rail loads `skill_lint`, which imports `mcp` and is not
    importable there. That is a correct fail-open (the rung says `CHECK FAILED (exit 3)`
    rather than guessing), but a refusal node has to run the door with an interpreter that
    can read the ban, and in the live checkout the wrapper's first probe resolves to the
    same venv. `python=False` is the no-interpreter leg below.

    Nothing is attributed to a job here: `witness.py` runs only with `LLOYD_JOB`, and a job
    identity would need the live pipeline directory to write a witness into.
    """
    env = dict(os.environ)
    env.update(LLOYD_VAULT=str(vault), VAULT_DIR=str(vault), HOME=str(Path.home()),
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    if python:
        env["LLOYD_PYTHON"] = sys.executable
    for k in ("LLOYD_JOB", "LLOYD_JOB_WRITES", "LLOYD_DATA"):
        env.pop(k, None)
    if not python:
        env.pop("LLOYD_PYTHON", None)
    env.update(extra)
    return env


def _run(vault, *args, env=None, script=None):
    """The wrapper by its own shebang (`#!/usr/bin/env bash`), not through python."""
    return subprocess.run([str(SCRIPT if script is None else script), *args],
                          capture_output=True, text=True,
                          env=env or _env(vault), cwd=REPO)


def _module(vault, *args, script=None):
    return subprocess.run([sys.executable,
                           str(MODULE if script is None else script),
                           "--vault", str(vault), *args],
                          capture_output=True, text=True, cwd=REPO)


def _head(vault) -> str:
    return _git(vault, "rev-parse", "HEAD").stdout.strip()


def _head_paths(vault) -> list[str]:
    """Every path in HEAD — recursed into subtrees, the reason #3545 states for
    `git show --name-only` alone being the wrong assertion."""
    r = _git(vault, "show", "--pretty=format:", "--name-only", "-r", "HEAD")
    return [p for p in r.stdout.splitlines() if p.strip()]


def _index_paths(vault) -> list[str]:
    """Every path the INDEX holds. A refused path must not be in it: a refused path left
    staged becomes the NEXT commit's path (#3545)."""
    return _git(vault, "ls-files").stdout.splitlines()


def _copy_rung_dir(dest: Path, *, with_module: bool = True, stub_exit: int | None = None):
    """A scripts/util/ copy in `dest`, to hold the wrapper's `$SCRIPT_DIR` fixed.

    The wrapper resolves its rungs against its own directory (#2696: a login shell's `cd`
    into `~` made that relative resolve to `~/scripts/...`), so a test for the
    missing-matcher branch has to move the copy, not the vault.
    """
    util = dest / "scripts" / "util"
    util.mkdir(parents=True)
    shutil.copy(SCRIPT, util / "vault-commit.sh")
    if with_module:
        shutil.copy(MODULE, util / "skill_line_cite_findings.py")
    if stub_exit is not None:
        # A matcher that decides nothing and exits `stub_exit`: what the bash branch for
        # "exit > 1" is for, and unreachable any other way — the real module exits 3 only
        # when git or the rule itself disagrees, which no fixture can arrange on demand.
        (util / "skill_line_cite_findings.py").write_text(
            f"import sys\nprint('stub: cannot look', file=sys.stderr)\nsys.exit({stub_exit})\n"
        )
    return util / "vault-commit.sh"


def _copied_module(dest: Path) -> Path:
    """The rail module alone, under `dest/scripts/util/`, with NO sibling rule module.

    `_REPO_ROOT` is `parents[2]` of the file, so this copy looks for the ban at
    `<dest>/scripts/skill_lint.py`, which does not exist — the honest way to reach the
    rung's own 3-branch without breaking git.
    """
    util = dest / "scripts" / "util"
    util.mkdir(parents=True)
    shutil.copy(MODULE, util / "skill_line_cite_findings.py")
    return util / "skill_line_cite_findings.py"


# ---------------------------------------------------------------- clause 1: the door

def test_the_wrapper_shells_out_to_the_shared_matcher_and_restates_no_rule():
    """The bash half of the seam exists, and the rule stays in the one module.

    `grep -in cite scripts/util/vault-commit.sh` is the item's own acceptance measurement:
    at this round's base it returned nothing, so the assertion below is the inversion,
    counted as MATCHING LINES the way `grep -in` counts them. Restating the matcher in
    bash is the #2468 failure — the two doors disagreeing about what the class is — so the
    same node asserts the rail carries no pattern of its own and loads the ban by path.
    """
    script = SCRIPT.read_text(encoding="utf-8")
    assert "skill_line_cite_findings.py" in script, script
    matching = [ln for ln in script.splitlines() if "cite" in ln.lower()]
    assert matching, "the wrapper still never mentions a line-cite check"
    assert any("skill_line_cite_findings.py" in ln for ln in matching)

    rail = MODULE.read_text(encoding="utf-8")
    assert "check_line_cites" in rail, "the rail must call the one definition"
    assert "_RULE_PATH" in rail and "importlib" in rail, (
        "the ban is loaded lazily by path, so a failed load is a 3 and not a 1")
    # No second matcher: the only pattern this module compiles is git's hunk header, and
    # the only cite pattern it touches is the rule's own compiled object.
    assert rail.count("re.compile") == 1, (
        "the rail compiles a second pattern; it must reuse the rule's LINE_CITE_RE")
    assert "LINE_CITE_RE" in rail and "LINE_CITE_RE.finditer" in rail, (
        "the span of a cite must come from the rule's own object, not a copy")

    assert RULE.exists() and RULE.read_text(encoding="utf-8").count(
        "def check_line_cites") == 1
    # The one-call-site guarantee `tests/test_skill_lint_gates.py` pins at the LAND door
    # stays true: this round adds a door in `scripts/util/`, not a second call in the gate.
    assert GATE.read_text(encoding="utf-8").count("check_line_cites(") == 1, (
        "the land gate now reaches the ban from two places: the single-surfaced ruling "
        "that keeps a counted figure from becoming a refusal is gone")


def test_the_rung_refuses_rather_than_prints_and_sits_before_the_index_readback():
    """Exit 1 is a refusal path, not a warning beside the warning-shaped majority.

    Pinned structurally the way the timezone rung is: the block that reads `LINE_CITE_RC`
    at 1 contains `exit 1` and `git reset -q --` of the named paths, does not contain the
    commit line, adds no new exit code to this script's vocabulary, and runs before the
    index readback — so a refused path never reaches the commit body or the #1070
    unattributed list.
    """
    script = SCRIPT.read_text(encoding="utf-8")
    at = script.find('"$LINE_CITE_RC" -eq 1')
    assert at != -1, "no branch acting on the matcher's exit code 1"
    block = script[at:script.find("\nfi\n", at)]
    assert "exit 1" in block, block
    assert "reset -q --" in block, "the refused paths must leave the index (#3545)"
    assert "exit 4" not in block, "a new exit code would be a new vocabulary word (#4913)"
    readback = script.find("git diff --cached --name-only -z")
    assert readback != -1 and script.find("LINE_CITE_RUNG=") < readback, (
        "the rung must run before the index readback, like the rungs above it")


def test_a_fresh_line_cite_in_a_staged_skill_edit_is_refused_and_nothing_committed(tmp_path):
    """The acceptance check, first half: a fresh bare cite is refused and nothing lands.

    Nothing is `git add`-ed by hand here on purpose: the wrapper's own staging step is part
    of the seam, and a fixture that pre-staged the file would pass even if the rung read a
    path the wrapper never staged.
    """
    vault = _vault(tmp_path)
    before = _head(vault)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 1, f"exit {r.returncode}: {r.stdout}{r.stderr}"
    assert "SKILL LINE CITE REFUSED" in r.stderr, r.stderr
    assert _head(vault) == before, "a refused check must not commit anything"
    assert rel not in _head_paths(vault)


def test_the_refused_path_leaves_the_index_and_its_bytes_stay_on_disk(tmp_path):
    """Refused, not deleted, and not left staged for somebody else's next commit.

    Both halves are load-bearing. Bytes on disk is what makes the refusal satisfiable:
    edit the one line and re-stage is the entire remedy (#3545). Path out of the index is
    what stops a refusal becoming the next job's refusal — a kept-staged path would be
    taken by the next commit that names `skills/`, under a job that never wrote it.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    body = _cite_body(FRESH_CITE)
    (vault / rel).write_text(body, encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")
    assert rel in _index_paths(vault), "the fixture must start with the path staged"

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 1, r.stderr
    assert rel not in _index_paths(vault), (
        f"the refused path is still in the index, so the next commit takes it: {r.stderr}")
    assert (vault / rel).read_text(encoding="utf-8") == body, (
        "the writer's prose must survive the refusal on disk")


def test_the_refusal_names_the_path_the_line_the_cite_and_both_ways_out(tmp_path):
    """A refusal the caller can act on without opening the file.

    The line number is checked against the fixture's own layout — recomputed, never
    hardcoded — because a refusal pointing at the wrong line is a refusal a writer cannot
    fix (#3455). The two ways out are the two the land rail offers: re-point to a symbol,
    or carry the cite in `LINE_CITE_EXEMPT` with a reason, which is the only route when the
    number is itself the evidence.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    body = _cite_body(FRESH_CITE)
    want_line = _line_of(body, f"- see `{FRESH_CITE}` for the gate.")
    (vault / rel).write_text(body, encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")

    r = _module(vault)

    assert r.returncode == 1, r.stderr
    assert r.stdout.strip().splitlines() == [rel], (
        "stdout carries the refused paths and nothing else: that is the bash contract")
    assert f"{rel}: line {want_line}" in r.stderr, r.stderr
    assert FRESH_CITE in r.stderr, "the refusal must name the cite it objects to"
    assert "path.py::symbol" in r.stderr, "the fix must be spelled in the refusal"
    assert "LINE_CITE_EXEMPT" in r.stderr, "the carry route must be spelled too"
    wrapper = _run(vault, "nightly: knowledge write", "--", "skills/")
    assert wrapper.returncode == 1 and rel in wrapper.stderr, wrapper.stderr


def test_the_same_cite_repointed_to_a_symbol_commits(tmp_path):
    """The acceptance check, second half: the refused author has a way out, and it is short.

    Same file, same position, `path.py::symbol` instead of `path.py:<line>`. This is the
    edit #4911's repair made by hand after the fact; through this door it is the edit that
    clears the refusal on the next attempt.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    assert _run(vault, "first attempt", "--", "skills/").returncode == 1

    (vault / rel).write_text(_cite_body(REPOINTED), encoding="utf-8")
    before = _head(vault)

    r = _run(vault, "nightly: knowledge write, cite re-pointed", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before
    assert rel in _head_paths(vault)


# ---------------------------------------------------- clause 2: diff-relative judgement

def test_a_commit_that_only_edits_other_lines_of_a_citing_skill_still_commits(tmp_path):
    """The cited line is unchanged context, so it is not this commit's doing.

    This is the clause that keeps the door off the nightly writer's back. The served corpus
    carries its pre-ban cites in `LINE_CITE_EXEMPT`, and every one of them would be a
    whole-body finding: a file-relative check would hold the nightly batch — which spans
    `memory/ lloyd/ people/ projects/ knowledge/ skills/ backlog/ autonomy/` — on a line
    nobody in this commit wrote. That is #2245's stranded-snapshot failure mode, not a rail.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    # A CARRY, not an offence: the fixture skill's slug is exempted for this cite so the
    # pre-image is something the door must tolerate rather than something it would refuse
    # again. The exemption is read from the table, so this is a real carry.
    carry = _exempt_cites()[0]
    (vault / rel).write_text(_cite_body(carry, slug=EXEMPT_SKILL), encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "seed the skill that already carries a cite")
    assert sl.check_line_cites(EXEMPT_SKILL,
                               _cite_body(carry, slug=EXEMPT_SKILL)) == [], (
        "the seed cite is not exempt, so the pre-image is not a carry")

    # Only the prose line changes; the cited line is untouched context below it.
    (vault / rel).write_text(
        _skill_body(slug=EXEMPT_SKILL, extra="Opening prose, reworded by this commit.",
                    body_lines=(f"- see `{carry}` for the gate.",)), encoding="utf-8")
    before = _head(vault)

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before, "the unrelated edit must land"
    assert rel in _head_paths(vault)


def test_a_fresh_cite_added_next_to_a_carried_one_is_the_only_finding(tmp_path):
    """Diff-relativity and the exemption map together, on one staged hunk.

    Three carries the table already names plus one fresh anchor, all in the block this
    commit adds: exactly one finding, and it is the fresh one. If the door reported the
    carries it would be refusing the corpus rather than the commit.
    """
    vault = _vault(tmp_path)
    rel = f"skills/{EXEMPT_SKILL}/SKILL.md"
    (vault / "skills" / EXEMPT_SKILL).mkdir(parents=True)
    carries = _exempt_cites()
    body = _cite_body(*carries, FRESH_CITE, slug=EXEMPT_SKILL)
    (vault / rel).write_text(body, encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")

    r = _module(vault, "--json")

    assert r.returncode == 1, r.stderr
    found = json.loads(r.stdout)
    assert [f["cite"] for f in found] == [FRESH_CITE], (
        f"the door found {found}; only the uncarried cite is this commit's offence")
    assert found[0]["path"] == rel
    assert found[0]["slug"] == EXEMPT_SKILL
    assert found[0]["line"] == _line_of(body, f"- see `{FRESH_CITE}` for the gate.")


def test_renaming_a_skill_that_carries_a_cite_still_commits(tmp_path):
    """A `git mv` moves a cite without writing one — the hardest case diff-relativity has.

    Rename detection is why this needs a node of its own: `git diff -M` given only the
    destination pathspec answers `new file mode` with every line inside a `+` range, so
    passing one path instead of both would refuse a rename for content nobody typed. The
    fixture makes it harder on purpose — the slug changes, so the destination skill's
    exemption no longer covers the carried cite and the file genuinely holds an offence
    after the move. Only git's rename pairing says this commit wrote no such line, and the
    assertions below first prove the offence IS there, so the node cannot pass by the cite
    simply not being one.
    """
    vault = _vault(tmp_path)
    carry = _exempt_cites()[0]
    old = f"skills/{EXEMPT_SKILL}/SKILL.md"
    new = f"skills/{EXEMPT_SKILL}-archive/SKILL.md"
    (vault / f"skills/{EXEMPT_SKILL}").mkdir(parents=True)
    (vault / old).write_text(_cite_body(carry, slug=EXEMPT_SKILL), encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "seed the skill that is about to be moved")

    # `git mv` refuses a destination whose parent directory does not exist, so the archive
    # slug's folder is made first — the move itself is what the node is about.
    (vault / f"skills/{EXEMPT_SKILL}-archive").mkdir()
    _git(vault, "mv", old, new)
    body = _cite_body(carry, slug=EXEMPT_SKILL)
    assert sl.check_line_cites(f"{EXEMPT_SKILL}-archive", body) == [carry], (
        "the destination slug must NOT be exempt, or this node tests nothing about "
        "rename pairing — it would pass with the exemption doing the work")
    assert (vault / new).read_text(encoding="utf-8") == body
    before = _head(vault)

    r = _run(vault, "move the skill into an archive slug", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before
    assert new in _head_paths(vault)


def test_deleting_a_citing_skill_commits(tmp_path):
    """A removal adds no line, so the one place a cite leaves is never refused."""
    vault = _vault(tmp_path)
    rel = "skills/deprecated-skill/SKILL.md"
    (vault / "skills/deprecated-skill").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "seed the skill that is about to go")

    _git(vault, "rm", "-q", rel)
    before = _head(vault)

    r = _run(vault, "retire a skill", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(vault) != before
    # `ls-tree` and not `_head_paths`: `git show --name-only` lists a deletion commit's
    # removed path, which is the very thing being asserted away here.
    in_head = _git(vault, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
    assert rel not in in_head, in_head


def test_the_worktree_copy_does_not_clear_a_cite_the_index_still_ships(tmp_path):
    """The check reads the staged blob, never the working tree.

    `skill_timezone_findings._staged_blob` is the precedent and the reason is #1867/#2245:
    this wrapper commits pathspec-scoped batches, so an index can hold a line the worktree
    no longer does — and `git commit` takes the index. A matcher that opened the file on
    disk would bless that commit and ship the cite it just inspected.

    Asked of the matcher and not of the wrapper, because the wrapper's own pathspec `git
    add` closes the window first: by the time its rungs run, the index already holds the
    worktree bytes. What this pins is which bytes the matcher reads.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills/nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")
    # The worktree is cleaned; the index still ships the cite.
    (vault / rel).write_text(_cite_body(REPOINTED), encoding="utf-8")

    r = _module(vault)

    assert r.returncode == 1, (
        "the matcher read the worktree: the commit it just cleared still ships the cite")
    assert FRESH_CITE in r.stderr, r.stderr


def test_a_cite_broken_across_a_newline_is_refused(tmp_path):
    """The span model, not a line-at-a-time matcher.

    `LINE_CITE_RE` deliberately matches `foo.py:` + newline + digits and the ban keys on
    the whitespace-stripped span, which is the shape #4332's own check was written with and
    the shape that MISSED the cites #4718 was filed from. A rung that asked the rule one
    file line at a time would find nothing here and report a clean commit.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills/nightly-reflection-signals").mkdir(parents=True)
    body = _skill_body(body_lines=("- see `app/autonomy.py:", "4321` for the loop."))
    (vault / rel).write_text(body, encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")

    r = _module(vault, "--json")

    assert r.returncode == 1, r.stderr
    found = json.loads(r.stdout)
    assert [f["cite"] for f in found] == [FRESH_CITE], (
        f"wrapped cite produced {found}")
    assert found[0]["line"] == _line_of(body, "- see `app/autonomy.py:")
    assert found[0]["end_line"] == found[0]["line"] + 1, (
        "the refusal must say which two lines hold the one cite")
    assert "broken across a newline" in _module(vault).stderr


# --------------------------------------------- clause 3: one definition, exemptions and all

def test_the_exempted_cites_of_a_served_skill_stage_and_commit_green(tmp_path):
    """Clause 3's green edge, on the real carry table.

    Every cite `LINE_CITE_EXEMPT` carries for a real served slug, written into that slug's
    `SKILL.md` by this commit — and it commits. This is the edge that makes the door free
    to land at all over today's corpus: `a9d39fad4` (2026-12-08) added one of these very
    cites and reached `main` only because the table names it, so a door built on the flat
    filter, or one that ignored the table, would have refused the nightly the day this
    round's premise was measured.
    """
    vault = _vault(tmp_path)
    rel = f"skills/{EXEMPT_SKILL}/SKILL.md"
    (vault / "skills" / EXEMPT_SKILL).mkdir(parents=True)
    (vault / rel).write_text(_cite_body(*_exempt_cites(), slug=EXEMPT_SKILL),
                             encoding="utf-8")
    before = _head(vault)

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before
    assert rel in _head_paths(vault)


def test_the_rail_asks_the_ban_which_of_its_cites_are_offences():
    """No invented guilt: the set of offences is `check_line_cites`'s answer, verbatim.

    Behavioural, not textual — a `grep` for the function name would survive a rewrite that
    called it and ignored the result. For one body, the cites this module reports as
    refuseable (spans whose key the ban returned, minus exemptions) must be exactly the
    cites `check_line_cites` returns for that body. The exemption subtraction therefore
    cannot be reimplemented here even by accident.
    """
    body = _cite_body("gate.py:7", "gate.py:8", "other.py:9")
    offenders = set(sl.check_line_cites("plain-skill", body))
    assert offenders == {"gate.py:7", "gate.py:8", "other.py:9"}, offenders
    exempted = set(sl.check_line_cites(EXEMPT_SKILL, body))
    assert exempted == offenders, (
        "the fixture body must hold no cite the table carries, or the two skills below "
        "differ by more than the exemption")

    rail = MODULE.read_text(encoding="utf-8")
    # The module asks the rule twice and answers itself once: which cites exist (spans,
    # through the rule's own compiled pattern) and which of them are offences.
    assert "check_line_cites(slug" in rail or "check_line_cites(" in rail
    # The table is named in this module's prose, so the claim is about its CODE: the only
    # rule attribute it may read is the compiled matcher and the ban itself.
    assert ".LINE_CITE_EXEMPT" not in rail, (
        "the rail reads the exemption table itself; subtracting carries is the ban's job, "
        "and a second reader of the table is a second opinion on what is carried")
    assert ".LINE_CITE_GRANDFATHERED" not in rail, "same reason, same table"
    assert ".LINE_CITE_RE" in rail and ".check_line_cites(" in rail, (
        "the rail must read the rule's matcher and ask the rule what is an offence")


def test_a_non_py_cite_is_not_refused_because_the_graded_ban_is_py_only(tmp_path):
    """#4776's ruling, kept at this door too.

    The graded ban is `.py`-only and `tests/test_skill_lint_gates.py` pins that `conf`,
    `ts` and `log` never reach `LINE_CITE_RE`; the non-`.py` cites in the corpus are a
    published COUNT, not an offence. A fresh `supervisord.conf:<line>` in a served skill
    therefore commits through this door exactly as it does today — widening the matcher is
    what #4776's owed-check declined, and this round does not reopen it from the other end.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/SKILL.md"
    (vault / "skills/nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(NON_PY_CITE), encoding="utf-8")
    assert sl.LINE_CITE_RE.search(_cite_body(NON_PY_CITE)) is None, (
        "the ban now matches a non-.py cite, so this fixture proves nothing about the "
        "boundary #4776 set — re-check that ruling rather than deleting this node")
    before = _head(vault)

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before


def test_the_matcher_is_started_by_path_and_imports_the_rule_without_a_package():
    """`sys.path[0]` is `scripts/util/`, so a root-package import would exit 1.

    Exit 1 is this tool's REFUSAL code: a top-level `from scripts...` that fails would
    refuse every vault commit in the tree while naming no path (#3403). The sibling rails'
    answer is to load the rule lazily by path, which is asserted here and exercised for the
    bash-launched interpreter by the sweep in tests/test_no_runtime_paths_in_code.py.
    """
    src = MODULE.read_text(encoding="utf-8")
    head = src.split("def ", 1)[0]
    assert not re.search(r"(?m)^from (app|scripts)\.([\w.]+) import", head), head
    assert "importlib" in src


# ------------------------------------------------------ clause 4: scope and exit codes

def test_a_sibling_detail_file_with_a_fresh_cite_commits(tmp_path):
    """A skill's sibling `.md` is NOT this door's business, on two settled rulings.

    #4776's owed-check keeps the graded ban code-cites-only, and #4718's closed ledger
    rules against widening to sibling files: those are dated-witness archives whose figures
    record what was true at a date, a class #4708 and #4718 ruled must be CARRIED and
    re-dated, never re-pointed. Refusing one here would park a red the nightly lane has no
    route out of, because the exemption map is code. Same selector as the land rail, for
    the same reason, and a future widening has to pass through this node on purpose.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/probes-archive.md"
    (vault / "skills/nightly-reflection-signals").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    assert sl.check_line_cites("nightly-reflection-signals",
                               _cite_body(FRESH_CITE)) == [FRESH_CITE], (
        "the cite is not an offence at all, so this node would pass for the wrong reason")
    before = _head(vault)

    r = _run(vault, "nightly: knowledge write", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before
    assert rel in _head_paths(vault)


def test_a_skill_md_deeper_in_a_skill_folder_commits(tmp_path):
    """Two slashes, nothing deeper — the land rail's selector, byte for byte.

    A nested `SKILL.md` is the file the rail's `p.count("/") == 2` clause exists to exclude,
    and this is the node that stops `endswith("/SKILL.md")` from quietly becoming the whole
    selector.
    """
    vault = _vault(tmp_path)
    rel = "skills/nightly-reflection-signals/archive/week-49/SKILL.md"
    (vault / "skills/nightly-reflection-signals/archive/week-49").mkdir(parents=True)
    (vault / rel).write_text(_cite_body(FRESH_CITE), encoding="utf-8")
    before = _head(vault)

    r = _run(vault, "archive a week of skill material", "--", "skills/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before
    assert rel in _head_paths(vault)


def test_a_fresh_cite_outside_skills_is_not_this_rungs_business(tmp_path):
    """The scope cuts both ways: this rung governs served skills, not the whole vault.

    A line cite in a knowledge note is a different class with its own owner, and the ban's
    own scope is the served skill corpus (`skill_roots()`), so refusing it here would put
    two doors on one sentence with neither holding the ruling.
    """
    vault = _vault(tmp_path)
    (vault / "knowledge").mkdir()
    (vault / "knowledge" / "a-note.md").write_text(
        f"# Note\n\nThe door lives at `{FRESH_CITE}`.\n", encoding="utf-8")
    before = _head(vault)

    r = _run(vault, "add a note", "--", "knowledge/")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert _head(vault) != before


def test_a_missing_matcher_prints_check_skipped_and_still_commits(tmp_path):
    """The wrapper's own fail-open, and the one that answers 'is the rung reachable?'.

    #2696: the login shell's `cd` into `~` used to make every relative rung path resolve
    outside the checkout, so every check ran against nothing and the guard was a no-op for
    months. This node cannot be satisfied by an in-place module copy: the wrapper resolves
    its rungs against its own directory, so the copy has to live in a `scripts/util/` of its
    own.
    """
    vault = _vault(tmp_path)
    (vault / "skills" / "demo").mkdir(parents=True)
    (vault / "skills" / "demo" / "SKILL.md").write_text(_cite_body(FRESH_CITE),
                                                        encoding="utf-8")
    stub = _copy_rung_dir(tmp_path / "nocheck", with_module=False)

    r = _run(vault, "demo: commit despite the missing check", "--", "skills/",
             script=stub)

    assert r.returncode == 0, r.stderr
    assert "CHECK SKIPPED" in r.stderr and "skill line-cite" in r.stderr, r.stderr
    assert "skills/demo/SKILL.md" in _head_paths(vault), "fail open: it commits"
    assert "SKILL LINE CITE REFUSED" not in r.stderr


def test_no_python_interpreter_prints_check_skipped_and_still_commits(tmp_path):
    """The other fail-open leg: the matcher is on disk but there is nothing to run it.

    The wrapper's `$PY` probe is the checkout venv, then `command -v python3`, so both have
    to be unreachable — the venv by `python=False` (a throwaway worktree has no `.venvs`, so
    pinning nothing here would name one anyway) and the fallback by taking every interpreter
    out of `PATH`; see `_interpreterless_bin` for why that is a farm and not `/nonexistent`.
    Refusal is the wrong answer here on purpose: a commit path that fails when the box has no
    interpreter would strand every writer's files over an instrument.
    """
    vault = _vault(tmp_path)
    (vault / "skills" / "demo").mkdir(parents=True)
    (vault / "skills" / "demo" / "SKILL.md").write_text(_cite_body(FRESH_CITE),
                                                        encoding="utf-8")

    r = _run(vault, "demo: commit with no interpreter", "--", "skills/",
             env=_env(vault, python=False, PATH=_interpreterless_bin(tmp_path)))

    assert r.returncode == 0, r.stderr
    assert "CHECK SKIPPED" in r.stderr and "skill line-cite" in r.stderr, r.stderr
    assert "skills/demo/SKILL.md" in _head_paths(vault)
    # The other fail-open is not this one: with no interpreter the cite is committed, so
    # the refusal text must not appear in any form.
    assert "SKILL LINE CITE REFUSED" not in r.stderr


def _interpreterless_bin(tmp_path) -> str:
    """A PATH holding every system binary except an interpreter.

    Farming the real `/usr/bin` and `/bin` rather than a hand-picked list, because the
    wrapper's commit path calls more than the rungs: `git`, `sed`, `grep`, `date`,
    `mktemp`, `dirname`, `tr`, `rm`, `tail`, and `bash` itself — the shebang is
    `/usr/bin/env bash`, and `env` finds `bash` through THIS PATH. Excluding by name prefix
    catches `python`, `python3`, `python3.11` and `pypy` in one rule, which is the point:
    `/nonexistent` would take `git` with it and the wrapper would die at its first `git
    rev-parse` instead of reaching the rung.
    """
    farm = tmp_path / "no-python-bin"
    farm.mkdir()
    seen: set[str] = set()
    for d in ("/usr/bin", "/bin", "/usr/local/bin"):
        root = Path(d)
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            name = entry.name
            # A `seen` SET and not `(farm / name).exists()`: that call follows the link it
            # just wrote, so a source entry that is itself dangling reads as "not linked
            # yet" and the repeat link over the same name raises FileExistsError.
            if name.startswith(("python", "pypy")) or name in seen:
                continue
            seen.add(name)
            os.symlink(entry, farm / name)
    assert not (farm / "python3").exists()
    assert (farm / "git").exists() and (farm / "bash").exists()
    return str(farm)


def test_a_matcher_exiting_above_one_prints_check_failed_and_does_not_decide(tmp_path):
    """A broken check commits the batch, but says it went blind instead of implying clean.

    The exit code is the only thing distinguishing these cases, so the wrapper has to read
    it and not merely survive it: exit 0 with a `CHECK FAILED` line naming the code, no
    refusal line, and the offending file committed. A blindness that reads as a clean
    corpus is the failure this whole family is written against.
    """
    vault = _vault(tmp_path)
    (vault / "skills" / "demo").mkdir(parents=True)
    body = _cite_body(FRESH_CITE)
    (vault / "skills" / "demo" / "SKILL.md").write_text(body, encoding="utf-8")
    stub = _copy_rung_dir(tmp_path / "exitthree", with_module=True, stub_exit=3)

    r = _run(vault, "demo: commit despite a broken check", "--", "skills/", script=stub)

    assert r.returncode == 0, r.stderr
    assert "CHECK FAILED" in r.stderr and "exit 3" in r.stderr, r.stderr
    assert "SKILL LINE CITE REFUSED" not in r.stderr, r.stderr
    assert "skills/demo/SKILL.md" in _head_paths(vault)
    assert FRESH_CITE in (vault / "skills" / "demo" / "SKILL.md").read_text(
        encoding="utf-8"), "fail-open does not mean the check got to edit the prose"


def test_the_matcher_exits_three_when_the_rule_cannot_be_loaded(tmp_path):
    """The module's own 3-branch, reached by taking the ban away from it.

    The rail resolves the rule at `<parents[2]>/scripts/skill_lint.py`; a copy of the rail
    with no such sibling exists is the honest way to get there — no monkeypatching, and no
    fake git failure. Exit 3, and never 1: a 1 from an unavailable check would refuse every
    commit in the tree while naming no path.
    """
    vault = _vault(tmp_path)
    (vault / "skills" / "demo").mkdir(parents=True)
    (vault / "skills" / "demo" / "SKILL.md").write_text(_cite_body(FRESH_CITE),
                                                        encoding="utf-8")
    _git(vault, "add", "-A", "--", "skills/")
    orphan = _copied_module(tmp_path / "orphan")

    r = _module(vault, script=orphan)

    assert r.returncode == 3, r.stderr
    assert "CHECK FAILED (not a clean read)" in r.stderr, r.stderr
    assert "REFUSED" not in r.stderr, r.stderr


def test_the_matcher_exits_three_when_the_vault_cannot_be_read(tmp_path):
    """A directory git will not answer for is not a clean vault."""
    not_a_repo = tmp_path / "loose-files"
    not_a_repo.mkdir()
    (not_a_repo / "skills").mkdir()

    r = _module(not_a_repo)

    assert r.returncode == 3, r.stderr
    assert "CHECK FAILED (not a clean read)" in r.stderr, r.stderr
    assert "REFUSED" not in r.stderr, (
        "a 1 from a crash would refuse every commit in the tree, naming no path")


def test_the_matcher_is_quiet_when_no_staged_path_is_a_served_skill(tmp_path):
    """A commit touching nothing in the governed shape costs one git call and no verdict.

    The `skills/` pathspec is the whole scope clause; this node is here so a future
    widening to the whole vault has to pass through this assertion on purpose.
    """
    vault = _vault(tmp_path)
    (vault / "memory").mkdir()
    (vault / "memory" / "x.md").write_text(f"# x\n\nsee `{FRESH_CITE}`\n",
                                           encoding="utf-8")
    _git(vault, "add", "-A")

    r = _module(vault, "--json")

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "[]", r.stdout


# ------------------------------------------------------- clause 5: the replay on real history

#: The frozen replay window. Bounded at both ends deliberately: the acceptance clause is a
#: day-one statement about a corpus ("the whole current corpus commits green through the new
#: door on day one"), and an open-ended window would turn this node into the live-corpus
#: exposure this item exists to close — a later raw `git commit` of one bad cite in a
#: knowledge note would redden `main` through a test about a door that was never involved.
#: The live corpus has its own reporting copy, `tests/test_skill_lint_gates.py`; this node
#: is a regression fixture over history that cannot move.
#:
#: Both bounds name a full INSTANT, and that is not decoration. git parses a bare date with
#: approxidate and fills the missing time-of-day from the clock, so `--until=2026-12-09`
#: meant "up to THIS MOMENT on the 9th" and `--since=2026-12-05` meant "from this same
#: time-of-day on the 5th": the window slid with the wall clock and gained every served
#: commit of its last open day, and the newest-`REPLAY_WINDOW` slice then pushed the culprit
#: out — measured 2026-12-09 14:05 local, the date-only bounds listed 27 serving commits and
#: put `281f96324` 26th from the newest, so the node failed at #5057's base with no diff
#: present. A frozen corpus needs frozen instants, which is what
#: `test_the_replay_bounds_name_instants_so_the_corpus_cannot_grow` holds.
REPLAY_SINCE = "2026-12-05T00:00:00"
REPLAY_UNTIL = "2026-12-09T00:00:00"
REPLAY_WINDOW = 25
#: The one commit the replay must refuse: #4911's incident, repaired by vault `abbc58b06`.
REPLAY_CULPRIT = "281f96324"


def _rail_module():
    """This round's rail, imported once for the replay's 25 calls.

    By path, exactly as the bash door starts it, so the replay judges the file the wrapper
    runs and not an installed copy.
    """
    spec = importlib.util.spec_from_file_location("rail_under_test", MODULE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_replay_over_the_last_25_vault_commits_refuses_only_the_4911_one():
    """Clause 5: the door refuses exactly one commit of the history that produced this item.

    Every vault commit in the frozen window that changes a served `SKILL.md`, each judged by
    the real rail through its own `--commit` seam (first parent, staged blob, diff-relative —
    the same code path the door runs), and the answer is one refusal out of the window:
    `281f96324`, `skills/nightly-reflection-signals/SKILL.md`, the cite for the autonomy
    module that #4911 then repaired. Nothing else in the corpus is refused on day one, which
    is what makes a hard refusal free to land: the same replay at `#4806`'s base found the
    carry table empty of the #4832 cite and would have refused the nightly too, and the
    rulings in the item's Findings are measured against a corpus that has since been swept.

    The graded 25 are the newest `REPLAY_WINDOW` serving commits of the frozen interval,
    which is why its bounds name instants: over `2026-12-05T00:00:00` → `2026-12-09T00:00:00`
    the vault lists 31 commits touching `skills/`, 27 of them changing a served `SKILL.md`,
    and `281f96324` sits 22nd from the newest — permanently inside the slice.

    The counts below are asserted, not quoted: the window size, the number of refusals, and
    the culprit's path, line and cite text. A node that merely asserted "no crash" would
    pass while refusing nothing — including the one commit it exists to catch.
    """
    vault = Path(os.environ.get("LLOYD_VAULT") or (Path.home() / "obsidian"))
    if not (vault / ".git").is_dir():
        pytest.fail(f"no vault git history at {vault} to replay; this node is a "
                    "regression fixture, not an optional check")
    rail = _rail_module()

    listing = subprocess.run(
        ["git", "-C", str(vault), "log", "--pretty=%H",
         f"--since={REPLAY_SINCE}", f"--until={REPLAY_UNTIL}", "--", "skills/"],
        capture_output=True, text=True, check=True).stdout.split()
    window = [sha for sha in listing if rail.serving_changes(vault, sha)][:REPLAY_WINDOW]
    assert len(window) == REPLAY_WINDOW, (
        f"the window held {len(window)} commits touching a served SKILL.md, not "
        f"{REPLAY_WINDOW}: the replay would be grading a shorter corpus than the one "
        "this item was measured over")

    # Keyed by the 9-character form the clause and the vault's own log name commits by, so
    # the assertion below reads against the same handle the item cites.
    refused = {sha[:9]: rail.fresh_line_cites(vault, sha) for sha in window}
    offenders = {sha: f for sha, f in refused.items() if f}
    assert REPLAY_CULPRIT in refused, (
        f"{REPLAY_CULPRIT} is not in the replayed window at all, so this node would pass "
        "on a window that never contained the incident it grades")
    assert list(offenders) == [REPLAY_CULPRIT], (
        "the replay refused "
        + ", ".join(f"{s} ({len(f)} cite(s))" for s, f in offenders.items())
        + f" of the {REPLAY_WINDOW} commits in the window; only {REPLAY_CULPRIT} is the "
        "known offence, and any second one is either the corpus refusing to be green or a "
        "door judging lines its commit did not write")

    findings = offenders[REPLAY_CULPRIT]
    assert len(findings) == 1, findings
    rec = findings[0]
    assert rec["path"] == "skills/nightly-reflection-signals/SKILL.md", rec
    assert rec["line"] == 465, rec
    assert rec["cite"] == "app/autonomy.py:5837", rec
    assert rec["status"] == "M", rec


def test_the_replay_bounds_name_instants_so_the_corpus_cannot_grow():
    """The frozen window is frozen: both bounds are instants, and git agrees.

    `REPLAY_SINCE`/`REPLAY_UNTIL` used to read `"2026-12-05"` and `"2026-12-09"`. git fills a
    bare date's time-of-day in from the clock, so those two strings meant "from this
    time-of-day on the 5th up to this very moment on the 9th" — a window that slides, and
    that gained every served commit of its last open day until the newest-25 slice pushed
    `281f96324` out and the replay node above reddened `main` with no diff present (#5057).
    Two things are pinned, the shape and the effect:

      * each bound carries a `T` and a clock time, so neither can be shortened back to a day
        without this node firing;
      * every commit `git log` returns for those bounds carries a commit date INSIDE them.
        That is the witness, not the string: a bound git reads wider than it reads fails
        here however correct the constant looks, and it is the check that would have caught
        the drift the day this fixture landed.
    """
    for bound in (REPLAY_SINCE, REPLAY_UNTIL):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", bound), (
            f"{bound!r} names a DAY, not an instant: git's approxidate supplies the missing "
            "time-of-day from the clock, so the replay corpus would grow and shrink with the "
            "wall clock instead of being the frozen history this file grades")

    vault = Path(os.environ.get("LLOYD_VAULT") or (Path.home() / "obsidian"))
    if not (vault / ".git").is_dir():
        pytest.fail(f"no vault git history at {vault} to bound; this node is a regression "
                    "fixture, not an optional check")

    stamps = subprocess.run(
        ["git", "-C", str(vault), "log", "--pretty=%ct",
         f"--since={REPLAY_SINCE}", f"--until={REPLAY_UNTIL}", "--", "skills/"],
        capture_output=True, text=True, check=True).stdout.split()
    assert stamps, (f"nothing touched skills/ between {REPLAY_SINCE} and {REPLAY_UNTIL}: the "
                    "replay above would be grading an empty corpus")
    low = datetime.datetime.fromisoformat(REPLAY_SINCE).timestamp()
    high = datetime.datetime.fromisoformat(REPLAY_UNTIL).timestamp()
    outside = [int(s) for s in stamps if not low <= int(s) <= high]
    assert not outside, (
        f"{len(outside)} of the {len(stamps)} commits git listed for these bounds falls "
        f"outside them — newest is "
        f"{datetime.datetime.fromtimestamp(max(int(s) for s in stamps)).isoformat()} against "
        f"an upper bound of {REPLAY_UNTIL}. git widened the window on its own, which means a "
        "bound is not a fixed instant, and the culprit slides out of the slice as the corpus "
        "grows")


def test_the_replay_seam_judges_a_root_commit_as_writing_every_line(tmp_path):
    """The unborn-HEAD and root-commit edge of `--commit`, which the replay depends on.

    A first commit really does write every line it holds, so it must be judged as an all-`+`
    diff — the same answer `git diff --cached` gives against an unborn HEAD, and the reason
    no special case is needed there. A rail that answered "clean" for a root commit would
    bless the commit that introduces a skill wholesale, which is the shape a nightly
    skill-authoring job writes.
    """
    vault = tmp_path / "fresh-vault"
    vault.mkdir()
    _git(vault, "init", "-q", "-b", "main")
    _git(vault, "config", "user.email", "test@example.invalid")
    _git(vault, "config", "user.name", "Test")
    (vault / "skills" / "nightly-reflection-signals").mkdir(parents=True)
    (vault / "skills/nightly-reflection-signals/SKILL.md").write_text(
        _cite_body(FRESH_CITE), encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "the very first commit of this vault")
    sha = _head(vault)

    r = subprocess.run([sys.executable, str(MODULE), "--vault", str(vault),
                        "--commit", sha, "--json"],
                       capture_output=True, text=True, cwd=REPO)

    assert r.returncode == 1, r.stderr
    assert [f["cite"] for f in json.loads(r.stdout)] == [FRESH_CITE], r.stdout
