"""Work-root, branch and marker hygiene for the automod loop.

    python -m scripts.automod.hygiene plan            # the default; read-only
    python -m scripts.automod.hygiene plan --json F   # the same plan, as data
    python -m scripts.automod.hygiene apply --confirm [--plan F]
    python -m scripts.automod.hygiene empty-trash [--confirm]
    python -m scripts.automod.hygiene checkout <rev> -- <command ...>

What it looks at: every direct child of the work root (`worktree.WORK_ROOT`,
`~/lloyd-work`), every registered worktree of the production repo, every branch
under `refs/heads/automod/`, every ref under `refs/automod/`, the round state
directories and their `gate.running` / `land.running` markers. `plan` prints
each candidate with its class, age, size and the reason it is safe, and each
kept class with the reason it is kept. `apply` performs exactly that plan and
nothing else, and only with `--confirm`.

What it may do, and the only things it may do (architecture/automod.md §11.1):

* an unregistered directory or loose file under the work root is RENAMED into
  a dated trash directory beside the root (`~/lloyd-work-trash/<stamp>/`, same
  filesystem, checked), never removed. `empty-trash --confirm` removes a trash
  directory only when this tool created it (its manifest says so) and it is
  older than `trash_age_days`;
* a registered scratch checkout is removed with `git worktree remove`, never
  `--force`: one with uncommitted files, or whose HEAD is on no ref, is kept
  and the plan says so;
* a branch under `automod/` is deleted (`git update-ref -d <ref> <sha>`) only
  when its round is settled and its tip is kept elsewhere: an ancestor of
  `main`, or of the round's own `refs/automod/rounds/<round>`.

What it never does: touch the production tree, a live or open round, anything
a running process, a recent session or a queued job names, anything younger
than `min_age_days` (by the NEWEST mtime anywhere inside it), a symlink, the
gate's `.t` root, a keep-ref (`refs/automod/rounds/*`, the only copy of a
squashed landing's history, §6.1), a round state directory (held by #1037,
re-asked at 10,000 dirs or 500 MB, #4060), or a marker. A stale marker is
reported and left: `backlog._reverify_decision` reads a PRESENT marker with a
dead pid as evidence that a landing died, so clearing one is a verdict change,
not housekeeping.

Every action `apply` and `empty-trash` take is journaled, one JSON line each,
to `app.paths.AUTOMOD_HYGIENE_JOURNAL`.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from scripts.automod import state as S
from scripts.automod import worktree as W

TOOL_ID = "scripts.automod.hygiene"

#: Config defaults for `automod.hygiene` (config.yaml). `apply_unattended` is the
#: one switch in this effort that ships OFF: it is a deleter that runs with no one
#: watching, and the plan it would perform has been read once, by hand.
DEFAULTS: dict = {
    "report": True,
    "apply_unattended": False,
    "min_age_days": 14,
    "branch_min_age_days": 30,
    "trash_age_days": 14,
    "report_interval_hours": 24,
    #: A session counts as live while its transcript was written this recently:
    #: a running turn rewrites its `sessions/<id>.json` every iteration. Not the
    #: age window — every scratch checkout is named by the session that made it,
    #: so a 14-day window kept everything for as long as it was on disk.
    "live_session_days": 3,
}

#: A round id as the loop mints it (`round.new_round_id`): `SM_<YYYYMMDD>_<HHMMSS>`,
#: and the rehearsal's `<id>-drill` home.
ROUND_ID_RE = re.compile(r"SM_\d{8}_\d{6}(?:-drill)?")
#: The gate's child TMPDIR root (`gate.CHILD_TMP_DIRNAME`). Never aged here.
CHILD_TMP_DIRNAME = ".t"
TRASH_SUFFIX = "-trash"
TRASH_STAMP_RE = re.compile(r"\d{8}T\d{6}Z(?:-\d+)?")
MANIFEST_NAME = ".hygiene-trash.json"
BRANCH_PREFIX = "refs/heads/automod/"
KEEP_REF_PREFIX = "refs/automod/rounds/"
#: Queue states that are finished. Anything else (queued, claimed, running, a
#: state added later) counts as live, so an unknown state keeps a path.
TERMINAL_JOB_STATES = ("completed", "failed", "poisoned", "quarantined", "skipped", "cancelled")
#: The round-state-dir hold's two re-ask bounds, as `retention-sweep.py` declares
#: them (`STATE_ROUNDS_REOPEN_DIRS`, `STATE_ROUNDS_REOPEN_MB`); a test pins equality.
STATE_ROUNDS_REOPEN_DIRS = 10000
STATE_ROUNDS_REOPEN_MB = 500
GIT_TIMEOUT_S = 120.0
DUE_PATH_NAME = "hygiene_last.json"
LEDGER_EVENT = "hygiene_plan"

#: Why each kept class is kept. The plan prints this beside every kept item.
KEEP_REASONS: dict[str, str] = {
    "production-tree": "the production checkout: never touched",
    "symlink": "a symlink: never followed, never moved",
    "gate-tmp-root": "the gate's child TMPDIR root; its children are bounded by "
                     "retention-sweep.py's `.t` rule (#4697)",
    "live-round": "the round current.json names, or one with a live gate/land marker",
    "open-round": "a registered round or review worktree: closing a round is "
                  "abort/land/the reaper's job, not this tool's",
    "registered-elsewhere": "a worktree registered in another repository",
    "referenced": "named by a running process, a recent session or a queued job",
    "young": "younger than min_age_days by the newest mtime anywhere inside it",
    "unmeasured": "could not be walked completely, so its age is unknown",
    "locked": "a locked worktree (`git worktree lock`)",
    "dirty-checkout": "uncommitted or untracked files: `git worktree remove` without "
                      "--force would refuse, and this tool never forces",
    "unpushed-commits": "HEAD is on no ref: removing it would orphan commits",
    "clone-with-local-commits": "a clone whose branch or HEAD commits are on no "
                                "production ref",
    "dirty-clone": "a clone with uncommitted or untracked files",
    "special-file": "not a regular file, directory or symlink",
    "rail-unreadable": "a liveness source could not be read, so nothing is acted on",
    "outside-work-root": "a registered worktree outside the work root: never touched",
    "checked-out": "a branch checked out in a worktree",
    "live-branch": "the branch of a live or open round",
    "young-branch": "younger than branch_min_age_days (tip date and the round's "
                    "newest ledger row)",
    "sole-record": "tip on no other ref: the only record of a refused or aborted "
                   "round (held by retention-sweep.py clause 12; never deleted)",
    "kept-history": "refs/automod/rounds/<round>: a squashed landing's working "
                    "history (§6.1), read by reopen_reverted_landings and "
                    "merge_risk_replay; kept",
    "unknown-ref": "a ref under refs/automod/ outside the rounds namespace",
    "round-state-dirs": "held indefinitely by #1037; re-asked at "
                        f"{STATE_ROUNDS_REOPEN_DIRS} dirs or {STATE_ROUNDS_REOPEN_MB} MB (#4060)",
    "stale-marker": "pid dead or recycled. Reported, not cleared: "
                    "backlog._reverify_decision reads a present dead marker as "
                    "evidence that the landing died",
    "live-marker": "a marker whose pid is a live automod process",
    "trash-young": "a trash directory younger than trash_age_days",
}


class UnsafeRoot(ValueError):
    """The work root (or the trash root) is missing, empty, or not what it should be."""


class RailUnavailable(RuntimeError):
    """A source every decision depends on (the worktree list) could not be read."""


@dataclass
class Item:
    kind: str            # entry | worktree | branch | keep-ref | ref | marker | state | trash
    name: str
    cls: str
    action: str | None   # trash | worktree-remove | delete-ref | rmtree-trash | None (kept)
    reason: str
    bytes: int = 0
    age_days: float | None = None
    path: str = ""
    detail: dict = field(default_factory=dict)


@dataclass
class Plan:
    root: str
    repo: str
    trash_root: str
    created_at: float
    thresholds: dict
    rails: dict
    items: list[Item]

    def candidates(self) -> list[Item]:
        return [i for i in self.items if i.action]

    def kept(self) -> list[Item]:
        return [i for i in self.items if not i.action]

    def summary(self) -> dict:
        def roll(items):
            out: dict[str, dict] = {}
            for i in items:
                b = out.setdefault(f"{i.kind}:{i.cls}", {"n": 0, "bytes": 0})
                b["n"] += 1
                b["bytes"] += int(i.bytes or 0)
            return out
        cand = [i for i in self.candidates() if i.kind != "trash"]
        return {"root": self.root, "candidates": len(cand),
                "reclaimable_bytes": sum(int(i.bytes or 0) for i in cand),
                "by_class": roll(cand), "kept": roll(self.kept()),
                "trash_due": sum(1 for i in self.candidates() if i.kind == "trash"),
                "rails": {k: (v if v == "ok" else "unreadable") for k, v in self.rails.items()},
                "thresholds": self.thresholds}

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tool"] = TOOL_ID
        return d


# ---------------------------------------------------------------------------
# where things are
# ---------------------------------------------------------------------------

def production_tree() -> Path:
    """The production checkout, read off the passwd entry and never `$HOME`
    (a gate child runs with `HOME=<round>/home`), the way conftest does."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / "lloyd"


def check_root(root, *, production: Path | None = None) -> Path:
    """The work root, or `UnsafeRoot`. A missing, empty or unexpected root is
    refused (2026-09-29: an empty path became the cwd and a cleanup deleted
    production). Expected means: absolute, an existing real directory named as
    `worktree.WORK_ROOT` is named, not a checkout, not `/`, not a home, and
    neither inside nor around the production tree or the data root."""
    if root is None or not str(root).strip() or str(root).strip() in (".", "./"):
        raise UnsafeRoot(f"empty work root {root!r}")
    p = Path(str(root))
    if not p.is_absolute():
        raise UnsafeRoot(f"work root {p} is not absolute")
    if p.is_symlink():
        raise UnsafeRoot(f"work root {p} is a symlink")
    if not p.is_dir():
        raise UnsafeRoot(f"work root {p} does not exist or is not a directory")
    r = p.resolve()
    if r == Path(r.anchor):
        raise UnsafeRoot("work root is the filesystem root")
    if r.name != W.WORK_ROOT.name:
        raise UnsafeRoot(f"work root {r} is not named {W.WORK_ROOT.name!r}")
    homes = {Path.home().resolve(), Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()}
    if r in homes:
        raise UnsafeRoot(f"work root {r} is a home directory")
    if (r / ".git").exists():
        raise UnsafeRoot(f"work root {r} is a git checkout")
    for other in filter(None, (production if production is not None else production_tree(),
                               _data_root())):
        o = Path(other).resolve()
        if r == o or o in r.parents or r in o.parents:
            raise UnsafeRoot(f"work root {r} overlaps {o}")
    return r


def _data_root() -> Path | None:
    try:
        from app.paths import DATA_ROOT
        return Path(DATA_ROOT)
    except Exception:  # noqa: BLE001 — a tree without app/ still has a work root
        return None


def trash_root_for(root: Path) -> Path:
    """`<root>-trash`, beside the root: outside it, so the retention sweep's
    7-day scratch window never reaches it and no reader of the root counts it."""
    return root.parent / f"{root.name}{TRASH_SUFFIX}"


def check_trash_root(trash: Path, root: Path) -> Path:
    if trash.parent.resolve() != root.parent.resolve() or trash.name != root.name + TRASH_SUFFIX:
        raise UnsafeRoot(f"trash root {trash} is not {root.name}{TRASH_SUFFIX} beside {root}")
    if trash.is_symlink():
        raise UnsafeRoot(f"trash root {trash} is a symlink")
    return trash


def hygiene_journal() -> Path:
    from app.paths import AUTOMOD_HYGIENE_JOURNAL
    return Path(AUTOMOD_HYGIENE_JOURNAL)


def hygiene_cfg(repo: Path | None = None) -> dict:
    """`automod.hygiene` from config.yaml over `DEFAULTS`, read each call (no restart)."""
    root = Path(repo) if repo else W.LIVE_ROOT
    out = dict(DEFAULTS)
    try:
        import yaml
        raw = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
        block = ((raw.get("automod") or {}).get("hygiene") or {})
        if isinstance(block, dict):
            out.update({k: v for k, v in block.items() if k in DEFAULTS})
    except Exception:  # noqa: BLE001 — unreadable config: the defaults, which never apply
        pass
    return out


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> subprocess.CompletedProcess:
    # --no-optional-locks: `status` must not refresh (write) an index during a plan.
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=timeout, check=False)


def registered_worktrees(repo: Path) -> list[dict]:
    """`git worktree list --porcelain`, parsed. Raises on a failed read: an empty
    list here would read as "nothing registered" and make every checkout look stray."""
    r = _git(repo, "worktree", "list", "--porcelain")
    if r.returncode != 0:
        raise RailUnavailable(f"git -C {repo} worktree list failed rc={r.returncode}: "
                              f"{r.stderr.strip()[:200]}")
    out, cur = [], None
    for line in r.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            cur = {"path": line[9:], "head": "", "branch": "", "locked": False,
                   "prunable": False}
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[5:]
        elif line.startswith("branch "):
            cur["branch"] = line[7:]
        elif line.startswith("locked"):
            cur["locked"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
        elif not line:
            out.append(cur)
            cur = None
    return out


def measure(path: Path) -> tuple[int, float, bool]:
    """(bytes on disk, newest mtime anywhere inside, complete). Never follows a symlink.

    The newest mtime, not the entry's own: a checkout someone is running pytest
    in renews files deep inside while its top directory keeps the mtime of the
    day it was cut."""
    st = path.lstat()
    total, newest, complete = st.st_blocks * 512, st.st_mtime, True
    if not stat.S_ISDIR(st.st_mode):
        return total, newest, complete

    def onerror(_exc):
        nonlocal complete
        complete = False

    for dirpath, dirnames, filenames in os.walk(path, followlinks=False, onerror=onerror):
        for name in dirnames + filenames:
            try:
                s = os.lstat(os.path.join(dirpath, name))
            except OSError:
                complete = False
                continue
            total += s.st_blocks * 512
            newest = max(newest, s.st_mtime)
    return total, newest, complete


def _name_pattern(root: Path) -> re.Pattern:
    spellings = [re.escape(str(root))]
    if root.parent == Path.home().resolve() or root.parent == Path(pwd.getpwuid(os.getuid()).pw_dir):
        for home in ("~", r"\$HOME", r"\$\{HOME\}"):
            spellings.append(home + "/" + re.escape(root.name))
    return re.compile(r"(?:%s)/([^/\s\"'`\\;|&()<>]+)" % "|".join(spellings))


def session_refs(root: Path, sessions_dir: Path | None, window_days: float,
                 now: float) -> tuple[set[str], str]:
    """Child names of `root` that any session file written inside the window names."""
    names: set[str] = set()
    if sessions_dir is None:
        return names, "no sessions dir given"
    try:
        entries = list(os.scandir(sessions_dir))
    except OSError as exc:
        return names, f"{sessions_dir}: {exc}"
    pat = _name_pattern(root)
    cutoff = now - window_days * 86400
    for e in entries:
        if not e.name.endswith(".json"):
            continue
        try:
            if e.stat().st_mtime < cutoff:
                continue
            text = Path(e.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        names.update(m.group(1) for m in pat.finditer(text))
    return names, "ok"


def job_refs(root: Path, workers_db: Path | None) -> tuple[set[str], str]:
    """Child names a queued, claimed or running job's payload names."""
    names: set[str] = set()
    if workers_db is None:
        return names, "no workers.db given"
    if not Path(workers_db).is_file():
        return names, f"{workers_db}: missing"
    try:
        conn = sqlite3.connect(f"file:{workers_db}?mode=ro", uri=True, timeout=10)
        try:
            marks = ",".join("?" * len(TERMINAL_JOB_STATES))
            rows = conn.execute(f"SELECT payload_json FROM queue WHERE state NOT IN ({marks})",
                                TERMINAL_JOB_STATES).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return names, f"{workers_db}: {exc}"
    pat = _name_pattern(root)
    for (payload,) in rows:
        names.update(m.group(1) for m in pat.finditer(str(payload or "")))
    return names, "ok"


def process_refs(root: Path, proc: Path = Path("/proc")) -> tuple[set[str], str]:
    """Child names of `root` that a running process has as cwd, root, exe or an open fd."""
    names: set[str] = set()
    prefix = str(root) + "/"
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError as exc:
        return names, f"{proc}: {exc}"

    def note(link: str) -> None:
        try:
            target = os.readlink(link)
        except OSError:
            return
        if target.startswith(prefix):
            names.add(target[len(prefix):].split("/", 1)[0])

    for pid in pids:
        base = os.path.join(proc, pid)
        for link in ("cwd", "root", "exe"):
            note(os.path.join(base, link))
        try:
            fds = os.listdir(os.path.join(base, "fd"))
        except OSError:
            continue
        for fd in fds:
            note(os.path.join(base, "fd", fd))
    return names, "ok"


def ledger_newest(state=S) -> dict[str, float]:
    """Each round's newest ledger timestamp (the retention sweep keeps each
    round's newest row in the live file, so the live file is enough)."""
    out: dict[str, float] = {}
    try:
        rows = state.ledger_rows()
    except Exception:  # noqa: BLE001 — no ledger: ages fall back to mtimes
        return out
    for row in rows:
        rid, ts = row.get("round_id"), row.get("ts")
        if isinstance(rid, str) and isinstance(ts, (int, float)):
            out[rid] = max(out.get(rid, 0.0), float(ts))
    return out


def live_rounds(state=S) -> set[str]:
    """The round current.json names plus every round with a live gate or land marker."""
    out: set[str] = set()
    try:
        cur = state.read_current() or {}
        if cur.get("round_id"):
            out.add(str(cur["round_id"]))
    except Exception:  # noqa: BLE001
        pass
    try:
        rids = [e.name for e in os.scandir(state.ROUNDS_DIR) if e.is_dir()]
    except OSError:
        rids = []
    for rid in rids:
        try:
            if state.gate_in_progress(rid) or state.land_in_progress(rid):
                out.add(rid)
        except Exception:  # noqa: BLE001 — unreadable marker: not evidence either way
            continue
    return out


def _on_a_ref(repo: Path, sha: str, main: str = "refs/heads/main") -> bool:
    """Whether `sha` is reachable from a branch, remote, tag or automod ref of `repo`."""
    if not sha:
        return False
    if _git(repo, "merge-base", "--is-ancestor", sha, main).returncode == 0:
        return True
    r = _git(repo, "for-each-ref", "--contains", sha, "--count=1", "--format=%(refname)",
             "refs/heads", "refs/remotes", "refs/tags", "refs/automod")
    return r.returncode == 0 and bool(r.stdout.strip())


def _dirty(path: Path) -> tuple[bool | None, str]:
    r = _git(path, "status", "--porcelain", "--untracked-files=normal")
    if r.returncode != 0:
        return None, r.stderr.strip()[:200]
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    return bool(lines), (f"{len(lines)} path(s), e.g. {lines[0][3:]}" if lines else "")


def _foreign_gitdir(entry: Path, repo: Path) -> str | None:
    """For a `.git` FILE, the common dir of the repository it is registered in,
    when that registration exists and is not `repo`'s."""
    try:
        text = (entry / ".git").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.match(r"gitdir:\s*(.+)", text.strip())
    if not m:
        return None
    gitdir = Path(m.group(1).strip())
    if not gitdir.is_absolute():
        gitdir = (entry / gitdir).resolve()
    if not gitdir.exists():
        return None
    common = gitdir.parent.parent  # <common>/worktrees/<name>
    try:
        if common.resolve() == (repo / ".git").resolve():
            return None
    except OSError:
        return None
    return str(common)


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------

def build_plan(root=None, repo: Path | None = None, *, now: float | None = None,
               min_age_days: float | None = None, branch_min_age_days: float | None = None,
               trash_age_days: float | None = None, sessions_dir: Path | None = None,
               workers_db: Path | None = None, proc: Path = Path("/proc"),
               production: Path | None = None, state=S, cfg: dict | None = None) -> Plan:
    """Read everything, change nothing, and say what `apply` would do and why."""
    cfg = cfg or hygiene_cfg()
    now = time.time() if now is None else now
    min_age = float(cfg["min_age_days"] if min_age_days is None else min_age_days)
    br_age = float(cfg["branch_min_age_days"] if branch_min_age_days is None else branch_min_age_days)
    tr_age = float(cfg["trash_age_days"] if trash_age_days is None else trash_age_days)
    live_days = float(cfg.get("live_session_days", DEFAULTS["live_session_days"]))
    if min_age < 1 or br_age < 1 or tr_age < 1:
        raise ValueError("every age threshold is at least one day")
    prod = Path(production) if production is not None else production_tree()
    root = check_root(W.WORK_ROOT if root is None else root, production=prod)
    repo = Path(repo) if repo is not None else prod
    trash = check_trash_root(trash_root_for(root), root)
    regs = registered_worktrees(repo)   # raises: no plan without it
    live = live_rounds(state)
    newest_row = ledger_newest(state)

    rails: dict[str, str] = {"worktrees": "ok"}
    refs_by: dict[str, set[str]] = {}
    for label, (names, status) in (
            ("processes", process_refs(root, proc)),
            ("sessions", session_refs(root, sessions_dir, live_days, now)),
            ("jobs", job_refs(root, workers_db))):
        rails[label] = status
        refs_by[label] = names
    rails_ok = all(v == "ok" for v in rails.values())
    items: list[Item] = []
    prod_r = prod.resolve() if prod.exists() else prod

    # registered worktrees: which top-level entry each one lives under
    under: dict[str, list[dict]] = {}
    for reg in regs:
        p = Path(reg["path"])
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp == prod_r:
            items.append(Item("worktree", str(p), "production-tree", None,
                              KEEP_REASONS["production-tree"], path=str(p)))
            continue
        if root not in rp.parents:
            items.append(Item("worktree", str(p), "outside-work-root", None,
                              KEEP_REASONS["outside-work-root"], path=str(p)))
            continue
        top = rp.relative_to(root).parts[0]
        under.setdefault(top, []).append(reg)

    try:
        children = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError as exc:
        raise RailUnavailable(f"{root} unreadable: {exc}") from exc
    for e in children:
        items.append(_classify_entry(e, root, repo, under.get(e.name, []), live, newest_row,
                                     refs_by, rails_ok, min_age, now, prod_r))

    items.extend(_classify_refs(repo, regs, live, newest_row, br_age, now))
    items.extend(_classify_markers(state, now))
    items.append(_state_dirs_item(state))
    items.extend(_classify_trash(trash, tr_age, now))
    return Plan(root=str(root), repo=str(repo), trash_root=str(trash), created_at=now,
                thresholds={"min_age_days": min_age, "branch_min_age_days": br_age,
                            "trash_age_days": tr_age, "live_session_days": live_days},
                rails=rails, items=items)


def _keep(kind, name, cls, path="", bytes_=0, age=None, extra="", **detail) -> Item:
    reason = KEEP_REASONS[cls] + (f" ({extra})" if extra else "")
    return Item(kind, name, cls, None, reason, bytes_, age, path, detail)


def _classify_entry(e: os.DirEntry, root: Path, repo: Path, regs: list[dict], live: set[str],
                    newest_row: dict, refs_by: dict, rails_ok: bool, min_age: float,
                    now: float, prod: Path) -> Item:
    name, path = e.name, Path(e.path)
    if e.is_symlink():
        return _keep("entry", name, "symlink", str(path))
    try:
        rp = path.resolve()
    except OSError:
        rp = path
    if rp == prod or rp in prod.parents:
        return _keep("entry", name, "production-tree", str(path))
    is_dir, is_file = e.is_dir(follow_symlinks=False), e.is_file(follow_symlinks=False)
    if not (is_dir or is_file):
        return _keep("entry", name, "special-file", str(path))
    round_shaped = bool(ROUND_ID_RE.fullmatch(name))
    special = None
    if name == CHILD_TMP_DIRNAME:
        special = ("gate-tmp-root", "")
    elif name in live or name.removesuffix("-drill") in live:
        special = ("live-round", "")
    elif regs and (round_shaped or name.startswith("review_")):
        special = ("open-round", f"{len(regs)} registration(s)")
    if special:
        try:  # measured for the report only; nothing below is asked of it
            size = measure(path)[0]
        except OSError:
            size = 0
        return _keep("entry", name, special[0], str(path), size, extra=special[1])
    try:
        size, newest, complete = measure(path)
    except OSError as exc:
        return _keep("entry", name, "unmeasured", str(path), extra=str(exc))
    stamp = max(newest, newest_row.get(name, 0.0), newest_row.get(name.removesuffix("-drill"), 0.0))
    age = (now - stamp) / 86400
    if not complete:
        return _keep("entry", name, "unmeasured", str(path), size, age)
    if age < min_age:
        return _keep("entry", name, "young", str(path), size, age)
    for label in ("processes", "sessions", "jobs"):
        if name in refs_by.get(label, set()):
            return _keep("entry", name, "referenced", str(path), size, age, extra=label)
    if not rails_ok:
        return _keep("entry", name, "rail-unreadable", str(path), size, age)
    if regs:
        for reg in regs:
            if reg["locked"]:
                return _keep("entry", name, "locked", str(path), size, age)
            if reg["prunable"]:
                continue
            dirty, why = _dirty(Path(reg["path"]))
            if dirty is None or dirty:
                return _keep("entry", name, "dirty-checkout", str(path), size, age,
                             extra=why or "status unreadable")
            if not _on_a_ref(repo, reg["head"]):
                return _keep("entry", name, "unpushed-commits", str(path), size, age,
                             extra=f"HEAD {reg['head'][:12]}")
        cls = "pseudo-round-checkout" if name.startswith("SM_") else "scratch-checkout"
        why = (f"registered scratch checkout, clean, HEAD on a ref, untouched "
               f"{age:.1f} d; `git worktree remove` (no --force)")
        if cls == "pseudo-round-checkout":
            why += ("; an SM_ name the depth guard can read as an open round "
                    "(autocode._loop_worktrees)")
        return Item("entry", name, cls, "worktree-remove", why, size, age, str(path),
                    {"worktrees": [r["path"] for r in regs]})
    if is_dir:
        git_entry = path / ".git"
        if git_entry.is_file():
            foreign = _foreign_gitdir(path, repo)
            if foreign:
                return _keep("entry", name, "registered-elsewhere", str(path), size, age,
                             extra=foreign)
        elif git_entry.is_dir():
            dirty, why = _dirty(path)
            if dirty is None or dirty:
                return _keep("entry", name, "dirty-clone", str(path), size, age,
                             extra=why or "status unreadable")
            r = _git(path, "for-each-ref", "--format=%(objectname)", "refs/heads")
            shas = set(r.stdout.split()) | set(_git(path, "rev-parse", "HEAD").stdout.split())
            lost = [s for s in sorted(shas) if not _on_a_ref(repo, s)]
            if r.returncode != 0 or lost:
                return _keep("entry", name, "clone-with-local-commits", str(path), size, age,
                             extra=f"{len(lost)} commit(s)")
        if round_shaped:
            cls, kind_word = "round-home", "round home (unregistered)"
        elif name.startswith("SM_"):
            cls, kind_word = "sm-named-dir", "SM_-named directory that is no round id"
        else:
            cls, kind_word = "stray-dir", "unregistered directory"
        why = (f"{kind_word}, no process, session or job names it, untouched "
               f"{age:.1f} d; renamed into trash, restorable")
        return Item("entry", name, cls, "trash", why, size, age, str(path))
    return Item("entry", name, "stray-file", "trash",
                f"loose file, nothing names it, untouched {age:.1f} d; renamed into "
                f"trash, restorable", size, age, str(path))


def _classify_refs(repo: Path, regs: list[dict], live: set[str], newest_row: dict,
                   br_age: float, now: float) -> list[Item]:
    r = _git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(committerdate:unix)",
             BRANCH_PREFIX.rstrip("/"), "refs/automod")
    if r.returncode != 0:
        raise RailUnavailable(f"git for-each-ref failed: {r.stderr.strip()[:200]}")
    refs = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3:
            refs.append((parts[0], parts[1], float(parts[2] or 0)))
    keep_refs = {ref[len(KEEP_REF_PREFIX):]: sha for ref, sha, _ in refs
                 if ref.startswith(KEEP_REF_PREFIX)}
    checked_out = {reg["branch"] for reg in regs if reg.get("branch")}
    open_rounds = set()
    for reg in regs:
        b = reg.get("branch") or ""
        if b.startswith(BRANCH_PREFIX):
            open_rounds.add(b[len(BRANCH_PREFIX):])
    out: list[Item] = []
    for ref, sha, cdate in refs:
        if ref.startswith(KEEP_REF_PREFIX):
            out.append(_keep("keep-ref", ref, "kept-history", detail_sha=sha))
            continue
        if not ref.startswith(BRANCH_PREFIX):
            out.append(_keep("ref", ref, "unknown-ref", detail_sha=sha))
            continue
        rid = ref[len(BRANCH_PREFIX):]
        age = (now - max(cdate, newest_row.get(rid, 0.0))) / 86400
        if ref in checked_out:
            out.append(_keep("branch", ref, "checked-out", age=age))
            continue
        if rid in live or rid in open_rounds:
            out.append(_keep("branch", ref, "live-branch", age=age))
            continue
        where = ""
        if _git(repo, "merge-base", "--is-ancestor", sha, "refs/heads/main").returncode == 0:
            where = "main"
        elif rid in keep_refs and _git(repo, "merge-base", "--is-ancestor", sha,
                                       KEEP_REF_PREFIX + rid).returncode == 0:
            where = KEEP_REF_PREFIX + rid
        if not where:
            out.append(_keep("branch", ref, "sole-record", age=age))
            continue
        if age < br_age:
            out.append(_keep("branch", ref, "young-branch", age=age, extra=f"tip in {where}"))
            continue
        out.append(Item("branch", ref, "settled-branch", "delete-ref",
                        f"round settled {age:.1f} d ago and its tip is kept in {where}; "
                        f"`git update-ref -d` against the planned sha", 0, age, "",
                        {"sha": sha, "kept_in": where}))
    return out


def _classify_markers(state, now: float) -> list[Item]:
    out: list[Item] = []
    try:
        rids = sorted(e.name for e in os.scandir(state.ROUNDS_DIR) if e.is_dir())
    except OSError:
        return out
    for rid in rids:
        for fname, reader, live_fn in (("gate.running", state.read_gate_marker, state.gate_in_progress),
                                       ("land.running", state.read_land_marker, state.land_in_progress)):
            p = Path(state.ROUNDS_DIR) / rid / fname
            if not p.exists():
                continue
            try:
                rec = reader(rid) or {}
                alive = bool(live_fn(rid))
                age = (now - p.stat().st_mtime) / 86400
            except Exception:  # noqa: BLE001
                rec, alive, age = {}, False, None
            out.append(_keep("marker", f"{rid}/{fname}", "live-marker" if alive else "stale-marker",
                             str(p), age=age, extra=f"pid {rec.get('pid')}, "
                             f"started {rec.get('started_iso', '?')}"))
    return out


def _state_dirs_item(state) -> Item:
    n, size = 0, 0
    try:
        for e in os.scandir(state.ROUNDS_DIR):
            if e.is_dir(follow_symlinks=False):
                n += 1
                try:
                    size += measure(Path(e.path))[0]
                except OSError:
                    pass
    except OSError:
        pass
    return _keep("state", str(state.ROUNDS_DIR), "round-state-dirs", str(state.ROUNDS_DIR), size,
                 extra=f"{n} dirs, {size / 2**20:.0f} MiB now")


def _read_manifest(d: Path) -> dict | None:
    try:
        m = json.loads((d / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) and m.get("tool") == TOOL_ID else None


def _classify_trash(trash: Path, tr_age: float, now: float) -> list[Item]:
    out: list[Item] = []
    if not trash.is_dir() or trash.is_symlink():
        return out
    for e in sorted(os.scandir(trash), key=lambda x: x.name):
        d = Path(e.path)
        if e.is_symlink() or not e.is_dir() or not TRASH_STAMP_RE.fullmatch(e.name):
            continue
        man = _read_manifest(d)
        if man is None:
            continue
        age = (now - float(man.get("created_at") or now)) / 86400
        size = measure(d)[0]
        if age < tr_age:
            out.append(_keep("trash", e.name, "trash-young", str(d), size, age))
        else:
            out.append(Item("trash", e.name, "trash-dir", "rmtree-trash",
                            f"a trash directory this tool made {age:.1f} d ago; "
                            f"`empty-trash --confirm` removes it", size, age, str(d)))
    return out


# ---------------------------------------------------------------------------
# acting
# ---------------------------------------------------------------------------

def journal(entry: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.time(), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "tool": TOOL_ID, **entry}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _key(i) -> tuple:
    if isinstance(i, dict):
        return (i.get("kind"), i.get("name"), i.get("cls"), i.get("action"))
    return (i.kind, i.name, i.cls, i.action)


def apply_plan(plan: Plan, *, journal_to: Path, only: list[dict] | None = None,
               confirm: bool = False) -> list[dict]:
    """Perform `plan`'s candidates (or the subset of them a saved plan also lists).

    Trash directories are not emptied here: that is `empty_trash`, with its own flag."""
    if not confirm:
        raise PermissionError("apply needs an explicit confirm")
    if not plan.rails or any(v != "ok" for v in plan.rails.values()):
        raise RailUnavailable(f"a liveness rail was unreadable: {plan.rails}")
    root = check_root(plan.root)
    trash_root = check_trash_root(Path(plan.trash_root), root)
    repo = Path(plan.repo)
    todo = [i for i in plan.candidates() if i.kind != "trash"]
    if only is not None:
        wanted = {_key(o) for o in only}
        todo = [i for i in todo if _key(i) in wanted]
    results: list[dict] = []
    if not todo:
        return results
    trash_root.mkdir(mode=0o700, exist_ok=True)
    if not _same_fs(trash_root, root):
        raise UnsafeRoot(f"{trash_root} is not on {root}'s filesystem: a rename would be a copy")
    with open(trash_root / ".lock", "a") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}"
        bin_dir = trash_root / stamp
        manifest = {"tool": TOOL_ID, "created_at": time.time(), "work_root": str(root),
                    "entries": []}
        made_bin = False
        for item in todo:
            res = {"action": item.action, "kind": item.kind, "name": item.name,
                   "class": item.cls, "reason": item.reason, "bytes": item.bytes,
                   "age_days": round(item.age_days or 0.0, 2)}
            try:
                if item.action in ("trash", "worktree-remove"):
                    src = root / item.name
                    if src.is_symlink() or src.resolve().parent != root or not src.exists():
                        res["result"] = "skipped: no longer a direct child of the work root"
                    elif item.action == "worktree-remove":
                        res.update(_remove_worktrees(repo, item))
                        if res["result"] == "removed" and src.exists():
                            made_bin = made_bin or _make_bin(bin_dir, manifest)
                            os.rename(src, bin_dir / item.name)
                            manifest["entries"].append({"name": item.name, "from": str(src),
                                                        "class": item.cls, "bytes": item.bytes})
                            res["trash"] = str(bin_dir / item.name)
                    else:
                        if src.lstat().st_mtime > plan.created_at:
                            res["result"] = "skipped: changed since the plan"
                        else:
                            made_bin = made_bin or _make_bin(bin_dir, manifest)
                            os.rename(src, bin_dir / item.name)
                            manifest["entries"].append({"name": item.name, "from": str(src),
                                                        "class": item.cls, "bytes": item.bytes})
                            res["result"], res["trash"] = "trashed", str(bin_dir / item.name)
                elif item.action == "delete-ref":
                    sha = item.detail.get("sha", "")
                    r = _git(repo, "update-ref", "-d", item.name, sha)
                    res["sha"] = sha
                    res["result"] = "deleted" if r.returncode == 0 else f"failed: {r.stderr.strip()[:200]}"
                else:
                    res["result"] = f"skipped: unknown action {item.action}"
            except OSError as exc:
                res["result"] = f"failed: {type(exc).__name__}: {exc}"
            if made_bin:
                _write_manifest(bin_dir, manifest)
            journal(res, journal_to)
            results.append(res)
    return results


def _same_fs(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def _make_bin(bin_dir: Path, manifest: dict) -> bool:
    bin_dir.mkdir(mode=0o700)
    _write_manifest(bin_dir, manifest)
    return True


def _write_manifest(bin_dir: Path, manifest: dict) -> None:
    tmp = bin_dir / (MANIFEST_NAME + ".tmp")
    tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(tmp, bin_dir / MANIFEST_NAME)


def _remove_worktrees(repo: Path, item: Item) -> dict:
    """`git worktree remove` (never --force) on each registration under the entry."""
    for wt in item.detail.get("worktrees", []):
        if not Path(wt).exists():
            continue
        dirty, why = _dirty(Path(wt))
        if dirty is None or dirty:
            return {"result": f"kept: dirty since the plan ({why or 'status unreadable'})"}
        r = _git(repo, "worktree", "remove", wt)
        if r.returncode != 0:
            return {"result": f"kept: git worktree remove refused: {r.stderr.strip()[:200]}"}
    return {"result": "removed"}


def empty_trash(trash_root: Path, *, older_than_days: float, journal_to: Path,
                confirm: bool = False, now: float | None = None, root: Path | None = None) -> list[dict]:
    """Remove trash directories this tool created, older than `older_than_days`.

    Only a direct child of the trash root, named by `TRASH_STAMP_RE`, a real
    directory, carrying this tool's manifest, whose manifest's `created_at` (not
    an mtime, which a restore or a touch could renew or age) is past the bound."""
    if older_than_days < 1:
        raise ValueError("trash is kept at least one day")
    root = check_root(root if root is not None else W.WORK_ROOT)
    trash_root = check_trash_root(Path(trash_root), root)
    now = time.time() if now is None else now
    out: list[dict] = []
    if not trash_root.is_dir():
        return out
    for e in sorted(os.scandir(trash_root), key=lambda x: x.name):
        d = Path(e.path)
        if e.is_symlink() or not e.is_dir(follow_symlinks=False) or not TRASH_STAMP_RE.fullmatch(e.name):
            continue
        man = _read_manifest(d)
        if man is None:
            continue
        age = (now - float(man.get("created_at") or now)) / 86400
        if age < older_than_days:
            continue
        size = measure(d)[0]
        res = {"action": "rmtree-trash", "kind": "trash", "name": e.name, "bytes": size,
               "age_days": round(age, 2), "entries": len(man.get("entries") or []),
               "reason": f"this tool's trash, {age:.1f} d old (bound {older_than_days} d)"}
        if not confirm:
            res["result"] = "due (dry run)"
        else:
            try:
                shutil.rmtree(d)
                res["result"] = "removed"
            except OSError as exc:
                res["result"] = f"failed: {type(exc).__name__}: {exc}"
            journal(res, journal_to)
        out.append(res)
    return out


# ---------------------------------------------------------------------------
# the sanctioned throwaway checkout
# ---------------------------------------------------------------------------

def scratch_checkout(rev: str, cmd: list[str], *, root=None, repo: Path | None = None) -> int:
    """Run `cmd` in a detached checkout of `rev` under the work root, then remove it.

    What the unattended sessions were doing by hand (`git worktree add --detach
    ~/lloyd-work/check-$$ HEAD`) minus the half they forget: the removal is in a
    `finally`, and SIGTERM/SIGHUP are turned into an exception so `timeout` still
    reaches it (Python's default SIGTERM skips `finally`, §3.2f.1)."""
    if not cmd:
        raise ValueError("no command given")
    prod = production_tree()
    root = check_root(W.WORK_ROOT if root is None else root, production=prod)
    repo = Path(repo) if repo is not None else prod
    r = _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    if r.returncode != 0:
        raise ValueError(f"not a commit: {rev}: {r.stderr.strip()[:200]}")
    sha = r.stdout.strip()
    path = root / f"hyg-{os.getpid()}-{sha[:10]}"
    if path.exists():
        raise FileExistsError(path)

    def _raise(signum, _frame):
        raise SystemExit(128 + signum)

    old = {s: signal.signal(s, _raise) for s in (signal.SIGTERM, signal.SIGHUP)}
    made = False
    try:
        r = _git(repo, "worktree", "add", "--detach", str(path), sha)
        if r.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {r.stderr.strip()[:300]}")
        made = True
        return subprocess.call(cmd, cwd=str(path))
    finally:
        if made:
            # Our own checkout, made above: forced, because a test run fills it with
            # untracked files and it was a throwaway by contract.
            _git(repo, "worktree", "remove", "--force", str(path))
            if path.exists() and not path.is_symlink() and path.parent.resolve() == root:
                shutil.rmtree(path, ignore_errors=True)
            _git(repo, "worktree", "prune")
        for s, h in old.items():
            signal.signal(s, h)


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def _fmt_size(n: int) -> str:
    return f"{n / 2**30:.2f} GiB" if n >= 2**30 else f"{n / 2**20:.1f} MiB"


def format_plan(plan: Plan, *, list_kept_refs: int = 5) -> str:
    lines = [f"automod hygiene plan — {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(plan.created_at))}",
             f"  work root   {plan.root}", f"  repo        {plan.repo}",
             f"  trash root  {plan.trash_root}",
             "  thresholds  " + ", ".join(f"{k}={v:g}" for k, v in plan.thresholds.items()),
             "  rails       " + ", ".join(f"{k}: {v}" for k, v in plan.rails.items()), ""]
    groups: dict[tuple, list[Item]] = {}
    for i in plan.items:
        groups.setdefault((bool(i.action), i.kind, i.cls), []).append(i)
    lines.append("CANDIDATES (what `apply --confirm` would do)")
    for (act, kind, cls), its in sorted(groups.items()):
        if not act:
            continue
        total = sum(i.bytes for i in its)
        lines.append(f"  {kind}/{cls}: {len(its)}, {_fmt_size(total)} — {its[0].action}")
        for i in sorted(its, key=lambda x: -(x.bytes or 0)):
            age = f"{i.age_days:6.1f}d" if i.age_days is not None else "     ?"
            lines.append(f"    {age} {_fmt_size(i.bytes):>11}  {i.name}  — {i.reason}")
    lines += ["", "KEPT (and why)"]
    for (act, kind, cls), its in sorted(groups.items()):
        if act:
            continue
        total = sum(i.bytes for i in its)
        lines.append(f"  {kind}/{cls}: {len(its)}, {_fmt_size(total)} — {KEEP_REASONS.get(cls, '')}")
        shown = its if kind in ("entry", "marker", "state", "worktree", "trash") else its[:list_kept_refs]
        for i in sorted(shown, key=lambda x: -(x.bytes or 0)):
            age = f"{i.age_days:6.1f}d" if i.age_days is not None else "     -"
            extra = i.reason[len(KEEP_REASONS.get(cls, "")):].strip()
            lines.append(f"    {age} {_fmt_size(i.bytes):>11}  {i.name}  {extra}".rstrip())
        if len(shown) < len(its):
            lines.append(f"    … and {len(its) - len(shown)} more")
    s = plan.summary()
    lines += ["", f"TOTAL: {s['candidates']} candidate(s), {_fmt_size(s['reclaimable_bytes'])} "
                  f"reclaimable; {s['trash_due']} trash dir(s) due for empty-trash"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# housekeeping
# ---------------------------------------------------------------------------

_TICK_LOCK = threading.Lock()


def _is_production_code() -> bool:
    try:
        return W.LIVE_ROOT.resolve() == production_tree().resolve()
    except OSError:
        return False


def _due(now: float, cfg: dict, state=S) -> bool:
    try:
        last = json.loads((Path(state.STATE_DIR) / DUE_PATH_NAME).read_text()).get("ts", 0)
    except (OSError, ValueError, AttributeError):
        last = 0
    return now - float(last or 0) >= float(cfg["report_interval_hours"]) * 3600


def housekeeping_tick(*, now: float | None = None, cfg: dict | None = None,
                      background: bool = True, state=S, **plan_kw) -> str:
    """Called from autocode's housekeeping pass. Once per `report_interval_hours`:
    build the plan (read-only) and append one `hygiene_plan` ledger row with its
    counts and reclaimable bytes; perform it only under `apply_unattended` (off).

    Only production's own code takes the report — a worktree, a round or a test
    importing this module would be reporting on a work root it does not own."""
    cfg = cfg or hygiene_cfg()
    now = time.time() if now is None else now
    if not cfg.get("report"):
        return "off"
    if not plan_kw and not _is_production_code():
        return "not-production"
    if not _due(now, cfg, state):
        return "not-due"
    if background:
        threading.Thread(target=_tick_body, args=(now, cfg, state, plan_kw), daemon=True,
                         name="automod-hygiene").start()
        return "started"
    return _tick_body(now, cfg, state, plan_kw)


def _tick_body(now: float, cfg: dict, state, plan_kw: dict) -> str:
    if not _TICK_LOCK.acquire(blocking=False):
        return "busy"
    try:
        due = Path(state.STATE_DIR) / DUE_PATH_NAME
        due.parent.mkdir(parents=True, exist_ok=True)
        due.write_text(json.dumps({"ts": now}))   # first, so a crash does not retry every pass
        kw = dict(plan_kw)
        if "sessions_dir" not in kw or "workers_db" not in kw:
            from app.paths import SESSIONS_DIR, WORKERS_DB
            kw.setdefault("sessions_dir", Path(SESSIONS_DIR))
            kw.setdefault("workers_db", Path(WORKERS_DB))
        journal_to = kw.pop("journal_to", None)
        try:
            plan = build_plan(now=now, cfg=cfg, state=state, **kw)
        except (UnsafeRoot, RailUnavailable) as exc:
            state.append_event({"event": LEDGER_EVENT, "ok": False,
                                "error": f"{type(exc).__name__}: {exc}"[:400]})
            return "refused"
        row = {"event": LEDGER_EVENT, "ok": True, **plan.summary()}
        if cfg.get("apply_unattended"):
            res = apply_plan(plan, journal_to=journal_to or hygiene_journal(), confirm=True)
            row["applied"] = {"actions": len(res),
                              "done": sum(1 for r in res if r.get("result") in
                                          ("trashed", "removed", "deleted"))}
        state.append_event(row)
        return "applied" if cfg.get("apply_unattended") else "reported"
    finally:
        _TICK_LOCK.release()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.automod.hygiene", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    def knobs(p):
        p.add_argument("--min-age-days", type=float)
        p.add_argument("--branch-min-age-days", type=float)
        p.add_argument("--sessions-dir", type=Path, help="default: app.paths.SESSIONS_DIR")
        p.add_argument("--workers-db", type=Path, help="default: app.paths.WORKERS_DB")
        p.add_argument("--repo", type=Path, help="default: the production tree")

    p = sub.add_parser("plan", help="print what apply would do (read-only; the default)")
    knobs(p)
    p.add_argument("--json", type=Path, help="also write the plan as JSON here")
    a = sub.add_parser("apply", help="perform the plan")
    knobs(a)
    a.add_argument("--confirm", action="store_true", help="required")
    a.add_argument("--plan", type=Path, help="act only on candidates this saved plan lists "
                                             "that are still candidates now")
    a.add_argument("--journal", type=Path, help="default: app.paths.AUTOMOD_HYGIENE_JOURNAL")
    t = sub.add_parser("empty-trash", help="remove this tool's trash dirs past trash_age_days")
    t.add_argument("--confirm", action="store_true")
    t.add_argument("--older-than-days", type=float)
    t.add_argument("--journal", type=Path)
    c = sub.add_parser("checkout", help="run a command in a throwaway checkout of REV, then remove it")
    c.add_argument("rev")
    c.add_argument("command", nargs=argparse.REMAINDER)
    return ap


def _default_stores(args) -> tuple[Path | None, Path | None]:
    from app import paths
    if paths.IS_WORKTREE and (args.sessions_dir is None or args.workers_db is None):
        print("hygiene: app.paths is anchored to a worktree, so its sessions and "
              "workers.db are not production's; pass --sessions-dir and --workers-db",
              file=sys.stderr)
    return (args.sessions_dir or Path(paths.SESSIONS_DIR),
            args.workers_db or Path(paths.WORKERS_DB))


def main(argv: list[str] | None = None) -> int:
    argv = list(argv or [])
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        argv = ["plan", *argv]
    args = _parser().parse_args(argv)
    cmd = args.cmd
    cfg = hygiene_cfg()
    if cmd == "checkout":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        return scratch_checkout(args.rev, command)
    if cmd == "empty-trash":
        root = check_root(W.WORK_ROOT)
        if args.confirm and args.journal is None:
            from app import paths
            if paths.IS_WORKTREE:
                print("hygiene: refusing to journal into a worktree's data root; pass --journal",
                      file=sys.stderr)
                return 2
        res = empty_trash(trash_root_for(root),
                          older_than_days=float(args.older_than_days or cfg["trash_age_days"]),
                          journal_to=args.journal or hygiene_journal(), confirm=args.confirm)
        for r in res:
            print(f"{r['result']:>14}  {r['name']}  {_fmt_size(r['bytes'])}  {r['reason']}")
        print(f"{len(res)} trash dir(s) {'removed' if args.confirm else 'due'}")
        return 0
    sessions_dir, workers_db = _default_stores(args)
    plan = build_plan(repo=args.repo, min_age_days=args.min_age_days,
                      branch_min_age_days=args.branch_min_age_days,
                      sessions_dir=sessions_dir, workers_db=workers_db, cfg=cfg)
    print(format_plan(plan))
    if cmd == "plan":
        if args.json:
            args.json.write_text(json.dumps(plan.to_dict(), indent=1), encoding="utf-8")
        return 0
    if not args.confirm:
        print("\nhygiene: apply needs --confirm; nothing was changed", file=sys.stderr)
        return 2
    if args.journal is None:
        from app import paths
        if paths.IS_WORKTREE:
            print("hygiene: refusing to journal into a worktree's data root; pass --journal",
                  file=sys.stderr)
            return 2
    only = None
    if args.plan:
        saved = json.loads(args.plan.read_text(encoding="utf-8"))
        if saved.get("root") != plan.root or saved.get("repo") != plan.repo:
            print("hygiene: the saved plan is for another root or repo", file=sys.stderr)
            return 2
        only = [i for i in saved.get("items", []) if i.get("action")]
    res = apply_plan(plan, journal_to=args.journal or hygiene_journal(), only=only, confirm=True)
    for r in res:
        print(f"{r['result']:>10}  {r['action']:<16} {r['name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
