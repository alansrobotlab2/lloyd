"""The automod hygiene pruner (`scripts/automod/hygiene.py`).

Every safety rule the module states is pinned here against a real git repository
and a real work root under `tmp_path`: what it may act on, what it must keep, that
`apply` performs exactly the plan, that a stray is renamed (never removed), that a
registered checkout goes through `git worktree remove` without `--force`, that
`empty-trash` touches only trash this tool made, and that every action is journaled.
No network, no live store, no sleeps: ages are made with `os.utime`.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.automod import hygiene as H  # noqa: E402
from scripts.automod import state as S  # noqa: E402

DAY = 86400.0
NOW = time.time()


def g(repo: Path, *args: str, env: dict | None = None) -> str:
    r = subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo),
                        *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def age(path: Path, days: float) -> None:
    """Make `path` and everything inside it `days` old (never through a symlink)."""
    t = NOW - days * DAY
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path):
            for n in dirnames + filenames:
                os.utime(os.path.join(dirpath, n), (t, t), follow_symlinks=False)
    os.utime(path, (t, t), follow_symlinks=False)


class FakeState:
    def __init__(self, base: Path, current: str | None = None, rows=()):
        self.ROUNDS_DIR = base / "rounds"
        self.ROUNDS_DIR.mkdir(parents=True, exist_ok=True)
        self.STATE_DIR = base
        self._current = current
        self._rows = list(rows)
        self.events: list[dict] = []

    def read_current(self):
        return {"round_id": self._current} if self._current else None

    def gate_in_progress(self, rid):
        return None

    def land_in_progress(self, rid):
        return None

    def read_gate_marker(self, rid):
        p = self.ROUNDS_DIR / rid / "gate.running"
        return json.loads(p.read_text()) if p.exists() else None

    def read_land_marker(self, rid):
        p = self.ROUNDS_DIR / rid / "land.running"
        return json.loads(p.read_text()) if p.exists() else None

    def ledger_rows(self):
        return self._rows

    def append_event(self, row):
        self.events.append(row)


@pytest.fixture
def box(tmp_path):
    """A production stand-in repo, its work root, and a fake automod state."""
    prod = tmp_path / "prod" / "lloyd"
    prod.mkdir(parents=True)
    g(prod, "init", "-q", "-b", "main")
    (prod / "a.txt").write_text("a\n")
    g(prod, "add", "a.txt")
    g(prod, "commit", "-q", "-m", "first")
    root = tmp_path / "w" / "lloyd-work"
    root.mkdir(parents=True)
    st = FakeState(tmp_path / "state")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    db = tmp_path / "workers.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE queue (id INTEGER PRIMARY KEY, payload_json TEXT, state TEXT)")
    conn.commit()
    conn.close()
    proc = tmp_path / "proc"
    proc.mkdir()
    return SimpleNamespace(prod=prod, root=root, state=st, sessions=sessions, db=db, proc=proc,
                           journal=tmp_path / "journal.jsonl", tmp=tmp_path)


def plan(box, **kw):
    kw.setdefault("cfg", dict(H.DEFAULTS))
    return H.build_plan(box.root, box.prod, now=NOW, sessions_dir=box.sessions,
                        workers_db=box.db, proc=box.proc, production=box.prod,
                        state=box.state, **kw)


def entry(p, name):
    hits = [i for i in p.items if i.kind == "entry" and i.name == name]
    assert len(hits) == 1, (name, [i.name for i in p.items if i.kind == "entry"])
    return hits[0]


def checkout(box, name: str, days: float = 30, rev: str = "HEAD") -> Path:
    path = box.root / name
    g(box.prod, "worktree", "add", "-q", "--detach", str(path), rev)
    age(path, days)
    return path


# ---------------------------------------------------------------------------
# the root
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", " ", ".", "./", None, "lloyd-work"])
def test_an_empty_or_relative_root_is_refused(bad):
    with pytest.raises(H.UnsafeRoot):
        H.check_root(bad)


def test_a_missing_symlinked_misnamed_or_checkout_root_is_refused(box, tmp_path):
    with pytest.raises(H.UnsafeRoot):
        H.check_root(tmp_path / "nowhere" / "lloyd-work", production=box.prod)
    link = tmp_path / "l" / "lloyd-work"
    link.parent.mkdir()
    link.symlink_to(box.root)
    with pytest.raises(H.UnsafeRoot):
        H.check_root(link, production=box.prod)
    other = tmp_path / "scratch"
    other.mkdir()
    with pytest.raises(H.UnsafeRoot, match="not named"):
        H.check_root(other, production=box.prod)
    with pytest.raises(H.UnsafeRoot):
        H.check_root("/", production=box.prod)
    (box.root / ".git").mkdir()
    with pytest.raises(H.UnsafeRoot, match="checkout"):
        H.check_root(box.root, production=box.prod)


def test_a_root_around_or_inside_production_is_refused(tmp_path):
    prod = tmp_path / "lloyd-work" / "lloyd"
    prod.mkdir(parents=True)
    with pytest.raises(H.UnsafeRoot, match="overlaps"):
        H.check_root(tmp_path / "lloyd-work", production=prod)
    inner = tmp_path / "p" / "lloyd" / "lloyd-work"
    inner.mkdir(parents=True)
    with pytest.raises(H.UnsafeRoot, match="overlaps"):
        H.check_root(inner, production=tmp_path / "p" / "lloyd")


def test_the_cli_root_is_the_round_codes_resolver():
    src = (ROOT / "scripts" / "automod" / "hygiene.py").read_text()
    assert "W.WORK_ROOT if root is None else root" in src
    assert H.trash_root_for(Path("/x/lloyd-work")) == Path("/x/lloyd-work-trash")


# ---------------------------------------------------------------------------
# classification: what is a candidate and what is kept
# ---------------------------------------------------------------------------

def test_an_old_clean_registered_checkout_is_a_worktree_remove_candidate(box):
    checkout(box, "triage-1-base")
    it = entry(plan(box), "triage-1-base")
    assert (it.cls, it.action) == ("scratch-checkout", "worktree-remove")


def test_a_dirty_checkout_is_kept_and_never_forced(box):
    wt = checkout(box, "check-dirty")
    (wt / "untracked.txt").write_text("work\n")
    age(wt, 30)
    it = entry(plan(box), "check-dirty")
    assert it.action is None and it.cls == "dirty-checkout"


def test_a_checkout_whose_head_is_on_no_ref_is_kept(box):
    wt = checkout(box, "owed-commits")
    (wt / "b.txt").write_text("b\n")
    g(wt, "add", "b.txt")
    g(wt, "commit", "-q", "-m", "only here")
    age(wt, 30)
    it = entry(plan(box), "owed-commits")
    assert it.action is None and it.cls == "unpushed-commits"


def test_age_is_the_newest_mtime_inside_not_the_entrys_own(box):
    wt = checkout(box, "in-use")
    deep = wt / "sub" / "deeper"
    deep.mkdir(parents=True)
    age(wt, 30)
    (deep / "fresh.pyc").write_text("x")   # written now, deep inside
    os.utime(wt, (NOW - 30 * DAY,) * 2)
    assert entry(plan(box), "in-use").cls == "young"


def test_young_entries_are_kept_and_the_age_is_configurable(box):
    d = box.root / "fresh-scratch"
    d.mkdir()
    age(d, 5)
    assert entry(plan(box), "fresh-scratch").cls == "young"
    assert entry(plan(box, min_age_days=3), "fresh-scratch").action == "trash"
    with pytest.raises(ValueError):
        plan(box, min_age_days=0.5)


def test_unregistered_dirs_and_loose_files_are_trash_candidates(box):
    d = box.root / "cp-of-tree"
    d.mkdir()
    (d / "x").write_text("x")
    age(d, 40)
    f = box.root / "probe.py"
    f.write_text("print(1)")
    age(f, 40)
    p = plan(box)
    assert (entry(p, "cp-of-tree").cls, entry(p, "cp-of-tree").action) == ("stray-dir", "trash")
    assert (entry(p, "probe.py").cls, entry(p, "probe.py").action) == ("stray-file", "trash")
    assert entry(p, "cp-of-tree").bytes > 0


def test_symlinks_the_gate_tmp_root_and_production_are_kept(box):
    (box.root / "link").symlink_to(box.prod)
    t = box.root / ".t"
    t.mkdir()
    age(t, 90)
    p = plan(box)
    assert entry(p, "link").cls == "symlink"
    assert entry(p, ".t").cls == "gate-tmp-root"
    assert [i.cls for i in p.items if i.kind == "worktree" and i.name == str(box.prod)] == ["production-tree"]


def test_a_live_or_open_round_is_kept_at_any_age(box):
    checkout(box, "SM_20261201_000000", days=60)
    old_round = box.root / "SM_20261101_000000"
    old_round.mkdir()
    age(old_round, 60)
    box.state._current = "SM_20261101_000000"
    p = plan(box)
    assert entry(p, "SM_20261201_000000").cls == "open-round"
    assert entry(p, "SM_20261101_000000").cls == "live-round"


def test_a_registered_sm_named_scratch_is_a_pseudo_round_candidate(box):
    checkout(box, "SM_20261222_130302-base-613ca43bc")
    it = entry(plan(box), "SM_20261222_130302-base-613ca43bc")
    assert (it.cls, it.action) == ("pseudo-round-checkout", "worktree-remove")
    assert "open round" in it.reason


def test_a_round_dated_by_a_recent_ledger_row_is_young(box):
    d = box.root / "SM_20261101_000000"
    d.mkdir()
    age(d, 60)
    box.state._rows = [{"round_id": "SM_20261101_000000", "ts": NOW - 2 * DAY}]
    assert entry(plan(box), "SM_20261101_000000").cls == "young"


def test_a_path_a_live_session_names_is_kept(box):
    d = box.root / "check-5293"
    d.mkdir()
    age(d, 30)
    (box.sessions / "20261224_000000_owedcheck_abcd.json").write_text(
        json.dumps({"cmd": f"cd {box.root}/check-5293 && pytest"}))
    it = entry(plan(box), "check-5293")
    assert it.cls == "referenced" and "sessions" in it.reason


def test_a_session_not_written_in_the_live_window_does_not_hold_a_path(box):
    d = box.root / "check-old"
    d.mkdir()
    age(d, 30)
    s = box.sessions / "20261201_000000_owedcheck_abcd.json"
    s.write_text(json.dumps({"cmd": f"cd {box.root}/check-old"}))
    age(s, 10)
    assert entry(plan(box), "check-old").action == "trash"


def test_a_path_a_queued_job_names_is_kept_and_a_finished_one_is_not(box):
    for name in ("queued-ref", "done-ref"):
        (box.root / name).mkdir()
        age(box.root / name, 30)
    conn = sqlite3.connect(box.db)
    conn.execute("INSERT INTO queue (payload_json, state) VALUES (?, 'queued')",
                 (json.dumps({"w": f"{box.root}/queued-ref"}),))
    conn.execute("INSERT INTO queue (payload_json, state) VALUES (?, 'completed')",
                 (json.dumps({"w": f"{box.root}/done-ref"}),))
    conn.commit()
    conn.close()
    p = plan(box)
    assert entry(p, "queued-ref").cls == "referenced"
    assert entry(p, "done-ref").action == "trash"


def test_a_path_a_running_process_has_open_is_kept(box):
    d = box.root / "running-here"
    d.mkdir()
    age(d, 30)
    (box.proc / "4242").mkdir()
    (box.proc / "4242" / "cwd").symlink_to(d / "sub")
    it = entry(plan(box), "running-here")
    assert it.cls == "referenced" and "processes" in it.reason


def test_an_unreadable_rail_keeps_everything_and_apply_refuses(box):
    d = box.root / "would-go"
    d.mkdir()
    age(d, 30)
    box.db.unlink()
    p = plan(box)
    assert p.rails["jobs"] != "ok"
    assert entry(p, "would-go").cls == "rail-unreadable"
    assert not p.candidates() or all(i.kind != "entry" for i in p.candidates())
    with pytest.raises(H.RailUnavailable):
        H.apply_plan(p, journal_to=box.journal, confirm=True)


def test_a_clone_with_local_commits_is_kept(box):
    clone = box.root / "tri-clone"
    subprocess.run(["git", "clone", "-q", str(box.prod), str(clone)], check=True)
    (clone / "c.txt").write_text("c")
    g(clone, "add", "c.txt")
    g(clone, "commit", "-q", "-m", "local only")
    age(clone, 30)
    assert entry(plan(box), "tri-clone").cls == "clone-with-local-commits"


def test_a_worktree_registered_in_another_repo_is_kept(box, tmp_path):
    other = tmp_path / "sandbox"
    other.mkdir()
    g(other, "init", "-q", "-b", "main")
    (other / "s").write_text("s")
    g(other, "add", "s")
    g(other, "commit", "-q", "-m", "s")
    g(other, "worktree", "add", "-q", "--detach", str(box.root / "sandbox-wt"), "HEAD")
    age(box.root / "sandbox-wt", 30)
    assert entry(plan(box), "sandbox-wt").cls == "registered-elsewhere"


# ---------------------------------------------------------------------------
# refs
# ---------------------------------------------------------------------------

def _old_commit_env(days: float) -> dict:
    stamp = f"{int(NOW - days * DAY)} +0000"
    return {**os.environ, "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}


def test_branches_go_only_when_settled_old_and_kept_elsewhere(box):
    g(box.prod, "branch", "automod/SM_20261001_000000")              # tip in main, old below
    g(box.prod, "commit", "-q", "--allow-empty", "-m", "landed", env=_old_commit_env(60))
    g(box.prod, "branch", "-f", "automod/SM_20261001_000000", "HEAD")
    g(box.prod, "checkout", "-q", "-b", "automod/SM_20261002_000000")  # tip on no other ref
    g(box.prod, "commit", "-q", "--allow-empty", "-m", "refused", env=_old_commit_env(60))
    g(box.prod, "checkout", "-q", "main")
    g(box.prod, "branch", "automod/SM_20261220_000000")              # tip in main, young
    g(box.prod, "commit", "-q", "--allow-empty", "-m", "fresh")
    g(box.prod, "branch", "-f", "automod/SM_20261220_000000", "HEAD")
    g(box.prod, "update-ref", "refs/automod/rounds/SM_20261001_000000", "HEAD~1")
    p = plan(box)
    by = {i.name: i for i in p.items if i.kind in ("branch", "keep-ref")}
    old = by["refs/heads/automod/SM_20261001_000000"]
    assert (old.cls, old.action) == ("settled-branch", "delete-ref")
    assert by["refs/heads/automod/SM_20261002_000000"].cls == "sole-record"
    assert by["refs/heads/automod/SM_20261220_000000"].cls == "young-branch"
    assert by["refs/automod/rounds/SM_20261001_000000"].cls == "kept-history"
    assert all(i.action is None for i in p.items if i.kind == "keep-ref")


def test_a_branch_checked_out_in_a_worktree_is_kept(box):
    g(box.prod, "branch", "automod/SM_20261001_000001")
    g(box.prod, "worktree", "add", "-q", str(box.root / "SM_20261001_000001"),
      "automod/SM_20261001_000001")
    by = {i.name: i for i in plan(box, branch_min_age_days=1).items if i.kind == "branch"}
    assert by["refs/heads/automod/SM_20261001_000001"].cls in ("checked-out", "live-branch")


def test_apply_deletes_a_ref_only_at_the_planned_sha(box):
    g(box.prod, "commit", "-q", "--allow-empty", "-m", "old", env=_old_commit_env(60))
    g(box.prod, "branch", "automod/SM_20261001_000000")
    g(box.prod, "branch", "automod/SM_20261001_000009")
    p = plan(box)
    # One branch moves after the plan: its delete must fail, not take the new tip.
    g(box.prod, "commit", "-q", "--allow-empty", "-m", "moved")
    g(box.prod, "branch", "-f", "automod/SM_20261001_000009", "HEAD")
    res = H.apply_plan(p, journal_to=box.journal, confirm=True)
    out = {r["name"]: r["result"] for r in res}
    assert out["refs/heads/automod/SM_20261001_000000"] == "deleted"
    assert out["refs/heads/automod/SM_20261001_000009"].startswith("failed")
    assert g(box.prod, "branch", "--list", "automod/*").split() == ["automod/SM_20261001_000009"]


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

def test_apply_needs_an_explicit_confirm(box):
    with pytest.raises(PermissionError):
        H.apply_plan(plan(box), journal_to=box.journal)


def test_apply_renames_into_dated_trash_removes_clean_checkouts_and_journals(box):
    checkout(box, "check-clean")
    d = box.root / "stray"
    d.mkdir()
    (d / "f").write_text("f" * 5000)
    age(d, 30)
    young = box.root / "young"
    young.mkdir()
    dirty = checkout(box, "check-dirty")
    (dirty / "u").write_text("u")
    age(dirty, 30)
    p = plan(box)
    res = H.apply_plan(p, journal_to=box.journal, confirm=True)
    assert {r["name"]: r["result"] for r in res} == {"check-clean": "removed", "stray": "trashed"}
    assert not (box.root / "check-clean").exists() and not (box.root / "stray").exists()
    assert young.exists() and (dirty / "u").exists()
    assert str(box.root / "check-clean") not in g(box.prod, "worktree", "list")
    trash = H.trash_root_for(box.root)
    bins = [b for b in trash.iterdir() if H.TRASH_STAMP_RE.fullmatch(b.name)]
    assert len(bins) == 1 and (bins[0] / "stray" / "f").read_text() == "f" * 5000
    man = json.loads((bins[0] / H.MANIFEST_NAME).read_text())
    assert man["tool"] == H.TOOL_ID and man["entries"][0]["from"] == str(box.root / "stray")
    rows = [json.loads(ln) for ln in box.journal.read_text().splitlines()]
    assert {r["name"] for r in rows} == {"check-clean", "stray"}
    for r in rows:
        assert {"ts", "action", "reason", "bytes", "class", "result"} <= set(r)
    assert next(r for r in rows if r["name"] == "stray")["bytes"] > 0


def test_apply_performs_only_what_a_saved_plan_also_lists(box):
    for n in ("one", "two"):
        (box.root / n).mkdir()
        age(box.root / n, 30)
    p = plan(box)
    saved = [i for i in p.to_dict()["items"] if i["name"] == "one"]
    res = H.apply_plan(p, journal_to=box.journal, confirm=True, only=saved)
    assert [r["name"] for r in res] == ["one"]
    assert (box.root / "two").exists()


def test_apply_skips_an_entry_changed_since_the_plan(box):
    f = box.root / "note.txt"
    f.write_text("x")
    age(f, 30)
    p = plan(box)
    f.write_text("touched")
    res = H.apply_plan(p, journal_to=box.journal, confirm=True)
    assert res[0]["result"].startswith("skipped") and f.exists()


def test_a_checkout_dirtied_after_the_plan_is_kept_not_forced(box):
    wt = checkout(box, "check-late")
    p = plan(box)
    (wt / "late.txt").write_text("work")
    res = H.apply_plan(p, journal_to=box.journal, confirm=True)
    assert res[0]["result"].startswith("kept")
    assert (wt / "late.txt").read_text() == "work"


def test_apply_refuses_a_trash_root_on_another_filesystem(box, monkeypatch):
    (box.root / "x").mkdir()
    age(box.root / "x", 30)
    p = plan(box)
    monkeypatch.setattr(H, "_same_fs", lambda a, b: False)
    with pytest.raises(H.UnsafeRoot, match="filesystem"):
        H.apply_plan(p, journal_to=box.journal, confirm=True)
    assert (box.root / "x").exists()


def test_markers_and_state_dirs_are_reported_and_never_touched(box):
    rd = box.state.ROUNDS_DIR / "SM_20261124_152419"
    rd.mkdir()
    marker = rd / "land.running"
    marker.write_text(json.dumps({"pid": 999999999, "started_iso": "2026-11-24T15:50:50Z"}))
    (box.root / "x").mkdir()
    age(box.root / "x", 30)
    p = plan(box)
    m = [i for i in p.items if i.kind == "marker"]
    assert [(i.name, i.cls, i.action) for i in m] == [
        ("SM_20261124_152419/land.running", "stale-marker", None)]
    assert [i.cls for i in p.items if i.kind == "state"] == ["round-state-dirs"]
    H.apply_plan(p, journal_to=box.journal, confirm=True)
    assert marker.exists() and rd.exists()


# ---------------------------------------------------------------------------
# empty-trash
# ---------------------------------------------------------------------------

def _trash_bin(trash: Path, name: str, created_days: float, manifest: bool = True) -> Path:
    d = trash / name
    d.mkdir(parents=True)
    (d / "payload").write_text("p")
    if manifest:
        (d / H.MANIFEST_NAME).write_text(json.dumps(
            {"tool": H.TOOL_ID, "created_at": NOW - created_days * DAY, "entries": []}))
    return d


def test_empty_trash_removes_only_its_own_old_trash(box, tmp_path):
    trash = H.trash_root_for(box.root)
    old = _trash_bin(trash, "20261101T000000Z-1", 40)
    young = _trash_bin(trash, "20261220T000000Z-1", 4)
    foreign = _trash_bin(trash, "20261101T000000Z-2", 40, manifest=False)
    misnamed = _trash_bin(trash, "keep-me", 40)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("p")
    (old / "link").symlink_to(outside)
    (trash / "20261101T000000Z-3").symlink_to(outside)
    dry = H.empty_trash(trash, older_than_days=14, journal_to=box.journal, now=NOW, root=box.root)
    assert [r["name"] for r in dry] == ["20261101T000000Z-1"] and old.exists()
    assert not box.journal.exists()
    res = H.empty_trash(trash, older_than_days=14, journal_to=box.journal, confirm=True,
                        now=NOW, root=box.root)
    assert [r["result"] for r in res] == ["removed"]
    assert not old.exists() and young.exists() and foreign.exists() and misnamed.exists()
    assert (outside / "precious").exists()
    assert json.loads(box.journal.read_text())["action"] == "rmtree-trash"
    with pytest.raises(ValueError):
        H.empty_trash(trash, older_than_days=0, journal_to=box.journal, root=box.root)


def test_empty_trash_refuses_a_trash_root_that_is_not_beside_the_work_root(box, tmp_path):
    with pytest.raises(H.UnsafeRoot):
        H.empty_trash(tmp_path / "elsewhere-trash", older_than_days=14, journal_to=box.journal,
                      confirm=True, root=box.root)


# ---------------------------------------------------------------------------
# the throwaway checkout helper
# ---------------------------------------------------------------------------

def test_scratch_checkout_runs_at_the_rev_and_removes_itself(box):
    out = box.tmp / "seen.txt"
    rc = H.scratch_checkout("HEAD", [sys.executable, "-c",
                                     f"import os; open({str(out)!r},'w').write(os.getcwd())"],
                            root=box.root, repo=box.prod)
    assert rc == 0
    ran_in = Path(out.read_text())
    assert ran_in.parent == box.root and ran_in.name.startswith("hyg-")
    assert not ran_in.exists() and list(box.root.iterdir()) == []
    assert str(ran_in) not in g(box.prod, "worktree", "list")


def test_scratch_checkout_cleans_up_after_a_failing_command(box):
    rc = H.scratch_checkout("HEAD", [sys.executable, "-c", "import sys; open('junk','w'); sys.exit(3)"],
                            root=box.root, repo=box.prod)
    assert rc == 3 and list(box.root.iterdir()) == []
    with pytest.raises(ValueError):
        H.scratch_checkout("no-such-rev", ["true"], root=box.root, repo=box.prod)


# ---------------------------------------------------------------------------
# housekeeping, config and the fence
# ---------------------------------------------------------------------------

def test_housekeeping_reports_a_ledger_row_and_never_applies_while_off(box):
    (box.root / "x").mkdir()
    age(box.root / "x", 30)
    cfg = dict(H.DEFAULTS)
    kw = dict(root=box.root, repo=box.prod, sessions_dir=box.sessions, workers_db=box.db,
              proc=box.proc, production=box.prod, journal_to=box.journal)
    assert H.housekeeping_tick(now=NOW, cfg=cfg, background=False, state=box.state, **kw) == "reported"
    row = box.state.events[-1]
    assert row["event"] == H.LEDGER_EVENT and row["candidates"] == 1
    assert row["by_class"]["entry:stray-dir"]["n"] == 1
    assert (box.root / "x").exists() and not box.journal.exists()
    assert H.housekeeping_tick(now=NOW + 60, cfg=cfg, background=False, state=box.state, **kw) == "not-due"
    cfg["apply_unattended"] = True
    assert H.housekeeping_tick(now=NOW + 2 * DAY, cfg=cfg, background=False, state=box.state,
                               **kw) == "applied"
    assert not (box.root / "x").exists() and box.journal.exists()


def test_housekeeping_is_silent_when_off_or_not_production(box):
    assert H.housekeeping_tick(cfg={**H.DEFAULTS, "report": False}, state=box.state) == "off"
    # This test runs from a worktree or a round, never from production's own tree.
    assert H.housekeeping_tick(cfg=dict(H.DEFAULTS), state=box.state) == "not-production"


def test_the_shipped_config_reports_and_never_applies_unattended():
    cfg = H.hygiene_cfg(ROOT)
    assert cfg["report"] is True and cfg["apply_unattended"] is False
    assert cfg["min_age_days"] >= 7 and cfg["trash_age_days"] >= 7
    assert H.DEFAULTS["apply_unattended"] is False


def test_a_round_may_not_change_the_hygiene_block():
    from scripts.automod import spec
    assert spec._config_denied_prefix("automod.hygiene.apply_unattended") == "automod.hygiene"
    assert spec._config_denied_prefix("automod.hygiene.min_age_days") == "automod.hygiene"


def test_the_journal_lives_under_the_data_root():
    from app import paths
    assert paths.AUTOMOD_HYGIENE_JOURNAL.parent.parent == paths.DATA_ROOT


def test_restated_constants_match_their_owners():
    sweep = (ROOT / "scripts" / "groundskeeper" / "retention-sweep.py").read_text()
    assert re.search(rf"^STATE_ROUNDS_REOPEN_DIRS = {H.STATE_ROUNDS_REOPEN_DIRS}$", sweep, re.M)
    assert re.search(rf"^STATE_ROUNDS_REOPEN_MB = {H.STATE_ROUNDS_REOPEN_MB}$", sweep, re.M)
    gate = (ROOT / "scripts" / "automod" / "gate.py").read_text()
    assert re.search(rf'^CHILD_TMP_DIRNAME = "{re.escape(H.CHILD_TMP_DIRNAME)}"', gate, re.M)
    from scripts.automod import round as R
    assert H.ROUND_ID_RE.fullmatch(R._round_id())


# ---------------------------------------------------------------------------
# a scratch checkout named after a round does not hold a round slot
# ---------------------------------------------------------------------------

def test_a_checkout_named_after_a_round_is_not_an_open_round():
    """2026-12-22..24: `SM_20261222_130302-base-613ca43bc/home/lloyd`, a session's
    base checkout, counted against depth 2 beside two real rounds."""
    from workers.sources import autocode as I
    root = I._LOOP_WORKTREE_ROOT
    pseudo = [str(root / n / "home" / "lloyd") for n in
              ("SM_20261222_130302-base-613ca43bc", "SM_5281_check", "SM_20261013_041452-before")]
    real = [str(root / "SM_20261224_174507" / "home" / "lloyd"),
            str(root / "SM_20261224_174507-drill"),
            str(root / "SM_A" / "home" / "lloyd"),
            str(root / "review_cal" / "home" / "lloyd")]
    owned, stray = I._loop_worktrees(pseudo + real)
    assert owned == real and stray == pseudo
