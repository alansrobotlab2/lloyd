"""Round worktrees.

Layout is dictated by the isolation model: the worktree must live at
`<round>/home/lloyd` so that `HOME=<round>/home` makes `Path.home()/"lloyd"`
and `app.paths.LLOYD_HOME` the same directory. It must be a real directory,
not a symlink — `app/paths.py` calls `.resolve()`.

A worktree shares the live repo's object store (19 MB, 555 tracked files), so
creating one is cheap and a commit made inside it is immediately reachable
from the live repo. That is what lets landing be a pure fast-forward with no
fetch and no push.

`main` is checked out in the live tree, and git refuses to check out the same
branch twice, so every round gets its own `automod/<round_id>` branch.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent
WORK_ROOT = Path.home() / "lloyd-work"


def git(repo: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=timeout, check=False)


#: One path component, starting with a letter or digit. Every id the loop mints
#: (`SM_<stamp>`, `review_<label>`) fits; nothing that could name a directory
#: other than a child of `WORK_ROOT` does.
_ROUND_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def valid_round_id(round_id: object) -> bool:
    """True when `round_id` names exactly one child of `WORK_ROOT`.

    `round_dir` is where a round id becomes a path, and `remove` hands that
    path to `rmtree`. `Path("~/lloyd-work") / ""` is the work root itself (every
    open round), `/ ".."` is `$HOME`, `/ "../lloyd"` is production, and an
    absolute id replaces the root outright — and the id arrives from a tool
    argument nothing validates. The 2026-09-29 rule (never delete a path you
    computed) is kept here by refusing to compute one from such an id.
    """
    return isinstance(round_id, str) and bool(_ROUND_ID_RE.fullmatch(round_id))


def round_dir(round_id: str) -> Path:
    if not valid_round_id(round_id):
        raise ValueError(f"not a round id: {round_id!r}")
    return WORK_ROOT / round_id


def worktree_path(round_id: str) -> Path:
    return round_dir(round_id) / "home" / "lloyd"


def round_home(round_id: str) -> Path:
    """`HOME` for a child process that runs CANDIDATE code.

    The layout in this module's docstring exists for exactly this and nothing
    else set it. With `HOME=<round>/home`, `Path.home()/"lloyd"` and
    `app.paths.LLOYD_HOME` are the same directory — the worktree — so a test
    that resolves its tree off `Path.home()` addresses the candidate.

    Until 2026-09-22 `gate._child_env` handed every child the real home, so the
    redirection this layout was built to provide was never actually applied: a
    candidate test that deleted `Path.home()/"lloyd"` deleted production, and on
    that day something did — the whole tree, `.git`, `.venvs`, `qmd`, the model
    weights, in about 35 seconds. `Path.home()` is the name the isolation turns
    on; `LLOYD_HOME` was already safe because `app/paths.py` resolves it from
    `__file__`.
    """
    return round_dir(round_id) / "home"


#: Never linked into a round's home. `lloyd` is the worktree itself, and it must
#: stay a real directory — `app/paths.py` calls `.resolve()`, and a symlink here
#: would resolve straight back to production, silently undoing the redirection.
#: `lloyd-data` is production's runtime data (sessions, workers.db, logs); a
#: round gets an empty one of its own, which `round_data_root` names.
HOME_LINK_SKIP = frozenset({"lloyd", "lloyd-data"})


def round_data_root(round_id: str) -> Path:
    """The round's own data root: `<round>/home/lloyd-data`, never production's.

    What `LLOYD_DATA` is set to for every rung that runs candidate code, so a
    candidate's `sessions/`, `workers.db` and logs land beside its worktree —
    the isolation a data dir inside the tree used to give for free.
    """
    return round_home(round_id) / "lloyd-data"


def ensure_round_home(round_id: str) -> Path:
    """Make `<round>/home` usable as a home, and return it.

    A directory holding only a checkout is not a home. The vault
    (`~/obsidian`), `~/.gitconfig`, and the caches every tool writes all live in
    the real one and are genuinely shared, so every entry but `lloyd` is
    symlinked across. Symlinks rather than copies because the goal is
    redirecting ONE name, not isolating the machine — and because `shutil.rmtree`
    refuses a symlink to a directory, so the same farm that keeps the vault
    readable also makes `rmtree(Path.home() / "obsidian")` raise instead of run.

    Raises if the redirection cannot be proved, because the caller's fallback is
    the real home and that has to be a decision somebody recorded rather than a
    thing that quietly happened.
    """
    wt = worktree_path(round_id)
    if not wt.is_dir():
        raise RuntimeError(f"no worktree at {wt} — cannot build a round home")
    home = round_home(round_id)
    home.mkdir(parents=True, exist_ok=True)
    real = Path.home()
    for entry in sorted(real.iterdir()):
        if entry.name in HOME_LINK_SKIP:
            continue
        link = home / entry.name
        # `is_symlink()` as well as `exists()`: a link whose target has gone is
        # still an entry, and `symlink_to` on top of it raises FileExistsError.
        if link.is_symlink() or link.exists():
            continue
        try:
            link.symlink_to(entry)
        except OSError:
            # One unlinkable entry is a missing convenience; failing the whole
            # farm over it would return the caller to the real home, which is
            # the outcome this exists to prevent.
            pass
    round_data_root(round_id).mkdir(parents=True, exist_ok=True)
    resolved = (home / "lloyd").resolve()
    if resolved != wt.resolve():
        raise RuntimeError(
            f"round home is not redirecting: {home / 'lloyd'} resolves to "
            f"{resolved}, expected {wt.resolve()}")
    return home


def create(round_id: str, base: str = "HEAD", repo: Path | None = None) -> Path:
    """Create `<work>/<round_id>/home/lloyd` on branch `automod/<round_id>`."""
    repo = repo or LIVE_ROOT
    wt = worktree_path(round_id)
    wt.parent.mkdir(parents=True, exist_ok=True)
    branch = f"automod/{round_id}"
    r = git(repo, "worktree", "add", "-q", "-b", branch, str(wt), base)
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {r.stderr.strip()[:400]}")
    return wt


def branch_exists(repo: Path, branch: str) -> bool:
    return git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0


def create_from_branch(round_id: str, branch: str, repo: Path | None = None) -> Path:
    """Create the round's worktree on a NEW branch that starts where `branch`
    left off — the resume path for a round the review rung sent back. The
    caller rebases onto live HEAD immediately and deletes the old branch."""
    repo = repo or LIVE_ROOT
    wt = worktree_path(round_id)
    wt.parent.mkdir(parents=True, exist_ok=True)
    r = git(repo, "worktree", "add", "-q", "-b", f"automod/{round_id}", str(wt), branch)
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add from {branch} failed: {r.stderr.strip()[:400]}")
    return wt


def delete_branch(repo: Path, branch: str) -> bool:
    return git(repo, "branch", "-D", branch).returncode == 0


def changed_paths(worktree: Path, base: str) -> list[str]:
    """Repo-relative paths changed between `base` and the worktree's HEAD.

    `--no-renames` is the point, as in `vet.py`: with rename detection on, a
    `git mv` lists only the destination, and this list is what the scope fence
    (`spec.classify`), the drill decision and the removed-tests check read.
    `git mv config.yaml app/old.yaml` showed one allowed path; a protected file
    renamed to an allowed name landed with no drill; a failing test moved out of
    `tests/` was not a removed test. A rename is a delete and an add, and both
    sides are judged.
    """
    r = git(worktree, "diff", "--name-only", "--no-renames", f"{base}...HEAD")
    if r.returncode != 0:
        return []
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def head(worktree: Path) -> str | None:
    r = git(worktree, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def squash_onto(worktree: Path, base: str, message: str, *,
                keep_ref: str = "") -> tuple[str | None, str]:
    """Collapse `base..HEAD` of the worktree's branch into ONE commit on `base`.

    `(new_sha, detail)`; `new_sha` is None when nothing was changed, and the
    branch is then exactly as it was. The promoter calls this after the last
    gate and before the fast-forward, so `main` gets one commit per landing
    instead of the round's working history (#1204 put eight on it). Three
    things make that safe to do after the gate rather than before it:

    - **The tree is proved identical.** The new commit's tree is compared with
      the gated HEAD's; any difference resets the branch back and returns None.
      What was tested is what lands, byte for byte — only its history differs.
    - **Only a linear branch on top of `base`.** Anything else could not have
      fast-forwarded either, and is left for that refusal to report.
    - **The working history is kept**, under `keep_ref` (a ref outside
      `refs/heads`, so it never shows in a branch list and gc never takes it).

    A single-commit branch is left alone: there is nothing to squash, and
    rewriting it would change a sha the gate recorded for no gain.

    The commit is built from the gated HEAD's own tree with `commit-tree` and
    the branch moved with `update-ref` (2026-12-23 landing review, finding 9):
    neither reads the index or the working directory, so an uncommitted file
    in the worktree can neither be swept into what lands nor stop the squash.
    It used to (`reset --soft` + `commit` needed a clean tree), the squash and
    the reword were then both skipped, and #5339 failed its landing on a
    foreign co-author line the reword would have removed.
    """
    old = head(worktree)
    if not old:
        return None, "no HEAD"
    if git(worktree, "merge-base", "--is-ancestor", base, old).returncode != 0:
        return None, f"{base[:8]} is not an ancestor of the branch"
    count = git(worktree, "rev-list", "--count", f"{base}..{old}")
    if count.returncode != 0 or int(count.stdout.strip() or 0) < 2:
        return None, "one commit or none: nothing to squash"
    old_tree = git(worktree, "rev-parse", f"{old}^{{tree}}").stdout.strip()
    # The history is kept BEFORE the branch moves, so no kill can leave the
    # round's commits reachable only through the reflog.
    prior = git(worktree, "rev-parse", "-q", "--verify", keep_ref).stdout.strip() if keep_ref else ""
    if keep_ref and git(worktree, "update-ref", keep_ref, old).returncode != 0:
        return None, f"could not write {keep_ref}; branch untouched"

    def _unkeep() -> None:
        if keep_ref:
            git(worktree, *(("update-ref", keep_ref, prior) if prior
                            else ("update-ref", "-d", keep_ref)))
    made = git(worktree, "commit-tree", old_tree, "-p", base, "-m", message)
    new = (made.stdout or "").strip() if made.returncode == 0 else ""
    new_tree = git(worktree, "rev-parse", f"{new}^{{tree}}").stdout.strip() if new else ""
    if not new or new == base or new_tree != old_tree:
        _unkeep()
        return None, (f"squash did not reproduce the gated tree "
                      f"({(made.stderr or '').strip()[:160]}); branch restored")
    # Compare-and-swap on the checked-out branch: only from `old`, and the
    # index and working tree are not touched.
    if git(worktree, "update-ref", "-m", "automod: squash at landing", "HEAD", new, old).returncode != 0:
        _unkeep()
        return None, "update-ref of the branch failed; branch restored"
    return new, f"squashed {count.stdout.strip()} commits ({old[:8]} → {new[:8]}), same tree"


def restore_branch(worktree: Path, gated: str) -> bool:
    """Put the worktree's branch back on `gated` (the head `gate.json` names)
    after a landing that rewrote it (squash, reword) failed before its merge.

    `update-ref` of HEAD: the index and the working tree are left alone, and
    after a squash or a reword they already hold `gated`'s tree, so the
    worktree reads clean exactly as it did when it was gated. Without this a
    failed fast-forward left the branch on the squashed sha, which no
    `gate.json` names, and the reaper read the round as never judged (the
    2026-12-23 landing review, finding 2). True when the branch is on `gated`.
    """
    if not gated:
        return False
    if head(worktree) == gated:
        return True
    git(worktree, "update-ref", "-m", "automod: restore the gated head", "HEAD", gated)
    return head(worktree) == gated


def reword_onto(worktree: Path, base: str, reword, *,
                keep_ref: str = "",
                author: tuple[str, str] | None = None) -> tuple[str | None, str]:
    """Rewrite the message of every commit in `base..HEAD` with `reword(msg)`.

    `(new_sha, detail)`; `new_sha` is None when no message changed or the
    rewrite was refused, and the branch is then exactly as it was. The
    promoter runs it on whatever `squash_onto` leaves alone — a single-commit
    round, or every commit when `squash` is off — because the model writes
    those messages, and one of them credited a stranger on GitHub (#1238's
    invented co-author, 2026-09-19). The squash's guarantees hold: each commit
    keeps its tree, its place in the chain and its authorship, and only its
    message changes; the final tree is proved identical to the gated one; the
    old history is kept under `keep_ref` unless something already holds it.

    `author` (name, email), when given, is also the author every commit must
    carry: a commit authored as anyone else is rewritten with it, its date
    kept. A round's model commits under whatever identity it types
    (`Lloyd <lloyd@localhost>` landed twice on 2026-09-26 after the credit
    fix), and a single-commit round skips the squash that would reset it.
    """
    old = head(worktree)
    if not old:
        return None, "no HEAD"
    if git(worktree, "merge-base", "--is-ancestor", base, old).returncode != 0:
        return None, f"{base[:8]} is not an ancestor of the branch"
    if git(worktree, "rev-list", "--count", "--merges", f"{base}..{old}").stdout.strip() != "0":
        return None, "branch has merge commits; left for the fast-forward to judge"
    listed = git(worktree, "rev-list", "--reverse", f"{base}..{old}")
    commits = (listed.stdout or "").split()
    if listed.returncode != 0 or not commits:
        return None, "no commits to reword"
    # No clean-tree requirement: every commit is built with `commit-tree` from
    # its own tree and the branch is moved with `update-ref`, neither of which
    # reads the index or the working directory (finding 9, as `squash_onto`).
    parent, changed = base, 0
    for sha in commits:
        meta = git(worktree, "log", "-1", "--format=%an%x00%ae%x00%aI%x00%B", sha).stdout
        name, email, date, msg = (meta.split("\0", 3) + ["", "", "", ""])[:4]
        msg = msg.rstrip("\n") + "\n"   # `log` pads %B; a stored message ends in one newline
        new_msg = reword(msg)
        if author and (name, email) != author:
            name, email = author
        elif new_msg == msg and not changed:
            parent = sha            # nothing rewritten below it yet: keep the gated sha
            continue
        changed += 1
        tree = git(worktree, "rev-parse", f"{sha}^{{tree}}").stdout.strip()
        env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
               "GIT_AUTHOR_DATE": date}
        made = subprocess.run(["git", "-C", str(worktree), "commit-tree", tree, "-p", parent,
                               "-F", "-"], input=new_msg, capture_output=True, text=True, env=env)
        parent = made.stdout.strip()
        if made.returncode != 0 or not parent:
            return None, f"commit-tree failed ({(made.stderr or '').strip()[:160]}); branch untouched"
    if not changed:
        return None, "every message and author already as wanted"
    old_tree = git(worktree, "rev-parse", f"{old}^{{tree}}").stdout.strip()
    if git(worktree, "rev-parse", f"{parent}^{{tree}}").stdout.strip() != old_tree:
        return None, "rewording did not reproduce the gated tree; branch untouched"
    if git(worktree, "update-ref", "-m", "automod: reword at landing", "HEAD", parent,
           old).returncode != 0:
        return None, "update-ref of the branch failed; branch untouched"
    if keep_ref and git(worktree, "rev-parse", "-q", "--verify", keep_ref).returncode != 0:
        git(worktree, "update-ref", keep_ref, old)
    return parent, f"reworded {changed} of {len(commits)} commit(s) ({old[:8]} → {parent[:8]}), same tree"


def is_clean(repo: Path) -> bool:
    r = git(repo, "status", "--porcelain")
    return r.returncode == 0 and not r.stdout.strip()


def commit_pending(worktree: Path, message: str) -> tuple[str | None, str]:
    """Commit everything uncommitted in a round's worktree: `(new_sha, detail)`.

    `new_sha` is None when there was nothing to commit or the commit failed,
    and `detail` says which. For the reaper, which gates a round whose turn
    stopped without gating (`autocode._gate_if_ungated`): the gate judges
    commits only, and the alternative — `abort` — runs `worktree remove
    --force`, which destroys exactly the edits a stalled turn left behind.
    `add -A` honours `.gitignore`, so caches and `graphify-out/` stay out.
    """
    r = git(worktree, "status", "--porcelain")
    if r.returncode != 0:
        return None, f"git status failed: {(r.stderr or '').strip()[:160]}"
    if not r.stdout.strip():
        return None, "nothing uncommitted"
    if git(worktree, "add", "-A").returncode != 0:
        return None, "git add -A failed"
    c = git(worktree, "commit", "-q", "--no-verify", "-m", message)
    if c.returncode != 0:
        return None, f"commit failed: {(c.stderr or c.stdout or '').strip()[:160]}"
    return head(worktree), f"committed {len(r.stdout.strip().splitlines())} uncommitted path(s)"


def dirty_paths(repo: Path, limit: int | None = None) -> list[str]:
    """Every path `git status` reports as modified or untracked.

    "live tree is dirty" sent round SM_20260909_081105 hunting: four tool
    calls to find the one uncommitted file, then half an hour polling for it
    to clear. The paths are one command away and belong in the refusal — and
    now in the decision too, because the gate and the promoter tolerate dirt
    that is disjoint from the round's own diff. A rename reports both sides.
    """
    r = git(repo, "status", "--porcelain")
    if r.returncode != 0:
        return []
    out: list[str] = []
    for ln in r.stdout.splitlines():
        if not ln.strip():
            continue
        entry = ln[3:].strip() if len(ln) > 3 else ln.strip()
        for part in entry.split(" -> "):
            part = part.strip().strip('"')
            if part and part not in out:
                out.append(part)
    return out[:limit] if limit else out


def rebase_onto(worktree: Path, onto: str, *, upstream: str | None = None) -> tuple[bool, str, list[str]]:
    """Rebase the round's branch onto `onto`. `(ok, detail, conflicting_paths)`.

    The tree is shared. A human commits to `main` while a round is open, and
    until 2026-09-09 that turned every later gate and every landing into a
    refusal — "something landed under you; abort and re-cut", which threw
    away the round's diff to reapply it by hand onto a base one commit newer.
    A rebase is that reapplication, done by git, and what follows it in the
    ladder is the retest.

    Fails closed and leaves nothing half-done: a conflict is aborted so the
    worktree is exactly as it was, and the conflicting paths come back so the
    round can resolve them by hand and gate again. A worktree with uncommitted
    changes is refused rather than autostashed — those changes are not in the
    round's diff either way, and carrying them silently across a rebase is
    how a round comes to believe it gated work it never committed.

    `upstream` is the round's recorded base, and passing it keeps the replay
    to the round's own commits (`git rebase --onto <onto> <upstream>`). A bare
    `git rebase <onto>` replays everything reachable from the branch and not
    from `onto` — which, when the base was a promotion the guardian has since
    reset away, is that promotion too, re-landed under a new sha and a tree
    hash the denylist cannot match.
    """
    if not is_clean(worktree):
        return False, "worktree has uncommitted changes — commit them before gating", []
    r = git(worktree, *(("rebase", "--onto", onto, upstream) if upstream else ("rebase", onto)))
    if r.returncode == 0:
        return True, "", []
    c = git(worktree, "diff", "--name-only", "--diff-filter=U")
    conflicts = [ln.strip() for ln in c.stdout.splitlines() if ln.strip()]
    git(worktree, "rebase", "--abort")
    return False, (r.stderr or r.stdout).strip()[:400], conflicts


def has_merge_commits(repo: Path, base: str, head_ref: str) -> bool:
    r = git(repo, "rev-list", "--count", "--merges", f"{base}..{head_ref}")
    return r.returncode == 0 and r.stdout.strip() not in ("", "0")


def remove(round_id: str, *, keep_branch: bool = False, repo: Path | None = None) -> None:
    """Remove the worktree. On failure we keep the branch — it is the only
    forensic record of what was attempted."""
    repo = repo or LIVE_ROOT
    wt = worktree_path(round_id)
    if wt.exists():
        git(repo, "worktree", "remove", "--force", str(wt))
    git(repo, "worktree", "prune")
    if not keep_branch:
        git(repo, "branch", "-D", f"automod/{round_id}")
    rd = round_dir(round_id)
    # Belt to `round_dir`'s braces: the directory deleted is a real child of the
    # work root, never the root, a symlink out of it, or anything above it.
    if rd.is_symlink() or rd.resolve().parent != WORK_ROOT.resolve():
        raise ValueError(f"{rd} is not a round directory under {WORK_ROOT}")
    if rd.exists():
        shutil.rmtree(rd, ignore_errors=True)


def prune(repo: Path | None = None) -> None:
    """Drop registrations whose directories are gone, without reading the list."""
    git(repo or LIVE_ROOT, "worktree", "prune")


class WorktreeListUnavailable(RuntimeError):
    """`git worktree list` could not be read, so its emptiness means nothing."""


def list_registered(repo: Path | None = None) -> list[str]:
    """Every registered worktree path. Raises rather than returning `[]` on a
    failed read.

    `git()` runs with `check=False`, so the failure mode of the old inline
    read was an empty stdout and an empty list — indistinguishable from "this
    repo has no worktrees". Measured on 2026-09-17: `prune_orphans` against a
    directory that is not a repo returned `[]` with no exception, exit 128.
    Both callers of that list are guards, and an empty list satisfies both of
    them: the implement loop's depth check passes at zero, and a landing check
    iterated over zero rounds finds no landing. A read that cannot be taken is
    a different answer from a read that came back empty, and it has to be
    sayable — hence the raise.
    """
    repo = repo or LIVE_ROOT
    r = git(repo, "worktree", "list", "--porcelain")
    if r.returncode != 0:
        raise WorktreeListUnavailable(
            f"git -C {repo} worktree list failed rc={r.returncode}: "
            f"{(r.stderr or '').strip()[:200]}")
    return [line.split(" ", 1)[1] for line in r.stdout.splitlines()
            if line.startswith("worktree ")]


def prune_orphans(repo: Path | None = None) -> list[str]:
    """Drop worktree registrations whose directories are gone."""
    repo = repo or LIVE_ROOT
    git(repo, "worktree", "prune")
    return list_registered(repo)


#: Seconds a READ-ONLY git call made while a landing holds the automod lock may
#: take before it raises `subprocess.TimeoutExpired` instead of holding that lock
#: for ever. `git()` above has always carried 120 s; the promoter's and the round
#: CLI's raw `subprocess.run(["git", ...])` reads (rev-parse, merge-base, diff)
#: carried none until 2026-11-22. A local `rev-parse` answers in milliseconds, so
#: the bound is a hang detector, never a budget. The two `merge --ff-only` calls
#: in `promote.py` are deliberately NOT bounded: `subprocess.run` enforces a
#: timeout by killing the child, and a merge killed part-way leaves production's
#: working tree half moved under an unmoved HEAD, which is worse than a hang.
GIT_READ_TIMEOUT_S = 120.0
