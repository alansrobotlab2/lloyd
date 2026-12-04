"""The vault pre-commit hook refuses an off-set knowledge/ `type` (#1512) and a bad ledger commit (#4863).

Driven through real git in a scratch repo with `core.hooksPath` pointed at the
tracked hook, which is how production installs it — so what is pinned is the
refusal a plain `git commit` meets, not a function call.

#4863 added the second rule and it is the reason the harness has to be real git:
the two job doors (`scripts/util/vault-commit.sh`, `scripts/automod/vault_round.py`)
each have their own commit, and the route that landed the orphan rows at vault
`f39224e4d` was a plain `git commit` that reached neither. The verdict is the
matcher's (`scripts/util/ledger_strand_findings.findings`), so the anchors these
nodes write are the instrument's own `anchor_of`, never a hand-copied 60 characters.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "scripts" / "vault" / "hooks"

pytestmark = pytest.mark.skipif(not Path("/usr/bin/python3").exists() or shutil.which("git") is None,
                                reason="needs /usr/bin/python3 and git")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


#: The instrument the matcher itself reads its definitions from, loaded the same way.
ML = _load("memory_ledger_for_hook_test", ROOT / "scripts" / "memory" / "memory_ledger.py")

MEMORY_REL = "lloyd/MEMORY.md"
LEDGER_REL = "lloyd/memory/memory-md-ledger.md"
FRONT = "---\ntype: note\ntimestamp: '2026-01-05T00:00:00'\n---\n"

# Mirrors `tests/test_vault_commit_ledger_rung.py`'s vault: two lines whose rows are
# live, one line that never had a row, and one row whose line is ALREADY gone at HEAD.
# That last one is the pre-existing orphan, and it is what proves a clean commit stays
# clean for the right reason — the readings are diff-relative, so a defect this commit
# did not create is nobody's blocking condition (#2415's withheld ruling 2).
KEEP = ("- [project] (2026-01-02) **A stored command whose root moved** — a stored "
        "argv naming the old root returns a clean non-answer -> topics/a-stored-command\n")
GONE = ("- [feedback] (2026-01-03) **Never re-apply the merge** — the three names stay "
        "distinct -> topics/entity-resolution\n")
DEAD_ANCHOR = ML.anchor_of("- [project] (2025-12-31) **A row whose index line was "
                           "removed by an earlier commit** -> topics/dead\n")


def _row(anchor: str, date: str = "2026-01-05") -> str:
    """One row in the shipped shape: `- [tag] (date) anchor: <a> | why: …`."""
    return (f"- [project] ({date}) anchor: {anchor} | why: fixture row | "
            f"origin: fixture | retire_when: never | check: `true` | "
            f"checked: {date} (fixture)\n")


def _git(repo: Path, *args: str,
         env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    env.update(env_extra or {})
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)


def _stage(repo: Path, rel: str, type_value: str | None) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    fm = f"---\ntitle: x\ntype: {type_value}\n---\n" if type_value is not None else "---\ntitle: x\n---\n"
    p.write_text(fm + "body\n")
    _git(repo, "add", rel)


@pytest.fixture
def vault(tmp_path):
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.hooksPath", str(HOOKS))
    return repo


@pytest.fixture
def ledger_vault(tmp_path):
    """A vault with the loaded index and its ledger COMMITTED, and hooks pointed here.

    A base commit is not decoration: both readings are diff-relative and one of them
    needs a HEAD to diff against, so without it a refusal could be read as a bug in the
    fixture rather than in the commit.
    """
    repo = tmp_path / "ledger-vault"
    (repo / "lloyd" / "memory").mkdir(parents=True)
    (repo / "backlog").mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.hooksPath", str(HOOKS))
    (repo / MEMORY_REL).write_text(FRONT + "# Index\n\n" + KEEP + GONE + "\nSee `topics/`.\n")
    (repo / LEDGER_REL).write_text(FRONT + "# MEMORY.md ledger\n\n"
                                   + _row(ML.anchor_of(KEEP)) + _row(ML.anchor_of(GONE))
                                   + _row(DEAD_ANCHOR))
    (repo / "backlog" / "9-item.md").write_text("---\nstatus: draft\n---\n# item\n")
    _git(repo, "add", "-A")
    base = _git(repo, "commit", "-qm", "base")
    assert base.returncode == 0, base.stderr
    return repo


def _commit_ledger_row(repo: Path, anchor: str) -> subprocess.CompletedProcess:
    """Append one row with `anchor` to the ledger, stage it, and really commit."""
    with (repo / LEDGER_REL).open("a") as fh:
        fh.write(_row(anchor, date="2026-01-06"))
    _git(repo, "add", LEDGER_REL)
    return _git(repo, "commit", "-qm", "adds a ledger row")


def _stderr_lines(result: subprocess.CompletedProcess) -> list[str]:
    return result.stderr.splitlines()



def test_the_hook_is_executable():
    assert os.access(HOOKS / "pre-commit", os.X_OK)


def test_a_retired_spelling_in_knowledge_is_refused_by_name(vault):
    _stage(vault, "knowledge/software/a.md", "note")
    r = _git(vault, "commit", "-qm", "x")
    assert r.returncode != 0
    assert "knowledge/software/a.md" in r.stderr and "'note'" in r.stderr and "`notes`" in r.stderr
    assert _git(vault, "rev-parse", "--verify", "HEAD").returncode != 0  # nothing committed


def test_a_canonical_type_commits(vault):
    _stage(vault, "knowledge/software/a.md", "notes")
    assert _git(vault, "commit", "-qm", "x").returncode == 0


def test_outside_knowledge_and_absent_types_are_not_its_business(vault):
    _stage(vault, "projects/a.md", "note")
    _stage(vault, "knowledge/b.md", None)
    assert _git(vault, "commit", "-qm", "x").returncode == 0


def test_the_staged_bytes_are_judged_not_the_working_tree(vault):
    _stage(vault, "knowledge/a.md", "note")
    (vault / "knowledge/a.md").write_text("---\ntype: notes\n---\nfixed on disk, not staged\n")
    assert _git(vault, "commit", "-qm", "x").returncode != 0


# --------------------------------------------------------------------------- #
# #4863 — the third door. A plain `git commit` now meets the same matcher the two
# job doors run: the route that landed the orphan rows at vault f39224e4d reached
# neither `vault-commit.sh` nor `vault_round.py::land()`.
# --------------------------------------------------------------------------- #

def test_an_absent_taxonomy_fails_open_loudly(tmp_path):
    # A broken lloyd checkout must not freeze the vault, but a skipped check may not
    # read as a clean one either — so it has to be SAID, not silently allowed.
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q")
    hooks_dir = tmp_path / "shadow" / "scripts" / "vault" / "hooks"
    hooks_dir.mkdir(parents=True)
    shutil.copy2(HOOKS / "pre-commit", hooks_dir / "pre-commit")
    (hooks_dir.parent / "__init__.py").write_text("")   # scripts/vault exists, taxonomy does not
    _git(repo, "config", "core.hooksPath", str(hooks_dir))
    _stage(repo, "knowledge/software/x.md", "note")
    r = _git(repo, "commit", "-qm", "x")
    assert r.returncode == 0, r.stderr
    assert "skipped" in r.stderr.lower(), r.stderr


def _shadow_lloyd(tmp_path, *, with_matcher: bool, with_instrument: bool) -> Path:
    """A lloyd checkout with the real hook but a hole where the matcher's reader lives.

    The holes are the only way to reach the two fail-open arms as they occur in
    production — `ImportError` when `scripts/util/ledger_strand_findings.py` is not in
    the tree the hook points at, and `why_unread` when the matcher loads but its ledger
    instrument is missing (`ledger_strand_findings.py:183`). Nothing is patched: the
    hook, the taxonomy and the matcher it does have are the real files, so the message
    under test is the one the real code produces.
    """
    shadow = tmp_path / "shadow-lloyd"
    for pkg in ("scripts", "scripts/vault", "scripts/util", "scripts/vault/hooks"):
        (shadow / pkg).mkdir(parents=True, exist_ok=True)
        (shadow / pkg / "__init__.py").write_text("")
    shutil.copy2(HOOKS / "pre-commit", shadow / "scripts/vault/hooks/pre-commit")
    for name in ("okf_taxonomy.py", "okf_stranded.py"):
        shutil.copy2(ROOT / "scripts" / "vault" / name, shadow / "scripts/vault" / name)
    # The matcher's only top-level app import is `app.paths`, whose own imports reach
    # the rest of the package; copying the top level is what makes it importable
    # without pulling the whole tree into every fixture.
    (shadow / "app").mkdir()
    (shadow / "app" / "__init__.py").write_text("")
    for mod in sorted((ROOT / "app").glob("*.py")):
        if mod.name != "__init__.py":
            shutil.copy2(mod, shadow / "app" / mod.name)
    if with_matcher:
        shutil.copy2(ROOT / "scripts/util/ledger_strand_findings.py",
                     shadow / "scripts/util/ledger_strand_findings.py")
    if with_instrument:
        (shadow / "scripts/memory").mkdir(exist_ok=True)
        (shadow / "scripts/memory/__init__.py").write_text("")
        shutil.copy2(ROOT / "scripts/memory/memory_ledger.py",
                     shadow / "scripts/memory/memory_ledger.py")
    return shadow


def _base_ledger_repo(root: Path) -> Path:
    """A committed base: index with one loaded line, ledger with its row."""
    (root / "lloyd" / "memory").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.hooksPath", str(HOOKS))
    (root / MEMORY_REL).write_text(FRONT + "# Index\n\n" + KEEP + "\nSee `topics/`.\n")
    (root / LEDGER_REL).write_text(FRONT + "# MEMORY.md ledger\n\n" + _row(ML.anchor_of(KEEP)))
    _git(root, "add", "-A")
    base = _git(root, "commit", "-qm", "base")
    assert base.returncode == 0, base.stderr
    return root


def _hook_lines(stderr: str) -> list[str]:
    """What the HOOK said, with `app.paths`' worktree notice removed.

    Importing the matcher imports `app.paths`, which warns when lloyd is checked out
    anywhere but the main tree — which is exactly where this suite and the gate's
    candidate venv run. The notice is not the hook speaking, and a production vault
    commit from the main checkout never prints it, so it is filtered rather than
    asserted around; everything left is the hook's own output.
    """
    return [ln for ln in stderr.splitlines()
            if not ln.startswith("app.paths is anchored to a git WORKTREE")]


def test_a_plain_commit_of_a_row_no_staged_line_yields_is_refused(ledger_vault):
    """Clause 1: the bypass that landed `f39224e4d` is now refused by the hook.

    The row's `anchor:` is the real line's first 58 characters — the typo shape the
    instrument was built for, and 58 is below `ML.ANCHOR_CHARS`, so no line yields it.
    The pre-existing orphan row at HEAD is not what refuses this commit: both readings
    are diff-relative, which is why the base commit was clean with it present.
    """
    before = _git(ledger_vault, "rev-parse", "HEAD").stdout.strip()
    r = _commit_ledger_row(ledger_vault, ML.anchor_of(KEEP)[:58])
    assert r.returncode != 0, (
        "a plain git commit landed a row no staged line yields — the third door is open")
    said = "\n".join(_hook_lines(r.stderr))
    assert "ANCHORLESS LEDGER ROW REFUSED" in said, said
    assert "lloyd/memory/memory-md-ledger.md" in said, said
    assert "anchor_of" in said, f"a refusal must name the repair, not just the no: {said}"
    assert "Nothing is unstaged and nothing is committed" in said, said
    assert _git(ledger_vault, "rev-parse", "HEAD").stdout.strip() == before, "committed anyway"
    assert _git(ledger_vault, "status", "--porcelain").stdout.strip() == f"M  {LEDGER_REL}", (
        "the refusal must leave the staged row staged, not unstage it: "
        + _git(ledger_vault, "status", "--porcelain").stdout)


def test_a_commit_removing_a_loaded_line_and_leaving_its_row_is_refused(ledger_vault):
    """Clause 2: the strand reading, taken from the matcher rather than restated.

    Not clause 1 with the files swapped: here no row is added at all, so a hook that
    only knew the row-anchor rule would pass it. It refuses because `findings()` said
    `LEDGER STRAND REFUSED` — one rule, three doors, no second implementation to drift
    from the first (#2468).
    """
    before = _git(ledger_vault, "rev-parse", "HEAD").stdout.strip()
    text = (ledger_vault / MEMORY_REL).read_text().replace(KEEP, "")
    (ledger_vault / MEMORY_REL).write_text(text)     # the row for KEEP stays live
    _git(ledger_vault, "add", MEMORY_REL)
    r = _git(ledger_vault, "commit", "-qm", "retire an index line, leave its row")
    assert r.returncode != 0, (
        "a loaded line was deleted with its row live and the plain-commit door said yes")
    said = "\n".join(_hook_lines(r.stderr))
    assert "LEDGER STRAND REFUSED" in said, said
    assert "LEDGER ROW ANCHOR REFUSED" not in said, "no row was added here"
    assert _git(ledger_vault, "rev-parse", "HEAD").stdout.strip() == before
    assert _git(ledger_vault, "status", "--porcelain").stdout.strip() == f"M  {MEMORY_REL}"


def test_a_paired_write_commits_and_an_unrelated_commit_says_nothing(ledger_vault):
    """Clause 3: the lawful write is lawful, and a clean commit stays quiet about it.

    Two things a refusal-prone door can get wrong, pinned together: refusing the
    paired write — a job landing a row and its index line in one commit is the normal
    case, and a door that blocks it gets bypassed with `--no-verify` within a day — and
    printing ledger noise on a commit that has no ledger in it, which at three ledger
    commits a week would make the signal worthless.
    """
    new = ("- [project] (2026-01-07) **A third loaded line** — its row arrives in the "
           "same commit -> topics/a-third-line\n")
    (ledger_vault / MEMORY_REL).write_text(
        (ledger_vault / MEMORY_REL).read_text().rstrip("\n") + "\n" + new + "\nSee `topics/`.\n")
    with (ledger_vault / LEDGER_REL).open("a") as fh:
        fh.write(_row(ML.anchor_of(new), date="2026-01-07"))
    _git(ledger_vault, "add", MEMORY_REL, LEDGER_REL)
    r = _git(ledger_vault, "commit", "-qm", "paired write")
    assert r.returncode == 0, f"the lawful paired write was refused: {r.stderr}"
    assert _hook_lines(r.stderr) == [], f"a lawful write was talked about: {r.stderr!r}"
    assert _git(ledger_vault, "rev-list", "--count", "HEAD").stdout.strip() == "2"

    (ledger_vault / "backlog" / "10-item.md").write_text("---\nstatus: draft\n---\n# item\n")
    _git(ledger_vault, "add", "backlog/10-item.md")
    r2 = _git(ledger_vault, "commit", "-qm", "touches neither ledger nor knowledge/")
    assert r2.returncode == 0, r2.stderr
    assert _hook_lines(r2.stderr) == [], f"a clean commit printed: {r2.stderr!r}"


def test_an_unreadable_matcher_skips_loudly_and_a_clean_read_says_nothing(tmp_path):
    """Clause 4: both fail-open arms SAY they skipped; a clean read never prints it.

    Each skip commit stages a row that WOULD be refused (the 58-character anchor of the
    keeper line), so a pass here can only mean the instrument was blind — not that the
    commit was lawful. Exit 0 is the pinned behaviour: a vault that cannot be committed
    because lloyd's own tree is missing is the worse failure, which is exactly why the
    skip has to be audible. The third block runs the SAME commit against the real tree:
    refused, and with no skip line anywhere.
    """
    row_anchor = ML.anchor_of(KEEP)[:58]

    for label, shadow in (
            ("module missing", _shadow_lloyd(tmp_path / "a", with_matcher=False,
                                             with_instrument=True)),
            ("instrument missing", _shadow_lloyd(tmp_path / "b", with_matcher=True,
                                                 with_instrument=False))):
        repo = _base_ledger_repo(tmp_path / f"v-{label.split()[0]}")
        _git(repo, "config", "core.hooksPath", str(shadow / "scripts/vault/hooks"))
        r = _commit_ledger_row(repo, row_anchor)
        assert r.returncode == 0, f"{label}: the skip arm refused the commit: {r.stderr}"
        skip = [ln for ln in _stderr_lines(r)
                if ln.startswith("vault pre-commit: ledger CHECK SKIPPED (")]
        assert len(skip) == 1, f"{label}: expected one SKIPPED line, got {r.stderr!r}"

    real = _base_ledger_repo(tmp_path / "c" / "vault")
    r3 = _commit_ledger_row(real, row_anchor)
    assert r3.returncode != 0, "the same row went through on a tree that CAN read it"
    assert "CHECK SKIPPED" not in r3.stderr, r3.stderr


def test_the_hook_docstring_names_the_door_it_closes_and_where_hooks_really_live():
    """Clause 5: the ruling that `.git/hooks` is where a hook gets installed is false.

    `core.hooksPath` points at this tracked directory, so git never reads
    `~/obsidian/.git/hooks/` — which is why that directory holds only `*.sample`, and
    why the owed-check that asked for an install there ruled it a silent no-op. Without
    this paragraph the next session re-proposes the install, and a hook that never runs
    is worse than none: everyone believes the door is shut.
    """
    doc = (HOOKS / "pre-commit").read_text().split('"""')[1]
    assert "core.hooksPath" in doc
    assert ".git/hooks" in doc
    assert "f39224e4d" in doc, "the incident this door exists for must be named"
    assert "fails open" in doc.lower() or "failing open" in doc.lower()

