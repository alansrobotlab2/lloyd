"""Runtime data lives outside the code tree, and every copy of the code gets its own.

On 2026-09-22 a pytest fixture teardown deleted `~/lloyd`, and the sessions,
databases, `_pipeline/` and logs went with the code. They moved to
`~/lloyd-data` (`architecture/data-home.md`). What this pins:

* the resolver: production gets `~/lloyd-data` only when it carries its marker
  (never a silent fallback into the tree), any other checkout keeps its own,
  and `LLOYD_DATA` wins;
* isolation: a round's test rungs, its canary and this suite each get a scratch
  root — the data used to be isolated by living inside the worktree, and a path
  outside it isolates nothing unless someone sets it;
* the guardian's data tripwire, the snapshot and restore scripts, and the
  one-shot migration, all against temp trees;
* the guardian's knowledge-graph path (#1525): derived from this resolver by file
  path, because the watchdog runs system python on a staged snapshot and cannot
  import `app.paths`, and degrading to its own literal rather than failing to
  boot when the resolver is missing or refuses;
* the cutover script's timer fleet (#1793): every name it stops and starts around
  the migration resolves to a unit file that exists, the tailnet renewal timer is
  one of them, and its fleet stop survives a unit this box never installed;
* the memory-capture watermark (#2294): composed by this resolver rather than from
  the extracting script's own directory, because a checkout tracks no `state.json`,
  so a watermark kept in the tree was a watermark that was never read — and the file
  it wrote on the pass that finally wrote one was untracked-but-un-ignored dirt in
  the very checkout a round's `git add -A` reaper sweeps.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pytest

import app.paths as paths
from app import ww_diag

ROOT = Path(__file__).resolve().parent.parent
GUARDIAN_DIR = ROOT / "agent-services" / "guardian"
sys.path.insert(0, str(GUARDIAN_DIR))

import datawatch as DW  # noqa: E402
import guardian as G  # noqa: E402
import policy  # noqa: E402
import vaultwatch as VW  # noqa: E402


# ── the resolver ─────────────────────────────────────────────────────────────

def _resolve(tmp_path, *, env=None, tree=None, worktree=False, marker=True):
    live = tmp_path / "home" / "lloyd"
    live.mkdir(parents=True, exist_ok=True)
    prod = tmp_path / "home" / "lloyd-data"
    prod.mkdir(parents=True, exist_ok=True)
    if marker:
        (prod / paths.DATA_ROOT_MARKER).write_text("{}")
    return paths.resolve_data_root(env=env, lloyd_home=(tree or live).resolve(),
                                   is_worktree=worktree, live_checkout=live,
                                   production_root=prod), prod


def test_production_uses_the_data_root_outside_the_tree(tmp_path):
    root, prod = _resolve(tmp_path)
    assert root == prod
    assert not root.is_relative_to(tmp_path / "home" / "lloyd")


def test_production_without_its_marker_refuses_rather_than_writing_into_the_tree(tmp_path):
    with pytest.raises(paths.DataRootMissing, match="refuses to fall back"):
        _resolve(tmp_path, marker=False)


def test_any_other_checkout_keeps_its_own_data(tmp_path):
    sandbox = tmp_path / "lloyd-sandbox"
    sandbox.mkdir()
    root, prod = _resolve(tmp_path, tree=sandbox)
    assert root == sandbox / ".lloyd-data" and root != prod


def test_a_worktree_of_the_live_path_is_not_production(tmp_path):
    # A linked worktree at the live path (a round layout under a swapped HOME)
    # is judged by `.git` being a file, not by where it sits.
    root, prod = _resolve(tmp_path, worktree=True)
    assert root != prod and root.name == ".lloyd-data"


def test_the_environment_wins(tmp_path):
    root, _ = _resolve(tmp_path, env=str(tmp_path / "elsewhere"))
    assert root == tmp_path / "elsewhere"


def test_this_suite_never_resolves_the_live_root():
    assert paths.DATA_ROOT != paths.PRODUCTION_DATA_ROOT
    assert os.environ["LLOYD_DATA"] == str(paths.DATA_ROOT)
    # `AUTONOMY_DESCRIPTION_LEDGER_PATH` joined this list with #2534: its writer is
    # engine code sitting on the MCP task-write path, so a row landing inside a
    # checkout would put a guard's witness where the 2026-09-22 teardown lives.
    for const in (paths.SESSIONS_DIR, paths.WORKERS_DB, paths.USAGE_DB, paths.LOGS_DIR,
                  paths.VAULT_KG_DB_DEFAULT, paths.EVENT_LOGS_DIR, paths.TASKS_DIR,
                  paths.AUTONOMY_DESCRIPTION_LEDGER_PATH):
        assert const.is_relative_to(paths.DATA_ROOT), const


def test_the_production_root_is_read_off_passwd_not_home(monkeypatch):
    import pwd
    monkeypatch.setenv("HOME", "/nonexistent-round-home")
    assert paths.production_data_root() == Path(pwd.getpwuid(os.getuid()).pw_dir) / "lloyd-data"


def test_config_expands_the_data_root_it_resolved_without_exporting_it(monkeypatch):
    from app import config
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    got = config._expand({"db": "${LLOYD_DATA}/workers.db", "x": ["${LLOYD_DATA}/_pipeline"]})
    assert got == {"db": f"{paths.DATA_ROOT}/workers.db", "x": [f"{paths.DATA_ROOT}/_pipeline"]}
    assert "LLOYD_DATA" not in os.environ


def test_the_workers_db_follows_the_data_root():
    from workers.queue import configured_db_path
    assert configured_db_path() == paths.WORKERS_DB


# ── a round, its canary ──────────────────────────────────────────────────────

def test_a_round_home_never_links_the_live_data_root(tmp_path, monkeypatch):
    from scripts.automod import worktree as W
    real = tmp_path / "real"
    (real / "lloyd-data" / "sessions").mkdir(parents=True)
    (real / "obsidian").mkdir()
    monkeypatch.setenv("HOME", str(real))
    wt = tmp_path / "work" / "SM_x" / "home" / "lloyd"
    wt.mkdir(parents=True)
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(W, "round_home", lambda rid: wt.parent)
    home = W.ensure_round_home("SM_x")
    assert (home / "obsidian").is_symlink()
    data = home / "lloyd-data"
    assert data.is_dir() and not data.is_symlink()
    assert not any(data.iterdir())
    assert W.round_data_root("SM_x") == data


def test_every_gate_child_gets_the_round_data_root_except_live_baselines(tmp_path, monkeypatch):
    """Every child is isolated; the one that writes a live baseline is isolated
    to PRODUCTION rather than left to resolve a data root for itself.

    `live_data` used to mean "unset", which was only ever a way of saying
    "inherit from the tree the script runs in" — safe while the prompt-surface
    launch ran from the live checkout, and a record destined for the worktree's
    own `.lloyd-data/` once #1790 moved that launch into the round's tree, since
    rule 3 of `app.data_root` keeps any non-production checkout's data inside it.
    Name the root, and the baseline lands where `compare_tool_choice.py` will
    look for it after the worktree is gone:
    `tests/test_gate_prompt_surface_rung.py::test_the_live_data_root_is_named_so_the_baseline_outlives_the_round`.
    """
    from app.data_root import production_data_root
    from scripts.automod import gate as GT
    from scripts.automod import worktree as W
    monkeypatch.setattr(W, "round_dir", lambda rid: tmp_path / rid)
    monkeypatch.setattr(W, "round_home", lambda rid: tmp_path / rid / "home")
    g = GT.Gate.__new__(GT.Gate)
    g.round_id, g.worktree = "SM_y", tmp_path / "SM_y" / "home" / "lloyd"
    env = g._child_env()
    assert env["LLOYD_DATA"] == str(tmp_path / "SM_y" / "home" / "lloyd-data")
    assert Path(env["LLOYD_DATA"]).is_dir()
    live = g._child_env(live_data=True)
    assert live["LLOYD_DATA"] == str(production_data_root())
    assert live["LLOYD_DATA"] != env["LLOYD_DATA"]


def test_the_canary_gets_its_own_data_root(tmp_path):
    from scripts.automod import canary_config as CC
    rd = tmp_path / "SM_z"
    env = CC.canary_env(rd, tmp_path / "wt", overlay=tmp_path / "o.yaml",
                        python=Path("/usr/bin/python3"))
    assert env["LLOYD_DATA"] == str(rd / "canary-home" / "lloyd-data")
    assert CC.canary_data_root(rd) == rd / "canary-home" / "lloyd-data"


# ── the guardian's data tripwire ─────────────────────────────────────────────

def _data_root(root: Path, sessions: int = 400) -> Path:
    (root / "sessions").mkdir(parents=True, exist_ok=True)
    for i in range(sessions):
        (root / "sessions" / f"2026_{i}.json").write_text("{}")
    (root / "logs").mkdir(exist_ok=True)
    (root / "workers.db").write_text("x")
    (root / DW.ROOT_MARKER).write_text("{}")
    return root


#: The stamp format `snapshot-data.sh` writes (`date -u +%Y%m%dT%H%M%SZ`) and
#: `prune-data-snapshots.sh` matches with `-name '20*T*Z'`.
SNAP_FMT = "%Y%m%dT%H%M%SZ"


def _snap_store(dirs: Path, *ages_seconds: float) -> list[str]:
    """Rebuild `dirs` holding one snapshot subvolume per age, returning the
    stamps in chronological order — newest last, which is the entry
    `ls | sort | tail -1` selects. Ages are seconds before now, so the age a
    reader computes matches the clock the check reads.
    """
    import datetime as dt
    import shutil
    now = dt.datetime.now(dt.timezone.utc)
    if dirs.is_dir():
        for p in dirs.iterdir():
            shutil.rmtree(p)
    dirs.mkdir(parents=True, exist_ok=True)
    stamps = []
    for age in ages_seconds:
        stamp = (now - dt.timedelta(seconds=age)).strftime(SNAP_FMT)
        (dirs / stamp).mkdir()
        stamps.append(stamp)
    return sorted(stamps)


def test_the_watch_is_not_armed_before_there_is_anything_to_lose(tmp_path):
    w = DW.DataWatch(str(tmp_path / "lloyd-data"), tmp_path / "gstate")
    assert w.tick() == (None, None)
    assert not w.armed


def test_the_watch_trips_on_a_wipe_a_swap_and_a_lost_marker(tmp_path):
    root = _data_root(tmp_path / "lloyd-data")
    w = DW.DataWatch(str(root), tmp_path / "gstate")
    assert w.tick(now=1000.0)[0] is None and w.armed
    (root / DW.ROOT_MARKER).unlink()
    why, _ = w.tick(now=1005.0)
    assert why and "marker" in why

    root2 = _data_root(tmp_path / "d2")
    w2 = DW.DataWatch(str(root2), tmp_path / "g2")
    w2.tick(now=1000.0)
    for f in list((root2 / "sessions").iterdir())[:300]:
        f.unlink()
    why, _ = w2.tick(now=1005.0)
    assert why and "disappeared" in why


def test_the_code_graph_cache_emptying_is_not_a_wipe(tmp_path):
    """`code-graph/` is a rebuildable cache inside the data root: a forced
    rebuild or a prune may empty it, and that must never latch the tripwire
    (pool paused, promotions halted, critical alert) — while a real data folder
    emptying the same way still trips."""
    import shutil as _sh
    root = _data_root(tmp_path / "lloyd-data")
    graphs = root / "code-graph" / "home__me__lloyd" / "cache"
    graphs.mkdir(parents=True)
    for i in range(400):
        (graphs / f"{i}.json").write_text("{}")
    w = DW.DataWatch(str(root), tmp_path / "gstate")
    snap = w.tick(now=1000.0)[1]
    assert "code-graph" not in snap.top, "the cache is counted as data"
    _sh.rmtree(root / "code-graph")
    assert w.tick(now=1005.0)[0] is None
    ok, why = DW.snapshot_gate(str(root), tmp_path / "gstate")
    assert ok, why

    for f in list((root / "sessions").iterdir()):
        f.unlink()
    why, _ = w.tick(now=1010.0)
    assert why, "emptying a real data folder no longer trips"


@pytest.fixture
def guardian(tmp_path, monkeypatch):
    root = _data_root(tmp_path / "lloyd-data")
    vault = tmp_path / "obsidian"
    vault.mkdir()
    monkeypatch.setattr(policy, "VAULT_ROOT", str(vault))
    monkeypatch.setattr(policy, "DATA_ROOT", str(root))
    monkeypatch.setattr(policy, "LOG_FILES", ())
    monkeypatch.setattr(policy, "REPO", str(tmp_path / "lloyd"))
    # A box that has been snapshotting: one fresh subvolume, so the snapshot
    # freshness check has a store to read and reports nothing on its own.
    monkeypatch.setattr(policy, "DATA_SNAPSHOTS", str(tmp_path / "snaps"))
    _snap_store(tmp_path / "snaps", 60.0)
    (tmp_path / "lloyd").mkdir()
    args = types.SimpleNamespace(
        repo=str(tmp_path / "lloyd"), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    acted: dict = {"workers": 0, "alerts": [], "pause_actors": []}
    monkeypatch.setattr(g, "_stop_sync", lambda: "n/a")

    def _pause(actor):
        # #2846: a data-root halt must be journalled as the DATA trip and never as the
        # vault's, because both tripwires share one pause helper.
        acted["pause_actors"].append(actor)
        acted["workers"] += 1
        return "paused"

    monkeypatch.setattr(g, "_pause_workers", _pause)
    monkeypatch.setattr(g, "alert", lambda level, title, body, **kw:
                        acted["alerts"].append((level, title, body)))
    monkeypatch.setattr(g, "_vault_evidence", lambda stamp: None)
    return g, root, acted


def test_the_guardian_acts_on_a_data_wipe_once(guardian):
    g, root, acted = guardian
    g.check_data()
    assert not acted["alerts"]
    import shutil
    shutil.rmtree(root / "sessions")
    g.check_data()
    assert acted["workers"] == 1 and g.state.is_halted()
    assert acted["pause_actors"] == [G.DATA_TRIP_ACTOR], acted["pause_actors"]
    assert "vault" not in G.DATA_TRIP_ACTOR, (
        "a data-root halt now carries the vault trip's name, which is an attribution "
        "nobody made (#2846)")
    [(level, title, body)] = acted["alerts"]
    assert level == "critical" and "restore-data.sh" in body
    g.check_data()
    assert acted["workers"] == 1


def test_the_guardian_neither_halts_nor_pauses_for_a_folder_it_saw_being_born(guardian):
    """#3153: the excuse has to reach the fleet, not only the watcher.

    `check_data` is where a verdict becomes a paused worker pool and a promotion halt,
    so a node proving `tick()` answers None is not enough — this drives the real
    Guardian over the #3153 shape (a non-checkout folder created after the baseline,
    then deleted) across that boundary. 40 files, not 3,000: under `DROP_MIN`, so the
    untouched whole-tree rule stays out of the way and the folder rule is what is being
    judged. The node above is the positive control — a wiped store still pauses and
    halts in exactly this fixture.
    """
    import shutil

    g, root, acted = guardian
    g.check_data()                                        # arms the watch

    job = root / "triage-job-1234"
    job.mkdir()
    for i in range(40):
        (job / f"f{i}.txt").write_text("", encoding="utf-8")
    g.check_data()                                        # the birth measurement
    shutil.rmtree(job)
    g.check_data()

    assert acted["workers"] == 0 and acted["pause_actors"] == [], acted
    assert not g.state.is_halted(), "a scratch clean-up halted promotions"
    assert acted["alerts"] == [], acted["alerts"]


def test_the_guardian_names_runtime_data_that_came_back_into_the_tree(guardian):
    g, _, acted = guardian
    g.check_data()  # arms the watch
    (Path(policy.REPO) / "sessions").mkdir()
    g._strays_checked_at = 0.0
    g.check_data()
    [(level, title, body)] = acted["alerts"]
    assert level == "error" and "/sessions" in body


# ── is the hourly snapshot still arriving? (backlog #1416) ───────────────────

TWO_DAYS = 2 * 24 * 3600.0


def test_a_stale_snapshot_store_alerts_once_and_a_fresh_one_is_quiet(guardian):
    """`snapshot-data.sh` refuses with `exit 0` and the `Type=oneshot` unit
    still reports `Result=success`, so neither the timer nor systemd can show a
    stopped snapshot stream. The data tick is the surface that can (#1416)."""
    g, _, acted = guardian
    snaps = Path(policy.DATA_SNAPSHOTS)
    g.check_data()
    assert not acted["alerts"]                       # a snapshot from a minute ago
    [stale] = _snap_store(snaps, TWO_DAYS)
    g._snapshots_checked_at = 0.0
    g.check_data()
    [(level, title, body)] = acted["alerts"]
    assert level == "error"
    assert stale in body and "2 d" in body           # names the stamp and its age
    assert str(snaps) in body                        # and the directory to look in
    g.check_data()
    assert len(acted["alerts"]) == 1                 # throttled, not every 5 s tick
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert len(acted["alerts"]) == 2                 # and it keeps re-checking
    _snap_store(snaps, 60.0)                         # a snapshot arrives again
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert len(acted["alerts"]) == 2                 # quiet from here on


def test_the_snapshot_alert_is_quiet_while_the_data_tripwire_is_set(guardian):
    """The refusal the tripwire causes is intended and already paged critical;
    a second alarm for the same incident is how an alert gets ignored."""
    g, _, acted = guardian
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    (g.gdir / "data-tripped.json").write_text(
        json.dumps({"reason": "900 of 1000 data files disappeared"}), encoding="utf-8")
    assert g.data.tripped()
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert not acted["alerts"]
    (g.gdir / "data-tripped.json").unlink()
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert [a[0] for a in acted["alerts"]] == ["error"]   # the marker was all that muted it


# ── how long has the railed second layer been down? (backlog #4360) ──────────
#
# The node above pins the rail: while `data-tripped.json` stands, the snapshot-age
# alarm is silent, because `snapshot-data.sh` refuses then by design. That design
# rests on one assumption — the critical trip page starts a repair inside the
# `policy.SNAPSHOT_MAX_AGE_SECONDS` the store is allowed to be stale — and on
# 2026-11-19 a trip stood over 12 hours, so the second protection layer was down
# for 9 of them past its own bound with nothing saying so. These nodes pin the
# readout that counts that window. It is a distinct title, never a second
# "Data snapshots are not arriving" page, and it reads the age the railled poll
# already measures rather than taking a second reading.


def _trip_marker(g, age_seconds: float, *, offset_hours: int = -8) -> str:
    """Write `data-tripped.json` in the shape `vaultwatch.trip` writes it, stamped
    `age_seconds` ago on a box `offset_hours` from UTC, and return the stamp.

    The offset is the point of the parameter. This box is UTC-8, so a stamp
    `age_seconds` old is written as a wall clock 8 hours BEHIND UTC; a reader that
    parsed that string as a naive local time reads it correctly, while one that
    parsed it as naive UTC is wrong by the offset — it would call a 3 h 10 m trip
    an 11 h 10 m trip. Changing `offset_hours` moves the wrong answer to a
    different number, so no test can pass by accident. The format string is
    `VW.TRIP_STAMP_FMT`, the writer's own constant, so a drifted format fails
    here rather than silently producing "age unknown" in production.
    """
    import datetime as dt
    instant = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_seconds)
    stamp = instant.astimezone(dt.timezone(dt.timedelta(hours=offset_hours))).strftime(
        VW.TRIP_STAMP_FMT)
    (g.gdir / "data-tripped.json").write_text(
        json.dumps({"tripped_at": stamp,
                    "reason": "900 of 1000 data files disappeared"}), encoding="utf-8")
    return stamp


def test_a_standing_data_trip_names_how_long_it_and_the_snapshot_gap_have_stood(guardian):
    """#4360 clause 1: the railed window gets a duration readout, stating both the
    trip's own age and the age of the newest snapshot, in one alert.

    The trip is 3 h 10 m old and the store 2 days: two different ages, both of
    which a reader needs — the first says how long the exposure has run, the
    second says how far back the last good copy goes.
    """
    g, _, acted = guardian
    [stale] = _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    stamp = _trip_marker(g, 3 * 3600 + 600)
    g._snapshots_checked_at = 0.0
    g.check_data()

    [(level, title, body)] = acted["alerts"]
    assert level == "error"
    assert title == G.DATA_TRIP_SNAPSHOT_AGE_TITLE
    assert title != "Data snapshots are not arriving"      # the rail stays the rail
    assert stamp in body                                   # the trip it speaks about
    assert "3 h 10 m" in body                              # its age, offset honoured
    assert "11 h 10 m" not in body                         # the naive-UTC misreading
    assert stale in body and "2 d" in body                 # the snapshot age, one reading
    assert str(policy.DATA_SNAPSHOTS) in body


def test_a_trip_the_watch_wrote_itself_is_readable_by_the_readout(guardian):
    """#4360 across the real process seam: a marker this node does NOT hand-write.

    `trip()` stamps `tripped_at` in the guardian's own local zone with `%z`, so on
    this UTC-8 box a marker written a moment ago is a wall clock 8 hours in the
    past. A reader that ignored the offset computes a negative age and — per the
    node below — reports nothing, so this node fails the moment the writer's format
    and the reader's parser drift apart. It also pins that the trip's own critical
    page and this readout are two alerts, one per condition, on the tick both are
    true.
    """
    import shutil

    g, root, acted = guardian
    g.check_data()                                        # arms the watch; store is fresh
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)    # the stream stops delivering
    shutil.rmtree(root / "sessions")
    g.check_data()                                        # the real trip writes the marker
    assert [t for (_, t, _) in acted["alerts"]] == [G.DATA_TRIP_ALERT_TITLE]

    g._snapshots_checked_at = 0.0
    g.check_data()
    _, title, body = acted["alerts"][-1]
    assert title == G.DATA_TRIP_SNAPSHOT_AGE_TITLE
    assert g.data.tripped()["tripped_at"] in body         # the writer's stamp, echoed
    assert "0 m" in body                                  # and an age read off it


def test_a_trip_marker_that_cannot_say_when_it_stood_reports_no_age(guardian):
    """#4360 clause 2: an absent, empty, naive or unparseable `tripped_at` is
    "age unknown" — never an elapsed age of zero, and never an alert.

    The first case is the marker the rail's own node seeds, so this is also the
    proof that a readout cannot light up a marker that pre-dates the field. A
    naive stamp is in the same class: guessing it as local or as UTC is an 8-hour
    guess, and a duration alert built on a guess is worse than silence.
    """
    g, _, acted = guardian
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    marker = g.gdir / "data-tripped.json"
    for stamp in (None, "", "2026-11-18T17:01:22", "yesterday", "not a timestamp"):
        body = {"reason": "900 of 1000 data files disappeared"}
        if stamp is not None:
            body["tripped_at"] = stamp
        marker.write_text(json.dumps(body), encoding="utf-8")
        assert g.data.tripped()
        g._snapshots_checked_at = 0.0
        g.check_data()
        assert not acted["alerts"], stamp


def test_a_fresh_snapshot_store_under_a_standing_trip_raises_nothing(guardian):
    """#4360 clause 3: the readout is gated on the same measurement as the alarm it
    stands in for, so a store that is still delivering under a standing trip is
    silent. The fixture's store is one minute old; only the marker is added.
    """
    g, _, acted = guardian
    _trip_marker(g, 2 * 24 * 3600.0)
    assert g.data.tripped()
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert not acted["alerts"]


def test_a_standing_trip_gets_one_duration_readout_not_one_per_check(guardian):
    """#4360 clause 4: three snapshot-check ticks over one trip are one alert.

    The tick is 5 s and the poll 15 minutes, so a per-check readout is 96 sections
    a day on the daily note for one incident nobody has cleared yet — the reason
    the age alarm it stands in for is throttled in the first place. The latch is
    keyed on the marker's stamp, so a NEW trip gets its own readout, and clearing
    the marker hands the microphone back to the age alarm the rail muted.
    """
    g, _, acted = guardian
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    _trip_marker(g, 5 * 3600.0)
    for _ in range(3):
        g._snapshots_checked_at = 0.0                     # each pass is a fresh poll
        g.check_data()
    assert [t for (_, t, _) in acted["alerts"]] == [G.DATA_TRIP_SNAPSHOT_AGE_TITLE]

    (g.gdir / "data-tripped.json").unlink()               # the human clears the trip
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert [t for (_, t, _) in acted["alerts"]] == [G.DATA_TRIP_SNAPSHOT_AGE_TITLE,
                                                    "Data snapshots are not arriving"]


def test_the_duration_readout_is_closed_when_the_trip_is_cleared(guardian, monkeypatch):
    """An alarm that lives only on the surface a human reads, with no retraction, is
    the #3882 finding recurring: the surviving record of a finished incident becomes
    an instruction to restore a tree that is fine. The readout is coalesced, so the
    tick that measures the exposure gone seals its own section.
    """
    g, _, acted = guardian
    seen: list = []
    real_notify = g._notify
    monkeypatch.setattr(g, "_notify",
                        lambda method, *a, **k: (seen.append((method, a[0] if a else None)),
                                                 real_notify(method, *a, **k))[1])
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    _trip_marker(g, 5 * 3600.0)
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert [t for (_, t, _) in acted["alerts"]] == [G.DATA_TRIP_SNAPSHOT_AGE_TITLE]
    assert ("resolve", G.DATA_TRIP_SNAPSHOT_AGE_TITLE) not in seen

    (g.gdir / "data-tripped.json").unlink()               # the human clears the trip...
    _snap_store(Path(policy.DATA_SNAPSHOTS), 60.0)        # ...and snapshots resume
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert not acted["alerts"][1:]
    assert ("resolve", G.DATA_TRIP_SNAPSHOT_AGE_TITLE) in seen


def test_an_empty_snapshot_directory_alerts_where_a_data_root_exists(guardian):
    """`prune-data-snapshots.sh` never deletes the newest snapshot whatever its
    age, so entry *count* can never report this: only the newest stamp against
    the clock separates an alive store from a deleted one."""
    g, _, acted = guardian
    snaps = Path(policy.DATA_SNAPSHOTS)
    _snap_store(snaps)                               # present, holding nothing
    g._snapshots_checked_at = 0.0
    g.check_data()
    [(level, title, body)] = acted["alerts"]
    assert level == "error" and str(snaps) in body


def test_the_snapshot_check_is_not_armed_on_a_box_without_a_data_root(guardian):
    """No marked data root means nothing to take snapshots of — the same
    not-armed rule `datawatch` applies to the tripwire, so a round home or an
    un-cut-over box is never paged for a missing snapshot store. The store is left
    stale on purpose: with the marker back it alerts, which says the marker guard
    is what muted it and not the state of the directory."""
    g, root, acted = guardian
    _snap_store(Path(policy.DATA_SNAPSHOTS), TWO_DAYS)
    marker = root / DW.ROOT_MARKER
    marker.unlink()
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert not acted["alerts"]
    marker.write_text("{}", encoding="utf-8")               # the root is marked again
    g._snapshots_checked_at = 0.0
    g.check_data()
    assert [a[0] for a in acted["alerts"]] == ["error"]


def test_the_data_tripwire_alert_names_the_snapshot_directory_that_exists(guardian):
    """This alert exists for the one incident in which a human goes looking for
    a snapshot, and it named `/home/.lloyd-data-snapshots` — a path that has
    never existed on this machine."""
    g, root, acted = guardian
    g.check_data()
    import shutil
    shutil.rmtree(root / "sessions")
    g.check_data()
    [(level, title, body)] = acted["alerts"]
    assert level == "critical" and "restore-data.sh" in body
    assert str(policy.DATA_SNAPSHOTS) in body
    assert "/home/.lloyd-data-snapshots" not in body


def test_only_stamp_shaped_directories_count_as_snapshots(tmp_path):
    """Same shape `prune-data-snapshots.sh` matches (`-name '20*T*Z'`), so a
    stray file neither gets pruned nor silences the freshness check."""
    snaps = tmp_path / "snaps"
    (snaps / "not-a-snapshot").mkdir(parents=True)
    (snaps / "2026-09-22").mkdir()
    (snaps / "20260922T000000Z-not").mkdir()
    assert DW.newest_snapshot(str(snaps)) is None


def test_the_snapshot_report_and_its_cli_read_one_measurement(tmp_path):
    """The guardian's alert, the CLI and the restore listing all come from
    `snapshot_state`, so the age an operator prints cannot disagree with the age
    the watchdog alerted on."""
    snaps = tmp_path / "snaps"
    stamps = _snap_store(snaps, TWO_DAYS + 7200.0, TWO_DAYS)     # oldest first
    fresh, why = DW.snapshot_report(str(snaps), 3 * 3600.0)
    assert not fresh and "2 d 0 h" in why and str(snaps) in why
    fresh, why = DW.snapshot_report(str(snaps), 3 * 24 * 3600.0)
    assert fresh and "2 d 0 h" in why
    out = subprocess.run([sys.executable, str(GUARDIAN_DIR / "datawatch.py"),
                          "snapshot-age", "--tsv", str(snaps)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    stamp, age, stale = out.stdout.strip().split("\t")
    assert stamp == stamps[-1] and age == "2 d 0 h" and stale == "1"


# ── snapshot, prune, restore ─────────────────────────────────────────────────

def _run(script, env, *args):
    return subprocess.run(["bash", str(ROOT / "scripts/backup" / script), *args],
                          capture_output=True, text=True, env={**os.environ, **env}, timeout=60)


def test_snapshots_refuse_a_tripped_or_unmarked_root(tmp_path):
    root = _data_root(tmp_path / "lloyd-data")
    gstate = tmp_path / "gstate"
    gstate.mkdir()
    env = {"LLOYD_DATA": str(root), "LLOYD_GUARDIAN_STATE": str(gstate),
           "LLOYD_DATA_SNAPSHOTS": str(tmp_path / "snaps")}
    (gstate / "data-tripped.json").write_text("{}")
    r = _run("snapshot-data.sh", env)
    assert r.returncode == 0 and "tripwire is set" in r.stdout
    (gstate / "data-tripped.json").unlink()
    (root / DW.ROOT_MARKER).unlink()
    r = _run("snapshot-data.sh", env)
    assert r.returncode == 0 and "REFUSING" in r.stdout
    assert not (tmp_path / "snaps").exists()


def test_pruning_keeps_48_hours_and_one_a_day_for_14_days(tmp_path):
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    names = [(now - dt.timedelta(hours=h)).strftime("%Y%m%dT%H%M%SZ") for h in range(0, 24 * 20, 6)]
    for n in names:
        (tmp_path / n).mkdir()
    r = _run("prune-data-snapshots.sh", {"DRY_RUN": "1"}, str(tmp_path))
    doomed = {line.rsplit("/", 1)[1] for line in r.stdout.splitlines() if line.startswith("would delete")}
    kept = set(names) - doomed
    assert all(n in kept for n in names[:8])            # last 48 h, every one
    old_days = {n[:8] for n in names if n not in names[:9]}
    kept_old = [n for n in kept if n not in names[:9]]
    assert len(kept_old) <= 14 and len({n[:8] for n in kept_old}) == len(kept_old)
    assert doomed and all(n[:8] in old_days for n in doomed)


def test_restore_refuses_the_live_root(tmp_path):
    live = tmp_path / "lloyd-data"
    live.mkdir()
    (tmp_path / "snaps" / "20260922T000000Z").mkdir(parents=True)
    r = _run("restore-data.sh", {"LLOYD_DATA": str(live), "LLOYD_DATA_SNAPSHOTS": str(tmp_path / "snaps")},
             "20260922T000000Z", str(live / "sub"))
    assert r.returncode == 1 and "refusing" in r.stderr


def _listing(tmp_path, snaps):
    return _run("restore-data.sh", {"LLOYD_DATA_SNAPSHOTS": str(snaps),
                                    "LLOYD_GUARDIAN_STATE": str(tmp_path / "gstate")})


def test_listing_snapshots_prints_the_age_of_the_newest_one(tmp_path):
    """The bare listing is how an operator checks what is restorable, and a list
    of names read as healthy after a week of silent refusals. The age printed
    here is `datawatch.age_text`, the same one the guardian alerts with."""
    snaps = tmp_path / "snaps"
    ten_days = 10 * 24 * 3600.0
    _, newest = _snap_store(snaps, ten_days + 3600.0, ten_days)
    r = _listing(tmp_path, snaps)
    assert r.returncode == 0, r.stderr
    assert newest in r.stdout
    assert f"newest {newest} is 10 d 0 h old" in r.stdout
    assert "stopped arriving" in r.stdout             # and what to do about it


def test_listing_a_fresh_snapshot_store_prints_its_age_without_an_alarm(tmp_path):
    snaps = tmp_path / "snaps"
    [newest] = _snap_store(snaps, 120.0)
    r = _listing(tmp_path, snaps)
    assert r.returncode == 0, r.stderr
    assert re.search(rf"newest {newest} is \d+ m old", r.stdout)
    assert "stopped arriving" not in r.stdout


def test_listing_an_empty_snapshot_directory_says_so(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    r = _listing(tmp_path, snaps)
    assert r.returncode == 0, r.stderr
    assert "NO SNAPSHOTS" in r.stdout


def test_the_listing_ages_the_store_through_the_checkout_when_the_pinned_copy_is_older(tmp_path):
    """`restore-data.sh` asks the pinned copy first, because that is the module
    the running watchdog judged — and that copy is re-staged only at unit start
    (`ExecStartPre=guardian-stage.sh`), so a landed change can go minutes without
    the subcommand in it. A listing that printed no age during exactly that
    window would hide the staleness the age line exists to show."""
    snaps = tmp_path / "snaps"
    [newest] = _snap_store(snaps, TWO_DAYS)
    pinned = tmp_path / "gstate" / "bin"
    pinned.mkdir(parents=True)
    # What a pinned copy from before `snapshot-age` does with the command.
    (pinned / "datawatch.py").write_text(
        "import sys\n"
        "print('usage: datawatch.py status|clear|snapshot-gate|strays', file=sys.stderr)\n"
        "sys.exit(2)\n", encoding="utf-8")
    r = _run("restore-data.sh", {"LLOYD_DATA_SNAPSHOTS": str(snaps),
                                 "LLOYD_GUARDIAN_STATE": str(tmp_path / "gstate")})
    assert r.returncode == 0, r.stderr
    assert f"newest {newest} is 2 d 0 h old" in r.stdout
    assert "stopped arriving" in r.stdout


def test_the_pinned_copy_is_the_one_that_answers_when_it_can(tmp_path):
    """Order matters, not just the fallback: the pinned copy is the rule the
    running watchdog applies, so an operator reading a listing should see what
    that process would have alerted on, not what an unrelated checkout says."""
    snaps = tmp_path / "snaps"
    _snap_store(snaps, 60.0)                                # genuinely fresh
    pinned = tmp_path / "gstate" / "bin"
    pinned.mkdir(parents=True)
    (pinned / "datawatch.py").write_text(
        "import sys\nprint('PINNED\\t1 d\\t1')\n", encoding="utf-8")
    r = _run("restore-data.sh", {"LLOYD_DATA_SNAPSHOTS": str(snaps),
                                 "LLOYD_GUARDIAN_STATE": str(tmp_path / "gstate")})
    assert r.returncode == 0, r.stderr
    assert "newest PINNED is 1 d old" in r.stdout
    assert "is 0 m old" not in r.stdout              # the store's own fresh age did not answer


def test_an_age_line_is_never_silently_missing(tmp_path):
    """The fallback is tried too, and if neither copy can answer the listing says
    so instead of printing a bare list that reads like a checked one."""
    snaps = tmp_path / "snaps"
    _snap_store(snaps, TWO_DAYS)
    # A copy of the script in a directory with no checkout two levels above it:
    # the only way both candidate `datawatch.py` paths can be absent at once.
    lone = tmp_path / "sbin"
    lone.mkdir()
    script = lone / "restore-data.sh"
    script.write_text((ROOT / "scripts/backup/restore-data.sh").read_text(encoding="utf-8"),
                      encoding="utf-8")
    pinned = tmp_path / "gstate" / "bin"
    pinned.mkdir(parents=True)
    (pinned / "datawatch.py").write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "LLOYD_DATA_SNAPSHOTS": str(snaps),
                            "LLOYD_GUARDIAN_STATE": str(tmp_path / "gstate")})
    assert r.returncode == 0, r.stderr
    assert "could not work out the newest snapshot's age" in r.stderr


def test_the_bash_listing_and_the_python_alert_default_to_the_same_directory(tmp_path):
    """Clause 4 says the alert must name the directory the running system uses,
    and the two resolve it independently: bash with
    `${LLOYD_DATA_SNAPSHOTS:-$HOME/.lloyd-data-snapshots}`, Python with
    `policy.DATA_SNAPSHOTS` (env, then `Path.home()`). Nothing but this test says
    those two defaults land in one place, and every other test passes a directory
    explicitly — so neither the agreement nor its failure would show up anywhere
    else."""
    home = tmp_path / "home"
    snaps = home / ".lloyd-data-snapshots"
    stamps = _snap_store(snaps, TWO_DAYS + 7200.0, TWO_DAYS)   # oldest first
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLOYD_")}
    env["HOME"] = str(home)

    def _py(code):
        return subprocess.run([sys.executable, "-c", code], cwd=str(GUARDIAN_DIR), env=env,
                              capture_output=True, text=True, timeout=60)

    listed = subprocess.run(["bash", str(ROOT / "scripts/backup/restore-data.sh")],
                            env=env, capture_output=True, text=True, timeout=60)
    assert listed.returncode == 0, listed.stderr
    assert f"newest {stamps[-1]}" in listed.stdout          # bash found the store by default
    assert "2 d 0 h" in listed.stdout

    resolved = _py("import policy; print(policy.DATA_SNAPSHOTS)")
    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout.strip() == str(snaps), (
        "policy.DATA_SNAPSHOTS and restore-data.sh's default snapshot directory "
        "disagreed: the alert would name a directory the timer does not write")

    env["LLOYD_DATA_SNAPSHOTS"] = str(tmp_path / "elsewhere")
    assert _py("import policy; print(policy.DATA_SNAPSHOTS)").stdout.strip() \
        == str(tmp_path / "elsewhere")                     # and the override agrees too


# ── the migration ────────────────────────────────────────────────────────────

def _tree(tree: Path) -> None:
    (tree / "sessions").mkdir(parents=True)
    (tree / "sessions" / "a.json").write_text('{"x": 1}')
    (tree / "_pipeline" / "vault-derived").mkdir(parents=True)
    kg = sqlite3.connect(tree / "_pipeline" / "vault-derived" / "kg.sqlite")
    kg.execute("create table t(x)"); kg.execute("insert into t values (1)"); kg.commit(); kg.close()
    db = sqlite3.connect(tree / "usage.db")
    db.execute("pragma journal_mode=wal"); db.execute("create table u(x)")
    db.executemany("insert into u values (?)", [(i,) for i in range(500)]); db.commit(); db.close()
    (tree / "logs").mkdir()
    (tree / "logs" / "server.err").write_text("e\n")
    (tree / "agent-services" / "logs").mkdir(parents=True)
    (tree / "agent-services" / "logs" / "agent-djev.log").write_text("d\n")
    (tree / "None").write_text("")
    (tree / "server.py").write_text("code")


def _migrate():
    sys.path.insert(0, str(ROOT / "scripts"))
    import migrate_data_home as M
    return M


# ── the guardian reaches this resolver by path, not by copying the layout ───
# #1525: the watchdog counted rows in `_pipeline/vault-derived/kg.sqlite` built
# from its own `DATA_ROOT` literal while `app.paths` built the same file from this
# module — two rules for one path, one root move apart, and latent until today:
# both spellings name the same existing file. The guardian cannot import
# `app.paths` (system python, staged snapshot, no venv), so it loads
# `app/data_root.py` by file path, which is stdlib-only for exactly this reason.

def _guardian_fallback_store(tmp_path) -> Path:
    """A store at the pre-#1525 spelling under a fallback root, holding 7 rows."""
    store = tmp_path / "fallback-data" / "_pipeline" / "vault-derived" / "kg.sqlite"
    store.parent.mkdir(parents=True)
    con = sqlite3.connect(store)
    con.execute("CREATE TABLE edges (src TEXT, dst TEXT)")
    con.executemany("INSERT INTO edges VALUES (?, ?)",
                    [(f"a{i}", f"b{i}") for i in range(7)])
    con.commit()
    con.close()
    return store


def test_the_guardian_kg_path_follows_lloyd_data(tmp_path, monkeypatch):
    """Clause 1, first half: a root set for the watchdog is the root it counts.

    Deliberately not compared to `paths.VAULT_KG_DB_DEFAULT` under this
    environment: that constant is env-immune by design (`app/paths.py:193`), so it
    answers `DATA_ROOT` and not `LLOYD_DATA`, and a test that expected them to
    agree here would be pinning a difference the code states as intended. What the
    two readers must share is the layout below it, which is the next node's
    business.
    """
    root = tmp_path / "guardian-data"
    monkeypatch.setenv("LLOYD_DATA", str(root))

    got, src = policy.kg_db_path(repo=str(ROOT),
                                 fallback_root=str(tmp_path / "unused-fb"))

    assert got == str(root / "_pipeline" / "vault-derived" / "kg.sqlite")
    assert "unused-fb" not in got, "a resolved answer must not name the fallback root"
    assert src == policy.KG_SOURCE_RESOLVER, (
        f"the watchdog followed LLOYD_DATA but reported {src!r}: the label it "
        "prints is what tells a moved root from an unloadable resolver")


def test_the_guardian_asks_the_resolver_instead_of_restating_the_layout(tmp_path):
    """Clause 1, second half — provenance, not spelling. The stand-in returns a
    path no restatement of `_pipeline/vault-derived/kg.sqlite` could produce, so
    the call can only return it by reading it out of the loaded module. The old
    literal answers with the fallback root's path instead, which reddens this."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "data_root.py").write_text(
        'import pathlib\n\n\n'
        'def kg_store_for_tree(tree=None):\n'
        '    return pathlib.Path("/resolver/answered/this/kg-4242.sqlite")\n',
        encoding="utf-8")

    got, src = policy.kg_db_path(repo=str(repo), fallback_root=str(tmp_path / "fb"))

    assert got == "/resolver/answered/this/kg-4242.sqlite", got
    assert "fb" not in got, "the fallback root leaked into a resolved answer"
    assert src == policy.KG_SOURCE_RESOLVER, src


def test_the_resolver_and_app_paths_spell_the_store_from_one_constant():
    """The layout constant is shared, so the two readers cannot drift by editing
    one side: `app.paths` builds its default from `KG_DB_RELATIVE`, and the
    resolver the guardian loads answers from the same constant."""
    from app import data_root

    assert paths.VAULT_KG_DB_DEFAULT == paths.DATA_ROOT / paths.KG_DB_RELATIVE
    assert paths.KG_DB_RELATIVE == Path("_pipeline/vault-derived/kg.sqlite")
    assert data_root.kg_store_for_root(Path("/data/x")) == \
        Path("/data/x/_pipeline/vault-derived/kg.sqlite")


def test_the_guardian_falls_back_when_the_resolver_is_not_there(tmp_path):
    """Clause 2: no repo at all — the shape of a snapshot whose `REPO` has moved.
    Nothing may escape, and the watchdog must still be counting a store it can
    name, which is the pre-#1525 literal doing its job as the fallback."""
    store = _guardian_fallback_store(tmp_path)
    gone = str(tmp_path / "no-such-repo")

    assert policy._data_root_module(gone) is None
    got, src = policy.kg_db_path(repo=gone, fallback_root=str(tmp_path / "fallback-data"))

    assert got == str(store)
    assert src == policy.KG_SOURCE_FALLBACK, src
    assert G.count_kg_rows(got) == (7, str(store)), (
        "the fallback path has to be one the counter can actually read")


def test_the_guardian_falls_back_when_the_resolver_raises_on_import(tmp_path):
    """A resolver file that explodes while executing is the worst shape: an
    escaping exception here is a watchdog that never starts."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "data_root.py").write_text(
        'raise RuntimeError("boom during import")\n', encoding="utf-8")
    store = _guardian_fallback_store(tmp_path)

    assert policy._data_root_module(str(repo)) is None
    got, src = policy.kg_db_path(repo=str(repo),
                                 fallback_root=str(tmp_path / "fallback-data"))
    assert got == str(store)
    assert src == policy.KG_SOURCE_FALLBACK, src


def test_the_guardian_falls_back_when_the_resolver_refuses_the_root(tmp_path):
    """`DataRootMissing` is a designed answer, not a bug — a production checkout
    whose data root lost its marker is a refusal by design (the resolver's own
    refusal is pinned by `test_resolve_for_tree_refuses_an_unmarked_production_root`
    above). A watchdog must not inherit that refusal: it degrades to the literal
    and keeps counting, because a watchdog that dies is worse than one watching
    one root too many."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "data_root.py").write_text(
        'class DataRootMissing(Exception):\n'
        '    pass\n\n\n'
        'def kg_store_for_tree(tree=None):\n'
        '    raise DataRootMissing("the data root lost its marker")\n',
        encoding="utf-8")
    store = _guardian_fallback_store(tmp_path)

    got, src = policy.kg_db_path(repo=str(repo), fallback_root=str(tmp_path / "fallback-data"))

    assert got == str(store), "a refusing resolver must not take the tripwire down"
    assert src == policy.KG_SOURCE_FALLBACK, src
    assert G.count_kg_rows(got)[0] == 7


def test_the_promoter_and_the_watchdog_name_one_kg_store(tmp_path, monkeypatch):
    """The two sides of one `data_damage` comparison, compared (#1525).

    The baseline is written by `scripts/automod/promote.py::count_kg_rows` and the
    live count is taken by the watchdog's `policy.kg_db_path`. Until this round the
    promoter spelled the layout by hand (`production_data_root() / "_pipeline" /
    "vault-derived" / "kg.sqlite"`) while the watchdog asked the resolver: the same
    asymmetry that made the two VAULT counters read a `git gc` repack as a 6.7 %
    note loss twice (#537, #1206), which was only fixed by unifying them into
    `vaultwatch.measure`. Full unification of the KG counters is still owed — the
    promoter counts with its own sqlite handle and ignores `LLOYD_DATA` by design,
    being a reader that means production. What is pinned here is the part that can
    rot silently: the store both sides count comes from ONE constant, so editing the
    layout cannot move one side and leave the other behind.

    Latent, not firing: both spellings named the same existing 90 MB store the day
    this was written. That is exactly why an equality test is worth having — the
    drift is invisible to every other check until the comparison mis-fires.
    """
    import sqlite3 as sq
    from app import data_root
    from scripts.automod import promote as P

    live = data_root.live_checkout()
    assert not data_root.tree_is_worktree(live), (
        f"{live} looks like a linked worktree, so rule 3 gives the watchdog a"
        " tree-local root and this comparison would be pinning a difference the"
        " resolver intends")
    prod = data_root.production_data_root()
    expected = str(data_root.kg_store_for_root(prod))
    assert Path(expected).is_file(), (
        f"{expected} is not on disk: with no store to name there is nothing to"
        " compare, and a passing node here would prove nothing")

    # The watchdog's side, with no LLOYD_DATA in the way: the deploy shape.
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    watched, _src = policy.kg_db_path(repo=str(live), fallback_root=str(prod))
    assert watched == expected, watched

    # The promoter's side, read out of the URI it actually opens rather than out
    # of a path expression this test could write wrong. The fake connect records
    # and refuses, so nothing here touches the live store. Its signature is
    # `sqlite3.connect`'s own — the database is positional and `uri=True` is a
    # keyword — because a fake that mismatched would die inside the `try` here,
    # have its TypeError swallowed into a None, and leave this node asserting on
    # an empty list for the wrong reason.
    opened: list[str] = []

    def _probe(database, *_args, **_kw):
        opened.append(database)
        raise sq.OperationalError("probe: the live store stays closed")

    monkeypatch.setattr(sq, "connect", _probe)
    assert P.count_kg_rows() is None, (
        "the probe refused, so a count from the real store would be a lie")
    assert opened == [f"file:{expected}?mode=ro"], (
        f"the promoter opened {opened!r} while the watchdog counts {expected!r}")

    # And its spelling is the shared constant's, not a string of its own: move the
    # constant and point the promoter at a root of this test's, and the URI it
    # opens moves with the constant. Nothing here writes near the live root.
    fake_root = tmp_path / "promoter-root"
    (fake_root / "probe-layout").mkdir(parents=True)
    (fake_root / "probe-layout" / "kg.sqlite").write_bytes(b"")
    monkeypatch.setattr(data_root, "KG_DB_RELATIVE", Path("probe-layout/kg.sqlite"))
    monkeypatch.setattr(paths, "production_data_root", lambda: fake_root)
    opened.clear()
    assert P.count_kg_rows() is None            # the probe still refuses
    assert opened == [f"file:{fake_root / 'probe-layout' / 'kg.sqlite'}?mode=ro"], (
        f"the promoter answered {opened!r} after KG_DB_RELATIVE moved, so it is"
        " still spelling the layout somewhere of its own")


def test_the_resolver_the_guardian_loads_still_refuses_an_unmarked_root(tmp_path,
                                                                        monkeypatch):
    """The half the watchdog does not get to decide. The module the guardian loads
    is the module the promoter uses, and it still refuses rather than guessing a
    path inside the tree — the refusal this file has always pinned through
    `app.paths` (`test_production_without_its_marker_refuses_rather_than_writing_into_the_tree`),
    now pinned on the entry point a no-venv caller actually calls:
    `resolve_data_root_for_tree`, which reads the live environment."""
    from app import data_root

    live = (tmp_path / "lloyd").resolve()
    live.mkdir()
    prod = tmp_path / "lloyd-data"
    prod.mkdir()                                     # production root, unmarked
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    monkeypatch.setattr(data_root, "live_checkout", lambda: live)
    monkeypatch.setattr(data_root, "production_data_root", lambda: prod)

    with pytest.raises(data_root.DataRootMissing, match="refuses to fall back"):
        data_root.resolve_data_root_for_tree(live)


def test_the_migration_moves_everything_verifies_it_and_holds_the_originals(tmp_path):
    M = _migrate()
    tree, data, hold = tmp_path / "lloyd", tmp_path / "lloyd-data", tmp_path / "hold"
    _tree(tree)
    data.mkdir()
    report = M.apply(tree, data, hold)
    assert (data / ".lloyd-data-root").is_file()
    assert json.loads((data / "sessions" / "a.json").read_text()) == {"x": 1}
    assert (data / "logs" / "services" / "agent-djev.log").read_text() == "d\n"
    con = sqlite3.connect(data / "usage.db")
    assert con.execute("select count(*) from u").fetchone()[0] == 500
    con.close()
    # Nothing runtime is left in the tree, the code is, the originals are held.
    assert sorted(p.name for p in tree.iterdir()) == ["agent-services", "server.py"]
    held = Path(report["hold"])
    assert (held / "sessions" / "a.json").exists() and (held / "None").exists()
    assert (held / "migration-report.json").exists()
    with pytest.raises(SystemExit, match="already carries"):
        M.apply(tree, data, hold)


def test_the_migration_refuses_while_a_process_holds_a_source_open(tmp_path):
    M = _migrate()
    tree, data = tmp_path / "lloyd", tmp_path / "lloyd-data"
    _tree(tree)
    data.mkdir()
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sys,time; f=open(sys.argv[1],'a'); print('ok',flush=True); time.sleep(60)",
                               str(tree / "logs" / "server.err")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ok"
        with pytest.raises(SystemExit, match="hold files"):
            M.apply(tree, data, tmp_path / "hold")
    finally:
        holder.kill()
        holder.wait()
    assert (tree / "logs" / "server.err").exists() and not (data / ".lloyd-data-root").exists()


# ── the wake-miss diagnostic corpus (#1444) ────────────────────────────────
#
# `WakeMissCapture` wrote its corpus into a dot-directory under the account home
# instead of under the data root, and it was the one voice-produced path the
# 2026-09-22 move could not find by rewriting tree-relative paths, because it
# never lived in the tree. What that cost, each half reproduced by a test below:
#
#   * no snapshot — `scripts/backup/snapshot-data.sh` reads
#     `${LLOYD_DATA:-…/lloyd-data}` alone, and the box's other snapshotter
#     (snapper, one config, `SUBVOLUME="/"`) does not reach that dot-directory;
#   * outside the delete guard — `protected_roots()` protects the data root, so
#     `rm -r` over `<data root>/ww_diag` is refused while the same call over the
#     home's copy was allowed (the guard test is in test_protected_paths.py);
#   * no isolation under a gate — `scripts/automod/worktree.py:HOME_LINK_SKIP`
#     skips `lloyd` and `lloyd-data`, so the home's dot-directory *is* symlinked
#     into a round and candidate code appended to the live corpus. Under the root
#     a round gets `round_data_root`, which the gate exports as `LLOYD_DATA`.


CORPUS_READERS = [
    ("scripts/ww_diag_summary.py", "DEFAULT_PATH", "scores.jsonl"),
    ("scripts/voice/replay.py", "DIAG", None),
    ("scripts/voice/wake_eval.py", "DIAG", None),
    ("scripts/voice/hotword_eval.py", "DIAG", None),
]


def _import_fresh(rel: str, name: str):
    """Import one of this tree's scripts under a name no earlier test has used,
    so its module body re-runs against the environment the caller set up."""
    path = ROOT / rel
    assert path.is_file(), f"{rel} is not in the tree — the check found nothing"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_corpus_layout_is_resolved_once_and_hangs_off_the_data_root(tmp_path, monkeypatch):
    """`app.ww_diag` is the single expression of the layout, and the corpus is a
    *top-level folder* of the root — which is the level `protected_roots()`
    refuses to delete wholesale, so the guard covers it without a second list."""
    monkeypatch.setenv("LLOYD_DATA", str(tmp_path))
    corpus = tmp_path / ww_diag.CORPUS_DIR
    assert ww_diag.diag_dir() == corpus
    assert ww_diag.utterances_dir() == corpus / "utterances"
    assert ww_diag.misses_dir() == corpus / "misses"
    assert ww_diag.scores_path() == corpus / "scores.jsonl"
    assert ww_diag.labels_path() == corpus / "labels.jsonl"
    assert ww_diag.diag_dir().parent == ww_diag.data_root()


def test_wake_miss_capture_writes_under_the_data_root_not_the_home(tmp_path, monkeypatch):
    """Clause 1: with `LLOYD_DATA` set, constructing the rig creates the corpus
    there, an utterance lands in it, and the home's dot-directory is never
    created — the directory a round's home symlinks straight to the live corpus."""
    home, data = tmp_path / "home", tmp_path / "data"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LLOYD_DATA", str(data))
    if str(ROOT / "agent-services") not in sys.path:
        sys.path.append(str(ROOT / "agent-services"))
    import livekit_worker

    capture = livekit_worker.WakeMissCapture()
    assert capture.DIAG_DIR == data / ww_diag.CORPUS_DIR
    assert (capture.UTTERANCES_DIR).is_dir() and (capture.MISSES_DIR).is_dir()
    assert not (home / ".lloyd").exists()

    capture.record_utterance(
        utterance_id="tst", room="lloyd-test", identity="alan", duration_s=0.5,
        rms_mean=0.01, rms_peak=0.02, voiced_ratio=0.4, ww_ran=True,
        ww_name="lloyd", ww_score=0.1, ww_threshold=0.4, ww_fired=False,
        in_continuation=False, stt_text="go", stt_latency_s=0.1,
        samples=np.zeros(8000, dtype=np.int16), sample_rate=16000)

    wav = data / ww_diag.CORPUS_DIR / "utterances" / "tst.wav"
    assert wav.is_file()
    row = json.loads((data / ww_diag.CORPUS_DIR / "scores.jsonl").read_text().splitlines()[-1])
    assert row["utterance_id"] == "tst" and row["ww_fired"] is False
    assert Path(row["audio_path"]) == wav, "the record must point inside the corpus"
    assert not (home / ".lloyd").exists(), "nothing may be created under the home"


@pytest.mark.parametrize("rel,attr,child", CORPUS_READERS)
def test_each_corpus_reader_names_the_data_root_corpus(rel, attr, child, tmp_path, monkeypatch):
    """Clause 2: all four readers resolve the corpus through `app.ww_diag`, so
    `LLOYD_DATA` moves a reader together with the writer. Each is imported fresh
    with the variable set, because each binds the path at import."""
    monkeypatch.setenv("LLOYD_DATA", str(tmp_path))
    mod = _import_fresh(rel, f"corpus_reader_{Path(rel).stem}")
    got = getattr(mod, attr)
    want = tmp_path / ww_diag.CORPUS_DIR if child is None else tmp_path / ww_diag.CORPUS_DIR / child
    assert got == want, f"{rel} resolves {attr} to {got}, not {want}"
    assert "/.lloyd" not in str(got), f"{rel} still keeps a home-relative corpus path"


#: The pre-#1444 spelling, assembled rather than written: the clause-4 grep
#: forbids the literal in any tracked `.py`, and the sweep's own test file is a
#: tracked `.py`. Every use of this name goes through `_home_relative_hits`, so
#: the sweep and its positive control cannot drift into hunting different strings.
BANNED_SPELLING = ".lloyd" + "/ww_diag"


def _home_relative_hits(root: Path, rels: list[str]) -> list[str]:
    """The clause-4 sweep: which of `rels` carry the pre-move spelling."""
    return [rel for rel in rels
            if BANNED_SPELLING in (root / rel).read_text(encoding="utf-8", errors="replace")]


def test_no_python_file_in_the_repo_names_the_home_relative_corpus():
    """Clause 4, run as the clause's own grep: the corpus has one location, and
    the second spelling is what let the writer and four readers drift.

    The tracked set is the repo: `git ls-files`, because the tree also carries
    `.venvs/` and `qmd/`, and the denominator is printed beside the result — an
    empty listing would otherwise read as a clean sweep the same way a clean
    sweep does."""
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "*.py"],
                            capture_output=True, check=True).stdout
    tracked = [raw.decode() for raw in listed.split(b"\0") if raw]
    assert len(tracked) > 500, f"only {len(tracked)} tracked .py files: the check saw nothing"
    hits = _home_relative_hits(ROOT, tracked)
    assert hits == [], f"still naming the pre-#1444 location: {hits}"


def test_the_home_relative_sweep_catches_the_spelling_that_shipped(tmp_path):
    """The positive control clause 4 asks for, on the same helper the sweep above
    runs — so the empty result it reports is a sweep that works, not a sweep
    pointed at a string no file could ever contain.

    The caught line is the exact form the worker shipped until #1444
    (`Path("~/.lloyd` + `/ww_diag").expanduser()`), assembled here for the same
    reason the sweep assembles its pattern: the literal is what this pair of tests
    exists to keep out of the tree."""
    offender = tmp_path / "worker.py"
    offender.write_text('DIAG_DIR = Path("~/.lloyd' + '/ww_diag").expanduser()\n')
    other = tmp_path / "fine.py"
    other.write_text('DIAG = Path("~/lloyd-data' + "/ww_diag\").expanduser()\n")

    hits = _home_relative_hits(tmp_path, ["worker.py", "fine.py"])
    assert hits == ["worker.py"], (
        f"the sweep matched {hits}: it neither catches the shipped spelling nor "
        "leaves the data-root spelling alone, so the clean repo result means nothing")
    # And the file this control lives in is itself inside the swept set: the
    # assembly above is why that is possible.
    assert _home_relative_hits(ROOT, ["tests/test_data_home.py"]) == []


def test_a_tracked_runtime_name_is_not_a_stray_until_something_untracked_lands(tmp_path):
    """`eval/baselines/` holds committed measurement records; the hourly check
    alerted on the directory existing at all (2026-09-25). Tracked content is
    quiet, an untracked or ignored file beside it is a stray, and a runtime
    name git knows nothing about is a stray however empty."""
    tree = tmp_path / "tree"
    base = tree / "eval" / "baselines"
    base.mkdir(parents=True)
    (tree / ".gitignore").write_text("eval/baselines/*\n*.db\n")
    (base / "measured.json").write_text("{}")
    run = lambda *a: subprocess.run(["git", "-C", str(tree), *a], check=True,  # noqa: E731
                                    capture_output=True)
    run("init", "-q")
    run("add", "-f", ".gitignore", "eval/baselines/measured.json")
    assert DW.stray_in_tree(str(tree)) == []
    (base / "written-by-a-stray.json").write_text("{}")
    assert DW.stray_in_tree(str(tree)) == ["eval/baselines"]
    (base / "written-by-a-stray.json").unlink()
    (tree / "workers.db").write_bytes(b"")
    assert DW.stray_in_tree(str(tree)) == ["workers.db"]


# ---------------------------------------------------------------------------
# #1541: the stray check reads the tree, not a hand-list of names.
#
# `RUNTIME_NAMES` was the whole candidate set, so a runtime writer whose
# directory nobody had written down — a new `cache/`, a `runs/`, anything a
# refactor renames — could not be reported however wrong it was. These four
# fixtures are the shape of the gap and the shape of the fix: an unlisted name
# is caught (clause 1), a gitignored one is caught too (clause 2), the ordinary
# tooling a real checkout carries is not (clause 3), and 9e98d0df's tracked-name
# rule still holds inside the widened check (clause 4).
# ---------------------------------------------------------------------------

def _checkout(tmp_path, gitignore="*.db\n"):
    """A scratch checkout that looks like `~/lloyd` in the two ways the stray
    check reads: git has an index that tracks *something*, and the gitignore
    hides runtime shapes the way `.gitignore:33` (`*.db`) and `:38` (`*.json`)
    do on the live tree. `.gitignore` itself is added because the check treats
    an untracked top-level entry as a candidate, and in a real checkout it is
    tracked."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".gitignore").write_text(gitignore)
    (tree / "README.md").write_text("# lloyd\n")

    def run(*a):
        return subprocess.run(["git", "-C", str(tree), *a], check=True,
                              capture_output=True)

    run("init", "-q")
    run("add", "-f", ".gitignore", "README.md")
    return tree


def test_an_unlisted_top_level_runtime_directory_is_reported(tmp_path, monkeypatch):
    """Clause 1 (#1541): `cache/` and `runs/` are reported, and neither name is
    in `RUNTIME_NAMES` — so what makes them visible is the tree, not the list.

    The second half is the one that pins the clause: with the hand-list emptied
    out entirely the report is identical, which no edit to `RUNTIME_NAMES` could
    ever have produced. The list itself stays byte-for-byte as shipped."""
    tree = _checkout(tmp_path)
    for rel, text in (("cache/x", "{}"), ("runs/j.log", "job\n")):
        f = tree / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    assert DW.stray_in_tree(str(tree)) == ["cache", "runs"]
    assert "cache" not in DW.RUNTIME_NAMES and "runs" not in DW.RUNTIME_NAMES, (
        "the fixture stopped resembling the gap it pins")

    monkeypatch.setattr(DW, "RUNTIME_NAMES", ())
    assert DW.stray_in_tree(str(tree)) == ["cache", "runs"], (
        "the candidate set still comes from the hand-list: an unlisted name is "
        "invisible the moment the list is not carrying it")


def test_a_runtime_writer_the_gitignore_hides_is_still_reported(tmp_path):
    """Clause 2 (#1541): `probe.db` at the tree root is matched by the
    fixture's `*.db` exactly as `usage.db`, `workers.db` and `research.db` are
    by `.gitignore:33`, so `git ls-files --others --exclude-standard` — the one
    call the item proposed — cannot see it: `--exclude-standard` is the flag
    that excludes the ignored. The candidate set comes from `os.scandir`, which
    reads the directory whatever the gitignore says.

    The control is asserted first, because it is the claim being made: if
    `--exclude-standard` could see this file, the clause would be pinning
    nothing."""
    tree = _checkout(tmp_path)
    (tree / "probe.db").write_bytes(b"")

    scoped = subprocess.run(["git", "-C", str(tree), "ls-files", "--others",
                             "--exclude-standard", "--", "probe.db"],
                            capture_output=True, text=True, check=True)
    assert scoped.stdout == "", (
        "--exclude-standard can see the gitignored file, so this fixture no "
        "longer reproduces the case the single call cannot give")

    assert DW.stray_in_tree(str(tree)) == ["probe.db"]


def test_the_known_good_top_level_entries_a_real_checkout_carries_stay_quiet(tmp_path):
    """Clause 3 (#1541): `~/lloyd` is never a clean tree. All nine of these sit
    at its top level right now with nothing tracked under them — `.venvs`,
    `qmd`, `.claude` (whose `worktrees/` holds an open automod round's trees),
    `.pytest_cache`, `.vscode`, `__pycache__`, `graphify-out`, `.env`, `.git` —
    and four of them are not even ignored by the repo's own `.gitignore`. A
    check that reported every untracked top-level entry would have alarmed
    hourly from its first tick, on every machine, including a round in flight.

    `architecture/data-home.md` is the authority on the set: things stay in the
    tree because they are code, build output or a rebuildable cache, not data."""
    tree = _checkout(tmp_path)
    for rel in (".venvs/lloyd/bin/python", "qmd/src/cli.ts",
                ".claude/worktrees/SM_round/round.yaml",
                ".pytest_cache/v/cache/lastfailed", ".vscode/settings.json",
                "__pycache__/test_data_home.cpython-312.pyc",
                "graphify-out/cache/ast/graph.json", ".env"):
        f = tree / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}\n")

    assert DW.stray_in_tree(str(tree)) == []


def test_a_tracked_runtime_name_is_judged_only_by_what_lands_in_it(tmp_path):
    """Clause 4 (#1541): the widening must not undo 9e98d0df, and it is the
    half that a naive open-set rewrite gets wrong — the top-level `eval` here
    holds untracked, gitignored content under a tracked name, and reporting
    that would alarm on every tree that has ever run a test.

    So the tracked-name rule is applied to the retained names only:
    `eval/baselines` with committed records is quiet even beside the tooling a
    real checkout carries, and one file written beside them is the stray again."""
    tree = _checkout(tmp_path, gitignore="eval/baselines/*\n*.db\n")
    base = tree / "eval" / "baselines" / "p4"
    base.mkdir(parents=True)
    (base / "measured.json").write_text("{}")
    subprocess.run(["git", "-C", str(tree), "add", "-f",
                    "eval/baselines/p4/measured.json"], check=True, capture_output=True)
    (tree / ".venvs" / "lloyd").mkdir(parents=True)
    (tree / ".venvs" / "lloyd" / "python").write_text("")
    (tree / ".pytest_cache").mkdir()
    (tree / ".pytest_cache" / "CACHEDIR.TAG").write_text("")

    assert DW.stray_in_tree(str(tree)) == [], (
        "a tracked runtime name holding only tracked content is not a stray, "
        "whatever else is untracked in the tree")
    (base / "written-by-a-stray.json").write_text("{}")
    assert DW.stray_in_tree(str(tree)) == ["eval/baselines"]


def test_an_untracked_top_level_entry_is_a_stray_below_the_top_level_it_is_not(tmp_path):
    """The scope limit the widening ships with (#1541): the open set is the
    top level, because one level deeper is the 367,353 ignored paths
    `git ls-files --others --ignored --exclude-standard` lists on this machine.

    `web/.vite` and `scripts/selfmod` are exactly that shape on the live tree
    today — untracked content under a tracked directory — and they must stay
    quiet, which is why the second rule is "git tracks nothing under it at all"
    rather than "it holds something untracked". Nested runtime names are the
    retained list's job, not the scan's."""
    tree = _checkout(tmp_path)
    for rel in ("web/index.html", "scripts/backup/snapshot-data.sh", "app/server.py"):
        f = tree / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# tracked source\n")
    subprocess.run(["git", "-C", str(tree), "add", "-f", "web", "scripts", "app"],
                   check=True, capture_output=True)
    for rel in ("web/.vite/deps/chunk.js", "scripts/selfmod/scratch.sh",
                "app/__pycache__/server.cpython-312.pyc"):
        f = tree / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")

    assert DW.stray_in_tree(str(tree)) == []


def test_a_tree_git_cannot_answer_about_falls_back_to_the_retained_names(tmp_path):
    """No index, no verdict: when `git ls-files` fails the open set stays shut
    and presence of a retained name decides, as it did before #1541.

    Without git there is no way to tell `.venvs` from a stray writer, and a
    check that guesses about every directory in an unknown tree alerts until
    someone turns it off. `workers.db` is still reported, because the retained
    half never needed git to decide presence."""
    tree = tmp_path / "not-a-checkout"
    (tree / "cache").mkdir(parents=True)
    (tree / "cache" / "x").write_text("{}")
    (tree / ".venvs").mkdir()
    (tree / "workers.db").write_bytes(b"")

    assert DW.stray_in_tree(str(tree)) == ["workers.db"]


def test_the_strays_cli_exits_nonzero_naming_an_unlisted_directory(tmp_path):
    """The process boundary the widened check also has to cross (#1541):
    `datawatch.py strays` is what `scripts/maintenance/cutover_data_home.sh`
    branches on, and the shell never imports the module — it reads the exit
    code and the printed paths. So an unlisted writer has to surface there, in a
    separate interpreter, with the tree named by `LLOYD_TREE` rather than by
    anything this test imported."""
    tree = _checkout(tmp_path)
    (tree / "cache").mkdir()
    (tree / "cache" / "x").write_text("{}")

    out = subprocess.run([sys.executable, str(GUARDIAN_DIR / "datawatch.py"), "strays"],
                         env={**os.environ, "LLOYD_TREE": str(tree)},
                         capture_output=True, text=True)

    assert out.returncode == 1, f"the cutover script would have said all clear:\n{out}"
    assert str(tree / "cache") in out.stdout, out.stdout
    assert str(tree / "README.md") not in out.stdout, "a tracked file reported as a stray"


# ── the cutover script's timer fleet (#1793) ─────────────────────────────────
#
# `scripts/maintenance/cutover_data_home.sh` is bash, run once by a person on a
# rebuilt box, and nothing here can import it. Three of its lines are what make the
# timer fleet real: the `set -euo pipefail` that turns any non-zero status into an
# aborted cutover, the `TIMERS=(…)` assignment that names the fleet, and the stop
# that runs it. The nodes below take those lines out of the file verbatim and
# execute them against a stub `systemctl` answering the way systemd answers a unit
# that is not loaded, so a retired name or a missing tolerance fails here instead of
# half-way through somebody's outage window with the guardian already down.

CUTOVER = ROOT / "scripts" / "maintenance" / "cutover_data_home.sh"
REPO_UNIT_DIR = ROOT / "agent-services" / "systemd"
USER_UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
CERT_RENEW_TIMER = "lloyd-cert-renew.timer"
#: #1012/#1574 deleted both halves of this unit on 2026-09-23 and the hand-kept
#: fleet array went on naming it — the defect clause 2 exists to keep out.
RETIRED_SURVEY_TIMER = "lloyd-groundskeeper-survey.timer"
#: The array as it stood at this round's base 706ef5f6, quoted from #1793's triage
#: rather than read out of git, so a rebase cannot move the control from under the
#: node that runs it.
PRE_FIX_TIMERS = ["lloyd-guardian-nag.timer", "lloyd-graph-backup.timer",
                  RETIRED_SURVEY_TIMER, "lloyd-qmd-cleanup.timer",
                  "lloyd-vault-backup.timer"]


def _cutover_lines(*needles: str) -> list[str]:
    """The one line of the cutover script containing each needle, verbatim.

    Insisting on exactly one hit is what stops an extraction quietly grabbing the
    wrong command: the same script also stops `lloyd-guardian` and
    `agent-supervisord`, and starts this very fleet twice more.
    """
    lines = CUTOVER.read_text(encoding="utf-8").splitlines()
    picked = []
    for needle in needles:
        hits = [ln.strip() for ln in lines if needle in ln]
        assert len(hits) == 1, (
            f"{needle!r} is on {len(hits)} line(s) of {CUTOVER.name}, so the "
            "program built from it is not exercising a single command")
        picked.append(hits[0])
    return picked


def _bash(program: str, *, stub_dir=None,
          stub_log=None) -> subprocess.CompletedProcess:
    """Run `program` under bash, optionally with a stub `systemctl` first on PATH."""
    env = dict(os.environ)
    if stub_dir is not None:
        env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
        env["STUB_LOG"] = str(stub_log)
    return subprocess.run(["bash", "-c", program], capture_output=True, text=True,
                          env=env)


def _cutover_timers() -> list[str]:
    """The TIMERS fleet as bash expands it, read from the script's own line."""
    (timers_line,) = _cutover_lines("TIMERS=(")
    out = _bash(f"{timers_line}\n" + "printf '%s\\n' \"${TIMERS[@]}\"")
    assert out.returncode == 0, f"the TIMERS line is not valid bash:\n{out.stderr}"
    return out.stdout.split()


def _unresolved(names: list[str]) -> list[str]:
    """Names with no unit file in the repo's unit dir or this box's user unit dir.

    Membership over repo-OR-live, never equality against the repo set: a name is
    unresolved only when neither directory can answer it, so a unit a box installs by
    hand with nothing tracked behind it reads as resolved as a tracked one.
    `freeclip-a2dp-fix.service` is that unit on this box today, and #2949 is the ruling
    that keeps it that way — its disposition is recorded in `install-services.sh`'s
    `HOST_LOCAL_UNITS`, not in the repo. `lloyd-graph-backup.timer` was the
    live-but-untracked witness until #2864 tracked the pair, which is why the rule is
    stated as a rule rather than tied to a name. `lloyd-data-snapshot.timer` sits outside
    the fleet on purpose because the script links and enables it separately at its step 8.
    """
    return [n for n in names
            if not ((REPO_UNIT_DIR / n).is_file() or (USER_UNIT_DIR / n).is_file())]


def test_the_cutover_timer_fleet_carries_the_cert_renewal_timer():
    """Clause 1: the renewal timer goes down and up with the rest of the fleet.

    #1727 landed the renewal script and its units, but the installer then only ECHOED
    its `systemctl --user enable` lines (#2774 is the round that made it run them) and
    `promote.py` only copies a unit and daemon-reloads, so
    placement was never activation and no other list knew the timer existed. The
    fleet array is the repo's only say in the matter: enabling the timer on goliath
    is host state and stays with the operator (#1793's owed half).
    """
    timers = _cutover_timers()

    assert CERT_RENEW_TIMER in timers, (
        f"the cutover stops and starts {timers}: a rebuilt box comes back with "
        "every timer except the one that renews the tailnet leaf")
    assert timers.count(CERT_RENEW_TIMER) == 1, timers
    named = [ln for ln in CUTOVER.read_text(encoding="utf-8").splitlines()
             if CERT_RENEW_TIMER in ln]
    assert len(named) == 1, (
        f"the unit is spelled on {len(named)} lines; the item's own check is "
        "`grep -c lloyd-cert-renew.timer scripts/maintenance/cutover_data_home.sh` "
        "== 1, and the second line is prose the fleet array does not need")


def test_every_cutover_timer_names_a_unit_file_that_exists():
    """Clause 2: no name in the fleet points at a unit nothing on this box can load.

    The array is kept by hand from memory of what the box runs, and #1012/#1574
    deleted `lloyd-groundskeeper-survey` out from under it on 2026-09-23. Resolving
    every name against a real unit file is the only check a hand-maintained list can
    survive; the witness at the end is what proves this node can fail, by running
    the same resolver over the array exactly as #1793 found it.
    """
    timers = _cutover_timers()

    assert RETIRED_SURVEY_TIMER not in timers, (
        f"{timers} still names a unit #1012 deleted: systemd answers a stop to it "
        "with 'Unit not loaded' and a non-zero exit")
    unresolved = _unresolved(timers)
    assert unresolved == [], (
        f"no unit file for {unresolved} in either {REPO_UNIT_DIR} or "
        f"{USER_UNIT_DIR}")
    assert (REPO_UNIT_DIR / CERT_RENEW_TIMER).is_file(), (
        "the renewal timer has to be tracked in the repo and not merely installed "
        "on this box, or the fleet this file pins exists on one machine")

    assert _unresolved(PRE_FIX_TIMERS) == [RETIRED_SURVEY_TIMER], (
        "the resolver did not flag the retired unit in the array as filed, so the "
        "assertion above is passing on a check that matches nothing")


def test_the_cutover_fleet_stop_survives_a_unit_that_is_not_loaded(tmp_path):
    """Clause 3: stopping the fleet cannot abort the cutover over one dead name.

    `set -euo pipefail` sits at the top of the script and both starts of this array
    already carry `|| true`; the stop did not. systemd answers a stop naming a unit
    that is not loaded by stopping the others and exiting non-zero, so the one edge
    expected to happen — a timer this box never installed, as of this round the
    retired survey timer — was the edge that abandoned a migration with the guardian
    stopped and the timers half down. The control at the end strips the tolerance
    from the same line to show which half of it is doing the work.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "systemctl"
    stub.write_text("#!/usr/bin/env bash\n"
                    "printf 'systemctl %s\\n' \"$*\" >> \"$STUB_LOG\"\n"
                    "exit 1\n", encoding="utf-8")
    stub.chmod(0o755)

    set_line, timers_line, stop_line = _cutover_lines(
        "set -euo pipefail", "TIMERS=(", 'systemctl --user stop "${TIMERS[@]}"')

    out = _bash("\n".join([set_line, timers_line, stop_line]),
                stub_dir=stub_dir, stub_log=tmp_path / "stop.log")
    assert out.returncode == 0, (
        f"the fleet stop aborted the script (rc {out.returncode}):\n{out.stderr}")
    called = (tmp_path / "stop.log").read_text(encoding="utf-8")
    assert "--user stop" in called, called
    for name in _cutover_timers():
        assert name in called, f"{name} was not in the stop that ran:\n{called}"

    intolerant = stop_line.replace(" || true", "")
    assert intolerant != stop_line, "the stop line carries no tolerance to test"
    control = _bash("\n".join([set_line, timers_line, intolerant]),
                    stub_dir=stub_dir, stub_log=tmp_path / "control.log")
    assert control.returncode != 0, (
        "the stop survives a not-loaded unit even with the tolerance stripped, so "
        "nothing here is pinning the tolerance")


def test_a_fresh_guardian_has_no_previous_stray_check(guardian):
    """#2057: a real `Guardian` starts with no previous stray check to cite.

    `guardian.py`'s stray alert may only call something a live writer when a measured
    mtime falls between the check that raised it and the one before, so the value that
    decides the alert's whole cause sentence has to start empty — `None`, not `0.0`,
    which would put every file ever written inside the first window. `__init__` is the
    only thing that puts it there, and this is the node that says so; every other
    stray node builds the object with `__new__`, which is why absence of the attribute
    could stand in for it but never prove it.
    """
    g, _root, _counters = guardian
    assert g._strays_prev_check_at is None, (
        "a fresh Guardian believes a stray check has already run, so its first alert "
        f"would cite a window: {g._strays_prev_check_at!r}")


# ── the memory-capture watermark (#2294) ─────────────────────────────────────

CAPTURE_SCRIPT = ROOT / "scripts" / "memory" / "extract-transcript.py"
#: The watermark's filename. Spelled literally, not imported from the constant the
#: code under test chose, so that a node can fail on the name rather than agree with
#: whatever the code decided.
CAPTURE_STATE_NAME = "memory-capture-state.json"


def _binding_of(source: str, name: str) -> str:
    """The source text of a module-level `name = ...` assignment, by ast.

    A grep for `__file__` in the whole file would flag line 24, which puts the tree on
    `sys.path` and is a perfectly legitimate use of the script's own location. The
    clause is about one binding, so the check is scoped to exactly that binding's
    source segment.
    """
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            segment = ast.get_source_segment(source, node)
            assert segment, f"could not read back the `{name}` binding's source"
            return segment
    raise AssertionError(f"the extractor no longer has a module-level `{name}` binding")


def _load_from_this_tree(path: Path, key: str):
    """Execute a script from THIS tree, then put the interpreter back as it was.

    Loaded by path under a private key: an `import` of a bare name can bind a module
    that predates this test — or, for the guardian's files, the staged copy under
    `~/.local/state/lloyd-guardian/bin`, which is not the diff under test. `ROOT` goes
    on `sys.path` only for the duration of the load, because this suite must not hold
    the guardian directory and this script's own `sys.path.insert` is not something to
    leave in the session. Every key the load created is dropped on the way out.
    """
    saved_path, had = list(sys.path), set(sys.modules)
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    sys.path.insert(0, str(ROOT))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        for created in set(sys.modules) - had:
            sys.modules.pop(created, None)
    return module


def test_the_capture_watermark_is_a_data_root_path_not_the_scripts_own_directory():
    """Clause 1: the watermark's path comes from the resolver, with no component off the script.

    Two claims, because each one alone leaves a way to pass it. The source half says the
    binding names no script-relative spelling — `__file__`, `dirname`, `abspath`,
    `LLOYD_HOME`, `LIVE_CHECKOUT` — and `tests/test_no_runtime_paths_in_code.py`'s
    operator-form patterns would not have caught the shipped line, which used
    `os.path.join(os.path.dirname(__file__), "state.json")` and so contains no `/`. The
    behavioural half loads the script and asks what it actually resolved: `app.paths`
    composes `DATA_ROOT / "memory-capture-state.json"`, and in this suite `DATA_ROOT` is
    the scratch root the run was given, so equality here is the resolver's answer and not
    a restatement of a constant.

    Why it mattered: no checkout tracks `state.json`, so the in-tree binding was a
    watermark that could not exist — `load_state()`'s `FileNotFoundError` branch ran
    forever, `lastRunTs` stayed 0, and the 2026-10-06 pass printed
    `DEBUG: Processing 7552 recent files` and truncated its own output to 50 KB.
    """
    binding = _binding_of(CAPTURE_SCRIPT.read_text(encoding="utf-8"), "STATE_FILE")
    for script_relative in ("__file__", "dirname", "abspath", "LLOYD_HOME", "LIVE_CHECKOUT"):
        assert script_relative not in binding, (
            f"`STATE_FILE = {binding}` builds the watermark off the script's own "
            f"directory ({script_relative}), which is the #2294 bug")
    assert "MEMORY_CAPTURE_STATE_PATH" in binding, (
        f"`{binding}` does not take the watermark from app.paths.MEMORY_CAPTURE_STATE_PATH")

    mod = _load_from_this_tree(CAPTURE_SCRIPT, "_capture_extractor_pin")
    resolved = Path(mod.STATE_FILE)
    assert resolved == paths.DATA_ROOT / CAPTURE_STATE_NAME, (
        f"the script resolved {resolved}, not the resolver's "
        f"{paths.DATA_ROOT / CAPTURE_STATE_NAME}")
    assert resolved.is_relative_to(paths.DATA_ROOT), resolved
    assert not resolved.is_relative_to(ROOT), (
        f"the watermark is inside the checkout again: {resolved}")
    assert resolved != ROOT / "scripts" / "memory" / "state.json", "the shipped path is back"


def test_a_capture_pass_writes_its_watermark_in_the_root_and_leaves_the_tree_clean(tmp_path):
    """Clause 2: a real pass over a scratch root writes there and creates nothing in the tree.

    Run as the skill runs it — a child interpreter, this tree's script, `LLOYD_DATA` set
    to a scratch root — because the boundary is the whole point: an in-process node would
    read a `DATA_ROOT` the suite resolved before the node existed, and the production
    checkout is not a thing to write into from a test.

    Non-`--dry-run` is the only shape that tests anything. `dry_run` gates every
    `save_state` call (the four at `:130`, `:137`, `:159`, `:171`), so a `--dry-run` pass
    left the production tree at `git status --porcelain` → 0 lines *before* the fix as
    well as after it — the item's own check block was half-wrong for exactly that reason,
    and the contrast is asserted below rather than assumed, so this node cannot quietly
    drift back into measuring the run that proves nothing.

    The dirt the old binding made was not invisible-but-harmless and not harmless-but-
    visible: `.gitignore` `!scripts/**/*.json` un-ignores where the file sat, so a pass
    produced `git status` dirt, and `scripts/automod/worktree.py:343` runs `git add -A`
    then `commit --no-verify` over a round's worktree — vault `c2152284` is what a sweep
    of unattributed paths looks like on the other side.
    """
    root = tmp_path / "data-root"
    (root / "sessions").mkdir(parents=True)
    (root / "sessions" / "20260101_seed.json").write_text(
        json.dumps({"session_id": "sid-0", "created_at": "2026-01-01T00:00:00",
                    "messages": [{"role": "user", "content": "does the watermark land "
                                 "outside the checkout", "timestamp": "2026-01-01T00:00:01"},
                                 {"role": "assistant", "content": "it lands under the root",
                                  "timestamp": "2026-01-01T00:00:02"}]}),
        encoding="utf-8")
    tree_dir = ROOT / "scripts" / "memory"
    before = sorted(p.name for p in tree_dir.iterdir())

    dry = subprocess.run([sys.executable, str(CAPTURE_SCRIPT), "--dry-run"],
                         capture_output=True, text=True, timeout=120,
                         env={**os.environ, "LLOYD_DATA": str(root)})
    assert dry.returncode == 0, dry.stderr[-400:]
    assert not (root / CAPTURE_STATE_NAME).exists(), (
        "a --dry-run pass wrote the watermark, so the contrast below proves nothing")

    real = subprocess.run([sys.executable, str(CAPTURE_SCRIPT)],
                          capture_output=True, text=True, timeout=120,
                          env={**os.environ, "LLOYD_DATA": str(root)})
    assert real.returncode == 0, real.stderr[-400:]
    assert "Traceback" not in real.stderr, real.stderr[-400:]

    written = root / CAPTURE_STATE_NAME
    assert written.is_file(), (
        f"the pass left no watermark under the root it was given ({root}): "
        f"{sorted(p.name for p in root.iterdir())}")
    assert json.loads(written.read_text(encoding="utf-8"))["lastRunTs"] > 0

    after = sorted(p.name for p in tree_dir.iterdir())
    assert after == before, (
        f"a capture pass put {sorted(set(after) - set(before))} into {tree_dir} — "
        "runtime state inside the checkout is what #2294 is about")
    assert not (tree_dir / "state.json").exists(), "the old in-tree watermark is back"


def test_the_tree_half_of_the_capture_check_can_see_the_dirt_it_denies(tmp_path):
    """The control on the node above: both halves of its silence are capable of noise.

    `after == before` is worth nothing if the listing cannot see a new file, and the
    reason an in-tree `state.json` was a bug rather than a nuisance is a `.gitignore`
    detail that has since stopped applying — so the second half is measured here, off a
    name that does not exist, through `git check-ignore`.

    `--no-index` grades the ignore rules alone; and, as #2282 learned the expensive way,
    exit 0 means only that *a* rule matched — a negation matches and exits 0 too. The
    discriminator is the winning rule's own text, so it is what is read, and a sibling
    name under an ignored directory is the positive control that keeps "the rule matched"
    from meaning "ignored" and "not ignored" at once.
    """
    probe = tmp_path / "listing-probe"
    probe.mkdir()
    (probe / "extract-transcript.py").write_text("", encoding="utf-8")
    assert sorted(p.name for p in probe.iterdir()) == ["extract-transcript.py"]
    (probe / "state.json").write_text("{}", encoding="utf-8")
    assert sorted(p.name for p in probe.iterdir()) == ["extract-transcript.py", "state.json"], (
        "the listing used by the node above cannot see a file being added, so its "
        "assertion that a pass adds none is passing on a broken instrument")

    def winning_rule(rel: str) -> tuple[int, str]:
        out = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--no-index", "-v", rel],
                             capture_output=True, text=True)
        return out.returncode, out.stdout.strip()

    dirt_rc, dirt_rule = winning_rule("scripts/memory/state.json")
    assert dirt_rc == 0 and "!" in dirt_rule, (
        f"a `state.json` under scripts/memory is no longer un-ignored ({dirt_rule!r}) — the "
        "in-tree watermark would have been invisible dirt, which is a different bug; update "
        "the node above, which currently claims the visible kind")

    control_rc, control_rule = winning_rule("qmd/dist/probe.js")
    assert control_rc == 0 and "!" not in control_rule, (
        f"positive control broken: git does not ignore `qmd/dist/probe.js` either "
        f"({control_rule!r}), so the answer above proves nothing about either case")


# ── #3208: the guardian's read-only consumers keep answering ───────────────
#
# #3208 made the stray MOVE resolve its root and refuse when it cannot, and the item's own
# findings say what the danger of that shape is: `policy.DATA_ROOT` is consumed AT IMPORT
# by `LOG_FILES` and by `KG_DB, KG_DB_SOURCE = kg_db_path()`, so an accessor that raised
# would leave the watchdog unable to start — in the exact state (a production root that
# lost its `.lloyd-data-root` marker) whose alert the un-started watchdog was supposed to
# file. So the raise went onto the move route only, and the readers kept a marked
# fallback. These two nodes pin both halves: the names did not move, and a guardian whose
# resolver refuses still imports.

_GUARDIAN_FILES_NEEDED = ("policy.py", "datawatch.py", "vaultwatch.py", "notify.py")


def _guardian_tree(tmp: Path, resolver_text: "str | None", name: str = "guardian-tree") -> Path:
    """A throwaway tree holding the guardian's files and one chosen `app/data_root.py`.

    `resolver_text=None` installs the shipped resolver; anything else is written as the
    tree's resolver, which is how a refusal state gets built without touching the live
    root — `production_data_root()` is read from the passwd entry, so no in-process call
    can put THIS machine's production checkout into it.
    """
    import shutil

    tree = tmp / name
    shutil.copytree(GUARDIAN_DIR, tree / "agent-services" / "guardian",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for name in _GUARDIAN_FILES_NEEDED:
        assert (tree / "agent-services" / "guardian" / name).is_file(), (
            f"{name} is not in the guardian directory, so this tree would import a "
            "different module than the one under test")
    (tree / "app").mkdir()
    shutil.copy(ROOT / "app" / "data_root.py", tree / "app" / "data_root.py")
    if resolver_text is not None:
        (tree / "app" / "data_root.py").write_text(resolver_text, encoding="utf-8")
    return tree


_UNMARKED_PRODUCTION_RESOLVER = '''"""A resolver that refuses the way an unmarked production root does (#3208 fixture).

The rules are the shipped `resolve_data_root` from @REAL@; the only thing declared here is
that THIS tree is the live checkout and its production root has no marker — a pair no test
can bind in-process, because `app.data_root` reads both off the passwd entry.
"""
import importlib.util as _u
import pathlib as _P

_spec = _u.spec_from_file_location("real_data_root", "@REAL@")
_real = _u.module_from_spec(_spec)
_spec.loader.exec_module(_real)

DataRootMissing = _real.DataRootMissing
QUARANTINE_DIR_RELATIVE = _real.QUARANTINE_DIR_RELATIVE
KG_DB_RELATIVE = _real.KG_DB_RELATIVE
DATA_ROOT_MARKER = _real.DATA_ROOT_MARKER
DATA_ROOT_ENV = _real.DATA_ROOT_ENV


def resolve_data_root_for_tree(tree=None):
    home = _P.Path(tree)
    return _real.resolve_data_root(
        env=None, lloyd_home=home, is_worktree=False, live_checkout=home,
        production_root=home.parent / "lloyd-data")
'''


def _run_guardian_probe(tree: Path, statement: str) -> dict:
    """One `/usr/bin/python3` process importing `policy` from `tree`, with the suite's
    `LLOYD_DATA` popped — the interpreter `lloyd-guardian.service` uses, and the only way
    to see rules 2 and 3 at all under a suite that exports rule 1."""
    probe = tree / "probe.py"
    probe.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {str(tree / 'agent-services' / 'guardian')!r})\n"
        "import policy\n"
        f"out = {statement}\n"
        "print(json.dumps(out))\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("LLOYD_DATA", "LLOYD_TREE")}
    proc = subprocess.run([sys.executable if not Path("/usr/bin/python3").exists()
                           else "/usr/bin/python3", str(probe)],
                          capture_output=True, text=True, timeout=180, env=env)
    assert proc.returncode == 0, (
        f"importing `policy` from {tree} exited {proc.returncode}\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr[-3000:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_guardians_read_only_paths_are_the_same_two_paths_they_were(tmp_path):
    """#3208 clause 5: `policy.LOG_FILES` and `policy.KG_DB` still name the error logs and
    the KG store they name today, so taking the move route off the constant did not move
    anything a reader depends on.

    The names are checked against this file's own copy of the layout module, not read back
    from `policy`, for the reason every other node in this file gives: an assertion that
    compares a constant with itself cannot see the constant change. `logs/server.err` and
    `logs/mcp.err` are the two files the error-rate check greps, and `KG_DB_RELATIVE` is the
    store `app/health.py` opens.

    Asserted through a child process with `LLOYD_DATA` popped, so the root under test is the
    one THIS tree's own rules give it — rule 3, `<tree>/.lloyd-data`, because a copy of the
    guardian sitting in a tmp checkout is not the production one. Under the suite's exported
    rule 1 every branch agrees and the comparison would be between two copies of the same
    answer, which is the vacuity #1415's review advisory named. The fallback branch is pinned
    next to it, so the clause cannot be satisfied by a fallback that stopped naming anything.
    """
    from app import data_root as AR

    tree = _guardian_tree(tmp_path, None)
    out = _run_guardian_probe(tree, """{
        "root": policy.DATA_ROOT,
        "source": policy.DATA_ROOT_SOURCE,
        "logs": list(policy.LOG_FILES),
        "kg": policy.KG_DB,
        "kg_source": policy.KG_DB_SOURCE,
        "repo": policy.REPO,
        # Computed IN THE CHILD: the shipped resolver's answer for the same repo, under the
        # same popped `LLOYD_DATA`. Asking the parent would compare a rule-1 path (the suite
        # exports it) with a rule-2 path (the child does not) and fail on the difference
        # between two correct answers.
        "kg_expected": (lambda r, m: None if r is None else str(
            __import__("pathlib").Path(r) / m.KG_DB_RELATIVE))(
            policy.data_root_for_tree(policy.REPO, repo=policy.REPO)[0],
            policy._data_root_module(policy.REPO))}""")

    assert out["root"] == str(AR.data_root_for_tree(tree)), (
        f"the guardian's read-only root {out['root']} is not the rule-3 root of its own tree "
        f"({AR.data_root_for_tree(tree)}); answering {AR.production_data_root()} from a copy "
        "in a tmp checkout is the bug #3208 is about")
    assert out["source"] == "resolver", out
    assert out["logs"] == [f"{out['root']}/logs/server.err", f"{out['root']}/logs/mcp.err"], (
        f"the error-rate check's files are not the two it tails today: {out['logs']}")
    # `KG_DB` is computed at import as `kg_db_path()` — no arguments — so its root comes from
    # `policy.REPO`, not from `DATA_ROOT`, exactly as it did before this change. Pinning that
    # asymmetry is the point: a "fix" that re-keyed the store onto `DATA_ROOT` would move the
    # path the tripwire and `app/health.py` read, and here the two roots are different
    # directories, so the move would show up.
    assert out["kg"] == out["kg_expected"], (
        f"the KG store the guardian reads at import is {out['kg']}, not the store the shipped "
        f"resolver gives for the repo it asks about ({out['repo']}): the same call "
        "`kg_db_path()` made before #3208")
    assert out["kg"].endswith(str(AR.KG_DB_RELATIVE)), out
    assert out["kg_source"] == "resolver", out
    assert Path(out["kg"]).parent.parent.parent != Path(out["root"]), (
        f"KG_DB and DATA_ROOT answered the same root ({out['root']}) in a fixture built so "
        "they differ, so one of the two consumers was re-keyed onto the other")

    fallback = _run_guardian_probe(tree, """{
        "root": policy.data_root_or_fallback(repo="/nonexistent-checkout-3208")[0],
        "source": policy.data_root_or_fallback(repo="/nonexistent-checkout-3208")[1]}""")
    assert fallback["root"] and fallback["source"] == "fallback-literal", (
        f"with no resolver to ask, the read-only consumers answered {fallback!r}: the "
        "fallback has to name a path and say that it is one, or the watchdog has no logs "
        "to read and no way for a reader to tell")
    assert fallback["root"] != out["root"], (
        f"the fallback branch answered the same path as the resolver ({out['root']}) and "
        "the label is the only thing that tells them apart — which is why the label is the "
        "assertion above and not the path")


def test_the_watchdog_still_starts_when_its_resolver_refuses(tmp_path):
    """#3208 clause 5's other half, and the failure the item's own findings predicted: a
    round that made the accessor raise wherever `DataRootMissing` appeared would produce a
    watchdog that cannot start.

    So: a tree whose resolver refuses with `DataRootMissing` — the unmarked production root
    — and `policy` imported by a child `/usr/bin/python3` in exactly that state. The exit
    code IS the clause: a raise at import is a nonzero exit and nothing else. The two paths
    must still be named, and `DATA_ROOT_SOURCE` must say the answer did not come from the
    resolver, because on this box the fallback and the live root are the same directory and
    only the label tells them apart (#1525's reason for the label).

    The positive control is the same probe against the same tree with the shipped resolver
    installed, where the source must be `resolver`: without it, a probe that never reached
    the resolver would satisfy every assertion below.
    """
    import policy as P

    refusing = _guardian_tree(
        tmp_path, _UNMARKED_PRODUCTION_RESOLVER.replace(
            "@REAL@", str(ROOT / "app" / "data_root.py")), name="refusing-tree")
    out = _run_guardian_probe(refusing, """{
        "root": policy.DATA_ROOT,
        "source": policy.DATA_ROOT_SOURCE,
        "why": policy.DATA_ROOT_SOURCE_WHY,
        "logs": list(policy.LOG_FILES),
        "kg": policy.KG_DB}""")

    assert out["source"] == P.DATA_SOURCE_FALLBACK, out
    assert "has no .lloyd-data-root" in (out["why"] or ""), (
        f"the watchdog does not say which refusal it fell back from: {out['why']!r}")
    assert out["logs"] == [f"{out['root']}/logs/server.err", f"{out['root']}/logs/mcp.err"], out
    assert out["kg"].endswith("_pipeline/vault-derived/kg.sqlite"), out

    shipped = _guardian_tree(tmp_path, None, name="shipped-tree")
    control = _run_guardian_probe(shipped, """{
        "source": policy.DATA_ROOT_SOURCE, "why": policy.DATA_ROOT_SOURCE_WHY}""")
    assert control["source"] == P.DATA_SOURCE_RESOLVER and control["why"] is None, (
        f"positive control broken: with the shipped resolver installed the source was "
        f"{control['source']!r} ({control['why']!r}), so the refusal above proves nothing "
        "about which branch the assertions read")


# ── the readers that guessed the root (#4531) ────────────────────────────────
#
# `architecture/data-home.md` lists the code that resolves the data root by hand
# instead of asking `app/data_root.py`. Four of them are #4531's, and all four spelled
# the same half-resolution: rule 1 over a `$HOME` default, no `.lloyd-data-root` check,
# no rule 3. Two of them are the deployed voice worker and the idle worker, both of
# which WRITE under the root they name — the worker's `livekit.voiceprint.profiles_dir`
# is `${LLOYD_DATA}/voice_profiles`, and `_expand_env` asks the worker's own
# `_data_root()` for that name, so a clone of it with nothing exported enrolled
# voiceprints into the live root. That is `quarantine_inert`'s asymmetry (#3208) one
# reader later: harmless while every consumer was a reader, not harmless the day one of
# them wrote.
#
# The two backup scripts get the same answer across a process boundary, so the boundary
# is what these tests cross: real `bash`, real `/usr/bin/python3`, and `btrfs` stubbed on
# `$PATH` so no arm here can snapshot or clone a subvolume.
#
# Three of the four were converted by #4531; the fourth, the idle worker, was refused by
# gate preflight at the time — its path was in no `ALLOWED_GLOBS` tuple and the #1376 rail
# counts only a verbatim grant, which a round cannot write for itself. #4532 landed that
# grant (`f8eb7e9b`) and #4670 converted the file, so all four are covered by the same
# no-guess rule below and no reader is outstanding. What is still true of the worker is
# about its traffic, not its root: not deployed (no `~/lloyd-data/idle-worker`, no idle
# unit, no supervisord program), so nothing here proves the daemon runs — only that it can
# no longer name a root it did not resolve.

#: The spellings of the guess, as the four files wrote them: the `:-$HOME/lloyd-data`
#: shell default, `os.path.expanduser("~/lloyd-data")` and `Path.home() /
#: "lloyd-data"` in Python. The same three alternatives the item's re-verify grep takes.
ROOT_GUESS = re.compile(
    r'LLOYD_DATA:-\$HOME/lloyd-data'
    r'|expanduser\("[^"]*lloyd-data"\)'
    r"""|Path\.home\(\)\s*/\s*["']lloyd-data["']""")

#: All four of #4531's readers, converted: the checkout paths whose guess is gone. The
#: fourth joined this tuple in #4670, the round #4532's grant unblocked; the constant that
#: named it as outstanding, `ITEM_4531_BLOCKED_READER`, is retired with it, because a node
#: that kept asserting a guess in a converted file would be pinning a state that no longer
#: exists — and a node that quietly dropped the file instead would let the tuple shrink back
#: to three without anyone noticing which reader fell out.
ITEM_4531_READERS = (
    "agent-services/livekit_worker.py",
    "scripts/backup/snapshot-data.sh",
    "scripts/backup/restore-data.sh",
    "agent-services/services/idle-worker/idle-worker.py",
)

BACKUP_DIR = ROOT / "scripts" / "backup"
DATA_ROOT_CLI = ROOT / "app" / "data_root.py"
STUB_BTRFS = """#!/usr/bin/env bash
echo "$@" >> "$BTRFS_STUB_LOG"
"""


def _stub_btrfs(tmp_path):
    """A `btrfs` on `$PATH` that records its arguments instead of running.

    Nothing in this file may reach `btrfs subvolume snapshot`: the source would be a
    real subvolume and the destination a directory full of read-only snapshots of the
    round's data. The log file is how an arm proves the call never happened.
    """
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "btrfs"
    stub.write_text(STUB_BTRFS, encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "btrfs-calls.txt"
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "BTRFS_STUB_LOG": str(log)}, log


def _run_backup_script(script, env, *args, drop=(), tree=None):
    """One backup script, with an environment this test owns.

    `_run` merges `os.environ` in, and the suite always exports `LLOYD_DATA` — so an arm
    that has to show no `$HOME` default standing in must REMOVE that name rather than
    shadow it, and say so at the call site. `tree` runs a copy of the script that lives
    in another checkout, which is how an arm gets a resolver answer this machine's own
    checkout cannot produce.
    """
    base = {k: v for k, v in os.environ.items() if k not in set(drop)}
    base.update(env)
    path = (Path(tree) / "scripts" / "backup" / script) if tree else (BACKUP_DIR / script)
    return subprocess.run(["bash", str(path), *args], capture_output=True,
                          text=True, env=base, timeout=120)


#: A checkout's `app/data_root.py` driven into the one state that must never yield a
#: value: the tree IS the production checkout and its root carries no
#: `.lloyd-data-root`. Everything that answers the caller — `cli_main`, `CLI_REFUSED`,
#: the `DataRootMissing` wording, the empty stdout — is the shipped code loaded from
#: `DATA_ROOT_CLI`, so what crosses the process boundary below is a real refusal and
#: not a stand-in for one. Which tree and which root the resolver is told about is
#: stated here for the same reason `test_the_data_root_cli_refuses_an_unmarked_production_root`
#: monkeypatches them: no scratch directory can BE the account's `~/lloyd` by being
#: built, because rule 2 compares against the passwd home's checkout — the running
#: system, which no test may boot a script from.
REFUSING_RESOLVER = '''#!/usr/bin/env python3
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("shipped_resolver", "{real}")
shipped = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shipped)
tree = Path("{tree}").resolve()
prod = Path("{prod}").resolve()
shipped.code_tree = lambda here=None: tree
shipped.live_checkout = lambda: tree
shipped.production_data_root = lambda: prod
raise SystemExit(shipped.cli_main([]))
'''


def _clone_checkout(tmp_path, script, name, *, with_guardian=True, resolver="real",
                    refusing_prod=None):
    """A minimal second checkout holding one backup script, and what it needs.

    `name` distinguishes two clones of the SAME script inside one node, which is how a
    refusal arm and a broken-installation arm can share a test.

    `snapshot-data.sh` and `restore-data.sh` derive their whole world from
    `dirname "$0"`, so a copy under `tmp_path` is a checkout as far as they are
    concerned — which is what lets an arm be a non-production tree with an unmarked
    `.lloyd-data` instead of hoping the round's tree is in that state by accident.

    `resolver` is which answer that checkout's `app/data_root.py` gives:

    * `"real"` — the shipped file, answering for its own (non-production) tree;
    * `"refusing"` — `REFUSING_RESOLVER`, the shipped `cli_main` refusing an unmarked
      production root: exit `CLI_REFUSED` (2), empty stdout, the reason on stderr;
    * `"missing"` — the broken installation: no `app/data_root.py` at all, so the
      caller meets python's file-not-found. A different real state, and a different
      thing for the script to survive, so it keeps its own arm.
    """
    import shutil
    clone = tmp_path / f"clone-{name}"
    (clone / "scripts" / "backup").mkdir(parents=True)
    shutil.copy(BACKUP_DIR / script, clone / "scripts" / "backup" / script)
    if resolver in ("real", "refusing"):
        (clone / "app").mkdir(parents=True)
        if resolver == "real":
            shutil.copy(DATA_ROOT_CLI, clone / "app" / "data_root.py")
        else:
            prod = refusing_prod or (tmp_path / f"unmarked-{name}")
            prod.mkdir(parents=True, exist_ok=True)
            (clone / "app" / "data_root.py").write_text(
                REFUSING_RESOLVER.format(real=DATA_ROOT_CLI, tree=clone, prod=prod),
                encoding="utf-8")
    if with_guardian:
        shutil.copytree(GUARDIAN_DIR, clone / "agent-services" / "guardian",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return clone


def test_the_converted_readers_guess_the_root_no_more():
    """Clause 1's second half, as the item's own re-verify grep: none of the four files
    may contain a `$HOME`-defaulted lloyd-data literal in code OR in prose, and each must
    now name the resolver it asks instead. An absence alone would also be satisfied by
    deleting the reader, so the second assertion is the positive one.

    `agent-services/services/idle-worker/idle-worker.py` joined this loop in #4670 and is
    asserted by exactly the same rule as the other three; the inverted node that used to
    live below this loop — requiring it to still contain that one literal line and nothing
    else matching `ROOT_GUESS` — is gone, because it pinned a state the conversion removes.
    It is worth naming why its removal is not a weakening: that node was satisfied only by
    a guess surviving, so keeping it after the conversion means keeping a red, and deleting
    it without adding the file to the loop above would mean the tuple silently shrinking
    back to three. The file is now covered by the loop, and
    `test_the_worker_refuses_a_root_it_did_not_resolve` covers the same ground for the
    daemon's own prose, where `ROOT_GUESS` cannot see a paraphrase.
    """
    for rel in ITEM_4531_READERS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        hits = [(i, line.strip()) for i, line in enumerate(text.splitlines(), 1)
                if ROOT_GUESS.search(line)]
        assert not hits, f"{rel} still resolves the data root by hand: {hits}"
        assert "app/data_root.py" in text or "app import data_root" in text, (
            f"{rel} no longer guesses the root but never names what it asks instead, so "
            "a later edit could put the guess back and this node would still pass")


#: The idle worker, #4531's fourth reader and the one this file's own clause-1 grep can
#: only partly reach. It runs as a daemon launched by path, so nothing here can watch it
#: pick a root at runtime; what IS observable is what the module does when it is imported,
#: because the conversion put the whole decision on its module line — the resolver's answer
#: becomes `DATA_DIR`, and `LOG_DIR.mkdir()` / `STATE_DIR.mkdir()` then create the answer.
#: Those two side effects are the measurement: a reader that chose the wrong root leaves
#: files in it, and #4670's is the reader whose writer made that the expensive kind of
#: miss — the reason `policy.py` could afford to fall back and this one cannot is spelled
#: out in the loader's own comment (`agent-services/services/idle-worker/idle-worker.py`,
#: the paragraph naming `state dir, log, PID file`). Because a launch-by-path under a
#: plain `python3` is the daemon's real condition and pytest's interpreter is not it, the
#: seam gets its own subprocess arm below: `test_the_worker_resolves_when_launched_by_path`.
IDLE_WORKER_FILE = ROOT / "agent-services/services/idle-worker/idle-worker.py"


def _clone_worker_tree(tmp_path, *, name="tree", with_resolver=True):
    """A minimal second checkout holding the worker: `worker.py` plus `app/data_root.py`.

    A clone rather than the round's own tree, for the same reason `_make_script_clone`
    builds one: only a tree the node built can be guaranteed NOT to be the production
    checkout, which is what makes rule 3 the answer instead of whatever state the round
    happens to be in. `with_resolver=False` is the broken installation, whose difference
    from an empty clone matters: no `app/data_root.py` at all, which the worker meets as a
    loader that finds no file.
    """
    import shutil

    clone = tmp_path / f"worker-{name}"
    (clone / "agent-services" / "services" / "idle-worker").mkdir(parents=True)
    shutil.copy2(IDLE_WORKER_FILE, clone / "agent-services/services/idle-worker/idle-worker.py")
    if with_resolver:
        (clone / "app").mkdir(parents=True)
        shutil.copy2(DATA_ROOT_CLI, clone / "app" / "data_root.py")
    return clone / "agent-services/services/idle-worker/idle-worker.py"


def _import_worker(worker, *, monkeypatch, lloyd_data=None, home=None):
    """Import one clone of the worker as a fresh module and hand back its constants.

    By path, because the dashed filename rules out `import idle_worker`, and fresh each
    call, because the answer lives on the module line: a cached module would report the
    environment of whichever arm imported it first. Module level also runs `basicConfig`
    and opens a `FileHandler`, so the arm's log file handles are closed on the way out —
    a pytest log handler left pointing at a `tmp_path` that is about to be removed is a
    teardown error charged to whichever node ran next, not to this one.
    """
    import importlib.util
    import logging

    if lloyd_data is None:
        monkeypatch.delenv("LLOYD_DATA", raising=False)
    else:
        monkeypatch.setenv("LLOYD_DATA", str(lloyd_data))
    if home is not None:
        monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("LLOYD_TREE", raising=False)

    name = f"idle_worker_{abs(hash(str(worker))) % 10_000:04d}"
    spec = importlib.util.spec_from_file_location(name, worker)
    assert spec is not None and spec.loader is not None, f"cannot load {worker}"
    module = importlib.util.module_from_spec(spec)
    opened = {id(h) for h in logging.getLogger("idle_worker").handlers}
    try:
        spec.loader.exec_module(module)
    finally:
        for handler in list(logging.getLogger("idle_worker").handlers):
            if id(handler) not in opened:
                handler.close()
                logging.getLogger("idle_worker").removeHandler(handler)
    return module


def test_the_worker_puts_every_writable_under_an_exported_root(tmp_path, monkeypatch):
    """#4670 clause 2: rule 1 still wins through the resolver, not through the deleted
    default — with `LLOYD_DATA` exported, `DATA_DIR`, `STATE_DIR`, `LOG_FILE` and
    `PID_FILE` all resolve under it.

    This arm passes on the unconverted file too, and is written anyway: the conversion
    removes the fallback that made rule 1 work, so what it proves is that the resolver
    honours rule 1 as faithfully as the deleted literal did. The discriminating arms are
    the two below it.
    """
    exported = tmp_path / "exported-root"
    exported.mkdir()
    decoy = tmp_path / "home-a"
    (decoy / "lloyd-data").mkdir(parents=True)

    worker = _import_worker(
        _clone_worker_tree(tmp_path, name="rule1"), monkeypatch=monkeypatch,
        lloyd_data=exported, home=decoy)

    assert worker.DATA_DIR == exported.resolve(), worker.DATA_DIR
    for name in ("STATE_DIR", "LOG_DIR", "LOG_FILE", "PID_FILE"):
        path = getattr(worker, name)
        assert path.is_relative_to(exported.resolve()), f"{name} = {path}"


def test_the_worker_writes_nothing_under_a_home_that_holds_a_marked_root(tmp_path,
                                                                        monkeypatch):
    """#4670 clause 3, the discriminating one: with `LLOYD_DATA` unset and the account
    home owning a marked lloyd-data root, the worker resolves its state under the
    checkout's own `.lloyd-data` and creates NOTHING under that home.

    The decoy is deliberately legitimate — `lloyd-data` exists and carries
    `.lloyd-data-root`, so nothing downstream would object to being pointed at it. That
    is what makes the arm about the root and not about a missing directory: the shipped
    reader answered the home, and importing it there created the home's `idle-worker/`
    and `logs/services/` with no crash and no marker check. This tree is non-production
    (`_make_script_clone`'s argument, which applies verbatim to a clone of a service
    directory), so the resolver's third rule is the right answer here and the second
    rule's refusal belongs to a different arm.
    """
    home = tmp_path / "home-b"
    decoy = home / "lloyd-data"
    decoy.mkdir(parents=True)
    (decoy / ".lloyd-data-root").write_text("marked by the fixture\n", encoding="utf-8")
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))

    worker = _import_worker(_clone_worker_tree(tmp_path, name="rule3"),
                            monkeypatch=monkeypatch, home=home)
    clone = worker.__dict__["REPO_ROOT"]

    assert worker.DATA_DIR == clone / ".lloyd-data", worker.DATA_DIR
    assert worker.STATE_DIR == clone / ".lloyd-data/idle-worker", worker.STATE_DIR
    assert worker.LOG_FILE == clone / ".lloyd-data/logs/services/idle-worker.log"
    assert worker.PID_FILE == clone / ".lloyd-data/idle-worker/idle-worker.pid"
    assert worker.DATA_DIR.is_dir(), "module level must create what it resolved"

    after = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert after == before, (
        f"the worker wrote under the account home: {sorted(set(after) - set(before))}")
    assert not (decoy / "idle-worker").exists()
    assert not (decoy / "logs").exists()


def test_the_worker_resolves_when_launched_by_path(tmp_path):
    """#4670 seam: the worker's module body run with THIS CHECKOUT absent from sys.path.

    Every other arm here imports the file with `exec_module`, inside pytest's interpreter,
    which already carries the checkout on `sys.path` — so a plain `import app.data_root`
    would satisfy them all while the daemon would not start: `start.sh` runs
    `nohup python3 "$SERVICE_DIR/idle-worker.py"`, a launch by path, where `sys.path[0]` is
    the worker's own directory and the checkout is nowhere on the path. That is the whole
    reason the loader is by-path. So this arm asserts the condition instead of describing it
    (`checkout_on_path is False` below), then reads the answer the module computed.

    The body is run through `runpy.run_path(..., run_name='launched_probe')` in a
    SUBPROCESS whose `PYTHONPATH` is cleared and whose `cwd` is `tmp_path`, so neither the
    checkout nor even the worker's own directory is importable — a stricter condition than
    the real launch, which does put the worker's directory first; stricter is the point,
    because it cannot be satisfied by anything the test process happens to have loaded.
    `run_name` is not `"__main__"`, so module-level code executes exactly as at launch and
    `if __name__ == '__main__': main()` stays closed: the daemon does not start.
    `sys.executable` is the interpreter running the suite, so a venv round cannot quietly
    test a different python. The clone is used because a clone is not a live checkout, so
    rule 3 owes it a knowable answer (`<clone>/.lloyd-data`); this tree's answer depends on
    the round host's own `LLOYD_DATA`, which is not under test here.
    """
    worker = _clone_worker_tree(tmp_path, name="launched")
    home = tmp_path / "home-d"
    decoy = home / "lloyd-data"
    decoy.mkdir(parents=True)
    (decoy / ".lloyd-data-root").write_text("decoy\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("LLOYD_DATA", "LLOYD_TREE", "PYTHONPATH")}
    env["HOME"] = str(home)

    driver = (
        "import runpy, sys\n"
        f"print('CHECKOUT_ON_PATH=' + str({str(ROOT)!r} in sys.path))\n"
        "g = runpy.run_path(sys.argv[1], run_name='launched_probe')\n"
        "print('REPO_ROOT=' + str(g['REPO_ROOT']))\n"
        "print('DATA_DIR=' + str(g['DATA_DIR']))\n"
        "print('PID_FILE=' + str(g['PID_FILE']))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", driver, str(worker)],
        capture_output=True, text=True, check=True, cwd=str(tmp_path), env=env,
        timeout=120).stdout
    got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    assert got["CHECKOUT_ON_PATH"] == "False", (
        "the child interpreter could import from this checkout, so this arm proved nothing "
        "about the launch-by-path condition it exists to test")
    assert got["REPO_ROOT"] == str(worker.parents[3]), (
        f"launched by path, the worker located its tree at {got['REPO_ROOT']}, not "
        f"{worker.parents[3]} — the `parents[3]` depth is wrong at the depth the daemon "
        "actually runs at")
    assert got["DATA_DIR"] == str(worker.parents[3] / ".lloyd-data"), (
        f"launched with nothing exported and a marked decoy home, the worker resolved "
        f"{got['DATA_DIR']}; rule 3 owes it the launched tree's own .lloyd-data")
    assert got["PID_FILE"] == str(
        worker.parents[3] / ".lloyd-data/idle-worker/idle-worker.pid")
    assert sorted(q.name for q in decoy.iterdir()) == [".lloyd-data-root"], (
        "a launch by path wrote into the decoy $HOME/lloyd-data: "
        f"{sorted(q.relative_to(decoy).as_posix() for q in decoy.iterdir())}")


def test_the_worker_refuses_a_root_it_did_not_resolve(tmp_path, monkeypatch):
    """#4670 clauses 1 and 5: the daemon's own prose may not re-spell the guess, and the
    file must stay launchable by path.

    Three things, all cheap and all things a whole-file rewrite can silently lose:

    * the loader's docstring is the file's only description of the OLD behaviour, so it
      names the account home in words — which is why #4531's `ROOT_GUESS` cannot police
      it and this node does, by requiring that no line still carries the literal the
      conversion deleted;
    * the refusal on a tree with no `app/data_root.py` is what "nothing here may guess"
      has to mean for a writer, so it is asserted rather than trusted;
    * `start.sh` launches this file by path, so the executable bit is load-bearing.
      `git ls-tree` is the tracked mode, not this checkout's copy of it.
    """
    text = IDLE_WORKER_FILE.read_text(encoding="utf-8")
    reguessed = [f"{i}:{line.strip()}" for i, line in enumerate(text.splitlines(), 1)
                 if "lloyd-data" in line and ("Path.home()" in line or "expanduser" in line)]
    assert not reguessed, (
        "the worker resolves the data root off the account home again, in prose or in "
        f"code: {reguessed} — the loader's docstring may describe the deleted guess only "
        "in words ROOT_GUESS cannot match, never re-spell its body")

    worker = _clone_worker_tree(tmp_path, name="no-resolver", with_resolver=False)
    with pytest.raises(RuntimeError, match="refusing to name a data root"):
        _import_worker(worker, monkeypatch=monkeypatch, home=tmp_path / "home-c")

    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "HEAD",
         "agent-services/services/idle-worker/idle-worker.py"],
        capture_output=True, text=True, check=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}).stdout.strip()
    assert listed, (
        "`git ls-tree HEAD` names no such path, so there is no tracked mode to check — "
        "the file left the commit, which is the other way clause 5 fails")
    mode = listed.split()[0]
    assert mode == "100755", (
        f"tracked mode {mode}: a whole-file rewrite that drops the +x bit leaves the "
        "daemon unlaunchable by path, which is how 8b2e6794 lost it once")


def test_the_architecture_page_stops_claiming_the_worker_is_ungranted():
    """#4670 clause 4: `architecture/data-home.md` may not keep the two claims
    `f8eb7e9b` made false, and must record the fourth reader as converted.

    Nothing read this page before, which is how the falsehood shipped: the suite stayed
    green while the paragraph said the path "is in no `ALLOWED_GLOBS` tuple" and that
    #4532 still carried the grant, days after the grant landed. So the node is a pair,
    and the second half does the work — a page that merely stops saying the bad thing
    can still be wrong about the good one, so the replacement sentence is checked against
    the spec it now points at rather than trusted.
    """
    page = (ROOT / "architecture" / "data-home.md").read_text(encoding="utf-8")
    stale = [phrase for phrase in ("is in no `ALLOWED_GLOBS`",
                                   "in no ALLOWED_GLOBS tuple",
                                   "#4532 carries it") if phrase in page]
    assert not stale, (
        "architecture/data-home.md still publishes "
        f"{stale} — the grant landed in f8eb7e9b, so a reader who trusts the page goes "
        "looking for a blocker that is not there")
    assert "#4670" in page, (
        "the page records no conversion of the fourth reader, so a reader cannot tell "
        "whether the guess is still outstanding")

    spec_text = (ROOT / "scripts/automod/spec.py").read_text(encoding="utf-8")
    assert '"agent-services/services/idle-worker/idle-worker.py"' in spec_text, (
        "the page now says the worker asks app/data_root.py and that the grant is what "
        "let it land; with no verbatim entry in ALLOWED_GLOBS that sentence is the next "
        "round's falsehood — restore the entry or make the page say otherwise")


def _livekit_worker():
    """The deployed voice worker, imported the way `test_livekit_client_wake.py`
    imports it: `agent-services` on the path, then the module by name.

    Not `pytest.importorskip`: that is how a clause of this item would be skipped and
    still read as a pass. The worker is the file whose write the clause is about, so an
    environment that cannot import it must fail the node, not shrink it.
    """
    agent_services = ROOT / "agent-services"
    if str(agent_services) not in sys.path:
        sys.path.insert(0, str(agent_services))
    import livekit_worker
    return livekit_worker


def test_the_voice_worker_names_the_root_the_environment_names(tmp_path, monkeypatch):
    """Clause 1's first half, across the worker's own import boundary: with `LLOYD_DATA`
    exported to a temp root, `livekit_worker._data_root()` answers that root — rule 1
    honoured through the resolver rather than through the deleted `or expanduser(...)`
    default.

    The clause's other half, the idle worker's `DATA_DIR`, is not here: gate preflight
    refused that path, so the file still carries the guess and #4532 carries the grant.
    Rule 1 is the same code path for every reader (`resolve_data_root_for_tree` reads the
    variable first), so this node pins the mechanism; what it cannot pin is a file this
    round may not write.
    """
    root = tmp_path / "delegated"
    monkeypatch.setenv("LLOYD_DATA", str(root))
    assert _livekit_worker()._data_root() == str(root)


def test_the_voiceprint_write_follows_the_resolved_root(tmp_path, monkeypatch):
    """Clause 2: the worker's `${LLOYD_DATA}` expansion, not its unused default.
    `config.yaml` ships profiles_dir as `${LLOYD_DATA}/voice_profiles`, so the default at
    the `vp_cfg.get` call never fires and the guess reached the voiceprint writer through
    `_expand_env` alone — a fix that changed only the default would change nothing
    observable, which is what this node refuses to accept."""
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert "profiles_dir: ${LLOYD_DATA}/voice_profiles" in cfg, (
        "the tracked config no longer spells profiles_dir against ${LLOYD_DATA} "
        "(config.yaml:1517), so the expansion pinned here is not the shipped one")
    spelling = "${LLOYD_DATA}/voice_profiles"
    worker = _livekit_worker()

    root = tmp_path / "delegated"
    monkeypatch.setenv("LLOYD_DATA", str(root))
    assert worker._expand_env(spelling) == str(root / "voice_profiles")

    # The arm the old body failed: nothing exported, and `$HOME` belonging to a round
    # whose `lloyd-data` exists — the wrong-root non-answer #1525 names, because it
    # created the profiles directory instead of failing.
    decoy = tmp_path / "round-home"
    (decoy / "lloyd-data").mkdir(parents=True)
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    monkeypatch.setenv("HOME", str(decoy))
    expanded = worker._expand_env(spelling)
    assert expanded != str(decoy / "lloyd-data" / "voice_profiles"), (
        f"the voiceprint write followed $HOME to {expanded}, which is what a clone of "
        "this worker did to the live root before #4531")
    assert expanded == str(ROOT / ".lloyd-data" / "voice_profiles"), (
        f"a non-production checkout must keep voiceprints under its own .lloyd-data "
        f"(rule 3), and it answered {expanded}")


def test_the_data_root_cli_prints_the_root_it_resolves(tmp_path, capsys):
    """Clause 3's first half, over the same process boundary the shell scripts use:
    `/usr/bin/python3`, not the venv — the resolver is stdlib-only, which is the whole
    reason the answer can be shipped as a CLI at all."""
    from app import data_root

    root = tmp_path / "delegated"
    r = subprocess.run(["/usr/bin/python3", str(DATA_ROOT_CLI)],
                       env={**os.environ, "LLOYD_DATA": str(root)},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"{root}\n", (
        "a caller captures this stdout straight into its root variable, so it must be "
        f"the path and nothing else; got {r.stdout!r}")

    home = tmp_path / "round-home"
    (home / "lloyd-data").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k != "LLOYD_DATA"}
    env["HOME"] = str(home)
    r = subprocess.run(["/usr/bin/python3", str(DATA_ROOT_CLI)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(ROOT / ".lloyd-data"), (
        f"with nothing exported a non-production checkout resolves its own .lloyd-data "
        f"(rule 3); it answered {r.stdout.strip()!r}")
    assert str(home / "lloyd-data") not in r.stdout, "the $HOME default is still there"

    # An argument list it ignored would be the same hand-roll in a friendlier costume: a
    # caller that passed one and got an answer would believe the tree it named.
    assert data_root.cli_main(["--tree", str(home / "lloyd")]) == 64
    assert capsys.readouterr().out == "", "a refused argument list prints no root"


def test_the_data_root_cli_refuses_an_unmarked_production_root(tmp_path, monkeypatch,
                                                               capsys):
    """Clause 3's second half: `LLOYD_DATA` unset and the account's `lloyd-data`
    carrying no marker, the CLI exits non-zero and prints NO path — a caller that
    captured its stdout must come back empty rather than with a directory to
    snapshot."""
    from app import data_root

    live = (tmp_path / "lloyd").resolve()
    live.mkdir()
    prod = tmp_path / "lloyd-data"
    prod.mkdir()                                     # production root, unmarked
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    monkeypatch.setattr(data_root, "live_checkout", lambda: live)
    monkeypatch.setattr(data_root, "production_data_root", lambda: prod)
    # The tree IS the production checkout here. No scratch directory can be that by
    # being built — rule 2 compares against the account's own `lloyd`, which is the
    # running system — so the tree is stated, the way this file already states a tree
    # for `resolve_data_root_for_tree`.
    monkeypatch.setattr(data_root, "code_tree", lambda here=None: live)

    rc = data_root.cli_main([])
    out = capsys.readouterr()
    assert rc == data_root.CLI_REFUSED and rc != 0, rc
    assert out.out == "", f"a refusal printed a path on stdout: {out.out!r}"
    assert str(prod) in out.err and "has no .lloyd-data-root" in out.err, out.err


def test_snapshot_data_snapshots_the_root_the_resolver_names(tmp_path):
    """Clause 4, with `btrfs` stubbed. Four arms over one script, in three checkouts,
    and each refusal arm is paired with a control that shows the SAME environment does
    snapshot when the resolver answers — because an arm that only ever refuses is
    satisfied by an implementation that falls back to `$HOME/lloyd-data` and is then
    refused by something else downstream.

    * exported: a snapshot IS taken, of that root, from this checkout's own script;
    * unexported, unmarked checkout, round's `$HOME`: the root it refuses over is the
      resolver's (`<clone>/.lloyd-data`), never `$HOME/lloyd-data`;
    * unexported, `$HOME` a HEALTHY MARKED root, resolver genuinely refusing: no
      snapshot, and the control in the same environment proves the marked `$HOME` root
      is one `btrfs` would have been called on;
    * no `app/data_root.py` at all: the broken installation also refuses rather than
      naming a directory it guessed.
    """
    stub_env, calls = _stub_btrfs(tmp_path)
    gstate = tmp_path / "gstate"
    gstate.mkdir()

    root = _data_root(tmp_path / "live" / "lloyd-data")
    snap_dir = tmp_path / "snaps"
    r = _run_backup_script("snapshot-data.sh", {**stub_env,
                                                "LLOYD_DATA": str(root),
                                                "LLOYD_GUARDIAN_STATE": str(gstate),
                                                "LLOYD_DATA_SNAPSHOTS": str(snap_dir)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls.is_file(), f"no btrfs call recorded: {r.stdout}"
    logged = calls.read_text(encoding="utf-8")
    assert f"subvolume snapshot -r {root} " in logged, logged
    assert f"snapshot-data: snapshot {snap_dir}/" in r.stdout, r.stdout

    # The deploy-shape arm: nothing exported, `$HOME` is a round's whose `lloyd-data`
    # exists and carries no marker, and the checkout is a clone.
    clone = _clone_checkout(tmp_path, "snapshot-data.sh", "unmarked")
    decoy_home = tmp_path / "round-home"
    (decoy_home / "lloyd-data").mkdir(parents=True)
    refused = clone / ".lloyd-data"
    calls.unlink()
    r = _run_backup_script("snapshot-data.sh", {**stub_env,
                                                "HOME": str(decoy_home),
                                                "LLOYD_GUARDIAN_STATE": str(gstate),
                                                "LLOYD_DATA_SNAPSHOTS": str(snap_dir)},
                           drop=("LLOYD_DATA",), tree=clone)
    assert r.returncode == 0, "a refusal exits 0 so the timer does not flap to failed"
    assert "REFUSING" in r.stdout, r.stdout
    # Which root the refusal NAMES is the whole test: the resolver answers `<clone>/.lloyd-data`
    # (rule 3, this checkout's own), the guardian's gate is what stops the snapshot, and the
    # `$HOME` directory the deleted default would have named appears nowhere. Before #4531
    # this line said `$HOME/lloyd-data` and the snapshot ran on it.
    assert f"{refused} has no .lloyd-data-root" in r.stdout, (
        f"the refused root must be the one this checkout resolves ({refused}); the "
        f"script said: {r.stdout}")
    assert str(decoy_home / "lloyd-data") not in r.stdout + r.stderr, (
        "the script named $HOME/lloyd-data, which is the guess #4531 is about")
    assert not calls.exists(), f"a snapshot ran after refusing: {calls.read_text()}"

    # A genuine resolver refusal, met by the caller. `$HOME` here is deliberately a
    # MARKED, populated root: a script that answered the CLI's exit 2 by falling back to
    # `${LLOYD_DATA:-$HOME/lloyd-data}` would pass the guardian's gate (the marker is
    # there, and this state dir has a healthy measurement of it from the control below)
    # and call `btrfs` on it. So this arm fails on that implementation, which is the one
    # the deleted default was.
    fallback_home = tmp_path / "healthy-home"
    marked = _data_root(fallback_home / "lloyd-data", sessions=4)
    unmarked_prod = tmp_path / "unmarked-prod-root"
    refusing = _clone_checkout(tmp_path, "snapshot-data.sh", "refusing",
                               resolver="refusing", refusing_prod=unmarked_prod)

    # Control first, in the identical environment: same clone dir layout, same stubbed
    # `btrfs`, same guardian state dir, same `$HOME` — the only difference is that the
    # resolver answers, naming that marked root. It snapshots. Without this the arm
    # below could be passing because nothing in this fixture ever reaches `btrfs`.
    calls.unlink(missing_ok=True)
    r = _run_backup_script("snapshot-data.sh", {**stub_env,
                                                "LLOYD_DATA": str(marked),
                                                "HOME": str(fallback_home),
                                                "LLOYD_GUARDIAN_STATE": str(gstate),
                                                "LLOYD_DATA_SNAPSHOTS": str(snap_dir)},
                           tree=clone)
    assert r.returncode == 0 and calls.is_file(), (
        f"positive control broken: with the root marked, this fixture did not snapshot "
        f"({r.stdout}{r.stderr})")
    assert f"subvolume snapshot -r {marked} " in calls.read_text(encoding="utf-8")

    calls.unlink()
    r = _run_backup_script("snapshot-data.sh", {**stub_env,
                                                "HOME": str(fallback_home),
                                                "LLOYD_GUARDIAN_STATE": str(gstate),
                                                "LLOYD_DATA_SNAPSHOTS": str(snap_dir)},
                           drop=("LLOYD_DATA",), tree=refusing)
    assert r.returncode == 0 and "REFUSING" in r.stdout, r.stdout
    assert "has no .lloyd-data-root" in r.stdout, (
        f"the refusal must carry the resolver's own reason; the script said: {r.stdout}")
    assert str(marked) not in r.stdout + r.stderr, (
        "the script fell back to $HOME/lloyd-data after the resolver refused — the "
        f"marked root {marked} appears in its output")
    assert not calls.exists(), (
        f"a snapshot ran after a resolver refusal: {calls.read_text()}")

    # And a broken installation, which is a different real state and a different thing
    # to survive: there is no `app/data_root.py` to ask, so what the script meets is
    # python's file-not-found, not a refusal carrying a reason. It must still refuse.
    broken = _clone_checkout(tmp_path, "snapshot-data.sh", "no-resolver",
                             with_guardian=False, resolver="missing")
    calls.unlink(missing_ok=True)
    r = _run_backup_script("snapshot-data.sh", {**stub_env,
                                                "HOME": str(fallback_home),
                                                "LLOYD_GUARDIAN_STATE": str(gstate),
                                                "LLOYD_DATA_SNAPSHOTS": str(snap_dir)},
                           drop=("LLOYD_DATA",), tree=broken)
    assert r.returncode == 0 and "REFUSING" in r.stdout, r.stdout
    assert not calls.exists(), f"a snapshot ran with no resolved root: {calls.read_text()}"


def test_restore_data_guards_the_resolved_root_and_still_restores_beside_it(tmp_path):
    """Clause 5. The guard is the one place a guessed `LIVE` was never cosmetic: it is
    what decides that a restore cannot land inside the live root, and the deleted
    `:-$HOME/lloyd-data` default aimed it at whatever directory the script happened to
    name. Six arms, and each guard arm is the differential of the other:

    * a DEST inside the resolved root is refused, and nothing is written there;
    * a side directory succeeds, so the guard is not simply blocking everything;
    * a DEST under a decoy `$HOME/lloyd-data` is NO LONGER refused — the guard aims at
      the resolver's answer now, and this checkout's answer is its own `.lloyd-data`;
    * the mirror of that, with `$HOME` left exactly as the run found it: a DEST inside
      the checkout's OWN resolved `.lloyd-data` IS refused. The shape the deleted guess
      did protect — `$HOME/lloyd-data` being the live root — is the production checkout,
      and a round cannot run its script from `~/lloyd`: that tree is the running system,
      and its copy of this script predates the change. What can be pinned here is the
      property that made that shape correct, which is that the comparison no longer
      reads `$HOME` at all — so these two arms together pin it from both sides, and the
      fourth one pins it with `$HOME` pointing somewhere the resolver will not go.
    * a genuine resolver refusal (exit 2, no path on stdout, the reason on stderr): no
      live root, so no guard, so no restore;
    * no `app/data_root.py` at all: the broken installation stops for the same reason.
    """
    stamp = "20260922T000000Z"
    snaps = tmp_path / "snaps"
    (snaps / stamp).mkdir(parents=True)   # a read-only snapshot of an empty subvolume
    root = _data_root(tmp_path / "live" / "lloyd-data", sessions=4)
    snap_env = {"LLOYD_DATA_SNAPSHOTS": str(snaps)}

    r = _run_backup_script("restore-data.sh", {**snap_env, "LLOYD_DATA": str(root)},
                           stamp, str(root / "sub"))
    assert r.returncode == 1 and "refusing to restore into the live data root" in r.stderr
    assert not (root / "sub").exists(), "the refused restore wrote into the live root"

    dest = tmp_path / "restore-dest"
    r = _run_backup_script("restore-data.sh", {**snap_env, "LLOYD_DATA": str(root)},
                           stamp, str(dest))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"restored {snaps / stamp} -> {dest}" in r.stdout, r.stdout
    assert dest.is_dir(), r.stdout

    decoy_home = tmp_path / "round-home"
    (decoy_home / "lloyd-data").mkdir(parents=True)
    # `LLOYD_DATA` has to GO, not be shadowed: with it inherited from the suite, the
    # deleted `${LLOYD_DATA:-…}` default and the resolver agree on the root, so this arm
    # would pass under the code it exists to catch. With the name unset the old line read
    # `LIVE=$HOME/lloyd-data` and would have refused this very DEST.
    r = _run_backup_script("restore-data.sh", {**snap_env, "HOME": str(decoy_home)},
                           stamp, str(decoy_home / "lloyd-data" / "sub"),
                           drop=("LLOYD_DATA",))
    assert "refusing to restore into the live data root" not in r.stderr, (
        "the guard refused a DEST inside $HOME/lloyd-data, which is the comparison "
        "#4531 removed: with nothing exported this checkout's live root is its own "
        ".lloyd-data, and a decoy home's directory is not it")
    assert (decoy_home / "lloyd-data" / "sub").is_dir(), (
        "the restore was allowed but wrote nothing: the point of the arm is that a "
        "directory merely named $HOME/lloyd-data is now an ordinary side directory")

    # The mirror arm, and the one that keeps the relaxation above honest. Same missing
    # `LLOYD_DATA`, `$HOME` untouched — whatever the run's home is, it is not what the
    # guard reads any more — and a DEST inside the checkout's OWN resolved root. The old
    # `LIVE=$HOME/lloyd-data` aimed the guard away from here, so the old script restored
    # straight into a checkout's `.lloyd-data`.
    own = _clone_checkout(tmp_path, "restore-data.sh", "own-root")
    r = _run_backup_script("restore-data.sh", snap_env, stamp,
                           str(own / ".lloyd-data" / "sub"), drop=("LLOYD_DATA",),
                           tree=own)
    assert r.returncode == 1, (
        f"a DEST inside this checkout's resolved .lloyd-data was not refused: "
        f"{r.stdout}{r.stderr}")
    assert "refusing to restore into the live data root" in r.stderr, r.stderr
    assert not (own / ".lloyd-data" / "sub").exists(), (
        "the restore wrote into the checkout's own data root, which is what the guard "
        "is for")

    # A genuine resolver refusal met by the shell: `cli_main` exits 2 with the reason on
    # stderr and NO path on stdout, and the script's own contract is that no live root
    # means no guard and therefore no restore. Under the deleted default this arm copied
    # happily, because `$HOME/lloyd-data` was always available as a name.
    unmarked_prod = tmp_path / "unmarked-prod-root"
    refusing = _clone_checkout(tmp_path, "restore-data.sh", "refusing",
                               resolver="refusing", refusing_prod=unmarked_prod)
    r = _run_backup_script("restore-data.sh", snap_env, stamp,
                           str(tmp_path / "dest-refused"), drop=("LLOYD_DATA",),
                           tree=refusing)
    assert r.returncode == 1, (
        f"a restore ran despite the resolver refusing: {r.stdout}{r.stderr}")
    assert "refusing" in r.stderr, r.stderr
    assert "has no .lloyd-data-root" in r.stderr, (
        f"the refusal must carry the resolver's reason, not just a non-zero exit; said "
        f"{r.stderr}")
    assert not (tmp_path / "dest-refused").exists(), r.stdout

    # A broken installation — no `app/data_root.py` to ask, so the script meets python's
    # file-not-found rather than a refusal — stops for the same reason.
    broken = _clone_checkout(tmp_path, "restore-data.sh", "no-resolver",
                             with_guardian=False, resolver="missing")
    r = _run_backup_script("restore-data.sh", {**snap_env, "HOME": str(decoy_home)},
                           stamp, str(tmp_path / "dest-broken"), tree=broken)
    assert r.returncode == 1 and "refusing" in r.stderr, r.stderr
    assert not (tmp_path / "dest-broken").exists(), r.stdout


#: The file #4532's grant admits, and the one #4531's clause 1 still has to convert.
#: Named here rather than read off ``ITEM_4531_BLOCKED_READER`` so that moving that
#: constant into ``ITEM_4531_READERS`` — which the round that converts the worker owes
#: — cannot break this node, whose claim outlives that move.
GRANTED_IDLE_WORKER = "agent-services/services/idle-worker/idle-worker.py"


def _git(*args: str) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"`git {' '.join(args)}` exited {r.returncode}: {r.stderr[:200]}"
    return r.stdout


def test_the_grant_that_admits_the_worker_leaves_the_worker_byte_identical():
    """#4532 clause 4: the grant is an admission and nothing else — the file it names is
    absent from the diff, and its `100755` survives.

    Two separate regressions, both real here. The first is scope: `spec.classify` says the
    path is writable once `ALLOWED_GLOBS` names it, so from the round that lands the grant
    onward a round CAN rewrite the file — and #4531 clause 1's conversion is deliberately
    NOT that round, because rung 0 grades with the spec the detached gate imports from the
    live tree and a widening never binds for its own round. The second is the mode: the
    daemon's file is `100755`, and a whole-file write strips the executable bit. That is
    not hypothetical — `8b2e6794`, the first attempt at the conversion, opened with
    `old mode 100755 / new mode 100644`, and `git diff --summary` is the only thing in the
    repo that shows it. A lost `+x` on a script a timer runs directly reads as a `203/EXEC`
    failure the gate's canary would never see, so the mode is asserted off the index, where
    it is a fact about the commit rather than about this checkout.
    """
    mode = _git("ls-tree", "HEAD", "--", GRANTED_IDLE_WORKER).split()
    assert mode and mode[0] == "100755", (
        f"{GRANTED_IDLE_WORKER} is {mode[0] if mode else 'absent'} in the index, not 100755; "
        "the worker is launched by path, so a stripped bit is an EXEC failure and no test of "
        "the daemon's logic would notice")

    sys.path.insert(0, str(ROOT / "tests"))
    from skip_inventory import changed_paths, round_base  # noqa: E402

    diff = set(changed_paths(ROOT))
    # The guard comes before any "is the reader alive" assertion, and is itself that check:
    # a reader that resolved nothing cannot name `spec.py`, so it takes the early return,
    # and a reader that does name it has just proved it resolves a non-empty diff. The
    # order matters because on a clean checkout of `main` the round base IS HEAD and the
    # diff is legitimately empty — an `assert diff` above this line reads as a false red
    # on any tree whose round is not an admission round (review finding on the first
    # attempt at this node).
    if "scripts/automod/spec.py" not in diff:
        return          # not an admission round: the grant landed long ago
    assert GRANTED_IDLE_WORKER not in diff, (
        f"the round that landed the grant also rewrote {GRANTED_IDLE_WORKER}. The grant is "
        "the whole of #4532 and the conversion is #4531 clause 1's next round: a diff may "
        "not grant itself the write it then uses")
    summary = _git("diff", f"{round_base(ROOT)}..HEAD", "--summary", "--", GRANTED_IDLE_WORKER)
    assert "mode change" not in summary, (
        f"the admission moved the file's mode anyway ({summary.strip()!r}) — the same bit "
        "8b2e6794 lost, by a different route")
