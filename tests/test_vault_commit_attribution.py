"""A vault commit cannot be read as authorship of the content it carries: #1070.

`scripts/util/vault-commit.sh` staged the whole tree — bare `git add -A` over
`~/obsidian` — and committed it under the *calling job's* message. It also took
exactly one argument, so no caller could narrow it: there was no pathspec
parameter to pass. The result is that `git log` answers "who wrote this line"
with "whoever committed last", and for three real incidents that answer is wrong:

* `0860640e` "autonomy-data-pipeline: pre-flight 2026-09-10" (21 files) captured
  `lloyd/MEMORY.md` truncated to one line. The clobber record the file itself now
  carries says the truncating writer is *still unidentified*, because the
  truncating writer was not the committer.
* `fe1cada6` "skills-mgmt: pre-run snapshot" (34 files) captured the earlier
  MEMORY.md copy of SOUL.md; backlog #464 closed with the writer unidentified.
* `3274963e` "skills-mgmt: pre-run snapshot" (44 files, +1599 −99) is where
  autonomy task #51's silent `model: secondary` → `primary` revert first appears,
  under a subject about skills management (#937, closed unattributed).

This is not historical. 55 `pre-flight`/`pre-run snapshot` commits landed after
this item was filed on 2026-09-13, and the shape is the same: `05aeb28a`
"autonomy-data-pipeline: pre-flight 2026-09-17" = 46 files, +2629 −248; `dd042a74`
"nightly-reflection: pre-flight 2026-09-16" = 32 files. A pre-flight step runs
*before* the job writes anything, so by construction every one of those commits is
some other job's dirty state under an innocent job's name.

Two behaviours replace it, and the pair is what makes `git log` honest:

1. **A pathspec.** `vault-commit.sh "msg" -- <path>…` stages and commits exactly
   the named paths, and the rest of the tree stays dirty and uncommitted.
2. **An honest fallback.** Invoked with no pathspec while the tree holds changes,
   the wrapper writes an `unattributed dirty state:` block into the commit body
   naming every path the commit carries, and prints the same list to stderr. The
   commit no longer claims to be the committer's own work.
3. **A declared write list** (#1867). `LLOYD_JOB_WRITES="a.md:b.md"` alongside
   `LLOYD_JOB` and a pathspec makes ownership mean *authorship* instead of
   *vicinity*: the block then names every carried path that is not on the list.
   Without it, ownership stays "under one of the named paths", which is what a
   job that names whole segments — `-- memory/ backlog/ …` — silently turns into
   a claim on whatever else was dirty in those segments. Opt-in: unset, both
   modes behave exactly as item 1 and item 2 describe.

The wrapper is one script whose commit step now also carries #341's branch guard,
#668's job identity (`LLOYD_JOB` → author + `Job:` trailer), #1127's autonomy-status
rung and #1867's declared-write ownership. Rewriting the staging/commit step can
silently drop any of them, so each is pinned here too rather than assumed.

The boundary under test is bash plus the git index: a job reaches this script as a
shell command and the claim is about what lands in a real commit, so every test
here runs the actual wrapper as a subprocess against a real fixture repo and reads
the result back with `git show`/`git log --format=%B`. Asserting on the script's
text would not fail if `git add` stopped being scoped or `-m` stopped being
repeated. The clause about the *skills* is graded against the live vault, which no
round controls, so those tests carry `live_vault` like the #668 tests next door.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "scripts" / "util" / "vault-commit.sh"
VAULT_SKILLS = Path.home() / "obsidian" / "skills"

#: The literal the wrapper puts at the head of both the commit-body block and the
#: stderr report. A `git log` reader and a job's own grep both key on it, so it is
#: asserted as a constant rather than paraphrased per test.
UNATTRIBUTED = "unattributed dirty state:"

#: The job used where a test crosses the #668 identity seam as well. Spelled as a
#: real skill directory, because that slug is the job's identity everywhere else.
JOB = "nightly-reflection-knowledge-write"


def _git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(("git", "-C", str(repo), *args),
                          capture_output=True, text=True, timeout=120,
                          env=env if env is not None else os.environ.copy())
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc


def _state_dir(repo: Path) -> Path:
    """The automod state dir the fixture's wrapper is told to read (#5202)."""
    return repo.parent / "automod-state"


def _env(repo: Path, job: str | None = None,
         writes: str | None = None) -> dict:
    """A minimal env: no HOME, so no `~/.gitconfig` leaks an identity into a
    fixture, and `LLOYD_PYTHON` names this interpreter for the #1127 rung the
    wrapper runs, rather than depending on what `/usr/bin/python3` has installed.

    `writes` is #1867's declared write list. `None` leaves the variable out of the
    environment, which is the unset case every call site has today; `""` is the
    distinct case of a job that set it from a variable that was not itself set.

    `LLOYD_AUTOMOD_STATE` points the #5202 in-flight-land rung at an EMPTY state dir
    beside the fixture. Without it the wrapper would read the real
    `~/.local/state/lloyd-automod/vault_lands/`, so a vault land that happened to be
    running while this file ran could hold one of these fixtures' paths out of a
    commit and redden tests that have nothing to do with lands. Every test here now
    sees no land in flight unless it writes a marker itself.
    """
    _state_dir(repo).mkdir(parents=True, exist_ok=True)
    env = {"VAULT_DIR": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin",
           "LLOYD_PYTHON": sys.executable,
           "LLOYD_AUTOMOD_STATE": str(_state_dir(repo))}
    if job is not None:
        env["LLOYD_JOB"] = job
    if writes is not None:
        env["LLOYD_JOB_WRITES"] = writes
    return env


def _write(repo: Path, name: str, text: str | None = None) -> Path:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text or f"written by this test: {name}\n", encoding="utf-8")
    return path


@pytest.fixture
def vault_repo(tmp_path):
    """A real git repo on `main` holding one committed file, so "a path the commit
    did not touch" exists to be distinguished from "a path it carried"."""
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main", ".")
    _git(repo, "config", "user.email", "alan@example.com")
    _git(repo, "config", "user.name", "alansrobotlab")
    _write(repo, "seed.md", "committed before the run\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _run_wrapper(repo: Path, msg: str, *, paths: list[str] | None = None,
                 job: str | None = None,
                 writes: str | None = None) -> subprocess.CompletedProcess:
    """Run the real wrapper as a job would. `paths=None` means the invocation has
    no `--` at all, which is the eight legacy call sites' shape. `writes` is the
    declared write list (#1867): `None` leaves `LLOYD_JOB_WRITES` out of the
    environment entirely, which is the unset case the other tests run in."""
    argv = ["bash", str(WRAPPER), msg]
    if paths is not None:
        argv.append("--")
        argv.extend(paths)
    return subprocess.run(argv, capture_output=True, text=True, timeout=120,
                          cwd=str(repo), env=_env(repo, job, writes))


def _commit_paths(repo: Path, sha: str = "HEAD") -> list[str]:
    out = _git(repo, "show", "--stat", "--format=", "--name-only", sha).stdout
    return [line for line in out.splitlines() if line.strip()]


def _body(repo: Path) -> str:
    return _git(repo, "log", "-1", "--format=%B").stdout


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _paths_in(block: str) -> list[str]:
    """The path lines of an `unattributed dirty state:` block: indented entries
    under the header, which is the only shape the wrapper emits."""
    return [line.strip() for line in block.splitlines()
            if line.startswith("    ") and line.strip()]


def _dirty_paths(repo: Path) -> list[str]:
    """Every path the working tree holds uncommitted, path field only (porcelain v1
    prefixes each record with two status columns and a space)."""
    out = _git(repo, "status", "--porcelain=v1", "--untracked-files=all",
               "--no-renames").stdout
    return [line[3:] for line in out.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Clause 1: `vault-commit.sh "msg" -- <path>…` commits exactly those paths.
# ---------------------------------------------------------------------------

def test_a_pathspec_commit_carries_the_named_path_and_none_of_the_other(vault_repo):
    """The clause's own scenario: two paths dirty in one repo, one named."""
    _write(vault_repo, "memory/mine.md")
    _write(vault_repo, "knowledge/theirs.md")
    proc = _run_wrapper(vault_repo, "job: my own writes", paths=["memory/"])
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/mine.md"], _body(vault_repo)
    # The un-named path is not in the commit AND is still dirty afterwards: the
    # wrapper must leave it for its own writer, not absorb it and not discard it.
    assert "knowledge/theirs.md" in _dirty_paths(vault_repo), _dirty_paths(vault_repo)


def test_a_named_path_the_job_did_not_write_is_skipped_and_not_fatal(vault_repo):
    """A job names every segment it writes and usually writes two of them.

    `git add -A -- <path>` is fatal on a pathspec that matches nothing ("fatal:
    pathspec 'nope/' did not match any files", exit 128), so a wrapper that passed
    the caller's list straight through would turn a quiet night — the common case
    for a nightly job — into a failed commit step that strands every file the job
    did write. The named-but-absent directory below is the case a skill hits
    literally, since `projects/` is not in this fixture at all.
    """
    _write(vault_repo, "memory/one.md")
    proc = _run_wrapper(vault_repo, "job: writes",
                        paths=["memory/", "lloyd/", "people/", "projects/"])
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/one.md"]


def test_a_pathspec_matching_nothing_creates_no_commit(vault_repo):
    """`-- <paths>` where none of them changed: exit 0, no commit, nothing staged.

    This is the "nothing to commit" path a pre-flight-style caller already relies
    on, reached through the new argument form instead of a clean tree.
    """
    _write(vault_repo, "knowledge/theirs.md")
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "job: nothing here", paths=["lloyd/"])
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) == before
    assert _dirty_paths(vault_repo) == ["knowledge/theirs.md"], _dirty_paths(vault_repo)


def test_a_named_file_owns_itself_and_none_of_its_directory(vault_repo):
    """Naming one file claims that file and nothing else: a sibling in the same
    directory is neither committed nor absorbed, so a job that writes one line of
    a shared file cannot also take responsibility for what a neighbour put in the
    same directory."""
    _write(vault_repo, "memory/audit/writes.jsonl")
    _write(vault_repo, "memory/audit/other.jsonl")
    proc = _run_wrapper(vault_repo, "job: one file",
                        paths=["memory/audit/writes.jsonl"])
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/audit/writes.jsonl"]
    assert UNATTRIBUTED not in _body(vault_repo), (
        "a commit holding only the named path carries nothing to disclose")
    assert _dirty_paths(vault_repo) == ["memory/audit/other.jsonl"], (
        _dirty_paths(vault_repo))


def test_a_pathspec_that_names_the_whole_tree_is_refused(vault_repo):
    """`-- .` is the unscoped commit with a pathspec's appearance, and the
    appearance is what a later reader would trust. The wrapper has to answer it the
    same way it answers an argument it cannot interpret."""
    _write(vault_repo, "memory/mine.md")
    before = _head(vault_repo)
    for spec in (".", "./", "*", "/memory"):
        proc = _run_wrapper(vault_repo, "job: whole tree claimed", paths=[spec])
        assert proc.returncode == 3, f"{spec!r}: {proc.stderr}"
        assert _head(vault_repo) == before
    assert _dirty_paths(vault_repo) == ["memory/mine.md"]


def test_a_second_argument_that_is_not_a_pathspec_separator_is_refused(vault_repo):
    """A pathspec the wrapper silently ignores is the original defect wearing the
    fix's clothes: the commit would still be whole-tree under the job's name. So an
    unexpected second argument is an invocation error, not a no-op.
    """
    _write(vault_repo, "memory/mine.md")
    before = _head(vault_repo)
    proc = subprocess.run(("bash", str(WRAPPER), "job: msg", "memory/mine.md"),
                          capture_output=True, text=True, timeout=120,
                          cwd=str(vault_repo), env=_env(vault_repo))
    assert proc.returncode == 3, proc.stderr
    assert _head(vault_repo) == before


# ---------------------------------------------------------------------------
# Clause 2: with no pathspec, the commit says so and names what it carries.
# ---------------------------------------------------------------------------

def test_without_a_pathspec_the_commit_body_names_every_path_it_carries(vault_repo):
    """`git log --format=%B` must answer "not this job" for each carried path."""
    _write(vault_repo, "lloyd/MEMORY.md")
    _write(vault_repo, "autonomy/51-x.md")
    proc = _run_wrapper(vault_repo, "nightly-reflection: pre-flight 2026-09-21")
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, body
    carried = _paths_in(body.split(UNATTRIBUTED, 1)[1])
    assert sorted(carried) == ["autonomy/51-x.md", "lloyd/MEMORY.md"], body
    # `seed.md` is in the repo and untouched: naming it would make the list a
    # listing of the repository rather than of the commit.
    assert "seed.md" not in carried


def test_the_unattributed_list_is_printed_to_stderr_as_well(vault_repo):
    """The job cannot read its own commit body from the terminal it is running in,
    and clause 5 makes it copy the list into its run record. That is only possible
    if the same list is on stderr, so the two lists are compared to each other
    rather than each to a fixture-shaped constant.
    """
    _write(vault_repo, "lloyd/MEMORY.md")
    _write(vault_repo, "memory/audit/writes.jsonl")
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight")
    assert proc.returncode == 0, proc.stderr
    assert UNATTRIBUTED in proc.stderr, proc.stderr
    body = _body(vault_repo)
    listed = _paths_in(proc.stderr.split(UNATTRIBUTED, 1)[1])
    assert sorted(listed) == ["lloyd/MEMORY.md", "memory/audit/writes.jsonl"], proc.stderr
    assert sorted(listed) == sorted(_paths_in(body.split(UNATTRIBUTED, 1)[1]))


def test_a_pathspec_commit_does_not_claim_unattributed_state(vault_repo):
    """The block is conditional, and this is the assertion that makes the previous
    two tests able to fail: a wrapper that always emitted the block would satisfy
    clause 2 and tell the reader nothing."""
    _write(vault_repo, "memory/mine.md")
    _write(vault_repo, "knowledge/theirs.md")
    proc = _run_wrapper(vault_repo, "job: scoped", paths=["memory/"])
    assert proc.returncode == 0, proc.stderr
    assert UNATTRIBUTED not in _body(vault_repo), _body(vault_repo)
    assert UNATTRIBUTED not in proc.stderr, proc.stderr


def test_a_pathspec_commit_still_names_state_that_was_already_staged(vault_repo):
    """`git commit` commits the index, not just what this call added.

    If another writer left something staged, a path-scoped invocation still ships
    it, and the honest answer is the same block naming it — the clause is about
    what the message claims, not about which argument form was used.
    """
    _write(vault_repo, "backlog/1070-x.md")
    _git(vault_repo, "add", "backlog/1070-x.md")
    _write(vault_repo, "memory/mine.md")
    proc = _run_wrapper(vault_repo, "job: scoped", paths=["memory/"])
    assert proc.returncode == 0, proc.stderr
    committed = _commit_paths(vault_repo)
    assert "backlog/1070-x.md" in committed, committed  # the hazard is real
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, body
    assert "backlog/1070-x.md" in _paths_in(body.split(UNATTRIBUTED, 1)[1]), body
    assert "memory/mine.md" not in _paths_in(body.split(UNATTRIBUTED, 1)[1]), body


# ---------------------------------------------------------------------------
# #2245: another writer's already-staged deletion must not cost this commit.
#
# The staging step builds its path list from
# `git status --porcelain=v1 --untracked-files=all --no-renames` and hands it to
# `git add -A --`. `--no-renames` reports a staged rename as its SOURCE with a
# staged-deletion status (`D  p`), and `git add -A -- p` on an absent `p` is fatal:
# "fatal: pathspec 'p' did not match any files", rc 128, which under
# `set -euo pipefail` aborts the wrapper with no commit at all. That is what happened
# at 15:52Z on 2026-10-05: another job's staged `git mv` of the promotions ledger to
# a dated witness name. The rename's SOURCE sat under `backlog/`, so it was inside
# task #24's own pathspec too — and so the
# pre-flight rollback snapshot and the post-flight commit both died, for ~20 minutes,
# until the owning job committed its rename (the vault's `7786c598`). The fallback
# the run fell back to, `842ad773`, bypassed this wrapper's attribution entirely.
#
# These are the three shapes the fix has to separate: a deletion ALREADY IN THE
# INDEX whose path is gone (skip — the index already says it), a deletion only in the
# worktree (add it — `git add -A` succeeds because the pathspec matches the index
# entry), and a pathspec that merely holds no change (skip it, which the wrapper has
# done since #1070 and must keep doing).
# ---------------------------------------------------------------------------

#: The pair the fixture renames, in the shape the incident's pair had. The real pair
#: is the retired promotions mirror and its dated witness name — vault `7786c598`
#: landed it — and this file cites that sha rather than the path, because
#: tests/test_automod_vault_round.py refuses a new file that names the mirror.
LEDGER = "backlog/data/ledger.jsonl"
WITNESS = "backlog/data/2026-10-05.2216-witness.jsonl"


def _stage_rename(vault_repo: Path) -> None:
    """Commit one file, then `git mv` it and leave the rename UNCOMMITTED, which is
    the state that blocked task #24."""
    _write(vault_repo, LEDGER, "board,at,round\nlloyd,2026-10-04,SM_x\n")
    _git(vault_repo, "add", LEDGER)
    _git(vault_repo, "commit", "-qm", "the promotions ledger exists at the old path")
    _git(vault_repo, "mv", LEDGER, WITNESS)


def test_a_staged_rename_left_by_another_writer_does_not_stop_the_commit(vault_repo):
    """The item's clause 1, and the incident itself: the rename is the ONLY thing
    dirty, and the invocation is the pre-flight one: no pathspec.

    Before the fix this exits 128 and commits nothing, which is how a job lost its
    rollback snapshot: the `git status` read the staging step scans reports the
    rename's SOURCE as `D  <ledger's old path>`, that path is not in the
    worktree, and `git add -A` refuses to name it. The assertion is not merely that
    the wrapper survived: the rename has to be IN the commit, because the index is
    what `git commit` reads and a wrapper that skipped the whole thing would also
    exit 0.
    """
    _stage_rename(vault_repo)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight 2026-10-05")
    assert proc.returncode == 0, (
        f"another writer's staged rename cost this commit again: {proc.returncode} "
        f"{proc.stderr}")
    assert _head(vault_repo) != before, (
        f"exit 0 with no commit is the other way to fail this clause: {proc.stderr}")
    assert _git(vault_repo, "status", "--porcelain=v1",
                "--untracked-files=all").stdout.strip() == "", (
        "the rename this invocation swept up is still uncommitted afterwards")
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, body
    assert WITNESS in _paths_in(body.split(UNATTRIBUTED, 1)[1]), body


def test_a_lone_staged_deletion_with_nothing_else_dirty_still_lands_a_commit(
        vault_repo):
    """The same index state with no rename destination to add, which is the shape
    that turns the fix into a silent no-op if it is written carelessly.

    A `git rm` staged and left uncommitted by a crashed run makes the skipped record
    the tree's ONLY record. Dropping it from the `git add` list is right, but a fix
    that then falls through to the wrapper's "nothing to commit (clean tree on main)"
    fast exit would exit 0, commit nothing, and tell the reader the tree was clean
    when the index plainly is not. The deletion has to reach a commit.
    """
    _write(vault_repo, LEDGER, "board,at,round\n")
    _git(vault_repo, "add", LEDGER)
    _git(vault_repo, "commit", "-qm", "the promotions ledger exists at the old path")
    _git(vault_repo, "rm", "-q", LEDGER)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "vault-maintenance: pre-run snapshot")
    assert proc.returncode == 0, proc.stderr
    assert "nothing to commit" not in proc.stderr, (
        f"a tree with a staged deletion is not clean: {proc.stderr}")
    assert _head(vault_repo) != before, proc.stderr
    assert _git(vault_repo, "show", "--format=", "--name-only", "HEAD").stdout.split() \
        == [LEDGER], _commit_paths(vault_repo)
    assert _git(vault_repo, "status", "--porcelain=v1").stdout.strip() == ""


def test_a_staged_rename_source_under_a_named_directory_does_not_stop_a_scoped_commit(
        vault_repo):
    """The item's clause 2: task #24's second dead route, the post-flight commit.

    `-- memory/ backlog/ autonomy/` is that run's literal, and the rename source sits
    under `backlog/`, so narrowing did not help — the directory pathspec pulled the
    same `D ` record into the scan and the same fatal followed. The named directory
    with nothing in it (`autonomy/`, committed and untouched here) is the other half
    of this clause: a pathspec holding no change has to stay skipped rather than
    become fatal, which is the #1070 behaviour the staging rewrite must not lose.
    """
    _stage_rename(vault_repo)
    _write(vault_repo, "memory/vault-maintenance/2026-10-05.md", "## Run 15:52Z\n")
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-10-05",
                        paths=["memory/", "backlog/", "autonomy/"])
    assert proc.returncode == 0, proc.stderr
    committed = _commit_paths(vault_repo)
    assert "memory/vault-maintenance/2026-10-05.md" in committed, (
        f"the caller's own write did not land: {committed}")
    assert WITNESS in committed, (
        f"the rename the index already held is not in the commit: {committed}")


def test_a_worktree_deletion_nothing_has_staged_is_still_staged_and_committed(
        vault_repo):
    """The item's clause 3, and the trap the skip rule could walk into.

    A file deleted in the worktree with nothing staged (` D p`) is ALSO absent from
    the worktree, and `git add -A -- p` succeeds for it because the pathspec matches
    the index entry the path still has — so a filter keyed on worktree-absence alone
    would quietly stop this wrapper ever committing a deletion, and every existing
    node here would stay green doing it. The separator is the INDEX column, not the
    missing file.

    Both shapes are in one tree here, which is the case that would pass a weaker
    test: the staged rename source has to be skipped and the unstaged deletion
    staged, in the same run, into the same commit.
    """
    _stage_rename(vault_repo)
    Path(vault_repo / "seed.md").unlink()
    records = _git(vault_repo, "status", "--porcelain=v1", "--no-renames").stdout
    assert f"D  {LEDGER}" in records.splitlines(), records
    assert " D seed.md" in records.splitlines(), (
        f"the fixture is not the two-shape tree this node is about: {records}")
    proc = _run_wrapper(vault_repo, "vault-maintenance: clean up seed.md")
    assert proc.returncode == 0, proc.stderr
    committed = _git(vault_repo, "show", "--format=", "--name-status",
                     "HEAD").stdout.split()
    assert "D" in committed and "seed.md" in committed, (
        f"a worktree-only deletion was dropped from the commit: {committed}")
    assert LEDGER not in _dirty_paths(vault_repo), _dirty_paths(vault_repo)


# ---------------------------------------------------------------------------
# Clause 3: what the wrapper already guaranteed, and must still guarantee.
# ---------------------------------------------------------------------------

def test_the_wrapper_is_executable_not_just_runnable_through_bash():
    """Every skill invokes the wrapper as `~/lloyd/scripts/util/vault-commit.sh "…"`,
    which needs the mode bit; running it as `bash <path>` in a test hides a rewrite
    that dropped it. `git diff --summary` is what says so: it prints
    `mode change 100755 => 100644` for the same defect."""
    assert WRAPPER.stat().st_mode & 0o111, oct(WRAPPER.stat().st_mode)


def test_a_clean_tree_still_exits_zero_without_creating_a_commit(vault_repo):
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "vault-maintenance: pre-run snapshot")
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) == before
    assert "nothing to commit" in proc.stderr, proc.stderr


def test_a_non_main_head_is_forced_back_to_main_before_the_commit_lands(vault_repo):
    """The #341 guard, re-pinned after the rewrite. It is the reason a stranded
    `experiment-*` HEAD stops being a data-loss event, and it sits three lines
    above the staging step this item changed."""
    _write(vault_repo, "memory/mine.md")
    _git(vault_repo, "checkout", "-q", "-b", "experiment-accuracy")
    proc = _run_wrapper(vault_repo, "job: after a stray branch")
    assert proc.returncode == 0, proc.stderr
    assert _git(vault_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert "Forcing checkout to main" in proc.stderr, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/mine.md"]


def test_the_job_identity_and_the_status_rung_survive_the_new_commit_step(vault_repo):
    """One seam the fix itself crosses: the commit is now built from two `-m`
    arguments instead of one, and #668's `--trailer` plus #1127's staged-tree rung
    hang off that same command.

    A second `-m` placed after `--trailer`, or a reordered command, loses one of
    them silently: the trailer would sit above the block and a reader who greps
    the last paragraph for `Job:` finds nothing, and the rung's finding is the
    only trace a dispatch-killing `status` flip leaves.
    """
    task = vault_repo / "autonomy" / "68-morning-brief-triage.md"
    task.parent.mkdir(exist_ok=True)
    task.write_text("---\ntype: autonomy\nid: 68\nname: Morning Brief Triage\n"
                    "status: up_next\nfrequency: every-15min\n---\n\nbody\n",
                    encoding="utf-8")
    _git(vault_repo, "add", "-A")
    _git(vault_repo, "commit", "-qm", "task 68 exists and is dispatchable")
    # An *added* task file is never a transition, so the flip has to be a
    # modification of a file HEAD already holds — otherwise this test would be
    # asserting that the rung fires on a shape it deliberately ignores.
    task.write_text("---\ntype: autonomy\nid: 68\nname: Morning Brief Triage\n"
                    "status: draft\nfrequency: every-15min\n---\n\nbody\n",
                    encoding="utf-8")
    _write(vault_repo, "memory/mine.md")
    proc = _run_wrapper(vault_repo, "nightly: knowledge write 2026-09-21", job=JOB)
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert f"Job: {JOB}" in body, body
    assert UNATTRIBUTED in body, body
    assert "autonomy-status FINDING:" in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    assert "status up_next -> draft" in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    author = _git(vault_repo, "log", "-1", "--format=%ae").stdout.strip()
    assert author == f"{JOB}@jobs.lloyd.local", author


# ---------------------------------------------------------------------------
# The declared write list (#1867) — `LLOYD_JOB_WRITES` turns "under a path I
# named" into "a file I wrote".
# ---------------------------------------------------------------------------

#: The 2026-09-30 01:17Z autonomy-data-pipeline run in fixture form. It ran the
#: Post-Flight literal `-- memory/ knowledge/ backlog/ autonomy/` and produced
#: commit 441c35d9: its own run-log note, another job's in-flight edit to a
#: backlog item (95 insertions), and the audit logger's append. All three lie
#: inside a named segment, so #1070's ownership rule called all three this job's
#: own and printed nothing — while the same run's no-`--` pre-flight commit,
#: 4e2fd7b9, printed the block for all 15 paths it carried.
OWN_NOTE = "memory/vault-maintenance/2026-09-30.md"
FOREIGN_ITEM = "backlog/1866-item.md"
AUDIT_APPEND = "memory/audit/writes.jsonl"

#: The Post-Flight literal's scope, verbatim.
PIPELINE_SCOPE = ["memory/", "knowledge/", "backlog/", "autonomy/"]


def _the_0117_tree(vault_repo):
    """One write this job made and two it did not, all inside the named segments."""
    _write(vault_repo, OWN_NOTE, "## Run 01:17Z\n")
    _write(vault_repo, FOREIGN_ITEM, "another job's in-flight item edit\n")
    _write(vault_repo, AUDIT_APPEND, '{"job": "audit-logger"}\n')


def test_a_declared_write_list_names_a_foreign_path_inside_a_named_directory(vault_repo):
    """The hole #1867 names, closed: a path-scoped commit carrying two paths
    absent from the declared list emits the block naming both.

    The same invocation was silent before this variable existed, because both
    foreign paths lie under a segment the caller named and #1070 compared
    ownership against the *pathspec*, never against what the job wrote.
    """
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                        writes=OWN_NOTE)
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, (
        "the commit carried a backlog item another job was editing and the audit "
        "logger's append and said nothing — the silent attribution 441c35d9 made")
    listed = _paths_in(body.split(UNATTRIBUTED, 1)[1])
    assert sorted(listed) == sorted([FOREIGN_ITEM, AUDIT_APPEND]), listed
    assert OWN_NOTE not in listed, (
        f"the one path this job did write was named as unattributed: {listed}")
    for path in (FOREIGN_ITEM, AUDIT_APPEND):
        assert path in proc.stderr, (
            f"{path} is in the commit body but not on stderr, and a job cannot read "
            f"its own commit body from where it is running")
    assert "Job: autonomy-data-pipeline" in body, (
        f"the block arrived by way of dropping #668's trailer: {body}")


def test_the_block_lists_exactly_the_committed_paths_that_are_not_declared(vault_repo):
    """The declared half of the rule: a path on the list is never named, and an
    entry may be a directory as well as a file.

    `memory/audit/` is declared as a directory here, which is how a job that owns a
    subtree says so — the entry has to cover the paths *under* it, not merely equal
    one. Everything declared stays out of the block, so what is left is exactly what
    the job cannot show it wrote.
    """
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                        writes=f"{OWN_NOTE}:memory/audit/")
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, proc.stderr
    assert _paths_in(body.split(UNATTRIBUTED, 1)[1]) == [FOREIGN_ITEM], body
    assert sorted(_commit_paths(vault_repo)) == sorted([FOREIGN_ITEM, OWN_NOTE,
                                                        AUDIT_APPEND]), (
        "the commit is still the scoped sweep it always was — the declared list "
        "changes what is reported, not what is staged")


def test_a_job_that_declared_every_path_it_carried_commits_without_a_word(vault_repo):
    """The other side of the same rule, and the reason this is not a tax: a run
    that names its own writes and carries nothing else commits with no block in the
    body and nothing on stderr."""
    _write(vault_repo, OWN_NOTE, "## Run 01:17Z\n")
    _write(vault_repo, "knowledge/mine.md")
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                        writes=f"{OWN_NOTE}:knowledge/mine.md")
    assert proc.returncode == 0, proc.stderr
    assert sorted(_commit_paths(vault_repo)) == sorted([OWN_NOTE,
                                                        "knowledge/mine.md"])
    body = _body(vault_repo)
    assert UNATTRIBUTED not in body, body
    assert UNATTRIBUTED not in proc.stderr, proc.stderr


def test_the_declared_list_splits_on_newlines_and_ignores_padding(vault_repo):
    """The one syntactic claim the header makes: `:` and newline are both
    separators, and whitespace around a separator is not part of a path.

    Worth a node because the failure is quiet — an entry read as
    `" memory/audit/"` matches nothing, so a job that wrote its list with padding
    would find its own file reported as unattributed.
    """
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                        writes=f"{OWN_NOTE}\n memory/audit/ ")
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, proc.stderr
    assert _paths_in(body.split(UNATTRIBUTED, 1)[1]) == [FOREIGN_ITEM], body


def test_an_unset_or_empty_declared_list_leaves_a_pathspec_asking_the_old_question(
        vault_repo):
    """Opt-in, in both spellings of it. With the variable absent — every human
    commit, and every call site that has not adopted it — and with it present but
    empty (`LLOYD_JOB_WRITES="$MAYBE_UNSET_VAR"`, which is how a run forgets),
    ownership is still "under one of the named paths" and a foreign path inside a
    named directory stays unreported. That is the behaviour
    `test_a_pathspec_commit_does_not_claim_unattributed_state` pins, re-pinned here
    with `LLOYD_JOB` set, which that test does not exercise.
    """
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline")
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED not in body, body
    assert UNATTRIBUTED not in proc.stderr, proc.stderr
    assert len(_commit_paths(vault_repo)) == 3, "the scoped sweep still swept"

    _write(vault_repo, "knowledge/empty-list.md")
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-09-30 (empty list)",
                        paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                        writes="")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["knowledge/empty-list.md"]
    assert UNATTRIBUTED not in _body(vault_repo), (
        "an empty declared list was read as 'this job wrote nothing', which would "
        "name the committer's own file as unattributed: " + _body(vault_repo))


def test_the_sweep_still_names_every_carried_path_when_nothing_is_declared(vault_repo):
    """Clause 3's other mode, with a job name attached (the pre-existing sweep test
    runs without one): no pathspec and no declared list is still #1070's honest
    snapshot, naming all three paths."""
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight 2026-09-30",
                        job="autonomy-data-pipeline")
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, proc.stderr
    listed = _paths_in(body.split(UNATTRIBUTED, 1)[1])
    assert sorted(listed) == sorted([OWN_NOTE, FOREIGN_ITEM, AUDIT_APPEND]), listed


def test_the_unset_block_keeps_the_sentence_1070_wrote_in_both_modes(vault_repo):
    """The exact-sentence half of clause 3. "Behaves exactly as today" is a claim
    about bytes, not about counts: eight call sites' run records quote these two
    sentences, and the sweep prose is what a job is told to copy. So the whole
    sentences are pinned here, with `LLOYD_JOB` set — the case the pre-existing
    tests do not run, and the only one in which a new "declared write list" branch
    could have reached in and reworded them."""
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight 2026-09-30",
                        job="autonomy-data-pipeline")
    assert proc.returncode == 0, proc.stderr
    assert ("unattributed dirty state: 3 path(s) in this commit that this invocation "
            "did not name as its own writes." in _body(vault_repo)
            ), _body(vault_repo)
    assert ("unattributed dirty state: 3 path(s) this commit carries that this "
            "invocation did not name — copy this exact list" in proc.stderr), proc.stderr
    assert "LLOYD_JOB_WRITES" not in proc.stderr, (
        "the unset sweep was told about a variable it never set: " + proc.stderr)


def test_a_declared_list_without_a_pathspec_does_not_quiet_the_sweep(vault_repo):
    """The declared list is scoped to the mode that needs it. With no `--`, the
    block keeps naming every carried path *including* the declared one: a
    pre-flight snapshot cannot buy back authorship by declaring, and a run that
    sets the variable and forgets the pathspec has to end up over-disclosing, never
    under."""
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight 2026-09-30",
                        job="autonomy-data-pipeline", writes=OWN_NOTE)
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED in body, proc.stderr
    listed = _paths_in(body.split(UNATTRIBUTED, 1)[1])
    assert OWN_NOTE in listed, (
        "a declaration silenced the sweep for its own path; with no pathspec there "
        f"is nothing to scope, so the block must name all three: {listed}")
    assert sorted(listed) == sorted([OWN_NOTE, FOREIGN_ITEM, AUDIT_APPEND]), listed


def test_a_declared_list_is_ignored_when_the_invocation_has_no_job_name(vault_repo):
    """An invocation that does not say which job it is has no own writes to check
    against, so the list is inert and the commit stays the #1070 unattributed one.
    Honouring a declaration from an anonymous caller would hand any commit the power
    to silence the guard that exists to interrogate it."""
    _the_0117_tree(vault_repo)
    proc = _run_wrapper(vault_repo, "somebody: 2026-09-30",
                        paths=PIPELINE_SCOPE, writes=OWN_NOTE)
    assert proc.returncode == 0, proc.stderr
    body = _body(vault_repo)
    assert UNATTRIBUTED not in body, body
    assert "Job:" not in body, body


def test_a_declared_entry_that_is_not_a_scoped_path_is_refused_as_an_invocation_error(
        vault_repo):
    """`LLOYD_JOB_WRITES=.` claims every path in the vault as this job's own work —
    the same claim `-- .` is refused for, by the same shape of rail, and here it is
    refused by the guard it would disarm. So is a glob, an absolute path and a `..`,
    because a declared entry that matches no staged path is indistinguishable, in a
    commit body, from a job that declared nothing. Exit 3, named by variable, nothing
    committed."""
    _the_0117_tree(vault_repo)
    before = _head(vault_repo)
    for claim in (".", "*", "memory/.."):
        proc = _run_wrapper(vault_repo, "job: claiming the vault",
                            paths=PIPELINE_SCOPE, job="autonomy-data-pipeline",
                            writes=claim)
        assert proc.returncode == 3, f"'{claim}': {proc.stderr}"
        assert "LLOYD_JOB_WRITES" in proc.stderr, proc.stderr
    assert _head(vault_repo) == before
    assert len(_dirty_paths(vault_repo)) == 3, (
        f"the refusal left the tree it refused to commit in another state: "
        f"{_dirty_paths(vault_repo)}")


# ---------------------------------------------------------------------------
# Clause 4: the live call sites and the walk that finds them — 12 sites in 8 skills on the
# live tree 2026-12-05, the counts in `_invocations`'s docstring are the ones to re-measure.
# ---------------------------------------------------------------------------

#: The wrapper spelled the way a skill spells it: bare, as a command token, when a fenced step
#: runs it, and inside single backticks when a paragraph is only talking about it. Deliberately a
#: different name from this module's `WRAPPER` (line 68), which is the absolute path the subprocess
#: nodes execute — rebinding that one from down here leaves every `bash scripts/util/vault-commit.sh`
#: fixture run looking for a relative path and failing at exit 127, which is how this was caught.
_MENTION = "scripts/util/vault-commit.sh"
_FENCE = "```"


def _invocations(root: Path = VAULT_SKILLS) -> list[tuple[Path, int, str]]:
    """Every non-comment line in a skill that *reaches* the wrapper as a command.

    Two signals are required, and both are needed:

    * **the line sits inside a ``` fenced block** — a skill's instructions to run
      something are a fenced command, and a paragraph that merely names the script is
      not an instruction to run it; and
    * **the path is not wrapped in single backticks** — markdown inline code is how
      these documents name a file while talking *about* it.

    #4883 is why both. Vault commit `2c098b04a` (item #4880, 2026-12-05) published a
    body-size ratchet by rotating dated incident prose verbatim into a new sibling, and
    that narrative mentions the wrapper twice as prose — `nightly-reflection-signals/SKILL.md`:
    "the door that +1,468 came through, reads" and the same file's `incident-history.md`:
    "the door the 2026-12-03 knowledge write came through". Both are outside any fence and
    both inline-backtick the path, and clause 4 counted each as a call site committing
    under a bare job name, red on the nightly `live_vault` rung. The prose side is a
    treadmill, not a fix: a nightly knowledge write rotates dated prose into a sibling
    every night, so any narrative that names the wrapper would fire the clause again —
    which is why #4516 fixed the same shape (then it was #4307 folding
    `autonomy-data-pipeline` into siblings) in this walk rather than in skill text.

    Requiring fence state *alone* would be the other half-truth: the toggle is stateful,
    so one stray ``` anywhere flips prose and code for the rest of that file and the
    guard silently loses whatever is below it. Keeping the backtick rule as a second,
    independent signal means a mention these documents write as inline code can never be
    read as an invocation no matter what fence state a stray marker leaves behind.

    Walked over every `.md` in each skill folder, not `SKILL.md` alone: #4307 folded
    `autonomy-data-pipeline` and two of its calls now live in the named siblings
    `step1-fact-extraction.md` and `post-flight.md`, where the spliced body a run is
    dispatched still carries their headings. Twelve sites in eight skills on the live tree
    2026-12-05; a `SKILL.md`-only walk finds 8 in 6 and reads a moved call site as a deleted
    one, the misreading #4496 collected nodes for. A skill is a folder — `tests/skill_folder.py`
    is that fact as a function, and the two nodes below that grade a named step read it through
    `disk_skill_folder`.

    `root` exists so a synthetic tree can be scanned by this same walk: after the narrowing
    the live vault holds no unpathspec'd call to catch, so the guard's own bite is only
    witnessed against a tree the test builds.
    """
    found = []
    for doc in sorted(root.glob("*/*.md")):
        fenced = False
        for n, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith(_FENCE):
                fenced = not fenced
                continue
            if _MENTION not in line or line.strip().startswith("#"):
                continue
            if not fenced or f"`{_MENTION}`" in line:
                continue
            found.append((doc, n, line.strip()))
    return found


def _bare_job_name_sites(found: list[tuple[Path, int, str]]) -> list[str]:
    """Which of the walk's call sites commit under a bare job name.

    A site must do one of two things: name a pathspec, so the commit is exactly that
    job's own writes; or say in its own message that the tree may hold state the job did
    not write. What must not exist is a site whose commit reads as the job's authorship
    while `git add -A` sweeps someone else's work into it.
    """
    return [f"{doc.parent.name}/{doc.name}:{n}: {line}"
            for doc, n, line in found
            if not (" -- " in line or " --\n" in line or "unattributed" in line.lower())]


def _pipeline_commit_literal() -> str:
    """The `autonomy-data-pipeline` post-flight invocation, read as a FOLDER.

    Through `tests/skill_folder.disk_skill_folder` rather than `(folder / "SKILL.md")`,
    because #4307 folded this skill and the commit step now lives in the named sibling
    `post-flight.md` under the `## Post-Flight: Git Snapshot` heading `SKILL.md` still
    carries. The union is what a run is dispatched — the autonomy route splices the folder
    together, so the literal this node takes verbatim and then executes is the same one the
    job executes. A `SKILL.md`-only read returns None here and the node reports "post-flight
    step no longer passes a pathspec" about a step that is intact two files over, which is
    the misreading #4496 names: a folded skill read as one file reports its moved text as
    deleted.
    """
    from tests.skill_folder import disk_skill_folder

    _main, union = disk_skill_folder(VAULT_SKILLS / "autonomy-data-pipeline")
    line = next((ln.strip() for ln in union.splitlines()
                 if "scripts/util/vault-commit.sh" in ln and " -- " in ln), None)
    assert line is not None, (
        "no post-flight call to scripts/util/vault-commit.sh with a pathspec anywhere in the "
        "autonomy-data-pipeline folder — SKILL.md or a named sibling")
    return line


@pytest.mark.live_vault
def test_every_wrapper_call_site_in_a_skill_scopes_its_commit_or_labels_it():
    """Clause 4, graded against the live vault.

    Each site must do one of two things: name a pathspec, so the commit is exactly
    that job's own writes; or say in its own message that the tree may hold state
    the job did not write. What must not exist is a site whose commit reads as the
    job's authorship while `git add -A` sweeps someone else's work into it — which
    is what every one of the eleven sites looked like before this change.
    """
    seen = _invocations()
    assert len(seen) >= 11, (
        f"expected the documented call sites, found {len(seen)} — a skill lost a call, or the walk "
        f"stopped reading the file that holds it (12 in 8 skills on the live tree 2026-12-05)")
    unlabelled = _bare_job_name_sites(seen)
    assert not unlabelled, "call sites committing under a bare job name:\n" + "\n".join(unlabelled)


def _synthetic_wrapper_tree(tmp_path: Path, name: str, body: str) -> Path:
    """Lay one skill folder holding `body`, and return its root for the walk to scan.

    The same `_invocations` walk, the same glob and the same two signals — a synthetic tree
    graded by a private copy of the matcher would prove nothing about the live node.
    """
    (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / name / "SKILL.md").write_text(body, encoding="utf-8")
    return tmp_path


def test_the_walk_still_reports_a_fenced_call_that_names_no_pathspec(tmp_path):
    """#4883 clause 2: the narrowing did not disarm the guard.

    After the change the live vault is all-clear, so nothing in it witnesses a catch any
    more — the bite is shown here, on a tree this node builds. A fenced call that gives
    neither a ` -- ` pathspec nor the word `unattributed` is exactly what #1070 exists to
    refuse, and it must still be reported as committing under a bare job name; the fenced
    call beside it, which does scope its commit, must not be.
    """
    root = _synthetic_wrapper_tree(tmp_path, "synthetic-bare-skill", """# Synthetic skill

Pre-flight, the shape that loses another job's work:

```bash
LLOYD_JOB=synthetic-bare bash scripts/util/vault-commit.sh "synthetic-bare: pre-flight 2026-12-05"
```

The same step done right, for contrast:

```bash
bash scripts/util/vault-commit.sh "synthetic-bare: snapshot 2026-12-05" -- memory/ knowledge/
```
""")
    seen = _invocations(root)
    assert len(seen) == 2, f"the walk lost a call site in a fenced block: {seen}"
    bare = _bare_job_name_sites(seen)
    assert len(bare) == 1, (
        "the guard no longer distinguishes a scoped commit from an unscoped one: "
        f"{bare}")
    assert "synthetic-bare: pre-flight" in bare[0], (
        f"the reported site is not the unpathspec'd call: {bare[0]}")


def test_the_walk_reads_a_prose_mention_as_prose_not_a_call_site(tmp_path):
    """#4883 clause 3: the two lines that red the nightly rung are not call sites.

    Scanned by the same walk the live node calls, on a tree this node builds. Three mentions,
    each one the way a rotated incident actually writes it, and none of them an instruction
    to run anything:

    1. outside any fence, path in single backticks — byte-for-byte the shape of
       `nightly-reflection-signals/SKILL.md` and its `incident-history.md`, the two lines
       that fired the nightly `live_vault` rung;
    2. **inside** a fence, path still in backticks: no invocation ever wraps the script path
       in inline code — every one of the 12 live call sites names it bare — so a backticked
       path is a mention even where a fence covers it. This is the leg that has to hold when
       the fence answer is wrong, because the toggle is stateful and one stray ``` flips
       prose↔code for the rest of a file; it is why the walk requires both signals and not
       fence state alone;
    3. outside any fence, path spelled bare: prose that names the script without marking it
       as code is still prose. A skill's instruction to RUN something is a fenced command,
       so a line no fence covers is a statement about the tooling, not a call site.

    Leg 3 is the narrowing #4883 chose and pays for: before it, such a line counted. It is
    asserted here rather than left unstated, so the next person who widens the walk sees
    which leg they are reversing. Dropping either signal is witnessed to fail this node —
    leg 2 fires without the backtick rule, leg 3 without the fence rule.
    """
    root = _synthetic_wrapper_tree(tmp_path, "synthetic-prose-skill", f"""# Synthetic skill

Leg 1, the cited shape — outside any fence, path in single backticks:

The uncapped door: `{_MENTION}` — the door the 2026-12-03 knowledge write came through —
reads no cap at all.

Leg 2 — inside a fence, path still in inline code:

```text
Run `{_MENTION}` and read what it prints. Inline code is not a command token.
```

Leg 3 — outside every fence, path spelled bare:

And {_MENTION} grows no caps either, which is a sentence about the tooling.
""")
    seen = _invocations(root)
    assert not seen, (
        "a prose mention of the wrapper is being read as an invocation, which is #4883 — the "
        "walk needs BOTH signals: inside a ``` fence, and the path not in single backticks. "
        f"{[f'{d.parent.name}/{d.name}:{n}: {ln}' for d, n, ln in seen]}")


#: The sentences #4883's narrowing was witnessed against, keyed by the skill FOLDER that
#: holds them — not by file. Keying by file is what reddened this witness on 2026-12-09:
#: vault commit `2bf4b841d` rotated the first sentence verbatim out of
#: `nightly-reflection-signals/SKILL.md` into its spill sibling `incident-history.md`, which
#: is the rotation that skill's index documents and its `NRS_NONPROBE_BODY_BUDGET` ratchet
#: compels. Both sentences sit in that sibling today (line 98 and line 15) and the sibling
#: only ever grows, so neither is coming back to `SKILL.md`.
_CITED_PROSE = {
    "nightly-reflection-signals": (
        "the door that +1,468 came through, reads",
        "the door the 2026-12-03 knowledge write came through",
    ),
}

#: One line satisfying every leg of the witness check, copied verbatim from the live sibling
#: it sits on now (`incident-history.md`:98), so a synthetic case below differs from the real
#: witness only in the single leg that case deliberately breaks.
_WITNESS_LINE = f"> `{_MENTION}`, the door that +1,468 came through, reads no cap at all."


def _witness_line_in_folder(skill: Path, needle: str) -> tuple[str, str]:
    """The one unedited copy of `needle` in `skill`, as `(which file, the line)`.

    Resolved over every `.md` the skill folder holds — `SKILL.md` and each named spill
    sibling — because the folder is the unit the scanner reads and the unit a nightly
    rotation moves text between. Three things still have to hold, and each is asserted
    rather than assumed, so widening WHERE the sentence may sit did not widen WHAT it has to
    say:

    * exactly one line in the folder carries it. Zero is a reword or a deletion; two is the
      same sentence left in both the body and its sibling by a rotation that appended
      without deleting, and then the check cannot say which copy the scanner was narrowed
      against. Either way the message names the files it searched and, when there are
      copies, the files holding them;
    * the line still names the wrapper as an inline-code span — the backtick signal;
    * the line is still unlabelled: no ` -- ` pathspec, and none of the word the wrapper
      itself prints for somebody else's dirty state. A labelled call site is what clause 4
      keys on, and unlabelled prose is what this witnesses. The two are separate assertions,
      so the failure names which label turned up rather than either-or.

    Returns the file and line so a test can assert WHICH of the folder's files resolved,
    rather than only that something did.
    """
    docs = sorted(skill.glob("*.md"))
    assert docs, (
        f"{skill}: a skill folder holding no `.md` at all cannot witness a scan — that is "
        "the 0-hit shape, not a pass")
    hits = [(f"{skill.name}/{d.name}", ln)
            for d in docs
            for ln in d.read_text(encoding="utf-8").splitlines()
            if needle in ln]
    assert len(hits) == 1, (
        f"{skill.name}: the prose #4883 was filed against is not sitting there unedited any "
        f"more ({len(hits)} lines across the {len(docs)} files of this skill's folder — "
        f"{[d.name for d in docs]} — carry {needle!r}"
        + (f", and they are in {sorted({r for r, _ in hits})}" if hits else "")
        + "). A vault reword does not satisfy this contract — the scanner is the side that "
        "was wrong.")
    rel, line = hits[0]
    assert f"`{_MENTION}`" in line, (
        f"{rel}: the cited line no longer names the wrapper as an inline-code span, so the "
        f"backtick signal is not what is being tested: {line}")
    assert " -- " not in line, (
        f"{rel}: the cited line gained a ` -- ` pathspec, so it is a labelled call site now "
        f"and this module's green no longer describes a narrowed scan: {line}")
    assert "unattributed" not in line.lower(), (
        f"{rel}: the cited line gained the word 'unattributed' — what the wrapper prints for "
        "state its committer did not write — so it is a labelled line now, not the unlabelled "
        f"mention the scan was narrowed against: {line}")
    return rel, line


def _synthetic_skill_folder(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    """Lay one skill folder of several `.md` files and return the folder to resolve in.

    `_synthetic_wrapper_tree` above lays a single `SKILL.md`, which is exactly the shape that
    let a witness check hard-code a filename; this one takes the folder as a mapping of
    filenames, so a test can put a sentence in the body, in the spill sibling, or in both.
    `_run_witness_node_on` below lays one of these and then runs the live witness node's own
    body over it, so what gets graded is that node and not a private copy of its matcher.
    """
    folder = tmp_path / name
    folder.mkdir(parents=True)
    for rel, body in files.items():
        (folder / rel).write_text(body, encoding="utf-8")
    return folder


@pytest.mark.live_vault
def test_the_prose_lines_that_red_the_nightly_rung_are_still_in_the_vault():
    """#4883 clause 1's witness: the narrowing is over text nobody was allowed to edit.

    The fix is in the scanner, so the two sentences that produced the red must still be on
    disk, still unlabelled, still outside any fence and still inline-backticked — otherwise
    this module is green because someone reworded the skill, which the contract rules out,
    and the scanner would have been narrowed against nothing.

    Each sentence is looked for anywhere in its skill's FOLDER, not at one pinned path
    (`_CITED_PROSE`), and that is the whole of this node's change. #5053 is why it was
    needed: the body-size ratchet rotates dated incident prose verbatim out of a `SKILL.md`
    into the sibling its own index line names — vault commit `2bf4b841d` (`nightly:
    knowledge write 2026-12-09`) moved the first sentence to `incident-history.md`:98 that
    way — so a path-pinned witness reads a moved witness as a deleted one and reddens the
    nightly `live_vault` rung on every rotation. That is the same treadmill
    `_invocations`' docstring already refuses for the scan side, and the scan has always
    covered "every `.md` in each skill folder, not `SKILL.md` alone"; the witness was the
    one part of this module that still assumed a skill is a file. The bytes, the inline-code
    span and the unlabelled state are all still required — only WHERE they may sit moved.

    What this node must therefore still refuse: a folder holding no copy (a reword or a
    deletion), a folder holding two, a copy that lost its backticks, or one that grew a label.
    Those are driven on synthetic folders by the four nodes below it, because the live vault
    cannot show them — it has exactly one unedited copy of each sentence, and a witness is
    worth nothing unless the damaged case still fails. Each of those four calls THIS node's
    body (`_run_witness_node_on`), over a folder it built and with the node's two globals
    rebound to it, and carries no `live_vault` mark — so the gate's `tests` rung, which
    deselects that marker, runs the damaged cases even though the against-the-vault half
    cannot run there.
    """
    for slug, needles in _CITED_PROSE.items():
        for needle in needles:
            _witness_line_in_folder(VAULT_SKILLS / slug, needle)


#: This module as an object. The witness node reads `VAULT_SKILLS` and `_CITED_PROSE` out of
#: module globals at CALL time, so rebinding those two names and calling the node runs its real
#: body against a folder the test laid. That is what makes the damaged cases below bite on the
#: node itself; a private copy of the matcher inside a test would leave the node unwitnessed.
_MODULE = sys.modules[__name__]


def _run_witness_node_on(tmp_path: Path, monkeypatch, name: str,
                         files: dict[str, str], needle: str) -> Path:
    """Run the live witness node's own body over one synthetic skill folder.

    `files` is the folder's contents and `needle` the sentence the node is made to look for,
    under the skill slug `name`. Returns the folder, for a caller that also wants to ask the
    helper WHICH file resolved. The node keeps its `live_vault` mark: the gate deselects that
    marker, so these callers, which build their own vault, do not carry it either.
    """
    folder = _synthetic_skill_folder(tmp_path, name, files)
    monkeypatch.setattr(_MODULE, "VAULT_SKILLS", tmp_path)
    monkeypatch.setattr(_MODULE, "_CITED_PROSE", {name: (needle,)})
    test_the_prose_lines_that_red_the_nightly_rung_are_still_in_the_vault()
    return folder


def test_a_witness_verbatim_in_the_spill_sibling_alone_satisfies_the_node(tmp_path, monkeypatch):
    """The 2026-12-09 vault shape, built rather than read: body empty, sibling holding it.

    This is what the live vault looks like now — vault commit `2bf4b841d` folded the sentence
    out of `SKILL.md` into `incident-history.md` word for word — and it is the positive control
    for the widening: driven over this folder the node does not raise, and the copy it resolves
    is the sibling's, byte for byte.
    """
    folder = _run_witness_node_on(
        tmp_path, monkeypatch, "synthetic-rotated-skill",
        {"SKILL.md": "# Synthetic skill\n\nThe body has an index line and no incident.\n",
         "incident-history.md": f"# Incidents\n\n{_WITNESS_LINE}\n"},
        "the door that +1,468 came through, reads")
    rel, line = _witness_line_in_folder(folder, "the door that +1,468 came through, reads")
    assert rel == "synthetic-rotated-skill/incident-history.md", rel
    assert line == _WITNESS_LINE, line


def test_a_skill_folder_holding_no_copy_of_a_witness_needle_still_fails(tmp_path, monkeypatch):
    """The widening kept the 0-hit bite: the node fails on a folder it cannot find it in.

    Without this the widening would be indistinguishable from dropping the assertion — an empty
    `hits` is both the reword and the deletion, and #4883's contract is that either one stays
    red. The folder here is a real reword rather than an empty tree: a sentence with the
    wrapper backticked and the needle's own clause re-cast as "the door the cap came through,
    states", plus a sibling that carries nothing.
    """
    with pytest.raises(AssertionError, match=r"0 lines across the 2 files"):
        _run_witness_node_on(
            tmp_path, monkeypatch, "synthetic-reworded-skill",
            {"SKILL.md": "# Synthetic skill\n\n"
                         f"> `{_MENTION}`, the door the cap came through, states\n",
             "incident-history.md": "# Incidents\n\nNothing here carries the sentence.\n"},
            "the door that +1,468 came through, reads")


def test_two_copies_of_one_witness_needle_fail_naming_the_files_holding_them(tmp_path,
                                                                            monkeypatch):
    """The hit count is taken over the FOLDER, so a duplicated witness is still caught.

    One copy in the body and one in the sibling is the state a rotation leaves if it appends
    without deleting, and a folder-wide search could quietly pass on whichever copy it read
    first. So two is as much a failure as zero — and the message has to name the paths holding
    the copies, or the next reader cannot tell which half to delete.
    """
    with pytest.raises(AssertionError, match=r"2 lines across the 2 files") as exc:
        _run_witness_node_on(
            tmp_path, monkeypatch, "synthetic-duplicated-skill",
            {"SKILL.md": f"# Synthetic skill\n\n{_WITNESS_LINE}\n",
             "incident-history.md": f"# Incidents\n\n{_WITNESS_LINE}\n"},
            "the door that +1,468 came through, reads")
    msg = str(exc.value)
    for holding in ("synthetic-duplicated-skill/SKILL.md",
                    "synthetic-duplicated-skill/incident-history.md"):
        assert holding in msg, f"{holding} is not named in the duplicate message: {msg}"


def test_a_witness_that_lost_its_backticks_or_gained_a_label_still_fails(tmp_path, monkeypatch):
    """The other legs survive the widening, and every damaged copy sits in the SIBLING.

    `incident-history.md` is the file the witness is newly allowed to resolve in, which is the
    point of driving the damaged cases into it: widening WHERE a witness may live must not
    widen WHAT it has to say. Case one spells the path bare, so the inline-code signal is gone;
    case two grew a ` -- ` pathspec and case three the wrapper's own word "unattributed", each
    of which makes the line a labelled call site instead of prose. The last two are separate
    assertions in the helper, so each case reddens on its own leg and dropping either one from
    the helper leaves the other case red.
    """
    for name, line, why in (
        ("synthetic-nobacktick-skill",
         f"> {_MENTION}, the door that +1,468 came through, reads no cap at all.",
         "inline-code span"),
        ("synthetic-pathspec-skill",
         f"> `{_MENTION}`, the door that +1,468 came through, reads no cap at all "
         "-- skills/synthetic-pathspec-skill/",
         "pathspec"),
        ("synthetic-unattributed-skill",
         f"> `{_MENTION}`, the door that +1,468 came through, reads no cap at all "
         f"(unattributed dirty state: backlog/synthetic.md)",
         "'unattributed'"),
    ):
        with pytest.raises(AssertionError, match=why):
            _run_witness_node_on(
                tmp_path, monkeypatch, name,
                {"incident-history.md": f"# Incidents\n\n{line}\n"},
                "the door that +1,468 came through, reads")


@pytest.mark.live_vault
def test_the_pipeline_post_flight_step_declares_the_writes_it_is_committing():
    """Clause 4, read off the live skill: the Post-Flight step names its own writes
    alongside the directory scope, not just the scope.

    The directory form alone is what let the 2026-09-30 01:17Z run commit another
    job's `backlog/1866-*.md` edit and the audit logger's append under
    `autonomy-data-pipeline: 2026-09-29` with nothing said: `-- memory/ knowledge/
    backlog/ autonomy/` asserts authorship of everything inside four segments. The
    run-log note is the one path every run writes, so it is the entry that has to be
    in the literal for the literal to be a declaration rather than a placeholder.
    """
    line = _pipeline_commit_literal()
    assert "LLOYD_JOB_WRITES=" in line, line
    assert "memory/vault-maintenance/" in line, (
        f"the declared list does not name the run-log note, the write every run "
        f"makes, so the declaration covers nothing: {line}")
    assert "LLOYD_JOB=autonomy-data-pipeline" in line, (
        f"a declared list without a job name is inert by design: {line}")


@pytest.mark.live_vault
def test_the_scoped_call_sites_execute_and_leave_the_rest_of_the_tree_alone(tmp_path):
    """Clause 4's mechanism, executed rather than read.

    A pathspec in prose is worth nothing if the line does not parse — a continuation
    slipped in the wrong place turns the job's commit step into a shell error at
    02:00 with the run's output left unstaged, which is the #341 failure this wrapper
    exists to prevent. `autonomy-data-pipeline`'s post-flight invocation is therefore
    taken verbatim out of the live skill and run against a fixture vault.

    The other writer in the fixture is `.obsidian/workspace.json`, which Obsidian
    itself rewrites continuously and no nightly job is a writer of — so it is the
    path whose survival in the tree, uncommitted, is the thing a scoped commit has to
    guarantee.

    Since #1867 the same literal carries a declared list naming only the run-log
    note, so the fixture's `memory/audit/writes.jsonl` is foreign by that rule even
    though it sits in a named segment: the commit still ships it, and now has to say
    so. That is the 01:17Z run reproduced with the skill's own line.
    """
    line = _pipeline_commit_literal()
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main", ".")
    _git(repo, "config", "user.email", "alan@example.com")
    _git(repo, "config", "user.name", "alansrobotlab")
    _write(repo, "seed.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    # The path the literal declares, under the same UTC date the literal expands.
    _write(repo, f"memory/vault-maintenance/{time.strftime('%Y-%m-%d', time.gmtime())}.md",
           "## Run 01:17Z\n")
    _write(repo, "memory/audit/writes.jsonl")
    _write(repo, ".obsidian/workspace.json")

    command = line.replace("~/lloyd/scripts/util/vault-commit.sh", str(WRAPPER))
    proc = subprocess.run(("bash", "-c", command), capture_output=True, text=True,
                          timeout=120, cwd=str(repo), env=_env(repo))
    assert proc.returncode == 0, proc.stderr
    assert sorted(_commit_paths(repo)) == ["memory/audit/writes.jsonl",
                                           f"memory/vault-maintenance/"
                                           f"{time.strftime('%Y-%m-%d', time.gmtime())}.md"], \
        proc.stderr
    assert ".obsidian/workspace.json" in _dirty_paths(repo), _dirty_paths(repo)
    body = _body(repo)
    assert UNATTRIBUTED in body, (
        "the pipeline's own Post-Flight line carried the audit logger's append and "
        f"reported nothing — the 01:17Z run's silent commit: {body}")
    listed = _paths_in(body.split(UNATTRIBUTED, 1)[1])
    assert listed == ["memory/audit/writes.jsonl"], listed


# ---------------------------------------------------------------------------
# Clause 5: the warning in nightly-reflection-signals becomes an instruction.
# ---------------------------------------------------------------------------

@pytest.mark.live_vault
def test_the_signals_skill_tells_the_job_to_copy_the_list_into_its_run_record():
    """Clause 5. `skills/nightly-reflection-signals/SKILL.md` already *described*
    the whole-tree commit as a "prose warning" while its own pre-flight step kept
    doing it, which is how a job report could stay silent about a change its commit
    was showing. The section must now instruct the job to carry the wrapper's exact
    list into the run record it writes.
    """
    text = (VAULT_SKILLS / "nightly-reflection-signals" / "SKILL.md").read_text(
        encoding="utf-8")
    phase = text.split("## Phase 1: Pre-Flight Snapshots", 1)
    assert len(phase) == 2, "the pre-flight section is gone; clause 5 has no target"
    section = phase[1].split("## Phase 2", 1)[0]
    assert UNATTRIBUTED in section, section
    assert "run record" in section, section
    assert "MANDATORY" in section, section
    # The old form described the behaviour passively; the instruction is the fix,
    # so the imperative verb is asserted rather than the topic.
    assert "Copy" in section, section


# ---------------------------------------------------------------------------
# #2184 clauses 3 and 4: the run record's own precedent lines, corrected.
# ---------------------------------------------------------------------------

VAULT = Path.home() / "obsidian"
_VAULT = str(VAULT)
def _section(text: str, when: str) -> str:
    """One `## Run <when> (task #24, data pipeline)` section of the run record."""
    head = f"## Run {when} (task #24, data pipeline)"
    parts = text.split(head, 1)
    assert len(parts) == 2, f"the {when} run section is gone"
    rest = parts[1]
    nxt = rest.find("\n## Run ")
    return rest if nxt < 0 else rest[:nxt]


VAULT_RECORD_2026_10_04 = Path.home() / "obsidian" / "memory" / "vault-maintenance" / \
    "2026-10-04.md"
#: The form three of the four 2026-10-04 run records used: whole commit object
#: (message included) grepped with a bare word list.
FLAWED_FORM = "git show --name-only | grep -iE 'MEMORY|USER|SOUL'"
#: The form #2184 puts in the wrapper: message suppressed, pattern anchored to the
#: curated filenames `app/harness/protected_paths.py` protects.
FIXED_PATTERN = r"'(^|/)lloyd/(MEMORY|USER|SOUL)\.md'"


def _no_word_list_grep(section: str, label: str) -> None:
    """Assert the section cites no message-inclusive word-list grep, however the
    line is wrapped. Comparing on collapsed whitespace is the point: the shape that
    fooled three 2026-10-04 run records is `git show --name-only | grep -iE
    'MEMORY|USER|SOUL'`, and a note may legitimately break it across two lines, which
    is exactly how a one-line substring check misses it and calls the clause green."""
    flat = " ".join(section.split())
    flawed = " ".join(FLAWED_FORM.split())
    assert flawed not in flat, f"{label}: the message-inclusive word-list grep is still cited"
    # and any *unanchored* pattern that is not accompanied by its own measured count
    for line in section.splitlines():
        if "grep -icE" in line and FIXED_PATTERN not in line:
            assert "→" in line, (
                f"{label}: an unanchored pattern is quoted without its measured count, "
                f"so a reader cannot see it is not the deciding form: {line}")


def _figure(measurements: dict[str, int], sha: str, *, pretty: bool | None = None,
            anchored: bool | None = None) -> int:
    """The stated count for the one quoted command that reads `sha`, optionally
    filtered by whether it suppresses the commit message and whether its pattern is
    path-anchored. Looking the line up by its properties rather than rebuilding its
    text is what keeps this node from failing on the note's own formatting."""
    hits = []
    for cmd, stated in measurements.items():
        if sha not in cmd:
            continue
        if pretty is not None and ("--pretty=format:" in cmd) != pretty:
            continue
        if anchored is not None and (FIXED_PATTERN in cmd) != anchored:
            continue
        hits.append((cmd, stated))
    assert len(hits) == 1, f"expected exactly one quoted command for {sha} " \
                           f"(pretty={pretty}, anchored={anchored}), got {hits}"
    return hits[0][1]


def _stated_measurements(section: str) -> list[tuple[str, int]]:
    """Every `git … | grep … → N` line a section quotes, as (command, stated count).

    The run records carry their evidence as copy-pasteable shell with the figure the
    run saw beside it. Reading the figure out of the note and re-running the command
    on the other side is the whole point of #2184: the note's numbers become
    executable, so a quoted count cannot outlive the git state that produced it."""
    out = []
    for line in section.splitlines():
        line = line.strip()
        if "→" not in line or not line.startswith("git -C"):
            continue
        cmd, _, figure = line.rpartition("→")
        out.append((cmd.strip(), int(figure.strip())))
    assert out, "the section quotes no `git … → N` measurement line"
    return out


def _run_measurements(section: str, label: str) -> None:
    """Re-run each stated measurement and fail naming the one that moved."""
    for cmd, stated in _stated_measurements(section):
        proc = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                              timeout=120)
        # `grep -c` exits 1 when it prints 0, which is this check's passing answer.
        assert proc.returncode in (0, 1), f"{label}: {cmd} → rc={proc.returncode}"
        got = int(proc.stdout.strip() or 0)
        assert got == stated, f"{label}: {cmd} → the note says {stated}, git says {got}"


@pytest.mark.live_vault
def test_the_08_56Z_record_states_the_anchored_command_and_not_the_returned_nothing_claim():
    """Clause 3. That section certified `a49a256d` with the flawed grep and described
    it as coming back empty; the same command returns 7 lines on that commit. The
    section now quotes the message-suppressed, path-anchored command, and every figure
    it quotes in that block is re-run here against the real vault repository."""
    text = VAULT_RECORD_2026_10_04.read_text(encoding="utf-8")
    section = _section(text, "08:56Z")
    assert FLAWED_FORM not in section, "the flawed grep is still the cited evidence"
    _no_word_list_grep(section, "08:56Z")
    assert "--pretty=format:" in section and FIXED_PATTERN in section, section
    _run_measurements(section, "08:56Z")
    # The block has to contain the deciding figure (0 on a49a256d) AND the positive
    # control, or the anchored pattern could be inert and the section still green.
    stated = dict(_stated_measurements(section))
    assert _figure(stated, "a49a256d", pretty=True, anchored=True) == 0, \
        "the deciding figure: the anchored, message-supplied check reports 0"
    assert _figure(stated, "a49a256d", pretty=False, anchored=False) == 7, \
        "the flawed form's own count is stated, not hidden"
    assert _figure(stated, "30dae7c6", pretty=True, anchored=True) == 1, \
        "positive control: a commit that really did edit lloyd/MEMORY.md registers 1, " \
        "so the anchored pattern is not simply inert"
    for cmd, _ in _stated_measurements(section):
        assert "a49a256d" in cmd or "30dae7c6" in cmd, \
            f"08:56Z: a quoted figure does not name the commit it measures: {cmd}"



@pytest.mark.live_vault
def test_the_13_15Z_record_states_the_measured_split_of_the_flawed_form():
    """Clause 4. Its first correction reported the flawed form's 3 lines on
    `ca546bac` as prose from the message, and that suppression alone would leave 0.
    Measured: 3 = 1 message line + 2 filenames, message-suppressed-unanchored is 2,
    anchored is 0. The section states that split and the three figures in its block
    are re-run here."""
    text = VAULT_RECORD_2026_10_04.read_text(encoding="utf-8")
    section = _section(text, "13:15Z")
    _no_word_list_grep(section, "13:15Z")
    _run_measurements(section, "13:15Z")
    stated = dict(_stated_measurements(section))
    assert _figure(stated, "ca546bac", pretty=False, anchored=False) == 3
    assert _figure(stated, "ca546bac", pretty=True, anchored=False) == 2, \
        "message suppression alone leaves 2: the anchor is load-bearing"
    assert _figure(stated, "ca546bac", pretty=True, anchored=True) == 0
    for cmd, _ in _stated_measurements(section):
        assert "ca546bac" in cmd, \
            f"13:15Z: a quoted figure does not name the commit it measures, which is " \
            f"how one section's numbers get read as another's: {cmd}"

    # The split's substance is which lines they were, so the section is pinned on the
    # filenames it enumerates (and on the three figures above), not on how it phrases
    # them: a rewording that keeps both names and all three counts is still correct.
    attribution = [f for f in ("memory/audit/writes.jsonl",
                               "memory/vault-maintenance/2026-10-04.md")
                   if f in section]
    assert len(attribution) == 2, \
        f"the 2-filename half of the split has to name them; found {attribution}"
    assert re.search(r"1 message line", section), \
        "the 1-message-line half of the split is no longer attributed to the message"

WITNESS_COPY = REPO_ROOT / "tests" / "data" / "loaded-memory-proof-2026-10-04.md"


def _corrected_proof_text() -> str:
    """The graded text #2184 clauses 3 and 4 are about, in the copy committed to THIS
    repository. The run record itself lives in the vault repository, so a reviewer
    standing in `~/lloyd` cannot read it — and the last review of this item reached
    for a `git show` of a vault file, read the commit *message* instead, and reported
    the live file as still carrying the flawed grep. These bytes exist so that
    judgment can be made on the file it names;
    `test_the_witness_copy_matches_the_vault_record` is what stops it drifting."""
    return WITNESS_COPY.read_text(encoding="utf-8")


def test_the_in_repo_witness_of_the_proof_carries_the_corrected_form_only():
    """Clauses 3 and 4, on bytes a reader of this repository actually holds.

    Every check here is textual on purpose: no vault commit is needed, so this node
    runs in the suite with no live-vault marker, and it fails if either passage ever
    cites the message-inclusive word-list grep (in any line wrapping), quotes an
    unanchored pattern without its measured count, or drops the measured split."""
    text = _corrected_proof_text()
    flat = " ".join(text.split())
    assert " ".join(FLAWED_FORM.split()) not in flat, \
        "the flawed grep is cited again, even in a note describing it"
    assert "--pretty=format:" in text and FIXED_PATTERN in text, text[:200]
    assert "1 message line" in flat and "2 of the" in flat, \
        "the 1-message-line + 2-filename split of the flawed form's 3 lines is gone"
    assert "suppressing the message would leave 0" in flat, \
        "the correction's own miscount has to stay named, or the anchor's role is lost"
    anchored = [ln for ln in text.splitlines() if "→" in ln and FIXED_PATTERN in ln]
    assert len(anchored) == 3, \
        f"want the anchored figures for a49a256d, ca546bac and the 30dae7c6 control: {anchored}"
    for line in text.splitlines():
        if "grep -icE" in line and FIXED_PATTERN not in line:
            assert "→" in line, f"unanchored form quoted without its count: {line}"


@pytest.mark.live_vault
def test_the_witness_copy_matches_the_vault_record():
    """The witness is a copy, so it is only evidence while it agrees with the record.
    Comparing the passages as text (not a hash) means a later edit to the run record
    that leaves the proof intact still fails this node, and says why: the copy is
    stale, and the numbers in `~/lloyd` are no longer the ones in `~/obsidian`."""
    live = VAULT_RECORD_2026_10_04.read_text(encoding="utf-8")
    witness = _corrected_proof_text()
    body = witness.split("-->\n", 1)[1]
    for when in ("08:56Z", "13:15Z"):
        start = body.index(f"### {when} run")
        stop = body.find("\n### ", start + 5)
        passage = body[body.index("\n\n", start) + 2:
                       len(body) if stop < 0 else stop].rstrip()
        section = _section(live, when)
        assert passage in section, (
            f"the {when} witness no longer appears verbatim in the run record; "
            f"re-cut {WITNESS_COPY.relative_to(REPO_ROOT)} from the vault file")


# ---------------------------------------------------------------------------
# #2184 clauses 1 and 2: the wrapper emits the check, and the check decides.
# ---------------------------------------------------------------------------

#: What the emitted line has to be: the commit's file list only (message
#: suppressed), anchored to the curated loaded-memory filenames, and safe to paste.
EMITTED_FLAGS = ("--name-only", "--pretty=format:", r"'(^|/)lloyd/(MEMORY|USER|SOUL)\.md'",
                 "|| true")


def _emitted_check(stderr: str) -> str:
    """The one command line the wrapper emitted on stderr, or a failure naming what
    it saw. Deliberately strict on count: two emitted checks would mean two forms in
    circulation, which is how three run records on 2026-10-04 each picked their own."""
    lines = [ln for ln in stderr.splitlines()
             if ln.startswith("git ") and "grep" in ln]
    assert len(lines) == 1, (
        f"expected exactly one emitted check line at column 0, got {lines}\n"
        f"in stderr:\n{stderr}")
    return lines[0]


#: Hex digits a `git rev-parse` output can hold. `set <= SHA_HEX` is the whole of the
#: "is this a commit and not a ref name" test that matters here: `HEAD`, `main`,
#: `HEAD~1` and `@{0}` all fail it, and no valid abbreviation of any length passes it.
SHA_HEX = set("0123456789abcdef")


def _emitted_commit_arg(cmd: str) -> str:
    """The commit the emitted check addresses — the token after `--pretty=format:`.
    Read positionally rather than by pattern so a check that names no commit at all
    (a dangling `--pretty=format: |`) fails here instead of quietly reading as a
    match on whatever HEAD happens to be."""
    tokens = cmd.split()
    assert "--pretty=format:" in tokens, f"no --pretty=format: in the emitted line: {cmd}"
    arg = tokens[tokens.index("--pretty=format:") + 1]
    assert arg and arg != "|", f"the emitted check names no commit at all: {cmd}"
    return arg


def _check_at(cmd: str, sha: str) -> str:
    """The emitted check line retargeted at `sha`, every other token left exactly as
    printed. Substitution, not a rebuild: a node that re-spelled the command would
    certify its own spelling whatever the wrapper emitted."""
    return cmd.replace(f"--pretty=format: {_emitted_commit_arg(cmd)} ",
                       f"--pretty=format: {sha} ")


def test_the_wrapper_emits_one_copyable_loaded_memory_check_beside_the_unattributed_list(
        vault_repo):
    """Clause 1. #1070 makes an unattributed commit a thing a job has to explain, and
    the run records then proved the obvious follow-on question ("is a curated
    loaded-memory file in it?") with a grep over `git show` output — whose input,
    because the wrapper deliberately writes the same path list into the commit
    message, contains the claim. The wrapper now has to supply the command that
    actually answers it, and supplying it must not disturb the block above it."""
    _write(vault_repo, "memory/audit/writes.jsonl")
    proc = _run_wrapper(vault_repo, "pipeline: snapshot", paths=None, job=JOB,
                        writes="knowledge/somebody-elses.md")
    assert proc.returncode == 0, proc.stderr
    cmd = _emitted_check(proc.stderr)
    for flag in EMITTED_FLAGS:
        assert flag in cmd, f"the emitted check is missing {flag}: {cmd}"
    # Column 0, because an indented line under the header reads as one of its path
    # entries — to `_paths_in` below, and to the run record that copies the block.
    assert cmd.startswith("git "), cmd
    assert f'git -C "{vault_repo}"' in cmd, f"the check must name this repo: {cmd}"
    # Clause 1 of #2488: it names the commit this wrapper created, by sha, and never
    # the moving ref. `HEAD` is what decoupled the quoted command from the figure
    # beside it in the run records — `memory/vault-maintenance/2026-10-09.md` prints
    # the HEAD-addressed line and reports "→ 0 for 7c58a8bd and 0 for 2eaec21a", and a
    # reader re-running that line today gets the answer for whatever HEAD is, not for
    # the two commits named beside it.
    assert " HEAD " not in f" {cmd} ", f"the check is addressed to a moving ref: {cmd}"
    named = _emitted_commit_arg(cmd)
    assert set(named) <= SHA_HEX and 7 <= len(named) <= 40, \
        f"the check names no commit sha, it names {named!r}: {cmd}"
    assert named == _head(vault_repo), (
        f"the check names {named}, not the commit this wrapper created "
        f"({_head(vault_repo)})")
    # The emitted check comes BEFORE the list: #1070 makes the list stderr's tail so
    # a job can copy it verbatim, and the tail is what this file's other nodes pin.
    stderr = proc.stderr
    assert stderr.index(cmd) < stderr.index(UNATTRIBUTED), \
        "the check is printed after the list, so it is the tail a job copies instead"
    # and it does not contaminate the list it sits beside
    listed = _paths_in(stderr[stderr.index(UNATTRIBUTED):])
    assert listed == ["memory/audit/writes.jsonl"], listed
    # The line is copy-pasteable in the literal sense: it runs, under a caller's
    # `set -e`, and prints 0 here — `grep -c` exits 1 on the zero it is asked for.
    run = subprocess.run(["bash", "-c", f"set -e\n{cmd}"], capture_output=True,
                         text=True, cwd=str(vault_repo), timeout=120)
    assert run.returncode == 0, f"pasting the emitted line under `set -e` failed: {run.stderr}"
    assert run.stdout.strip() == "0", run.stdout


# ────────────────────────── the #5098 pre-commit token vs the tail ──────────────────
#
# `vault-commit.sh` now prints `PRE_COMMIT_SHA=<40 hex>` on stderr — the sha the commit
# lands on top of, so the signals skill's loaded-memory shrink loop has something to
# bind that is not the moving ref. This file owns one claim about it: WHERE it sits.
# #1070 makes the `unattributed dirty state:` list stderr's tail precisely because jobs
# copy it verbatim into their run records, and the nodes above pin that tail's contents
# and its position as the last thing there; a token printed after it would be the new
# tail, and every one of those nodes would still pass while the copy step started
# carrying a sha line. The token also carries no `vault-commit.sh:` prefix, so it is not
# one of the report lines those nodes collect — see the comment above the emission.


def test_the_pre_commit_token_precedes_the_unattributed_tail(vault_repo):
    """Clause 4 of #5098: the token is emitted before the list, and the list is still
    the tail — same header, same paths, nothing appended.

    Both halves are needed. Ordering alone would still pass if the token had been
    printed *inside* the list region, where `_paths_in` and a job's copy step both
    reach; and an unchanged tail alone would pass for a token printed after it, which is
    the case that actually steals the tail from the job copying it.
    """
    _write(vault_repo, "memory/mine.md")
    proc = _run_wrapper(vault_repo, "pipeline: the unattributed token")
    assert proc.returncode == 0, proc.stderr
    stderr = proc.stderr

    tokens = [ln for ln in stderr.splitlines() if ln.startswith("PRE_COMMIT_SHA=")]
    assert len(tokens) == 1, f"want one token line, got {tokens}: {stderr}"
    named = tokens[0][len("PRE_COMMIT_SHA="):]
    assert len(named) == 40 and set(named) <= SHA_HEX, tokens[0]
    assert UNATTRIBUTED in stderr, stderr
    assert stderr.index(tokens[0]) < stderr.index(UNATTRIBUTED), (
        "the token is printed after the list, so the token — not the list — is what a "
        "job copying stderr's tail now copies")
    # The token is not part of the list region at all, so it cannot reach a copy step
    # or this file's path extractor.
    tail = stderr[stderr.index(UNATTRIBUTED):]
    assert "PRE_COMMIT_SHA=" not in tail, tail
    assert _paths_in(tail) == ["memory/mine.md"], tail
    # And the tail is still the last report line stderr has.
    reported = [ln for ln in stderr.splitlines() if ln.startswith("vault-commit.sh:")]
    assert UNATTRIBUTED in reported[-1], reported[-1]


def test_the_emitted_check_reads_only_the_commit_file_list_the_grepped_form_cannot(
        vault_repo):
    """Clause 2, on the item's own fixture: a commit whose MESSAGE BODY names
    `lloyd/MEMORY.md` and whose DIFF carries only `memory/audit/writes.jsonl`. The
    emitted check must report 0 there (no loaded-memory path is in the commit), while
    each half of the flawed form reports at least 1 — the message because the body
    names the file, the pattern because `memory/...` contains the word `MEMORY`
    case-insensitively. Asserting the pair is the point: a check that merely never
    matches anything would pass the first half and be useless."""
    _write(vault_repo, "memory/audit/writes.jsonl")
    # The body cites the curated file by its full vault-relative path, the way a real
    # run record does. That matters: `git show` indents the message body by four
    # spaces, so a bare `lloyd/MEMORY.md` in prose matches neither `^lloyd/` nor
    # `/lloyd/` and the fixture would leave the message in the input without ever
    # proving that its being there is the defect.
    proc = _run_wrapper(vault_repo,
                        "pipeline: snapshot — no curated file is in this commit; "
                        "~/obsidian/lloyd/MEMORY.md, lloyd/USER.md and lloyd/SOUL.md "
                        "are untouched by this run",
                        paths=None, job=JOB, writes="knowledge/somebody-elses.md")
    assert proc.returncode == 0, proc.stderr
    # The commit the emitted line names is read FROM the line, not assumed (#2488).
    # This node used to do `_emitted_check(...).replace("HEAD", sha)` with
    # `sha = "HEAD"` — a substitution that proved nothing, because the line already
    # said `HEAD` and HEAD is a moving ref, which is the whole defect.
    cmd = _emitted_check(proc.stderr)
    sha = _emitted_commit_arg(cmd)
    assert set(sha) <= SHA_HEX and sha == _head(vault_repo), \
        f"the check names {sha!r}, not the commit this wrapper created"
    repo = str(vault_repo)

    def count(*, pretty: bool, anchored: bool) -> int:
        pattern = EMITTED_FLAGS[2] if anchored else "'MEMORY|USER|SOUL'"
        line = (f"git -C '{repo}' show --name-only"
                + (" --pretty=format:" if pretty else "")
                + f" {sha} | grep -icE {pattern}")
        out = subprocess.run(["bash", "-c", line], capture_output=True, text=True,
                             timeout=120)
        assert out.returncode in (0, 1), out.stderr
        return int(out.stdout.strip() or 0)

    # the fixture is the fixture only if the body really names the file and the diff
    # really carries only the audit log
    assert "lloyd/MEMORY.md" in _body(vault_repo), "the message must name the file"
    assert _commit_paths(vault_repo, sha) == ["memory/audit/writes.jsonl"], \
        _commit_paths(vault_repo, sha)
    emitted = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                             timeout=120)
    assert emitted.returncode in (0, 1), emitted.stderr
    assert emitted.stdout.strip() == "0", (
        f"the emitted check reports a loaded-memory path in a commit that has none: "
        f"{emitted.stdout!r}")
    # each flawed half on its own still fires on this commit
    assert count(pretty=False, anchored=False) >= 1, (
        "the message-inclusive form was expected to fire on a body naming "
        "lloyd/MEMORY.md; if it does not, the fixture stopped exercising the defect")
    assert count(pretty=True, anchored=False) >= 1, (
        "the message-suppressed unanchored form was expected to fire on the "
        "memory/audit/writes.jsonl filename; if it does not, the fixture is inert")
    # Suppressing the message is load-bearing even with the anchor in place: the body
    # cites `~/obsidian/lloyd/MEMORY.md`, and `/lloyd/MEMORY.md` satisfies the anchor.
    assert count(pretty=False, anchored=True) >= 1, (
        "the anchor alone was expected to be defeated by a body that cites the path "
        "with any leading directory; it is not, so message suppression is decorative")
    # ...and the emitted line agrees with the anchored form it spells
    assert int(emitted.stdout.strip() or 0) == count(pretty=True, anchored=True)


def test_the_pattern_is_keyed_to_the_curated_set_and_not_to_the_bare_filenames(
        vault_repo):
    """The other half of the emitted pattern's job. `app/harness/protected_paths.py`
    guards `~/obsidian/lloyd/{SOUL,USER,MEMORY}.md` specifically, and a note named
    `MEMORY.md` anywhere else in the vault is ordinary content the pipeline is
    expected to commit. An anchored-but-unqualified pattern would report those as the
    incident, which is the failure mode that gets a guard switched off: this fixture
    commit carries one such file, and the check the wrapper emits has to walk past it."""
    # The real shape: a sweep commit that carries the file without the job having
    # declared it, which is what makes the wrapper print the list and, with it, the
    # check (clause 1 emits the check beside the list — with nothing unattributed
    # there is nothing to explain and nothing is emitted).
    _write(vault_repo, "memory/MEMORY.md", "a daily-note file that happens to be named MEMORY.md\n")
    proc = _run_wrapper(vault_repo, "pipeline: snapshot of a note",
                        paths=["memory/MEMORY.md"], job=JOB,
                        writes="knowledge/somebody-elses.md")
    assert proc.returncode == 0, proc.stderr
    cmd = _emitted_check(proc.stderr)
    assert _commit_paths(vault_repo) == ["memory/MEMORY.md"], _commit_paths(vault_repo)
    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=120)
    assert out.returncode in (0, 1), out.stderr
    assert out.stdout.strip() == "0", (
        f"a note called memory/MEMORY.md is not a curated loaded-memory file, and the "
        f"emitted check reported otherwise: {out.stdout!r}")
    # Positive control that the emitted pattern is not simply inert: the curated file
    # itself, in the same repository, does register. Re-keyed by #2488 — this used to
    # re-run `cmd` unchanged and rely on its naming HEAD, so it proved the pattern
    # fired only by asking the moving ref. Same substitution the emitted line invites:
    # one command form, addressed at the commit that really carries the file.
    _write(vault_repo, "lloyd/MEMORY.md", "the curated loaded-memory file\n")
    _git(vault_repo, "add", "lloyd/MEMORY.md")
    _git(vault_repo, "commit", "-qm", "a writer that edits the curated file")
    assert _emitted_commit_arg(cmd) != _head(vault_repo), (
        "the wrapper's commit is no longer the one under test, so this control would "
        "be reading a commit it was not printed for")
    out = subprocess.run(["bash", "-c", _check_at(cmd, _head(vault_repo))],
                         capture_output=True, text=True, timeout=120)
    assert out.stdout.strip() == "1", (
        f"the emitted check missed a commit that really does carry lloyd/MEMORY.md: "
        f"{out.stdout!r}")
    # ...and the pinned form still says 0 about the commit it was printed for, which is
    # the property the HEAD-addressed line could not have.
    still = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           timeout=120)
    assert still.stdout.strip() == "0", (
        f"the check stopped reporting the commit it was printed for: {still.stdout!r}")


# ---------------------------------------------------------------------------
# #2488: the emitted check names the commit it was printed for, by sha.
#
# Why the ref matters rather than being decoration: #1070 makes a job copy stderr
# into its run record, so the command and the figure beside it are published
# together — and `memory/vault-maintenance/2026-10-09.md:67-69` (likewise :182-184 and
# :276-278) publishes the HEAD-addressed command with "→ 0 for 7c58a8bd and 0 for
# 2eaec21a" beside it. Re-running the quoted line reports whatever HEAD is at the time,
# so the published figure cannot be checked, and `2026-10-08.md:367` shows a job that
# wanted the check to mean anything hand-minting its own `--pretty=format: <sha>` form
# of the wrapper's printf. The same record class is what #2184 owed ruling #4 exists to
# keep single-sourced.
# ---------------------------------------------------------------------------

def test_the_pinned_check_keeps_reporting_the_commit_it_was_printed_for_after_a_later_one(
        vault_repo):
    """Clause 3, and the node the HEAD-addressed line cannot pass by any wording.

    The wrapper commits a state carrying no curated loaded-memory path; the emitted
    line is run and reads 0. Then a SECOND commit in the same repository adds
    `lloyd/MEMORY.md`, and the very same emitted line is run again, unchanged. A check
    addressed to `HEAD` reads that second commit and reports 1, which is the defect:
    the figure the job copied into its run record said 0, and the command beside it no
    longer reproduces it. The sha-addressed line reports 0 again, forever.
    """
    _write(vault_repo, "memory/audit/writes.jsonl")
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: pre-flight 2026-10-09",
                        paths=None, job=JOB, writes="knowledge/somebody-elses.md")
    assert proc.returncode == 0, proc.stderr
    cmd = _emitted_check(proc.stderr)
    printed_for = _emitted_commit_arg(cmd)
    assert printed_for == _head(vault_repo) and printed_for != "HEAD", cmd
    first = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           timeout=120)
    assert first.stdout.strip() == "0", first.stdout

    _write(vault_repo, "lloyd/MEMORY.md", "the curated loaded-memory file\n")
    _git(vault_repo, "add", "lloyd/MEMORY.md")
    _git(vault_repo, "commit", "-qm", "a later writer edits the curated file")
    assert _head(vault_repo) != printed_for, "the second commit did not move HEAD"

    again = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           timeout=120)
    assert again.stdout.strip() == "0", (
        f"the check the job copied now reads a different commit than the one it names: "
        f"printed for {printed_for}, printed after HEAD moved -> {again.stdout!r}")
    # The check is not inert, and the substitution that proves it is the same one any
    # reader can do to the emitted line: addressed at the commit that really carries
    # the curated file, the identical command reports 1.
    later = subprocess.run(["bash", "-c", _check_at(cmd, _head(vault_repo))],
                           capture_output=True, text=True, timeout=120)
    assert later.stdout.strip() == "1", (
        f"the form is inert, so the 0 above proves nothing: {later.stdout!r}")


def test_no_loaded_memory_check_is_emitted_when_the_commit_does_not_happen(vault_repo):
    """Clause 4: the wrapper must not name a commit it did not create.

    `git commit` is the last thing the script used to do, so a check emitted before it
    named the PREVIOUS commit while announcing "run this once the commit is HEAD". A
    refused commit (`--no-verify` is deliberately not passed, so a hook can refuse it)
    now emits no command line at all — the block moved after the commit, and `set -e`
    stops the script there. The unattributed list moves with it: both describe a commit
    that does not exist, and the commit's own body is what #1070 makes them echo.
    """
    hook = vault_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'refused by this test' >&2\nexit 1\n",
                    encoding="utf-8")
    hook.chmod(0o755)
    _write(vault_repo, "memory/audit/writes.jsonl")
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "pipeline: snapshot", paths=None, job=JOB,
                        writes="knowledge/somebody-elses.md")
    assert proc.returncode != 0, (
        f"the wrapper reported success for a refused commit: {proc.stdout}\n{proc.stderr}")
    assert _head(vault_repo) == before, "HEAD moved on a commit the hook refused"
    check_lines = [ln for ln in proc.stderr.splitlines()
                   if ln.startswith("git ") and "grep" in ln]
    assert check_lines == [], (
        f"a commit was never created, yet the wrapper emitted: {check_lines}")
    assert "loaded-memory post-flight check" not in proc.stderr, proc.stderr
    assert UNATTRIBUTED not in proc.stderr, (
        "the unattributed list describes a commit that does not exist; it goes with "
        "the check, after it")


def test_no_skill_or_markdown_file_holds_a_copy_of_the_emitted_check():
    """Clause 5: #2184 owed ruling #4 keeps the skill prose-only, and the reason a
    copy is worse than a paraphrase is that a copy goes stale in exactly the way this
    item's premise is about — the four records that quote the HEAD form publish a
    command that no longer answers for the figures beside it.

    Checked over the live vault's skills, because that is where a fourth hand-maintained
    copy would land (`skills/autonomy-data-pipeline/SKILL.md` is the one #2184 ruled on)
    and the wrapper is the only place its own text lives.
    """
    shipped = "show --name-only --pretty=format:"
    hits = [p for p in VAULT_SKILLS.glob("*/SKILL.md")
            if shipped in p.read_text(encoding="utf-8", errors="replace")]
    assert hits == [], f"skill(s) copied the emitted command: {hits}"
    in_repo = sorted(str(p.relative_to(REPO_ROOT)) for p in REPO_ROOT.rglob("*.md")
                     if ".git" not in p.parts and "agent-services" not in p.parts
                     and shipped in p.read_text(encoding="utf-8", errors="replace"))
    assert in_repo == [str(WITNESS_COPY.relative_to(REPO_ROOT))], (
        f"only #2184's in-repo witness may carry the form; found {in_repo}")


# ---------------------------------------------------------------------------
# #5202: a vault land in flight owns its paths — the whole-tree sweep leaves them
# dirty for it instead of committing them under the snapshot's subject.
#
# `nightly-skills-management` opens by running this wrapper with a message and no
# pathspec, which makes `CHANGED` every dirty path in the vault. Vault `6a167ad2d`
# (2026-12-14 11:07:16Z, "skills-mgmt: pre-run snapshot (unattributed dirty state)")
# took exactly that: the two paths named by the marker for item 5199, whose land
# started 17 minutes earlier with its pid still running. The land's own commit step
# then had nothing left to commit, so it ledgered `ok: false` reading "nothing to
# commit on those paths" and the round's prose reached main under a snapshot subject
# — `git blame` names `nightly-skills-management` as its writer. Measured that night
# over the ledger: 35 `vault_land ok:false` rows containing that sentence since
# 2026-11-30, and 39 of the 58 path entries in their `held_by` maps name a
# `(unattributed dirty state)` commit, from all three snapshot producers.
#
# The boundary is bash + the git index + one python rung reading a state dir another
# process owns, so each test writes a real marker file and runs the real wrapper the
# way the job does, then reads the commit back with `git show`. Asserting the
# wrapper's text would not fail if `git add` stopped consulting the marker.
# ---------------------------------------------------------------------------

#: The stderr literal naming a path the sweep left dirty, asserted as a constant for
#: the same reason `UNATTRIBUTED` is: a job's run record and a reader's grep both key
#: on it. One line per path, with the owning item or session named on it.
LEFT_DIRTY = "vault-commit.sh: LEFT DIRTY"

#: #5267: the literal naming a path the SCOPED door left out of its own `git add`. A
#: constant for the same reason, and the 2026-12-23 recheck of #5230/#5231 counts it —
#: which is why it must not be, or contain, any of `LEFT DIRTY`,
#: `STAGED BY A LIVE LAND — committing NOTHING` or `PATHSPEC COMMIT REFUSED`: the three
#: existing counts are only separable if a scoped drop moves none of them.
SCOPED_SKIP = "vault-commit.sh: SCOPED SKIP"


def _land_marker(repo: Path, paths: list[str], *, item_id: int | None = None,
                 session_id: str = "", pid: int | None = None,
                 started_at: float | None = None) -> Path:
    """Write an in-flight-land marker into the fixture's automod state dir.

    The record and the filename are `scripts.automod.state.write_vault_land_marker`'s
    own shape — `pid`, `started_at`, `item_id`, `session_id`, `paths`, at
    `vault_lands/item-<id>.json` or `vault_lands/session-<sid>.json` — because what is
    under test is a shell door reading files a different component writes. A fixture
    with its own spelling would keep passing if the rung stopped reading the real ones.

    `pid=None` is this test process: alive, and started before the marker's stamp, so
    state's own liveness rule calls the marker live. Pass `pid` or `started_at` to
    stage one of the two dead arms.
    """
    state = _state_dir(repo)
    (state / "vault_lands").mkdir(parents=True, exist_ok=True)
    key = f"item-{item_id}" if item_id is not None else f"session-{session_id}"
    rec = {"pid": os.getpid() if pid is None else pid,
           "started_at": time.time() if started_at is None else started_at,
           "started_iso": "2026-12-14T10:50:37Z",
           "item_id": item_id, "session_id": session_id, "paths": list(paths)}
    path = state / "vault_lands" / f"{key}.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _dead_pid() -> int:
    """A pid that no longer exists: a child spawned, run to exit, and reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=60)
    return proc.pid


def test_a_live_land_marker_holds_its_path_out_of_the_whole_tree_sweep(vault_repo):
    """Clause 1: the held path is out of the commit and still dirty after it, while
    an unrelated dirty path in the same tree is committed as it always was.

    This is the 11:07:16Z shape on 2026-12-14: a land mid-flight, a snapshot with no
    pathspec, two dirty paths of which one belongs to the land.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/unrelated.md"], _body(vault_repo)
    after = _dirty_paths(vault_repo)
    assert "skills/in-flight/SKILL.md" in after, after
    assert "memory/unrelated.md" not in after, after
    # Clause 4's report, on the run that DOES commit: one line per path left out,
    # naming whose land it is being left for.
    assert f"{LEFT_DIRTY} skills/in-flight/SKILL.md" in proc.stderr, proc.stderr
    assert "item 5199" in proc.stderr, proc.stderr


def test_a_marker_whose_pid_is_gone_does_not_hold_its_path(vault_repo):
    """Clause 2, first dead arm: the marker's process has exited.

    The stale marker is the COMMON case, not the edge: `~/.local/state/lloyd-automod/
    vault_lands/` held 5 markers when #5202 was triaged and every one of them was
    dead, the oldest ~15 days old, because a land whose process died leaves its marker
    behind "for the next writer to overwrite". A skip keyed on file EXISTENCE would
    freeze the nightly snapshot on those paths forever.
    """
    _write(vault_repo, "memory/stale-land.md")
    _land_marker(vault_repo, ["memory/stale-land.md"], item_id=47,
                 pid=_dead_pid())
    proc = _run_wrapper(vault_repo,
                        "autonomy-data-pipeline: pre-flight 2026-12-14")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/stale-land.md"], _body(vault_repo)
    assert LEFT_DIRTY not in proc.stderr, proc.stderr


def test_a_marker_whose_pid_started_after_its_own_stamp_is_dead(vault_repo):
    """Clause 2, second dead arm: a RECYCLED pid.

    The marker names a live process, but one that began an hour after the marker was
    written — the pid counter came round. `kill -0` alone says "live", and the live
    marker in that case holds whatever path it names (`lloyd/MEMORY.md` is one the
    stale set names) out of every later commit. state's liveness rule compares the
    process's start against the stamp, and the skip reads that rule, so the snapshot
    commits.
    """
    _write(vault_repo, "knowledge/recycled-pid.md")
    _land_marker(vault_repo, ["knowledge/recycled-pid.md"], item_id=7777,
                 started_at=time.time() - 3600.0)
    proc = _run_wrapper(vault_repo, "nightly-reflection: pre-flight 2026-12-14")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["knowledge/recycled-pid.md"], _body(vault_repo)
    assert LEFT_DIRTY not in proc.stderr, proc.stderr


def test_a_sweep_whose_only_dirt_is_held_commits_nothing_without_a_clean_tree_claim(
        vault_repo):
    """Clause 4: exit 0, no commit, the held path still dirty — and no sentence
    claiming the tree was clean.

    "nothing to commit (clean tree on main)" is the literal the wrapper prints for a
    genuinely clean vault, and a job's run record quotes it as the reason nothing
    happened. Here the tree was NOT clean: the dirt is sitting there, deliberately
    unstaged, waiting for the land that owns it. A job told the tree was clean would
    stop looking.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) == before, "a commit was created for held paths"
    assert "skills/in-flight/SKILL.md" in _dirty_paths(vault_repo)
    assert "nothing to commit (clean tree on main)" not in proc.stderr, proc.stderr


def test_the_left_dirty_line_names_the_session_of_an_item_less_land(vault_repo):
    """Clause 4's other half: an item-less land is keyed by session, and the report
    has to name whichever owner the marker carries.

    `vault_lands/session-<sid>.json` is the shape `automod_vault_land` writes when it
    is called with no item, which is most prose lands. `item None` on that line would
    send a reader looking for an item that does not exist.
    """
    _write(vault_repo, "memory/held-by-session.md")
    _write(vault_repo, "knowledge/not-held.md")
    _land_marker(vault_repo, ["memory/held-by-session.md"],
                 session_id="20261214_020627_autonomy_9e20")
    proc = _run_wrapper(vault_repo, "skills-mgmt: pre-run snapshot")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["knowledge/not-held.md"], _body(vault_repo)
    line = [ln for ln in proc.stderr.splitlines()
            if ln.startswith(f"{LEFT_DIRTY} memory/held-by-session.md")]
    assert len(line) == 1, proc.stderr
    assert "session 20261214_020627_autonomy_9e20" in line[0], line[0]
    assert "item None" not in line[0], line[0]


def test_a_path_scoped_commit_leaves_out_a_path_a_live_land_names(vault_repo):
    """#5267 clause 1: the scoped door skips, and this is the node that pinned the leak.

    Until #5267 this test asserted the opposite — `_commit_paths(...) == ["memory/
    held-and-named.md"]` over a live marker — on the ruling that a caller naming a path
    made an explicit claim and dropping it silently would leave its own write stranded.
    That ruling reversed: the caller's claim is to its OWN writes, and the six producer
    call sites name whole directories (`-- memory/ knowledge/ backlog/ autonomy/`, vault
    `skills/autonomy-data-pipeline/post-flight.md:19`), so the claim a pathspec states is
    a scope, not a promise about anybody else's file. The door that honoured it took item
    #5263's content: vault `a9b4abeff` carries `autonomy/116-constraint-conflict-visibility-arms.md`
    under `autonomy-data-pipeline: 2026-12-17`, and that land's ledger is a blocking
    `vault_review kind: unsound` row with no `vault_land` row at all.

    Skipping is also the milder of the two available fixes, which is why the item asked
    for the SKIP and not #5230's REFUSAL: the caller's other dirty path still commits, so
    a land open for minutes cannot strand a nightly producer, and no index entry is
    touched, so #5230's no-`git reset` ruling stands. `git status` says the held path is
    still dirty, which is the whole point — it is the land's to stage.
    """
    _write(vault_repo, "memory/held-and-named.md")
    _write(vault_repo, "knowledge/other.md")
    _land_marker(vault_repo, ["memory/held-and-named.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "job: my own writes",
                        paths=["memory/", "knowledge/"])
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) != before, (
        "dropping the held path dropped the caller's own commit with it: "
        f"{proc.stderr}")
    assert _commit_paths(vault_repo) == ["knowledge/other.md"], _body(vault_repo)
    assert "memory/held-and-named.md" in _dirty_paths(vault_repo), (
        "the held path was staged anyway, so the land's own commit step finds a clean "
        f"tree and self-refuses: {_dirty_paths(vault_repo)}")
    # Clause 1's report half: the dropped path is named, with its owner, so a reader of
    # the run record can tell a skip from a loss.
    assert f"{SCOPED_SKIP} memory/held-and-named.md" in proc.stderr, proc.stderr
    assert "item 5199" in proc.stderr, proc.stderr


#: The python rung the wrapper spawns. Its own door is tested below because the
#: wrapper is not its only caller: a person running the sweep by hand, or a job that
#: grows one, reaches the same two files.
RUNG = REPO_ROOT / "scripts" / "util" / "vault_land_holdings.py"


def _run_rung(repo: Path, candidates: list[str] | None, *, vault_flag: bool = True,
              job_label: str = "", index: bool = False,
              scoped: bool = False) -> subprocess.CompletedProcess:
    """Spawn the rung the way the wrapper does: paths on stdin, answer on stdout.

    `vault_flag=False` leaves out `--vault`, which is the hand-run case and the only
    way to exercise the resolver default. `index=True` adds `--index`, the #5230 arm that
    counts a candidate only if the index holds it. `scoped=True` adds `--scoped`, the
    #5267 arm that changes only the report line's token. The two are mutually exclusive,
    and the node that passes them together asserts the refusal rather than coming through
    here, which asserts a clean answer. `candidates=None` leaves out the stdin
    seam entirely — the wrapper's own shape, where `--index` is asked about the whole
    index and nothing is piped in. `job_label` only decorates the failure text.
    """
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "LLOYD_PYTHON": sys.executable,
           "LLOYD_AUTOMOD_STATE": str(_state_dir(repo)),
           "LLOYD_VAULT_ROOT": str(repo)}
    argv = [sys.executable, str(RUNG)]
    if vault_flag:
        argv += ["--vault", str(repo)]
    stdin = ""
    if candidates is not None:
        argv.append("--paths-stdin")
        stdin = "\n".join(candidates) + "\n"
    if index:
        argv.append("--index")
    if scoped:
        argv.append("--scoped")
    proc = subprocess.run(argv, input=stdin,
                          capture_output=True, text=True, timeout=120, env=env)
    assert proc.returncode == 0, f"{job_label}: rung exit {proc.returncode}: {proc.stderr}"
    return proc


def test_the_rung_door_answers_on_stdout_and_names_the_owner_on_stderr(vault_repo):
    """The rung's own contract, across the process boundary the wrapper crosses.

    stdout is the machine-readable half — one held path per line, which is what the
    wrapper pulls out of its `CHANGED` array — and stderr is the human half. A
    candidate no live marker names must not appear on stdout, or the wrapper would
    drop a path it was entitled to commit.

    The second arm leaves `--vault` out and writes the marker's entry ABSOLUTE
    (`<vault>/memory/abs.md`), which is what a hand-called land caller records. The
    rung takes its vault root from `app.data_root.vault_root`, honouring both override
    names, so the absolute entry still has to resolve to the relative candidate: an
    entry the strip misses holds NOTHING (the sweep sweeps), which is the safe
    direction, but it also means the resolver was never consulted, and that is the
    half of the door a `--vault`-always-passes-wrapper cannot see.
    """
    _write(vault_repo, "memory/held-by-cli.md")
    _land_marker(vault_repo, ["memory/held-by-cli.md"], item_id=5199)
    proc = _run_rung(vault_repo, ["memory/held-by-cli.md", "memory/free.md"],
                     job_label="relative entry")
    assert proc.stdout.split() == ["memory/held-by-cli.md"], proc.stdout
    assert f"{LEFT_DIRTY} memory/held-by-cli.md" in proc.stderr, proc.stderr
    assert "item 5199" in proc.stderr, proc.stderr
    assert "memory/free.md" not in proc.stdout, proc.stdout

    _land_marker(vault_repo, [f"{vault_repo.resolve()}/memory/abs.md"], item_id=5200)
    bare = _run_rung(vault_repo, ["memory/abs.md"], vault_flag=False,
                     job_label="absolute entry, no --vault")
    assert bare.stdout.split() == ["memory/abs.md"], (
        f"the vault resolver default did not strip an absolute marker entry: "
        f"stdout={bare.stdout!r} stderr={bare.stderr!r}")
    assert "item 5200" in bare.stderr, bare.stderr


def test_a_broken_land_rung_fails_open_and_says_so_instead_of_stranding_the_commit(
        vault_repo, tmp_path):
    """The `set +e` arm: a rung that cannot answer must not stop the sweep.

    The wrapper runs under `set -e`, so a rung exiting non-zero would kill the whole
    commit right where every job's uncommitted state is meant to be saved — the shape
    #2245 is about. The rung call is therefore wrapped in `set +e` / `set -e` and a
    non-zero answer degrades to the pre-#5202 behaviour: stage everything, say loudly
    that the check did not run, exit 0.

    The rung is broken here by an interpreter shim that dies ONLY on it, because
    `LLOYD_PYTHON` names one interpreter for every rung the wrapper spawns — identity,
    witness, and this one alike. A shim that died for all of them would be testing a
    wrapper that cannot commit at all, which is a different claim.
    """
    shim = tmp_path / "python-shim.sh"
    shim.write_text("#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *vault_land_holdings.py*) exit 7 ;;\n"
                    "esac\n"
                    f"exec {sys.executable} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    _write(vault_repo, "memory/held-and-swept.md")
    _write(vault_repo, "knowledge/other.md")
    _land_marker(vault_repo, ["memory/held-and-swept.md"], item_id=5199)
    env = _env(vault_repo)
    env["LLOYD_PYTHON"] = str(shim)
    proc = subprocess.run(["bash", str(WRAPPER),
                           "skills-mgmt: pre-run snapshot (unattributed dirty state)"],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(vault_repo), env=env)
    assert proc.returncode == 0, proc.stderr
    assert "CHECK FAILED" in proc.stderr, proc.stderr
    assert _commit_paths(vault_repo) == ["knowledge/other.md",
                                         "memory/held-and-swept.md"], _body(vault_repo)
    assert LEFT_DIRTY not in proc.stderr, (
        f"a rung that never answered must not report holdings: {proc.stderr}")


# ---------------------------------------------------------------------------
# #5230: #5202's door reads `git status`, which is the WORKTREE. A land path that
# another process had ALREADY staged is in the index, and the wrapper's commit takes
# the index — so the snapshot committed it anyway, left `git status` empty, and told
# the land in the same breath that its path had been "left dirty". Reproduced at this
# round's base with the triage fixture: exit 0, one commit carrying the land's staged
# path plus an unrelated dirty path, and an empty status afterwards — which is the
# land's own commit step arriving to find nothing to commit (the #4734 shape). The
# five nodes below run that fixture against the wrapper: a live marker, the path
# staged before the run, unrelated dirt in the same tree.
# ---------------------------------------------------------------------------

#: The token a refusal is counted by. Asserted as a literal, like `UNATTRIBUTED` and
#: `LEFT_DIRTY`, because the owed-check greps run records for exactly this string to
#: tell a sub-second staging collision from a stall that is freezing snapshots.
STAGED_BY_A_LIVE_LAND = "STAGED BY A LIVE LAND"

#: #5202's sentence, and the reason it cannot be reused here: its middle clause claims
#: the path is NOT staged. For the path this arm refuses, that clause is false.
NOT_STAGED_CLAIM = "not staged, so it stays dirty for that land"


def _stage(repo: Path, *paths: str) -> None:
    """Put paths in the INDEX, which is what the wrapper's commit actually reads.

    `git add`, never `git update-index --assume-unchanged` or a hand-built index: the
    defect is about a real staging race between two processes, and only the real
    command makes the entry the kind `git diff --cached` names and `git commit` takes.
    """
    _git(repo, "add", "--", *paths)


def _staged(repo: Path) -> list[str]:
    """Paths the INDEX holds, which is what `git commit` with no pathspec would take.

    Separate from `_dirty_paths` on purpose: that one answers "what is uncommitted",
    which is true of a path whether it is staged or only worktree-dirty. The claim
    under test here is specifically about the index, because the index is what the
    snapshot commit reads.
    """
    return _git(repo, "diff", "--cached", "--name-only").stdout.split()


def test_a_staged_path_of_a_live_land_refuses_the_whole_snapshot_commit(vault_repo):
    """Clause 1: the commit is refused outright — no commit at all, the land's path
    still staged, and the rest of the tree left dirty rather than half-committed.

    Refusing the whole thing is the ruling, not a shortcut: unstaging the land's entry
    (`git reset`/`restore --staged`) would hand the land a commit of its own paths
    minus one, and committing only the paths that are not the land's is the same
    unattributed-authorship claim #1070 exists to stop.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) == before, (
        f"a live land's staged path was committed after all: HEAD moved "
        f"{before[:8]} -> {_head(vault_repo)[:8]}")
    assert "skills/in-flight/SKILL.md" in _staged(vault_repo), (
        "the land's path is no longer staged — this wrapper reached into another "
        "writer's index, the one thing the ruling forbids")
    # Both paths are still uncommitted, and the land's is still STAGED (asserted
    # above): nothing was swallowed and nothing was taken back. Sorted, because this
    # claim is about WHICH paths survive, not about the order `git status` prints them
    # in. At the round's base this list was empty — an empty status is the signal that
    # the snapshot ate the land's write.
    assert sorted(_dirty_paths(vault_repo)) == ["memory/unrelated.md",
                                                "skills/in-flight/SKILL.md"], (
        f"the tree should still show both paths as uncommitted: "
        f"{_dirty_paths(vault_repo)}")


def test_the_refusal_names_the_owner_and_the_token_and_never_the_sweep_s_lie(vault_repo):
    """Clause 2: one owner line per staged land-owned path, exactly ONE line carrying the
    token, and NOT #5202's sentence -- whose "not staged" clause is the exact opposite of
    the state this arm is refusing because of.

    The token count is the load-bearing assertion for the owed-check: it counts refusal
    EVENTS by counting the token, so the token appears exactly once per refusal run
    however many paths the refusal covers. A land holding two paths is one collision, not
    two, and a rate computed over path lines would overstate the very quantity the ruling
    is about -- whether this is the expected sub-second staging race or something stalling
    snapshots every night. The token therefore rides the wrapper's run line; the rung's
    per-path lines carry the path and the owner, which is what the owed-check needs in
    order to join this run to the land's own `vault_land ok:false` row (that row names a
    PATH, not a count).
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/second-held.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md", "memory/second-held.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md", "memory/second-held.md"],
                 item_id=5199)
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    token_lines = [ln for ln in proc.stderr.splitlines() if STAGED_BY_A_LIVE_LAND in ln]
    assert len(token_lines) == 1, (
        f"the token belongs on exactly one line per refusal, got {len(token_lines)}: "
        f"{proc.stderr}")
    owner_lines = [ln for ln in proc.stderr.splitlines()
                   if "5199" in ln and ln.startswith("vault-commit.sh:")]
    assert len(owner_lines) == 2, (
        f"one owner line per staged land-owned path, so the owed-check can name which "
        f"paths the land lost: {proc.stderr}")
    for path in ("skills/in-flight/SKILL.md", "memory/second-held.md"):
        assert any(path in ln for ln in owner_lines), (
            f"no stderr line names {path}, so this refusal cannot be matched to the "
            f"land's own failed row: {proc.stderr}")
    assert LEFT_DIRTY not in proc.stderr, (
        "#5202's sentence asserts 'not staged, so it stays dirty for that land', which "
        f"is false of a path the index holds: {proc.stderr}")


def test_an_item_less_land_s_refusal_names_the_session_instead(vault_repo):
    """Clause 2's other half: a land started for an ongoing session has no item id, and
    the line has to name the thing that does — the same fallback #5202's door uses,
    reached through the rung's single owner-label rule rather than a second one here.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], session_id="sess-77")
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert STAGED_BY_A_LIVE_LAND in proc.stderr, proc.stderr
    assert any("skills/in-flight/SKILL.md" in ln and "sess-77" in ln
               for ln in proc.stderr.splitlines()), proc.stderr


def test_the_refusal_exits_zero_and_claims_neither_a_clean_tree_nor_a_sha(vault_repo):
    """Clause 3: exit 0, because a sub-second staging collision must not kill a whole
    nightly job — and therefore the refusal must not borrow any of the three
    nothing-happened spellings a later reader would take for "the tree was clean".

    The sha assertion is written as "no 40-hex token anywhere", not "not `before`",
    because the latter held at this round's base: the base run moves HEAD, so the sha it
    prints is a NEW one and comparing against the standing sha finds nothing. Measured on
    the A/B fixture, the base run prints `PRE_COMMIT_SHA=<40 hex>` and then names the
    commit it just created by sha in the loaded-memory post-flight line, so this form
    fails there and passes here, where the refusal returns before either line. The
    HEAD check rides along for the same reason: at base HEAD moves.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert proc.returncode == 0, (
        f"a refusal has to be survivable for the job: exit {proc.returncode} on "
        f"{proc.stderr}")
    assert "nothing to commit (clean tree on main)" not in proc.stderr, proc.stderr
    assert before not in proc.stderr, (
        "the refusal printed the standing sha, which a reader of a run record reads "
        f"as a commit landing on it: {proc.stderr}")
    shas = re.findall(r"\b[0-9a-f]{40}\b", proc.stderr)
    assert not shas, (
        f"a run record that carries a sha reads as a commit having landed, which is the "
        f"opposite of this refusal: {shas} in {proc.stderr}")
    assert _head(vault_repo) == before, (
        f"HEAD moved on a refusal: {before[:8]} -> {_head(vault_repo)[:8]}")


def test_a_dead_marker_s_staged_path_is_committed_exactly_as_it_was(vault_repo):
    """Clause 4, first arm: a marker whose pid is gone is not a land in flight, so the
    staged path rides into the snapshot as it does today and no token is printed.

    Dead markers are the common case on a real box — 5 of the 5 on disk at #5202's
    triage were dead — so an over-broad refusal would freeze every nightly snapshot.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199,
                 pid=_dead_pid())
    proc = _run_wrapper(vault_repo,
                        "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/unrelated.md",
                                         "skills/in-flight/SKILL.md"], _body(vault_repo)
    assert STAGED_BY_A_LIVE_LAND not in proc.stderr, proc.stderr


#: The pathspec arm's token (#5231), asserted as a literal for the same reason
#: `STAGED_BY_A_LIVE LAND` is: the owed-check counts run lines by it, and it must stay
#: distinguishable from the sweep arm's line, which #5230's count already keys on.
PATHSPEC_COMMIT_REFUSED = "PATHSPEC COMMIT REFUSED"

#: #5230's run line, byte-for-byte, counted by a test rather than asserted by the code
#: that writes it: #5231 adds a second refusal arm beside this one, and the owed-check's
#: 2026-12-23 recheck counts the two arms apart. A reworded sweep line would silently
#: move that rate, which is the only evidence that decides whether the collision is the
#: expected sub-second staging race or something stalling the nightly producers.
SWEEP_REFUSAL_LINE = (
    "vault-commit.sh: STAGED BY A LIVE LAND — committing NOTHING: "
    "1 path(s) the index holds belong to a vault land in flight, each named above; "
    "they stay staged and untouched, and every other dirty path stays dirty for the "
    "next cycle (#5230)")


def test_a_pathspec_run_refuses_when_a_live_land_s_staged_path_is_inside_its_paths(
        vault_repo):
    """#5231 clause 1 — and the rewrite of this file's clause-4 pin of the OPPOSITE
    behaviour.

    This node used to assert `_commit_paths(...) == ["skills/in-flight/SKILL.md"]` with
    no token, which was #5202's owed ruling left standing: it took the land's staged path
    into the scoped commit. The ruling has since gone the other way, so that assertion
    cannot survive the item that implements it — the acceptance clause now reads "no
    commit created, path stays staged, exit 0" for exactly this fixture.

    The reason the ruling changed is a count, not a theory: of the 611 `held_by` path
    entries sitting under the ledger's 335 "nothing to commit on those paths" rows, 55
    (over 30 holder shas, newest 2026-12-12) name a commit whose body carries the
    DECLARED-ownership sentence, and that sentence is reachable only when a pathspec was
    passed — so those losses all came through THIS door. The shape is the real one: the
    nightly-reflection producer calls this wrapper `-- autonomy/ memory/ skills/
    backlog/ knowledge/ people/ projects/ lloyd/`, and vault `ad2e55cfd` (2026-12-08)
    carried five land-held `skills/…` paths inside that `skills/` entry.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/other-job.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "nightly-reflection: post-improvement 2026-12-08",
                        paths=["autonomy/", "memory/", "skills/", "backlog/"])
    assert proc.returncode == 0, (
        f"a scoped refusal has to be survivable for the job that hit it: "
        f"exit {proc.returncode} on {proc.stderr}")
    assert _head(vault_repo) == before, (
        f"the scoped call committed the land's staged path after all: HEAD moved "
        f"{before[:8]} -> {_head(vault_repo)[:8]}")
    assert "skills/in-flight/SKILL.md" in _staged(vault_repo), (
        "the land's index entry is gone: this wrapper unstaged a path it never staged, "
        "which would hand that land a commit of its own paths minus one")
    assert sorted(_dirty_paths(vault_repo)) == ["memory/other-job.md",
                                               "skills/in-flight/SKILL.md"], (
        f"nothing was supposed to be swallowed by a refusal: "
        f"{_dirty_paths(vault_repo)}")
    assert PATHSPEC_COMMIT_REFUSED in proc.stderr, (
        f"a refusal that does not name its own arm cannot be counted apart from the "
        f"sweep's: {proc.stderr}")
    assert "IN THIS COMMIT'S INDEX" in proc.stderr, (
        f"the refusal must still name WHICH path it refused over, or the owed-check "
        f"cannot join this run to the land's failed row: {proc.stderr}")
    assert LEFT_DIRTY not in proc.stderr, (
        f"#5202's skip arm claims the path is 'not staged', which is false here: "
        f"{proc.stderr}")


def test_a_broken_index_rung_commits_the_index_it_could_not_clear_and_exits_zero(
        vault_repo, tmp_path):
    """Clause 5: fail-open, in the one direction that cannot be a lie about ownership.

    A rung that exits non-zero has not ANSWERED — its contract is to exit 0 whatever the
    answer — so "no holdings" is not available as a fallback: the alternative to
    trusting it is refusing every snapshot forever on a transient import error. The
    commit therefore goes ahead with everything the index holds, and the CHECK FAILED
    line says which arm broke.
    """
    shim = tmp_path / "python-shim.sh"
    shim.write_text("#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *vault_land_holdings.py*--index*) exit 7 ;;\n"
                    "esac\n"
                    f"exec {sys.executable} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    env = _env(vault_repo)
    env["LLOYD_PYTHON"] = str(shim)
    proc = subprocess.run(["bash", str(WRAPPER),
                           "skills-mgmt: pre-run snapshot (unattributed dirty state)"],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(vault_repo), env=env)
    assert proc.returncode == 0, proc.stderr
    assert "CHECK FAILED" in proc.stderr, proc.stderr
    assert STAGED_BY_A_LIVE_LAND not in proc.stderr, (
        f"a rung that never answered cannot have found a land: {proc.stderr}")
    assert _commit_paths(vault_repo) == ["memory/unrelated.md",
                                         "skills/in-flight/SKILL.md"], _body(vault_repo)


def test_the_index_arm_trusts_the_rung_and_a_stale_pid_claim_changes_nothing(
        vault_repo):
    """Clause 5's first half, measured through the seam rather than off the file's text.

    A marker whose `pid` names a process that is ALIVE, stamped well after that pid's
    recorded start, is dead by the rule in `scripts.automod.state` — a live pid is not
    the same process, which is #4941's shape. A shell arm that guessed at liveness from
    the pid alone would call that LIVE and refuse the commit. So the assertion is the
    outcome the rung's answer makes possible, not a reading of the wrapper's prose: the
    snapshot commits, and no token appears.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/unrelated.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    # A pid that answers to a live process RIGHT NOW and did not exist an hour ago:
    # exactly a recycled pid, which is the second dead arm clause 4 names. Spawned
    # rather than guessed at, because a made-up number is only the FIRST dead arm.
    held_open = subprocess.Popen(["sleep", "120"])
    try:
        _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199,
                     pid=held_open.pid, started_at=time.time() - 3600.0)
        proc = _run_wrapper(
            vault_repo, "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    finally:
        held_open.terminate()
        held_open.wait(timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert STAGED_BY_A_LIVE_LAND not in proc.stderr, (
        f"a marker the shared rule calls dead was refused over: {proc.stderr}")
    assert _commit_paths(vault_repo) == ["memory/unrelated.md",
                                         "skills/in-flight/SKILL.md"], _body(vault_repo)


def test_the_rung_s_index_arm_answers_only_for_paths_the_index_actually_holds(vault_repo):
    """The seam itself, across the process boundary the wrapper crosses: the same two
    candidate lines, one live marker, and an index holding only one of them — so the
    sweep arm reports both and the index arm reports only the staged one.

    Asserted through the rung's own door because the wrapper is not its only caller and
    because the wrapper cannot be asked twice for one run: this is the node that says
    which of the two lists is the gate, and which is only the question.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/other.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md", "memory/other.md"],
                 item_id=5199)
    candidates = ["skills/in-flight/SKILL.md", "memory/other.md"]
    sweep = _run_rung(vault_repo, candidates, job_label="sweep arm")
    assert sweep.stdout.split() == candidates, sweep.stdout
    assert LEFT_DIRTY in sweep.stderr and STAGED_BY_A_LIVE_LAND not in sweep.stderr, (
        sweep.stderr)
    index = _run_rung(vault_repo, candidates, job_label="index arm", index=True)
    assert index.stdout.split() == ["skills/in-flight/SKILL.md"], index.stdout
    # And the way the wrapper actually asks it: `--index` with NO candidate list, where
    # the index is both sides of the intersection. Pinned separately because it is a
    # different call — a rung that only answers a caller-supplied list would report "no
    # collision" for every real snapshot, which is the silent direction of failure.
    whole = _run_rung(vault_repo, None, job_label="whole-index ask", index=True)
    assert whole.stdout.split() == ["skills/in-flight/SKILL.md"], whole.stdout
    assert whole.stdout.split() == index.stdout.split(), (
        "the whole-index ask and the caller's list disagree about what the index holds")
    assert "IN THIS COMMIT'S INDEX" in index.stderr, index.stderr
    assert "5199" in index.stderr, (
        f"the index arm's line must name the owner, since it is the only record of "
        f"which paths the refusal was about: {index.stderr}")
    # The token is the wrapper's run line, not the rung's per-path line: one refusal is
    # one counted event however many paths it covers, so the rung reporting two paths
    # must not emit two tokens for the owed-check to divide by.
    assert STAGED_BY_A_LIVE_LAND not in index.stderr, (
        f"the rung grew its own token line, so a refusal over "
        f"{len(index.stdout.split())} path(s) would count as "
        f"{len(index.stdout.split())} events: {index.stderr}")
    assert NOT_STAGED_CLAIM not in index.stderr, (
        f"the index arm reused #5202's sentence, which claims the path is not staged: "
        f"{index.stderr}")


# ---------------------------------------------------------------------------
# #5231: #5230's INDEX refusal covered only the no-pathspec sweep, because its block
# opened with `if [  -eq 0 ]`. The pathspec door is where the losses
# actually were: of the 611 `held_by` path entries under the ledger's 335 "nothing to
# commit on those paths" rows, 55 (over 30 holder shas, newest 2026-12-12) name a commit
# whose body carries the DECLARED-ownership sentence — and `OWNERSHIP=declared` is
# reachable only with a non-empty pathspec, so every one of those 55 stranded a land
# through THIS door. The callers are the three nightly producers, and they pass whole
# directories: `-- autonomy/ memory/ skills/ backlog/ knowledge/ people/ projects/
# lloyd/` (vault `skills/nightly-reflection-config/post-improvement-snapshots.md:19`), so
# a land's `skills/powerpoint/SKILL.md` sits inside the sweep's own claimed scope — vault
# `ad2e55cfd` (2026-12-08) carried five such paths.
#
# The same bash + git-index + one-python-rung boundary as #5230's nodes above, so the
# same fixtures: a real marker file, the real wrapper, the commit read back with git.
# ---------------------------------------------------------------------------

def _run_wrapper_without_rungs(repo: Path, msg: str,
                               paths: list[str]) -> subprocess.CompletedProcess:
    """Run a COPY of the wrapper from a directory holding none of its rung modules.

    The only way to ask the `CHECK SKIPPED` arm honestly: `LAND_RUNG` is resolved from the
    script's own directory, so a copy in an empty directory is the same script whose
    `vault_land_holdings.py` does not exist. A shim cannot stand in for it — a shim that
    exits non-zero is the CHECK FAILED arm, which is a different promise (the rung
    answered badly rather than not being there).
    """
    home = repo.parent / "rungless"
    home.mkdir(exist_ok=True)
    copy = home / "vault-commit.sh"
    copy.write_text(WRAPPER.read_text(encoding="utf-8"), encoding="utf-8")
    return subprocess.run(["bash", str(copy), msg, "--", *paths],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(repo), env=_env(repo))


def test_a_held_path_under_none_of_the_passed_paths_takes_the_commit_and_its_sha(
        vault_repo):
    """Clause 2: the scope test is the caller's own pathspec list, so a land path the
    call has nothing to do with does not refuse it — the run commits and prints its sha.

    This is also the bound the owed-check's deferred ruling sits behind: the `git commit`
    at the end of the wrapper takes the WHOLE index, so the foreign held path rides in
    anyway. That residual is asserted here rather than quietly improved, because the
    item rules it undecided (#4382's scratch-index route is the candidate) and a test that
    pretended the path had been spared would read as a fix that landed. What the wrapper
    does do is disclose it: with a pathspec and no declared write list, ownership is the
    pathspec, so the held path is foreign by that rule and #1070's block names it.
    """
    _write(vault_repo, "memory/held-elsewhere.md")
    _write(vault_repo, "knowledge/own.md")
    _stage(vault_repo, "memory/held-elsewhere.md")
    _land_marker(vault_repo, ["memory/held-elsewhere.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "knowledge-write: my segment",
                        paths=["knowledge/"])
    assert proc.returncode == 0, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, proc.stderr
    assert STAGED_BY_A_LIVE_LAND not in proc.stderr, proc.stderr
    assert _head(vault_repo) != before, (
        f"a held path outside the pathspec refused a call it has nothing to do with: "
        f"{proc.stderr}")
    assert re.search(r"^PRE_COMMIT_SHA=[0-9a-f]{40}$", proc.stderr, re.MULTILINE), (
        f"a run that committed must print the sha it moved off, and this one printed "
        f"no such line: {proc.stderr}")
    assert "knowledge/own.md" in _commit_paths(vault_repo), _body(vault_repo)
    assert "memory/held-elsewhere.md" in _body(vault_repo), (
        "the foreign held path rode in silently: #1070's block is the only record this "
        f"kind of carry has — {chr(10)}{_body(vault_repo)}")


def test_a_pathspec_that_is_a_prefix_of_the_held_directory_refuses_nothing(vault_repo):
    """Clause 3's prefix rule, on the side that must NOT match.

    `skill/` is a two-character prefix of `skills/`, and a raw prefix comparison would
    call the land's `skills/in-flight/SKILL.md` inside that call's scope — the #1593 bug
    one layer up, in the arm whose answer is a refusal. The refusal therefore goes
    through `owns_one_of`, the same slash-boundary rule the ownership block already uses
    (one function, defined once, above both callers), not a fresh parameter expansion
    written into the scoped arm.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "knowledge/own.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "knowledge-write: my segment",
                        paths=["skill/", "knowledge/"])
    assert proc.returncode == 0, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, (
        f"`skill/` does not cover `skills/…`, so this call refused a path outside its "
        f"own scope: {proc.stderr}")
    assert _head(vault_repo) != before, proc.stderr
    assert "knowledge/own.md" in _commit_paths(vault_repo), _body(vault_repo)


def test_the_scoped_door_refuses_nothing_for_a_marker_liveness_calls_dead(vault_repo):
    """Clause 3's other half: the scoped arm consults the rung's ANSWER and nothing else.

    The item's clause (3) as first written asked the shell to exempt a marker whose pid is
    the wrapper's own process or a `/proc` ancestor of it. That sub-clause is dropped, and
    this node is the reason: liveness is `scripts.automod.state.live_vault_land_markers`
    alone, and a second pid judgement in bash would be a second measurement of it — the
    rule #5230's own round held at `scripts/util/vault-commit.sh` section 5a ("This shell
    reads the answer and judges no pid"). It would also break the fix from underneath:
    `_land_marker` stamps `pid` with the pytest process, the wrapper runs as that process's
    child, so an ancestor rule makes every scoped refusal in this file non-refuse.

    What the arm does honour is the dead arm the rung already knows: the same fixture with
    a reaped pid commits the staged path as it did before #5231. Dead markers are the
    common case (5 of the 5 on disk at #5202's triage), so an arm that keyed on existence
    would freeze the nightly producers on paths nobody is writing.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "memory/other-job.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199,
                 pid=_dead_pid())
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "nightly-reflection: post-improvement 2026-12-08",
                        paths=["autonomy/", "memory/", "skills/", "backlog/"])
    assert proc.returncode == 0, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, (
        f"a marker with no land behind it refused a commit: {proc.stderr}")
    assert _head(vault_repo) != before, (
        f"the scoped door refused over a dead marker: {proc.stderr}")
    assert sorted(_commit_paths(vault_repo)) == ["memory/other-job.md",
                                                 "skills/in-flight/SKILL.md"], (
        _body(vault_repo))


def test_the_two_refusal_arms_are_countable_apart_and_the_sweep_line_is_unchanged(
        vault_repo):
    """Clause 4: one fixture, both doors, and each arm's run line counted on its own.

    The owed-check counts refusal EVENTS by grepping run records for the token, and its
    2026-12-23 recheck has to compare the two doors' rates — the sweep's `committing
    NOTHING` line is already the #5230 numerator, so a scoped refusal carrying either of
    that line's two grep handles would fold the new arm into an old count and report a
    changed rate as if it were the same measurement. Hence: the pathspec line carries
    `PATHSPEC COMMIT REFUSED` and neither `STAGED BY A LIVE LAND` nor `committing NOTHING`,
    and the sweep's whole sentence is pinned here byte-for-byte rather than by its token.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)

    sweep = _run_wrapper(vault_repo,
                         "skills-mgmt: pre-run snapshot (unattributed dirty state)")
    assert sweep.returncode == 0, sweep.stderr
    assert SWEEP_REFUSAL_LINE in sweep.stderr, (
        f"#5230's run line changed wording, so the 2026-12-23 recheck's count is no "
        f"longer the same quantity: {sweep.stderr}")
    assert PATHSPEC_COMMIT_REFUSED not in sweep.stderr, sweep.stderr

    scoped = _run_wrapper(vault_repo, "nightly-reflection: post-improvement 2026-12-08",
                          paths=["skills/"])
    assert scoped.returncode == 0, scoped.stderr
    scoped_lines = [ln for ln in scoped.stderr.splitlines()
                    if PATHSPEC_COMMIT_REFUSED in ln]
    assert len(scoped_lines) == 1, (
        f"exactly one line per refusal carries the arm's token, or a land holding "
        f"{len(scoped_lines)} paths counts as that many collisions: {scoped.stderr}")
    assert STAGED_BY_A_LIVE_LAND not in scoped.stderr, (
        f"the scoped arm borrowed the sweep's grep handle, so #5230's rate would move "
        f"without a sweep refusing anything: {scoped.stderr}")
    assert "committing NOTHING" not in scoped.stderr, (
        f"the scoped arm borrowed the sweep's other grep handle — the owed-check counts "
        f"that phrase as the #5230 arm: {scoped.stderr}")


def test_a_scoped_run_with_a_broken_index_rung_commits_and_exits_zero(vault_repo,
                                                                      tmp_path):
    """Clause 5, first arm: in pathspec mode a rung that cannot answer must not decide
    the commit either way.

    The rung's contract is to exit 0 whatever its answer, so a non-zero exit means "no
    answer", and the only safe reading of that is today's pre-#5231 behaviour: commit, and
    say the index went unchecked. Refusing instead would strand every nightly producer on
    a transient import error, which is #2245's twenty minutes of stranded commits again.
    The shim already matched `*vault_land_holdings.py*--index*`, so it fires in this mode
    unchanged — which is itself the point: the ask is the same ask in both modes.
    """
    shim = tmp_path / "python-shim.sh"
    shim.write_text("#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *vault_land_holdings.py*--index*) exit 7 ;;\n"
                    "esac\n"
                    f"exec {sys.executable} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    env = _env(vault_repo)
    env["LLOYD_PYTHON"] = str(shim)
    before = _head(vault_repo)
    proc = subprocess.run(["bash", str(WRAPPER),
                           "nightly-reflection: post-improvement 2026-12-08",
                           "--", "skills/"],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(vault_repo), env=env)
    assert proc.returncode == 0, proc.stderr
    assert "CHECK FAILED" in proc.stderr, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, (
        f"a rung that never answered cannot have found a land: {proc.stderr}")
    assert _head(vault_repo) != before, (
        f"the broken rung blocked the commit it failed to check: {proc.stderr}")
    assert "skills/in-flight/SKILL.md" in _commit_paths(vault_repo), _body(vault_repo)


def test_a_scoped_run_with_no_index_rung_on_disk_reports_skipped_and_commits(vault_repo):
    """Clause 5, second arm: the rung file missing, in pathspec mode.

    Pinned separately from the shim node because the two arms make different promises:
    `CHECK FAILED` says a rung was present and could not answer, `CHECK SKIPPED` says the
    guard is not installed at all. Both are fail-open, and both have to stay fail-open
    after #5231 widened this block's coverage — a door that grew a new refusal mode is
    exactly where a missing-guard fallback gets lost.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _stage(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper_without_rungs(vault_repo,
                                      "nightly-reflection: post-improvement 2026-12-08",
                                      ["skills/"])
    assert proc.returncode == 0, proc.stderr
    assert "in-flight vault-land (INDEX arm) CHECK SKIPPED" in proc.stderr, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, proc.stderr
    assert _head(vault_repo) != before, (
        f"a call blocked by an absent guard is a guard that fails closed: {proc.stderr}")
    assert "skills/in-flight/SKILL.md" in _commit_paths(vault_repo), _body(vault_repo)


def test_a_scoped_run_whose_only_dirt_is_held_commits_nothing_without_a_clean_tree_claim(
        vault_repo):
    """#5267 clause 3: with the caller's whole scope held, no commit, no clean-tree
    sentence — and this is the second node that pinned the leak.

    Its old form was `test_a_scoped_run_still_stages_a_land_path_that_is_only_worktree_dirty`,
    which asserted `_commit_paths(...) == ["skills/in-flight/SKILL.md"]` with
    `LEFT_DIRTY not in stderr` and called a widened skip arm "a different ruling from the
    one #5231 landed". The ruling changed under #5267, so the expectation here is the
    inverse: the path comes out, and what is left is the trap the naive fix walks into.
    Emptying `CHANGED` in PATHSPEC mode reaches the branch that prints "nothing to commit
    (clean tree on main)" — a sentence written for a genuinely clean vault, and here it
    would tell the job that no state was waiting anywhere when the state is sitting
    unstaged with an owner. (In a scoped run that claim is even further off than in a
    sweep: the `git status` this run made was scoped to `skills/`, so it never looked at
    the rest of the tree at all.)

    Note the two counts this node does NOT assert. The dropped path is named under
    `SCOPED SKIP`, not the sweep's `LEFT DIRTY`, and the call does not refuse, so
    `PATHSPEC COMMIT REFUSED` stays absent — #5230's refusal is for a path the INDEX
    holds, and this one never got there.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "nightly-reflection: post-improvement 2026-12-08",
                        paths=["skills/"])
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) == before, (
        f"a scoped commit was created for a path a live land owns: {proc.stderr}")
    assert "skills/in-flight/SKILL.md" in _dirty_paths(vault_repo), _dirty_paths(vault_repo)
    assert f"{SCOPED_SKIP} skills/in-flight/SKILL.md" in proc.stderr, proc.stderr
    assert "nothing to commit (clean tree on main)" not in proc.stderr, (
        f"the run claimed a clean tree for a vault whose only dirt had an owner: "
        f"{proc.stderr}")
    assert LEFT_DIRTY not in proc.stderr, proc.stderr
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, proc.stderr


# ---------------------------------------------------------------------------
# #5267: the scoped door's SKIP arm, section 5a-ter of the wrapper.
#
# #5202's skip was gated out of pathspec mode at `if [ ${#PATHSPEC[@]} -eq 0 ]`, and the
# only other live-land arm consulted `--index`, which answers about paths the INDEX holds.
# A land is dirty-unstaged for the minutes of its validation, review and code-agreement
# probe and index-held for the sub-second gap between its own `git add` and its `git
# commit`, so the refusal covered the rare instant and the leak was the dominant subset:
# vault `a9b4abeff` ("autonomy-data-pipeline: 2026-12-17", 2026-12-16 18:25:54 -0800)
# carried item 5263's `autonomy/116-constraint-conflict-visibility-arms.md` from inside a
# pathspec that named `autonomy/`, and #5263's only ledger row is a blocking
# `vault_review kind: unsound` — no `vault_land ok:false` "nothing to commit" row to count.
#
# Same boundary as the sections above: a real marker file, the real wrapper as a
# subprocess, the commit read back with `git show`. The new token is what makes this arm
# countable apart from the three that already exist, so the countability nodes below are
# as much a part of the ask as the drop itself.
# ---------------------------------------------------------------------------

def test_a_scoped_drop_is_counted_apart_from_the_sweep_and_from_both_refusals(vault_repo):
    """Clause 2: one line per dropped path under the new token, and none of the three
    existing ones — so the 2026-12-23 recheck's counts do not move.

    The marker names the DIRECTORY (`memory/in-flight/`), not the files, which is the
    shape a land writes when it is called with a directory argument, and the same
    slash-boundary rule #5231's scope test uses. Two held paths therefore arrive as two
    lines: the recheck compares this arm's rate against the sweep's and the two refusal
    arms', and a count that folded a scoped drop into `LEFT DIRTY` would report the
    sweep's rate moving when nothing about the sweep changed.
    """
    _write(vault_repo, "memory/in-flight/a.md")
    _write(vault_repo, "memory/in-flight/nested/b.md")
    _write(vault_repo, "memory/own.md")
    _land_marker(vault_repo, ["memory/in-flight/"], item_id=5263)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-12-17",
                        paths=["memory/"])
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/own.md"], _body(vault_repo)
    dropped = [ln for ln in proc.stderr.splitlines() if SCOPED_SKIP in ln]
    assert len(dropped) == 2, (
        f"one line per dropped path, or a land holding {len(dropped)} paths counts as "
        f"one event: {proc.stderr}")
    assert sum(f"{SCOPED_SKIP} memory/in-flight/{n} " in proc.stderr
               for n in ("a.md", "nested/b.md")) == 2, proc.stderr
    assert "item 5263" in proc.stderr, proc.stderr
    for other in (LEFT_DIRTY, STAGED_BY_A_LIVE_LAND, "committing NOTHING",
                  PATHSPEC_COMMIT_REFUSED):
        assert other not in proc.stderr, (
            f"the scoped arm put its drop under {other!r}, the token the "
            f"2026-12-23 recheck counts for another arm: {proc.stderr}")


def test_a_scoped_run_leaves_out_a_held_path_the_land_edited_not_created(vault_repo):
    """Clause 1's other half: the held path is a TRACKED file the land MODIFIED, so
    `git status` reports it ` M` — space in the INDEX column, `M` in the WORKTREE column.

    Every other node in this section writes a NEW file, whose record is `??`, and the
    wrapper's candidate test accepts either first column (`record:0:1` is ` ` or `?`).
    Testing only `??` would leave the ` ` half of that condition unexercised, and ` M` is
    the case a land most often makes in the real vault: `land()` rewrites a note that
    already has a commit — a daily note, a knowledge page — so its dirt sits on a tracked
    path. A skip that worked for new files and not for edited ones would have looked
    green while half the leak stayed open — and it is the half with no witness yet, since
    the one incident this class is proven from, vault `a9b4abeff` taking item 5263's
    `autonomy/116-constraint-conflict-visibility-arms.md`, was a NEW file (a `??` record).
    So ` M` is the shape this node brings rather than the one that was caught: a land
    rewriting a committed note is the same leak with no line in the ledger to point at.
    """
    _write(vault_repo, "memory/existing-note.md", "the version already committed\n")
    _git(vault_repo, "add", "-A")
    _git(vault_repo, "commit", "-qm", "seed: the note exists in HEAD")
    _write(vault_repo, "memory/existing-note.md", "rewritten by the land in flight\n")
    _write(vault_repo, "memory/own.md")
    _land_marker(vault_repo, ["memory/existing-note.md"], item_id=5263)
    # The fixture must actually be the state the wrapper's candidate test reads: nothing
    # in the INDEX, the edit only in the WORKTREE. If a later git changed its default
    # staging this node would silently degrade into the `??` case the other nodes cover.
    record = _git(vault_repo, "status", "--porcelain=v1", "--",
                  "memory/existing-note.md").stdout
    assert record.startswith(" M memory/existing-note.md"), repr(record)
    proc = _run_wrapper(vault_repo, "autonomy-data-pipeline: 2026-12-17",
                        paths=["memory/"])
    assert proc.returncode == 0, proc.stderr
    assert _commit_paths(vault_repo) == ["memory/own.md"], _body(vault_repo)
    assert f"{SCOPED_SKIP} memory/existing-note.md" in proc.stderr, proc.stderr
    # The land's edit is still there, unstaged, with its bytes: the whole point of the arm.
    still = _git(vault_repo, "status", "--porcelain=v1", "--", "memory/existing-note.md")
    assert still.stdout.startswith(" M memory/existing-note.md"), repr(still.stdout)
    assert "rewritten by the land in flight" in (
        vault_repo / "memory/existing-note.md").read_text(encoding="utf-8")


def test_a_scoped_run_with_no_skip_rung_on_disk_still_stages_every_dirty_path(vault_repo):
    """Clause 4, first arm: the rung file missing, in pathspec mode, over dirt that IS
    the shape the new arm filters — worktree-dirty and unstaged.

    Pinned separately from the missing-`--index` node above because the two calls are
    different spells (`--paths-stdin --scoped`, not `--index`), and the broken-rung shim
    next door matches only the `--index` spelling, so it cannot answer for this one. The
    answer must be today's behaviour with a loud line: a door that fails closed on a
    missing module strands every nightly producer, which is #2245's ~20 minutes.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _write(vault_repo, "skills/mine.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    before = _head(vault_repo)
    proc = _run_wrapper_without_rungs(
        vault_repo, "nightly-reflection: post-improvement 2026-12-08", ["skills/"])
    assert proc.returncode == 0, proc.stderr
    assert "in-flight vault-land (SCOPED arm) CHECK SKIPPED" in proc.stderr, (
        f"the new arm went missing in silence: {proc.stderr}")
    # The BARE token, not the `SCOPED_SKIP` constant: the 2026-12-23 recheck greps this
    # string to count dropped paths, so an absence notice that merely spelled the arm by
    # the same words would be counted as a drop that never happened.
    assert "SCOPED SKIP" not in proc.stderr, (
        f"a rung that was not there reported holdings, or named itself the drop's name: "
        f"{proc.stderr}")
    assert _head(vault_repo) != before, (
        f"a call blocked by an absent guard is a guard that fails closed: {proc.stderr}")
    assert sorted(_commit_paths(vault_repo)) == ["skills/in-flight/SKILL.md",
                                                "skills/mine.md"], _body(vault_repo)


def test_a_scoped_run_with_a_broken_skip_rung_still_stages_every_dirty_path(vault_repo,
                                                                            tmp_path):
    """Clause 4, second arm: the skip rung present and exiting non-zero, in pathspec mode.

    The shim dies only on the `--scoped` spelling, which is what makes this a separate
    node: the `--index` arm runs unshimmed and answers "nothing", because the path is
    dirty-unstaged and the index does not hold it — the exact state that reaches the new
    arm. So the run must commit everything and say the scoped check failed, and must not
    refuse: a rung that never answered cannot have found a land.
    """
    shim = tmp_path / "python-shim.sh"
    shim.write_text("#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *vault_land_holdings.py*--scoped*) exit 7 ;;\n"
                    "esac\n"
                    f"exec {sys.executable} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199)
    env = _env(vault_repo)
    env["LLOYD_PYTHON"] = str(shim)
    before = _head(vault_repo)
    proc = subprocess.run(["bash", str(WRAPPER),
                           "nightly-reflection: post-improvement 2026-12-08",
                           "--", "skills/"],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(vault_repo), env=env)
    assert proc.returncode == 0, proc.stderr
    # Arm-named, not the bare `CHECK FAILED`: six other rungs in this wrapper print that
    # pair, and a shared or reworded fail-open line would keep this node green while the
    # scoped door stopped reporting its own failure.
    assert "in-flight vault-land (SCOPED arm) CHECK FAILED" in proc.stderr, proc.stderr
    assert "SCOPED SKIP" not in proc.stderr, (
        f"a rung that never answered must not report holdings, or name itself the drop's "
        f"name: {proc.stderr}")
    assert PATHSPEC_COMMIT_REFUSED not in proc.stderr, (
        f"a rung that never answered cannot have found a land: {proc.stderr}")
    assert _head(vault_repo) != before, (
        f"the broken rung blocked the commit it failed to check: {proc.stderr}")
    assert _commit_paths(vault_repo) == ["skills/in-flight/SKILL.md"], _body(vault_repo)


def test_a_scoped_run_holds_nothing_out_for_a_marker_liveness_calls_dead(vault_repo):
    """Clause 5: the new skip keys on liveness, not on a marker file existing.

    The dead marker is the COMMON case — every one of the 5 markers on disk at #5202's
    triage was dead, a land whose process died leaves its marker behind on purpose — so an
    arm keyed on existence would freeze the six producers on unowned paths forever. Same
    fixture as clause 3's node with one change, the reaped pid: the path is staged and
    committed exactly as it was before #5267, and the new token never appears.
    """
    _write(vault_repo, "skills/in-flight/SKILL.md")
    _land_marker(vault_repo, ["skills/in-flight/SKILL.md"], item_id=5199,
                 pid=_dead_pid())
    before = _head(vault_repo)
    proc = _run_wrapper(vault_repo, "nightly-reflection: post-improvement 2026-12-08",
                        paths=["skills/"])
    assert proc.returncode == 0, proc.stderr
    assert _head(vault_repo) != before, (
        f"a scoped run refused over a marker with no land behind it: {proc.stderr}")
    assert _commit_paths(vault_repo) == ["skills/in-flight/SKILL.md"], _body(vault_repo)
    assert SCOPED_SKIP not in proc.stderr, proc.stderr
    assert LEFT_DIRTY not in proc.stderr, proc.stderr


def test_the_rung_door_answers_the_scoped_arm_under_its_own_token(vault_repo):
    """The rung's own door for `--scoped`: the same answer, a different head.

    Across the same bash→python boundary the wrapper crosses, because the wrapper is not
    the only thing that will ever ask: the token has to come from the rung that also owns
    the sentence, or two places get to decide what a scoped drop is called. stdout is
    unchanged — one held path per line — since the wrapper's filter reads that and must
    not change behaviour with the flag. The last arm is the invocation error: `--index`
    and `--scoped` pick different sentences, so a caller passing both gets exit 2 and no
    answer at all, which the wrapper's fail-open arm already reads as "unchecked".
    """
    _write(vault_repo, "memory/held-by-scoped.md")
    _land_marker(vault_repo, ["memory/held-by-scoped.md"], item_id=5199)
    proc = _run_rung(vault_repo, ["memory/held-by-scoped.md", "memory/free.md"],
                     scoped=True, job_label="scoped skip")
    assert proc.stdout.split() == ["memory/held-by-scoped.md"], proc.stdout
    assert f"{SCOPED_SKIP} memory/held-by-scoped.md" in proc.stderr, proc.stderr
    assert LEFT_DIRTY not in proc.stderr, (
        f"`--scoped` printed the sweep's token, so the two doors' counts collapse into "
        f"one: {proc.stderr}")
    assert "item 5199" in proc.stderr, proc.stderr

    both = subprocess.run([sys.executable, str(RUNG), "--vault", str(vault_repo),
                           "--paths-stdin", "--index", "--scoped"],
                          input="memory/held-by-scoped.md\n",
                          capture_output=True, text=True, timeout=120,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin",
                               "LLOYD_AUTOMOD_STATE": str(_state_dir(vault_repo)),
                               "LLOYD_VAULT_ROOT": str(vault_repo)})
    assert both.returncode != 0, (
        f"a caller asking for both report lines got one silently: {both.stdout}"
        f"{both.stderr}")
