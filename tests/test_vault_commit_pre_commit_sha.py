"""`vault-commit.sh` publishes the sha it lands on top of, and the shrink loop uses it: #5098.

The chain's loaded-memory shrink instrument (`skills/nightly-reflection-signals`) asks,
for each curated file, whether its live line count is below its count at the HEAD
*before* the pre-flight commit — the commit that could have folded in a truncation.
That question needs a sha, and the wrapper never gave one. Its only emitted sha was
`COMMITTED_SHA`, captured AFTER `git commit` and only inside the `UNATTRIBUTED` branch,
while the skill's own line read `cd ~/obsidian; PRE=$(git rev-parse HEAD)` and its
comparison fell back to `${PRE:-HEAD}`. A job that ran the wrapper and then the loop —
which is the order the skill's Phase 1 puts them in — bound the POST-commit HEAD by
default, so `git show HEAD:f | wc -l` equalled the live count for every file and the
loop printed zero `REFUSE:` lines. The instrument was green by default on the exact
class it exists to catch: `0860640e`, the sweep commit that carried `lloyd/MEMORY.md`
truncated to one line, is the incited case in that skill's own text.

That is not hypothetical, and the filing report says so twice over: three consecutive
`N/0` readings of that loop (0 because `git show` was handed an unusable ref, so the
head side printed zero for every file) became a non-vacuous `89/89`, `174/174`,
`3083/3083` only because that one run happened to type the `PRE=` binding itself.

The fix is one emission: the wrapper prints `PRE_COMMIT_SHA=<40 hex>` on stderr, at
column 0, unconditionally, before the commit — so it cannot displace the #1070
`unattributed dirty state:` tail, and cannot ride inside the attribution branch a shrink
is invisible to. The three nodes at the top pin the token's shape, its presence on the
clean path, and its ABSENCE when `rev-parse` cannot answer — the last because the token
is a fact about one commit and `HEAD` is not, which is the reason #2488 removed that
substitution for the post-flight check. The node after them is the control showing the
token is what makes the instrument bite: on one fixture holding one truncation, the
token-bound loop refuses and the HEAD-bound loop prints nothing. There are two of those
controls now, one per shrunken file: `lloyd/MEMORY.md` 5 → 2 and `lloyd/SOUL.md` 4 → 2. The
SOUL.md control is what #5184 added — the fixture held three of the four files the shipped
loop walks, so until it held all four a truncation of that one reached no finding in any
node here.

The boundary under test is bash plus the git index, as in `tests/
test_vault_commit_attribution.py`: every node here runs the real wrapper as a subprocess
against a real fixture repo, because asserting on the script's text would not fail if
the `printf` were moved after the commit or the guard dropped. Two nodes read the live
vault: one executes the loop as the skill ships it, the other compares the file set named
by every prose copy of that list against the fixture's. They read the vault because the
loop and the list are a skill body no round controls — the
precedent for pinning that surface is
`tests/test_vault_commit_attribution.py::test_the_signals_skill_tells_the_job_to_copy_the_list_into_its_run_record`,
and they carry the same `live_vault` mark for the same reason. Run them with:

    .venvs/lloyd/bin/python -m pytest -m live_vault \\
        tests/test_vault_commit_pre_commit_sha.py
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "scripts" / "util" / "vault-commit.sh"
LIVE_SKILL = (Path.home() / "obsidian" / "skills" / "nightly-reflection-signals"
              / "SKILL.md")

#: The published token, exactly as the acceptance names it: one line, the whole line,
#: 40 hex, nothing else on it. A prefix would break the pattern a job greps, and this
#: constant is why the wrapper's line carries no `vault-commit.sh:` prefix.
TOKEN = re.compile(r"^PRE_COMMIT_SHA=[0-9a-f]{40}$", re.MULTILINE)
TOKEN_PREFIX = "PRE_COMMIT_SHA="

#: The four curated loaded-memory files the shipped loop walks — in the order it names
#: them — and the line counts the fixture gives them. Two shrink: MEMORY.md 5 to 2 and
#: SOUL.md 4 to 2, and both figures appear verbatim in the `REFUSE:` line the node that
#: truncates that file asserts, so a loop comparing a file to itself cannot produce either
#: string. The other two exist so the loop walks its real file set and reports only the
#: file that actually moved. `_shrink_loop` takes its paths from these keys, and the parity
#: node compares them to every prose copy of the list, so no two can name different sets.
CURATED = {
    "lloyd/USER.md": "who\npreferences\nrulings\n",
    "lloyd/MEMORY.md": "goal\nstate\nruling\ncorrection\nreference\n",
    "lloyd/SOUL.md": "identity\nprime-directives\ntone\nrefusals\n",
    "memory/mental-models.md": "model\nmodel\nmodel\nmodel\n",
}
SHORT_MEMORY = "goal\nstate\n"

#: The fixture's second truncation, 4 lines to 2. `lloyd/SOUL.md` is the path #5143's
#: landing added to the shipped loop and this fixture never held, so it is the one the
#: widening has to prove it can actually see.
SHORT_SOUL = "identity\nprime-directives\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(("git", "-C", str(repo)) + args,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout


def _env(repo: Path, extra_path: str | None = None) -> dict:
    """Minimal env, as `tests/test_vault_commit_attribution.py` does it: no HOME, so no
    `~/.gitconfig` leaks an identity, and `LLOYD_PYTHON` names this interpreter for the
    rungs the wrapper runs. `extra_path` PREPENDS a directory holding a `git` shim."""
    env = {"VAULT_DIR": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin",
           "LLOYD_PYTHON": sys.executable}
    if extra_path:
        env["PATH"] = f"{extra_path}:{env['PATH']}"
    return env


@pytest.fixture
def vault(tmp_path):
    """A real git repo on `main`, holding all FOUR curated loaded-memory files — the four
    keys of `CURATED`, which is the set the shipped loop walks — plus one seed file no
    test touches. The seed is what keeps stderr's path list a list of THIS commit rather
    than a listing of the repository, and holding all four curated paths is what lets the
    loop below measure its real file set instead of three of it."""
    repo = tmp_path / "vault"
    for rel, text in CURATED.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main", ".")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / "seed.md").write_text("committed before the run\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _commit(repo: Path, msg: str, *, paths: list[str] | None = None,
            env: dict | None = None) -> subprocess.CompletedProcess:
    argv = ["bash", str(WRAPPER), msg]
    if paths is not None:
        argv += ["--", *paths]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120,
                          cwd=str(repo), env=env or _env(repo))


def _tokens(stderr: str) -> list[str]:
    return TOKEN.findall(stderr)


def _shrink_loop(prep_sha: str) -> str:
    """The skill's comparison leg, run against `prep_sha` as its binding: the same files as
    the fixture, because the list IS `CURATED`'s keys rather than a second copy of them —
    same `git show`, same `REFUSE:` text — so one node can put either binding through it and
    read the difference. The `|| echo 0` on the live side is no longer this harness's own
    addition: vault `6432c9e75` shipped it into all three live copies —
    `skills/nightly-reflection-signals/SKILL.md:533` (the fenced loop), the same file's
    inline-prose twin at `:576`, and the copy jobs propagate from
    `knowledge/software/memory-md-clobber-2026-09-10.md:85` — so a curated path missing
    from the working tree cannot raise an arithmetic error in place of a finding there
    either.

    The two `live=` reads still differ, and this one is NOT the shipped text: here it is
    `wc -l < "$f" 2>/dev/null || echo 0`, in the shipped leg `wc -l 2>/dev/null < "$f" ||
    echo 0`. Position is the whole difference, because bash applies redirections left to
    right. In the SHIPPED leg `2>/dev/null` is already in force by the time the input
    redirect fails, so the shell's own redirect failure is discarded and stderr stays at 0
    bytes — that is what makes the missing path fail closed as a `REFUSE` line. In THIS
    leg the input redirect is attempted first, so the failure is written to the caller's
    stderr before `2>/dev/null` gets applied. Re-measured on this box with `$f` set to
    `lloyd/SOUL.md`: this order leaks 55 B under bash and 53 B under sh, the shipped order
    writes 0 B under both. The byte count is the shell's message for that path, so it
    scales with the path and is nothing to assert on. No node in this file can see the
    difference either way (every one runs this loop over a fixture holding all four
    paths), so it is recorded here rather than tested.
    """
    files = " ".join(CURATED)
    return f"""
for f in {files}; do
  live=$(wc -l < "$f" 2>/dev/null || echo 0)
  head=$(git show "{prep_sha}":"$f" 2>/dev/null | wc -l)
  [ "$live" -lt "$head" ] && echo "REFUSE: $f shrank $head → $live"
done
true
"""


def _truncate_memory(repo: Path) -> None:
    """The incident, in miniature: a curated loaded-memory file loses three lines and
    the tree is dirty, which is what a pre-flight commit is about to certify."""
    (repo / "lloyd" / "MEMORY.md").write_text(SHORT_MEMORY, encoding="utf-8")


def _truncate_soul(repo: Path) -> None:
    """The same shape on `lloyd/SOUL.md`: two of its four fixture lines gone, dirty."""
    (repo / "lloyd" / "SOUL.md").write_text(SHORT_SOUL, encoding="utf-8")


def _refuse_loop_files(text: str, where: str) -> set[str]:
    """The file set of the one fenced `REFUSE:` loop in a live copy's markdown."""
    blocks = [b for b in re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
              if "REFUSE:" in b]
    assert len(blocks) == 1, (
        f"{where}: expected exactly one fenced shrink loop, found {len(blocks)}; this "
        "check compares one canonical loop per copy")
    loops = re.findall(r"for f in ([^;]+); do", blocks[0])
    assert len(loops) == 1, f"{where}: expected one `for f in ...; do` line: {loops}"
    return set(loops[0].split())


# ---------------------------------------------------------------------------
# Clause 1: the token is printed, exactly once, and names the commit's parent.
# ---------------------------------------------------------------------------

def test_a_wrapper_commit_prints_the_sha_it_lands_on_top_of(vault):
    """One `PRE_COMMIT_SHA=<40 hex>` line, equal to HEAD before the run, and NOT the
    sha of the commit that lands.

    The equality is the whole point: the value exists so a later reader can address the
    tree the commit CHANGED FROM. A token equal to the new HEAD would reproduce the
    defect one line's remove — the shrink this instrument exists to catch is already
    folded into that commit.
    """
    _truncate_memory(vault)
    before = _git(vault, "rev-parse", "HEAD").strip()
    proc = _commit(vault, "nightly-reflection: pre-flight", paths=["lloyd/"])
    assert proc.returncode == 0, proc.stderr
    found = _tokens(proc.stderr)
    assert len(found) == 1, f"want exactly one token line, got {found}: {proc.stderr}"
    landed = _git(vault, "rev-parse", "HEAD").strip()
    assert found == [f"{TOKEN_PREFIX}{before}"], (
        f"the token names {found}, not the commit this one lands on top of ({before})")
    assert found[0] != f"{TOKEN_PREFIX}{landed}", (
        "the token is the new commit's own sha, so a loop binding it cannot see a "
        "shrink that commit folded in — which is the defect this item filed")


# ---------------------------------------------------------------------------
# Clause 2: the clean path prints it too.
# ---------------------------------------------------------------------------

def test_the_token_is_printed_on_the_clean_path_too(vault):
    """A commit carrying no unattributed path still emits the token.

    This is why the emission could not simply join the `COMMITTED_SHA` block beside the
    unattributed list: that branch only fires when a job commits state it did not name,
    and a truncation is usually committed by the very job that owns the file — a nightly
    fold, a dream-consolidation pass — through a pathspec that claims it. A shrink is
    invisible to attribution, so an instrument that speaks only in the unattributed
    branch is silent on the common case.
    """
    _truncate_memory(vault)
    before = _git(vault, "rev-parse", "HEAD").strip()
    proc = _commit(vault, "dream-consolidation: fold MEMORY.md", paths=["lloyd/"])
    assert proc.returncode == 0, proc.stderr
    assert "unattributed dirty state:" not in proc.stderr, (
        f"the fixture is supposed to be the clean path: {proc.stderr}")
    assert _tokens(proc.stderr) == [f"{TOKEN_PREFIX}{before}"], proc.stderr


# ---------------------------------------------------------------------------
# Clause 3: no answer from rev-parse means no token, and no moving-ref substitute.
# ---------------------------------------------------------------------------

def test_no_token_is_printed_when_rev_parse_cannot_answer(vault, tmp_path):
    """The token is either 40 hex or absent — never the literal `HEAD`.

    A fixture always has a commit, so the unanswerable case is driven the only way it
    can be reached at this point in the script: a `git` on PATH that passes everything
    through EXCEPT `<anything> rev-parse HEAD`, which it fails the way an unborn branch
    does. That is the real boundary — bash asking git for a sha and getting nothing —
    not a paraphrase of it. It also proves the wrapper still commits and still prints
    its report with no sha to name, which is what the `COMMITTED_SHA` comment already
    promises for the post-flight check.
    """
    shim = tmp_path / "shimgit"
    shim.mkdir()
    real = shutil.which("git")
    assert real, "no git on PATH to put behind the shim"
    (shim / "git").write_text(
        "#!/bin/sh\n"
        "prev=''\n"
        'for a in "$@"; do\n'
        '  if [ "$prev" = "rev-parse" ] && [ "$a" = "HEAD" ]; then\n'
        "    echo \"fatal: cannot resolve HEAD (injected by this test)\" >&2\n"
        "    exit 128\n"
        "  fi\n"
        '  prev="$a"\n'
        "done\n"
        f"exec {real} \"$@\"\n",
        encoding="utf-8")
    (shim / "git").chmod(0o755)

    _truncate_memory(vault)
    proc = _commit(vault, "pipeline: pre-flight", env=_env(vault, str(shim)))
    assert proc.returncode == 0, proc.stderr
    assert TOKEN_PREFIX not in proc.stderr, (
        f"rev-parse could not answer, yet a token was printed: {proc.stderr}")
    # And the run is still a normal commit with a normal report: silence about the sha
    # is not a failed run, and the tail a job copies is unchanged by the missing token.
    assert "unattributed dirty state:" in proc.stderr, proc.stderr
    assert _git(vault, "show", "--format=", "--name-only", "HEAD").split() == [
        "lloyd/MEMORY.md"], "the commit itself did not land"


# ---------------------------------------------------------------------------
# The control: the token is what makes the loop able to fail.
# ---------------------------------------------------------------------------

def test_a_head_bound_loop_is_blind_where_the_token_bound_one_refuses(vault):
    """Same fixture, same truncation, two bindings.

    The wrapper commits the truncation — that is what a pre-flight snapshot does, and
    the skill's carve-out forbids refusing it. A loop binding the post-commit HEAD then
    reads `lloyd/MEMORY.md` at the commit that already holds the short version: 2 lines
    against 2 lines, and no finding. The loop binding the printed token reads it at the
    parent: 5 against 2, and refuses. This node is the mechanism; the node below is the
    claim that the skill uses it.
    """
    _truncate_memory(vault)
    proc = _commit(vault, "nightly-reflection: pre-flight", paths=["lloyd/"])
    assert proc.returncode == 0, proc.stderr
    token = _tokens(proc.stderr)[0][len(TOKEN_PREFIX):]

    bound = subprocess.run(["bash", "-c", _shrink_loop(token)], capture_output=True,
                           text=True, cwd=str(vault), timeout=120)
    assert bound.returncode == 0, bound.stderr
    assert "REFUSE: lloyd/MEMORY.md shrank 5 → 2" in bound.stdout, bound.stdout

    head = _git(vault, "rev-parse", "HEAD").strip()
    blind = subprocess.run(["bash", "-c", _shrink_loop(head)], capture_output=True,
                           text=True, cwd=str(vault), timeout=120)
    assert "REFUSE" not in blind.stdout, (
        "the HEAD-bound loop was expected to be blind on this fixture, so a REFUSE here "
        "means the fixture is not the incident it claims to be: " + blind.stdout)


# ---------------------------------------------------------------------------
# Clause 3 of #5184: SOUL.md is exercised, which is what makes the widening load-bearing.
# ---------------------------------------------------------------------------

def test_a_soul_md_shrink_refuses_by_name_where_the_head_bound_loop_says_nothing(vault):
    """Only `lloyd/SOUL.md` moves, 4 lines to 2: the token-bound loop prints
    `REFUSE: lloyd/SOUL.md shrank 4 → 2`, and the same fixture HEAD-bound prints no REFUSE.

    Before #5143's `26de5cd9b` gave the shipped loop a fourth path, no node in this file
    wrote to SOUL.md at all, and the drift that item filed left the fixture still without
    it: a truncation of one of the four files the chain guards was reported by nothing and
    the suite stayed green. Truncating MEMORY.md instead, or dropping SOUL.md back out of
    the fixture, both turn this node red — which is why the finding is asserted by file
    name and not as a bare `REFUSE`.

    It reads no vault path, so the gate's `-m "not live_vault"` selection keeps it as
    graded evidence; the nodes that read `~/obsidian` cannot be.
    """
    _truncate_soul(vault)
    proc = _commit(vault, "dream-consolidation: fold SOUL.md", paths=["lloyd/"])
    assert proc.returncode == 0, proc.stderr
    token = _tokens(proc.stderr)[0][len(TOKEN_PREFIX):]

    bound = subprocess.run(["bash", "-c", _shrink_loop(token)], capture_output=True,
                           text=True, cwd=str(vault), timeout=120)
    assert bound.returncode == 0, bound.stderr
    assert "REFUSE: lloyd/SOUL.md shrank 4 → 2" in bound.stdout, bound.stdout
    assert "REFUSE: lloyd/MEMORY.md" not in bound.stdout, (
        "MEMORY.md was not touched on this fixture, so a finding for it is the loop "
        "comparing a file to itself: " + bound.stdout)

    head = _git(vault, "rev-parse", "HEAD").strip()
    blind = subprocess.run(["bash", "-c", _shrink_loop(head)], capture_output=True,
                           text=True, cwd=str(vault), timeout=120)
    assert "REFUSE" not in blind.stdout, (
        "the HEAD-bound loop folded this shrink in and must report nothing; a REFUSE here "
        "means the commit under test did not actually carry it: " + blind.stdout)


# ---------------------------------------------------------------------------
# Clause 5: the skill's loop is the token-bound one, and runs non-vacuously.
# ---------------------------------------------------------------------------

@pytest.mark.live_vault
def test_the_signals_skill_binds_its_shrink_loop_to_the_token(vault):
    """`skills/nightly-reflection-signals/SKILL.md` binds `PRE` to the wrapper's printed
    token, keeps the `REFUSE: <file> shrank <head> → <live>` comparison, and reports the
    fixture's truncation instead of printing nothing.

    The block is read from the live skill and EXECUTED, with two literals rebound to the
    fixture — the vault path and the capture path, both of which name real shared files
    this test must not write to — so what runs is the instruction the nightly job
    follows, not this file's paraphrase of it. Its exit status is deliberately not
    asserted: the loop's last command is a `[ ... ] && echo`, which is 1 on the normal
    no-finding answer, so the finding is in its stdout. Stderr IS asserted, and empty.

    What a curated path missing from the working tree now does, since vault `6432c9e75`
    put `|| echo 0` on the shipped leg's `wc -l`, is fail CLOSED and visibly: the live
    count reads 0 against the count at the binding, so the loop prints a named
    `REFUSE: <path> shrank <head> → 0` on stdout and writes 0 bytes to stderr. It no
    longer dies at the arithmetic test and prints nothing.

    That is why the stderr assertion below is no longer the set-parity guard it used to
    be. A fixture missing one of the four curated paths now surfaces as a spurious extra
    `REFUSE` line with CLEAN stderr, and nothing here forbids an extra `REFUSE` naming a
    path the fixture does not hold — so parity between the fixture's set and every live
    copy of the list rests on
    `test_every_live_copy_of_the_curated_set_names_the_files_the_loop_walks`, not on this
    assertion. What this assertion still catches is a command in the block failing for
    some other reason: a `cd` that cannot land, a `git` that cannot answer, a token
    capture that never happened.
    """
    text = LIVE_SKILL.read_text(encoding="utf-8")
    blocks = [b for b in re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
              if "REFUSE:" in b]
    assert len(blocks) == 1, (
        f"expected exactly one shrink loop in the skill, found {len(blocks)}")
    block = blocks[0]
    assert TOKEN_PREFIX in block, block
    assert "$(git rev-parse HEAD)" not in block, (
        f"the loop still asks the agent to remember a binding: {block}")
    assert "${PRE:-HEAD}" not in block, (
        f"the loop still falls back to the moving ref: {block}")
    assert 'echo "REFUSE: $f shrank $head → $live"' in block, block

    _truncate_memory(vault)
    cap = vault.parent / "nrs-preflight.txt"
    proc = _commit(vault, "nightly-reflection: pre-flight")
    assert proc.returncode == 0, proc.stderr
    cap.write_text(proc.stdout + proc.stderr, encoding="utf-8")

    script = (block.replace("~/obsidian", str(vault))
                  .replace("/tmp/nrs-preflight.txt", str(cap)))
    run = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         timeout=120, env={"PATH": "/usr/bin:/bin:/usr/local/bin",
                                           "HOME": str(vault.parent)})
    assert "shrink loop NOT RUN" not in run.stdout, run.stdout
    assert "REFUSE: lloyd/MEMORY.md shrank 5 → 2" in run.stdout, run.stdout
    # The stdout assertion above is the finding; this one is the shell-error tripwire for
    # the block itself. It used to be the proof that the loop ran over every file it names:
    # a four-path loop against a fixture holding three files satisfied the stdout assertion
    # while bash reported the missing file on stderr — the exact zero-finding green this
    # instrument was filed against. Since vault 6432c9e75 shipped the `|| echo 0` the
    # missing path prints a REFUSE line with clean stderr instead, so that guarantee moved
    # to test_every_live_copy_of_the_curated_set_names_the_files_the_loop_walks.
    assert run.stderr == "", (
        "the shipped loop wrote to stderr against the fixture, so something in the block "
        "itself failed — the shipped `|| echo 0` means a curated path absent from the "
        "working tree gets here with 0 bytes and a REFUSE line on stdout, so read this as "
        "a `cd`, a `git` or the token capture misbehaving, not as a missing curated path "
        f"(parity of the file set is the parity node's job): {run.stderr!r}")


# ---------------------------------------------------------------------------
# Clause 5 of #5184: every live copy of the curated set walks the fixture's set.
# ---------------------------------------------------------------------------

MAINTENANCE_SKILL = (Path.home() / "obsidian" / "skills" / "nightly-vault-maintenance"
                     / "SKILL.md")
CLOBBER_NOTE = (Path.home() / "obsidian" / "knowledge" / "software"
                / "memory-md-clobber-2026-09-10.md")


@pytest.mark.live_vault
def test_every_live_copy_of_the_curated_set_names_the_files_the_loop_walks():
    """The shipped fenced loop, the maintenance skill's curated-set parenthetical and the
    clobber note's `for f in` line each name exactly the set `CURATED` gives the fixture.

    Three prose copies of one list, and no instrument comparing them: that is how #5143's
    landing left the shipped leg with a fourth path while this test's loop kept three, and
    how #5157 then widened two of the vault copies while the test stayed behind. Both vault
    copies are four-path already (#5157's `1feea222f`), so on today's tree the only set
    this node can catch out of step is the fixture's own — it is the guard against the next
    half-landing, not a report of a current one.

    The fenced loop is the canonical copy. The same file carries a second, inline-prose
    twin of the loop in its standing-non-findings section, outside any ```bash fence; this
    node does not parse it, because the fenced block is the one the nightly job is told to
    run and the filter that finds it asserts exactly one fenced loop.

    Marked `live_vault`: it reads `~/obsidian`, which no round under test controls, and the
    automod gate deselects it with `-m "not live_vault"` (pytest.ini) for the same reason
    the node above is — so this is a reporting copy on a tree a nightly job can rewrite.
    """
    fixture = set(CURATED)
    shipped = _refuse_loop_files(LIVE_SKILL.read_text(encoding="utf-8"),
                                 "skills/nightly-reflection-signals/SKILL.md")
    note = _refuse_loop_files(CLOBBER_NOTE.read_text(encoding="utf-8"),
                              "knowledge/software/memory-md-clobber-2026-09-10.md")
    parens = re.findall(r"curated loaded-memory file\s*\(([^)]*)\)",
                        MAINTENANCE_SKILL.read_text(encoding="utf-8"), re.DOTALL)
    assert len(parens) == 1, (
        f"expected one curated-set parenthetical in the maintenance skill, found "
        f"{len(parens)}; the prose this parses has moved")
    named = {p.strip().strip("`") for p in parens[0].split(",")}

    assert shipped == fixture, (
        f"shipped loop names {sorted(shipped)}, fixture names {sorted(fixture)}: a loop "
        "widened or shrunk without the other walks a file set nothing pins")
    assert note == fixture, (
        f"the clobber note names {sorted(note)}, fixture names {sorted(fixture)}")
    assert named == fixture, (
        f"the maintenance skill names {sorted(named)}, fixture names {sorted(fixture)}")

