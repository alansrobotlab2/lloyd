"""#5035: a foreground Bash write is recorded in the change ledger and reverts.

`agent_mcp/_bash_change_ledger.py` pre-images the targets a command's text names
(`sed -i`, `perl -i`, `>`/`>>`, `tee`, the destination of `cp`/`mv`/`install`) and
records the ones whose bytes changed through `_change_ledger`'s own `begin` /
`snapshot_pre` / `commit`, so `_change_ledger.revert` puts them back. The drills run
the real shell through `builtin_bash._bash` with a session and turn bound the way
`main.call_tool` binds them, against a ledger root under `tmp_path`.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_mcp import _bash_change_ledger as BL  # noqa: E402
from agent_mcp import _change_ledger as CL  # noqa: E402
from agent_mcp import _task_registry as TR  # noqa: E402
from agent_mcp import builtin_bash as B  # noqa: E402
from agent_mcp import builtin_fs as FS  # noqa: E402

SID = "20261209_130000_c0ffee"
TURN = "turn-5035"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    CL.reset()
    FS.reset_read_records()
    root = tmp_path / "sessions"
    root.mkdir()
    monkeypatch.setattr(CL, "CHANGES_ROOT", root)
    cfg = dict(CL._DEFAULTS)
    monkeypatch.setattr(CL, "config", lambda: dict(cfg))
    # tmp_path lives under /tmp (or the gate's TMPDIR), which production excludes on
    # purpose; here only the ledger's own root is excluded.
    monkeypatch.setattr(BL, "_excluded", lambda real: real.startswith(str(root)))
    monkeypatch.setattr(B, "get_bound_session", lambda: SID)
    tok = TR.current_turn_id.set(TURN)
    work = tmp_path / "work"
    work.mkdir()
    yield type("L", (), {"work": work, "cfg": cfg, "root": root})
    TR.current_turn_id.reset(tok)
    CL.reset()


def bash(command: str, cwd: Path) -> str:
    return asyncio.run(B._bash({"command": command, "cwd": str(cwd)}))


def entries() -> dict[str, dict]:
    return {Path(e["real"]).name: e for e in CL.list_changes(SID, TURN)}


# ── the drill ─────────────────────────────────────────────────────────────


def test_sed_in_place_is_recorded_and_reverted(ledger):
    f = ledger.work / "notes.txt"
    f.write_text("alpha\nbeta\n")
    bash("sed -i 's/alpha/ALPHA/' notes.txt", ledger.work)
    assert f.read_text() == "ALPHA\nbeta\n"
    e = entries()["notes.txt"]
    assert e["op"] == "bash" and e["snapshot"] == "ok"
    [res] = CL.revert(SID, TURN)
    assert res["status"] == "restored", res
    assert f.read_text() == "alpha\nbeta\n"


def test_each_write_shape_is_recorded(ledger):
    w = ledger.work
    for name in ("r.txt", "a.txt", "t.txt", "dst.txt", "mvd.txt", "p.txt"):
        (w / name).write_text("old\n")
    (w / "src.txt").write_text("new\n")
    (w / "mvsrc.txt").write_text("moved\n")
    (w / "sub").mkdir()
    (w / "sub" / "src.txt").write_text("old\n")
    bash("echo new > r.txt; echo more >> a.txt; echo tee | tee t.txt >/dev/null; "
         "cp src.txt dst.txt; mv mvsrc.txt mvd.txt; cp src.txt sub/; "
         "perl -pi -e 's/old/perl/' p.txt", w)
    got = {n: e["op"] for n, e in entries().items()}
    for name in ("r.txt", "a.txt", "t.txt", "dst.txt", "mvd.txt", "src.txt", "p.txt"):
        assert got.get(name) == "bash", (name, got)
    results = {Path(r["real"]).name: r["status"] for r in CL.revert(SID, TURN)}
    assert set(results.values()) == {"restored"}, results
    for name in ("r.txt", "a.txt", "t.txt", "dst.txt", "mvd.txt", "p.txt"):
        assert (w / name).read_text() == "old\n", name
    assert (w / "sub" / "src.txt").read_text() == "old\n"


def test_a_non_existent_target_is_recorded_as_created_and_reverts_by_unlinking(ledger):
    bash("printf 'hello\\n' > fresh.txt", ledger.work)
    e = entries()["fresh.txt"]
    assert e["op"] == "create" and e["snapshot"] == "none"
    [res] = CL.revert(SID, TURN)
    assert res["status"] == "deleted" and not (ledger.work / "fresh.txt").exists()


def test_a_target_over_the_size_bound_is_skipped(ledger):
    ledger.cfg["bash_max_bytes"] = 64
    big = ledger.work / "big.txt"
    big.write_text("x" * 200 + "\n")
    small = ledger.work / "small.txt"
    small.write_text("x\n")
    bash("sed -i 's/x/y/' big.txt small.txt", ledger.work)
    got = entries()
    assert "big.txt" not in got and got["small.txt"]["op"] == "bash"


def test_the_per_call_count_is_bounded(ledger):
    ledger.cfg["bash_max_targets"] = 3
    names = [f"f{i}.txt" for i in range(6)]
    for n in names:
        (ledger.work / n).write_text("a\n")
    bash("sed -i 's/a/b/' " + " ".join(names), ledger.work)
    assert len(entries()) == 3


def test_an_unchanged_target_records_nothing(ledger):
    (ledger.work / "same.txt").write_text("keep\n")
    bash("sed -i 's/absent/x/' same.txt", ledger.work)
    assert entries() == {}


def test_first_writer_wins_and_a_moved_file_is_refused(ledger, monkeypatch):
    """An Edit earlier in the turn keeps its pre-image; the Bash write only moves the
    post-image; a write from outside the turn afterwards makes revert refuse."""
    f = ledger.work / "doc.txt"
    f.write_text("v0\n")
    monkeypatch.setattr(FS, "get_bound_session", lambda: SID)
    monkeypatch.setattr(FS, "_gates_enabled", lambda: False)
    asyncio.run(FS.call_tool("Edit", {"file_path": str(f), "old_string": "v0",
                                      "new_string": "v1"}))
    bash("sed -i 's/v1/v2/' doc.txt", ledger.work)
    e = entries()["doc.txt"]
    assert e["op"] == "edit" and e["writes"] == 2
    [res] = CL.revert(SID, TURN)
    assert res["status"] == "restored" and f.read_text() == "v0\n"

    CL.reset()
    tok = TR.current_turn_id.set(TURN + "-b")
    try:
        bash("sed -i 's/v0/v3/' doc.txt", ledger.work)
        f.write_text("someone else\n")
        [res] = CL.revert(SID, TURN + "-b")
        assert res["status"] == "refused" and "changed since" in res["reason"]
    finally:
        TR.current_turn_id.reset(tok)


def test_no_turn_means_no_ledger_and_the_command_still_runs(ledger):
    TR.current_turn_id.set("")
    f = ledger.work / "x.txt"
    f.write_text("a\n")
    bash("sed -i 's/a/b/' x.txt", ledger.work)
    assert f.read_text() == "b\n" and CL.list_changes(SID, "") == []


def test_a_raising_ledger_leaves_the_command_and_its_result_alone(ledger, monkeypatch):
    f = ledger.work / "x.txt"
    f.write_text("a\n")
    monkeypatch.setattr(CL, "begin", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    out = bash("sed -i 's/a/b/' x.txt && echo done", ledger.work)
    assert out.strip() == "done" and f.read_text() == "b\n"


# ── the parser ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("cmd, want", [
    ("sed -i 's/a/b/' f1 f2", ["f1", "f2"]),
    ("sed -i.bak -e s/a/b/ -e s/c/d/ f1", ["f1"]),
    ("sed --in-place=.orig 's/a/b/' f1", ["f1"]),
    ("sed -n 's/a/b/p' f1", []),                       # not in place
    ("sed -Ei 's/a/b/' f1", ["f1"]),
    ("perl -0777 -pi -e 's/a/b/' f1", ["f1"]),
    ("perl -i.bak -pe 's/a/b/' f1 f2", ["f1", "f2"]),
    ("grep x f1 > out 2>/dev/null", ["out", "/dev/null"]),
    ("cmd 2>&1 | tee -a log1 log2", ["log1", "log2"]),
    ("cmd &> all.log", ["all.log"]),
    ("sudo tee /etc/x.conf < in", ["/etc/x.conf"]),
    ("cp -f a b", ["b"]),
    ("mv -t dest a b", ["dest/a", "dest/b"]),
    ("install -m 644 a /usr/local/bin/a", ["/usr/local/bin/a"]),
    ("install -d /opt/x", []),
    ("cat x | grep y", []),
    ("echo $(date) > $(mktemp)", []),
])
def test_targets_parse(cmd, want, tmp_path):
    got = BL.targets(cmd, str(tmp_path))
    rel = [os.path.relpath(p, tmp_path) if p.startswith(str(tmp_path)) else p for p in got]
    assert rel == want


def test_targets_follow_cd_expand_globs_and_skip_heredoc_bodies(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.md").write_text("")
    (tmp_path / "d" / "b.md").write_text("")
    cmd = ("cd d && sed -i 's/x/y/' *.md\n"
           "cat > made.txt <<'EOF'\n"
           "echo nope > not-a-target.txt\n"
           "EOF\n")
    got = BL.targets(cmd, str(tmp_path))
    assert got == [str(tmp_path / "d" / "a.md"), str(tmp_path / "d" / "b.md"),
                   str(tmp_path / "d" / "made.txt")]


def test_cp_into_an_existing_directory_names_the_file_inside_it(tmp_path):
    (tmp_path / "dir").mkdir()
    assert BL.targets("cp a.txt b.txt dir", str(tmp_path)) == [
        str(tmp_path / "dir" / "a.txt"), str(tmp_path / "dir" / "b.txt")]


def test_production_excludes_device_temp_and_ledger_paths():
    assert BL._excluded("/dev/null") and BL._excluded("/tmp/x") and BL._excluded("/proc/1/fd")
    assert BL._excluded(os.path.realpath(str(CL.CHANGES_ROOT)) + "/a.changes/t/x.pre")
    assert not BL._excluded(os.path.expanduser("~/some/project/file.txt"))
