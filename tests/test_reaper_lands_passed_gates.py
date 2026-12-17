"""A round whose gate passed and whose turn is over is landed, not closed.

#278's rescue, made deterministic. That round died at its iteration cap with
the change written; two minutes later the Inner Voice observer sent "if the
gate passed, land it" into the session, and the second turn landed it. Cut 1
of senses-not-supervision (2026-09-12) switched the observer off for unattended
turns and gave its stall, budget and context nudges deterministic replacements
— but not that one. From then on a round that was gated and green when its
turn ended was aborted, and its item re-offered for a whole new round.

2026-09-18, by the ledger:

  round    item   gate started   turn ended   gate PASSED   reaper
  070314   #1129  minute 37      00:57:22     00:58:05      aborted 01:02
  083651   #1121  minute 45      02:20:53     02:25:57      aborted 02:41
  121744   #1236  minute 42      06:15:03     06:22:15      aborted 06:34
  122306   #1234  minute 40      06:14:31     06:13:44      aborted 06:14  (saw the pass, 146 s left)

All four landed on their next round — 250 of that day's 994 implement minutes
went to redoing changes that had already passed every rung.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, round as R, state as S, worktree as W
from workers.sources import _common as C
from workers.sources import autocode as I

HEAD = "08a059b3c2d1e4f5a6b7c8d9e0f1a2b3c4d5e6f7"
RID = "SM_20260918_122306"

#: A second open round, for the clause that says a hold binds ONE round and not
#: the pass it runs in (`test_the_hold_binds_the_rescue_and_nobody_else`).
RID2 = "SM_20260918_121744"

#: The close under test, captured before `env` swaps in a stub. The reaper runs
#: in the backend and `round.abort` in whichever process calls it, so the
#: reaper-side clause can only be pinned against the real thing.
_REAL_ABORT = R.abort


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """The reaper's world: one open round with a worktree, nothing running in
    its session, no observer, the loop enabled."""
    import app.sessions_io as sio
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: True)
    monkeypatch.setattr(C, "source_inner_voice", lambda source, default=True: False)
    monkeypatch.setattr(sio, "active_sessions_snapshot", lambda: [])
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    world = {"head": HEAD, "aborted": [], "spawned": []}
    monkeypatch.setattr(W, "head", lambda path: world["head"])
    monkeypatch.setattr(R, "abort", lambda rid, reason="": world["aborted"].append(rid)
                        or {"aborted": rid})

    def spawn(argv, log, cwd=None):
        world["spawned"].append([str(a) for a in argv])
        return 424242
    monkeypatch.setattr(S, "spawn_detached", spawn)
# #3926: liveness moved from bare pid existence to
    # `marker_pid_is_live`, so the fake-alive seam is that helper —
    # these pids are not automod processes, and patching only
    # `pid_alive` would leave the identity leg to run for real.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: int(pid or 0) == 424242)
    _write_item(1234)
    return world


def _write_item(item_id: int) -> None:
    """One backlog item on the board. Extracted from `env` because a clause
    about which round a hold binds needs two of them in the same pass."""
    fm = {"status": "in_progress", "priority": "medium", "board": "lloyd", "tags": [],
          "created": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()}
    (B.BACKLOG_DIR / f"{item_id}-a-thing.md").write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
        encoding="utf-8")


def _gate(ok=True, head=HEAD, rid=RID):
    (S.ROUNDS_DIR / rid).mkdir(parents=True, exist_ok=True)
    (S.ROUNDS_DIR / rid / "gate.json").write_text(json.dumps(
        {"round_id": rid, "ok": ok, "head": head, "base": "9fab95d", "rungs": [
            {"name": "review", "ok": ok, "detail": "review: 4 met of 4 clause(s); fine"}]}),
        encoding="utf-8")


def _finished(outcome=None, stop_reason="stop", rid=RID, item_id=1234):
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": rid, "session_id": f"s-{item_id}", "stop_reason": stop_reason,
                    "outcome": outcome}, path=S.LEDGER_PATH)


def _events(kind):
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == kind]


DEFERRED = {"landed": False, "acceptance": "deferred", "deferred_to": [1234], "summary": "",
            "spawned": [], "clause_outcomes": []}


# ── it lands ────────────────────────────────────────────────────────────────

def test_a_passed_gate_at_the_rounds_own_commit_is_landed(env):
    """#1234's first round, to the second: the pass at 06:13:44, the turn's
    end at 06:14:31 with `acceptance: deferred`, the abort in the same second."""
    _gate()
    _finished(DEFERRED)
    out = I.reap_abandoned_rounds()
    assert env["aborted"] == [], "a change that had passed every rung was thrown away"
    assert env["spawned"] and env["spawned"][0][-3:] == ["scripts.automod.round", "land", RID][-3:]
    assert env["spawned"][0][-2:] == ["land", RID]
    assert [(r["round_id"], r["verb"]) for r in out] == [(RID, "landing")]
    marker = S.land_in_progress(RID)
    assert marker["by"] == "reaper" and marker["pid"] == 424242
    row = _events("land_rescued")[0]
    assert row["item_id"] == 1234 and row["head"] == HEAD and "gate passed at 08a059b3" in row["reason"]
    assert not _events("round_abandoned") and not _events("round_aborted")
    fm = B._split_frontmatter(next(B.BACKLOG_DIR.glob("1234-*.md")).read_text())[0]
    assert "the loop started one" in fm["activity_log"][-1]
    assert fm["status"] == "in_progress", "not handed back to the pool under its own landing"


def test_a_turn_that_died_with_no_finalizer_is_landed_too(env):
    """`max_turns` and the wall clock leave no outcome at all. The item then
    closes on the review rung's grading (`backlog.code_review_outcome`)."""
    _gate()
    _finished(None, stop_reason="max_turns")
    I.reap_abandoned_rounds()
    assert env["spawned"] and env["aborted"] == []


def test_the_second_pass_leaves_the_running_landing_alone(env):
    _gate()
    _finished(DEFERRED)
    I.reap_abandoned_rounds()
    assert I.reap_abandoned_rounds() == []
    assert len(env["spawned"]) == 1 and env["aborted"] == []


# ── it does not ─────────────────────────────────────────────────────────────

def _expect_the_old_behaviour(env):
    before = len(_events("land_rescued"))
    out = I.reap_abandoned_rounds()
    assert env["spawned"] == [] and env["aborted"] == [RID]
    assert [(r["round_id"], r.get("verb")) for r in out] == [(RID, None)]
    assert len(_events("land_rescued")) == before, "a second rescue was recorded"


def test_a_commit_made_after_the_gate_was_never_judged(env):
    _gate()
    env["head"] = "f" * 40
    _finished(DEFERRED)
    _expect_the_old_behaviour(env)


def test_a_gate_that_failed_closes_as_it_always_has(env):
    _gate(ok=False)
    _finished(DEFERRED)
    _expect_the_old_behaviour(env)


def test_a_round_that_was_never_gated_closes_as_it_always_has(env):
    # This fixture has no run spec, so `_gate_if_ungated` has no base to judge
    # a change against; with one, a never-gated change is gated instead
    # (tests/test_reaper_gates_ungated.py).
    _finished(DEFERRED)
    _expect_the_old_behaviour(env)


@pytest.mark.parametrize("verdict", ["rejected", "unnecessary"])
def test_a_turn_that_ended_on_an_item_verdict_decided_not_to_land(env, verdict):
    """Built it, gated it, measured no gain: the author's call, and a passed
    gate does not overrule it."""
    _gate()
    _finished({**DEFERRED, "acceptance": verdict, "summary": "p50 412 -> 409 ms; noise"})
    _expect_the_old_behaviour(env)


@pytest.mark.parametrize("prior", ["land_failed", "land_rescued"])
def test_one_rescue_per_round(env, prior):
    """A landing that failed is a ledger verdict the re-offer already reads;
    retrying it from here would loop on whatever refused it."""
    _gate()
    _finished(DEFERRED)
    S.append_event({"event": prior, "round_id": RID}, path=S.LEDGER_PATH)
    _expect_the_old_behaviour(env)


@pytest.mark.parametrize("blocked", ["is_halted", "is_broken", "disabled", "switch"])
def test_nothing_is_started_that_round_land_would_refuse(env, monkeypatch, blocked):
    _gate()
    _finished(DEFERRED)
    if blocked == "disabled":
        monkeypatch.setattr(S, "is_enabled", lambda repo=None: False)
    elif blocked == "switch":
        monkeypatch.setattr(I, "_source_cfg", lambda name: {"land_passed_gates": False})
    else:
        monkeypatch.setattr(S, blocked, lambda: True)
    _expect_the_old_behaviour(env)


def test_a_landing_that_cannot_start_falls_back_to_the_close(env, monkeypatch):
    _gate()
    _finished(DEFERRED)
    monkeypatch.setattr(R, "land_detached", lambda rid, by: {"error": "no worktree"})
    _expect_the_old_behaviour(env)


def test_a_gate_still_running_is_left_for_the_next_pass_and_then_landed(env):
    """The other three rounds: the turn ended first. The reaper must not touch
    a round mid-gate, and must come back for it."""
    _finished(DEFERRED)
    S.write_gate_marker(RID, pid=424242, head=HEAD, by="automod_gate")
    assert I.reap_abandoned_rounds() == [] and env["aborted"] == [] and env["spawned"] == []
    S.clear_gate_marker(RID)
    _gate()
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["landing"]


# ── and one bounded input can say "not yet" ─────────────────────────────────
#
# #5260. The rescue read nothing that could carry a dated landing constraint.
# #5258's round carried one in prose — land only after the next nightly
# suffix-review packet exists — was rescued at 2026-12-16T23:42 and landed at
# 00:46, about 3 h before the ~04:06 packet it waited behind, and that landing
# erased the pair's retraction line before it was ever published. A per-round
# hold with an expiry is the input. The expiry is load-bearing rather than a
# nicety: a round left open holds every other implement poll back
# (`_loop_is_free`, depth 1), so a hold with no end is a loop stall.

HOLD_REASON = "land only after the next nightly suffix-review packet exists"


def test_a_landing_hold_leaves_the_passed_round_open_for_the_next_pass(env):
    """Clause 1. Parked, not closed: the pass reports no action, spawns no
    landing, writes no `round_abandoned`, and the round's worktree is still on
    disk — the shape already pinned for a live gate by
    `test_a_gate_still_running_is_left_for_the_next_pass_and_then_landed`.
    Returning the round unanswered is NOT enough on its own: control would fall
    through the re-gate and ungated-work branches into `_reap_round`, which
    aborts the round and re-offers its item for a whole new round — destroying
    the passed gate the hold exists to protect."""
    _gate()
    _finished(DEFERRED)
    S.set_landing_hold(RID, 3600.0, HOLD_REASON, by="test")
    assert I.reap_abandoned_rounds() == []
    assert env["spawned"] == [], "the rescue started a landing under a landing hold"
    assert env["aborted"] == [], "the held round was aborted instead of parked"
    assert W.worktree_path(RID).is_dir(), "the hold ended with the round's worktree removed"
    assert not _events("round_abandoned") and not _events("round_aborted")
    assert not _events("land_rescued")


def test_the_first_pass_that_declines_for_a_hold_says_so_once(env):
    """Clause 4. One `land_hold_declined` row per hold, naming the round, the
    reason and the expiry — a gated round the loop declined to land must never
    be silently stuck. The reaper runs on the poll cadence, so three passes
    over a standing hold is the normal case and three rows would be noise."""
    _gate()
    _finished(DEFERRED)
    hold = S.set_landing_hold(RID, 3600.0, HOLD_REASON, by="test")
    I.reap_abandoned_rounds()
    rows = _events("land_hold_declined")
    assert len(rows) == 1, f"expected exactly one decline row, got {rows}"
    row = rows[0]
    assert row["round_id"] == RID and row["item_id"] == 1234
    assert row["hold_reason"] == HOLD_REASON
    assert row["hold_expires_at"] == pytest.approx(hold["expires_at"])
    assert row["hold_expires_iso"] == hold["expires_iso"]
    I.reap_abandoned_rounds()
    I.reap_abandoned_rounds()
    assert len(_events("land_hold_declined")) == 1, "one standing hold was announced three times"
    assert env["spawned"] == [] and env["aborted"] == []


@pytest.mark.parametrize("way", ["expired", "cleared"])
def test_the_same_round_is_rescued_once_the_hold_is_gone(env, way):
    """Clause 2. Clearing it or running out both hand the round back to the
    ordinary rescue: the same round id, the same passed gate report, and exactly
    one `land_rescued` row — the hold delays the landing, it does not replace
    it. The expiry leg passes `now` one second past the expiry rather than
    editing the marker: a hold's liveness is its own `expires_at` and nothing
    else, because unlike `gate.running` and `land.running` there is no process
    behind it for `marker_pid_is_live` to look for."""
    _gate()
    _finished(DEFERRED)
    hold = S.set_landing_hold(RID, 3600.0, HOLD_REASON, by="test")
    assert I.reap_abandoned_rounds() == [] and env["spawned"] == []
    if way == "cleared":
        assert S.clear_landing_hold(RID, by="test")
        out = I.reap_abandoned_rounds()
    else:
        out = I.reap_abandoned_rounds(now=hold["expires_at"] + 1.0)
    assert [(r["round_id"], r["verb"]) for r in out] == [(RID, "landing")]
    assert len(env["spawned"]) == 1 and env["aborted"] == []
    assert len(_events("land_rescued")) == 1, "the delayed rescue did not happen exactly once"
    assert len(_events("land_hold_declined")) == 1


def test_the_hold_binds_the_rescue_and_nobody_else(env):
    """Clause 3. Two rounds whose turns ended on one pass, a hold on one of
    them: the unheld round is still rescued in the same pass, and a landing
    started directly for the held round still starts — `round land` and
    `automod_land` both go through `land_detached`, and neither consults a
    hold. The hold is a leash on the rescue, not a freeze on the round."""
    _gate()
    _finished(DEFERRED)
    _write_item(1235)
    _gate(rid=RID2)
    _finished(rid=RID2, item_id=1235)
    S.set_landing_hold(RID, 3600.0, HOLD_REASON, by="test")
    out = I.reap_abandoned_rounds()
    assert [(r["round_id"], r["verb"]) for r in out] == [(RID2, "landing")]
    assert [argv[-2:] for argv in env["spawned"]] == [["land", RID2]]
    assert env["aborted"] == []
    started = R.land_detached(RID, by="cli")
    assert not started.get("error"), f"a direct landing was refused by the hold: {started}"
    assert env["spawned"][-1][-2:] == ["land", RID], "the hold reached past the rescue into `round land`"


@pytest.mark.parametrize("blocked", ["is_halted", "is_broken", "disabled", "switch"])
def test_a_hold_adds_no_veto_over_a_refusal_that_was_already_there(env, monkeypatch, blocked):
    """Clause 5. The hold is one more input to the rescue, read last: with
    promotions halted, the guardian BROKEN, automod disabled, or
    `land_passed_gates` off, a round under a hold closes exactly as it did
    before this input existed and nothing is spawned. `round land` would refuse
    those, and a hold is not a reason to spawn a process that would die."""
    _gate()
    _finished(DEFERRED)
    S.set_landing_hold(RID, 3600.0, HOLD_REASON, by="test")
    if blocked == "disabled":
        monkeypatch.setattr(S, "is_enabled", lambda repo=None: False)
    elif blocked == "switch":
        monkeypatch.setattr(I, "_source_cfg", lambda name: {"land_passed_gates": False})
    else:
        monkeypatch.setattr(S, blocked, lambda: True)
    _expect_the_old_behaviour(env)
    assert not _events("land_hold_declined"), (
        "the hold was named as the reason for a close that the refusal caused")


def test_a_hold_set_through_the_cli_is_the_one_the_reaper_reads(env):
    """The seam: `round hold` runs in a shell and the rescue runs in the
    backend, and the only thing between them is the marker file. This drives
    the real argument surface and then a real reaper pass, so what is under
    test is the file the two processes agree on, not a mock of it."""
    _gate()
    _finished(DEFERRED)
    assert R.main(["hold", RID, "--for", "3600", "--reason", HOLD_REASON, "--by", "round"]) == 0
    assert S.landing_hold(RID)["reason"] == HOLD_REASON
    assert I.reap_abandoned_rounds() == [] and env["spawned"] == []
    assert _events("land_hold_declined")[0]["hold_reason"] == HOLD_REASON
    assert R.main(["unhold", RID, "--by", "round"]) == 0
    assert S.landing_hold(RID) is None
    assert [r["verb"] for r in I.reap_abandoned_rounds()] == ["landing"]


# ── and it comes back within a retry, not an interval ───────────────────────

def test_a_held_loop_runs_the_reaper_at_the_retry_cadence(env, monkeypatch):
    """The reaper ran at turn end and then with housekeeping, up to 900 s
    later — and an open round with a passed gate is what holds the other
    slots (`_rounds_about_to_land`). #1236's gate passed at 06:22:15 and its
    round was closed at 06:34:14."""
    from workers.sources import DECLINED
    _gate()
    _finished(DEFERRED)
    monkeypatch.setattr(I, "_boot_settled", {"done": True})
    monkeypatch.setattr(I, "_housekeeping_due", lambda queue, cfg: False)
    monkeypatch.setattr(I, "_loop_is_free",
                        lambda depth=None: (False, f"{RID} passed its gate and is about to land"))
    out = asyncio.run(I.enqueue_if_due(object(), {"interval_seconds": 900}))
    assert out is DECLINED or out == DECLINED
    assert env["spawned"], "the round sat until housekeeping's next tick"


# ── and it says what the live checkout still held ───────────────────────────

def _scratch_live(tmp_path) -> Path:
    """A checkout standing in for `~/lloyd`. The reaper's whole blind spot is
    that the tree it closes a round against is not its own and not the
    worktree's, so the test needs a real second repo, not a mock."""
    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, check=False)
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    git(live.parent, "init", "-q", "-b", "main", str(live))
    git(live, "config", "user.email", "t@e.com")
    git(live, "config", "user.name", "t")
    (live / "app" / "m.py").write_text("V = 1\n", encoding="utf-8")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "base")
    return live


def _abandon_note() -> str:
    """The close's own activity line. Not the last one: `_reap_round` notes the
    abandonment and then moves the item, and `set_status` appends its own line
    after it."""
    log = B._split_frontmatter(
        next(B.BACKLOG_DIR.glob("1234-*.md")).read_text(encoding="utf-8"))[0]["activity_log"]
    hits = [line for line in log if "abandoned:" in line]
    assert hits, f"the close left no note; the log is {log}"
    return hits[-1]


def test_the_reapers_close_preserves_and_names_the_live_edits_it_leaves(env, tmp_path, monkeypatch):
    """The reaper tells the item "Its work is on branch `automod/<rid>` in
    ~/lloyd" — and an orphan edit in the live checkout is NOT on that branch,
    so the one sentence meant to preserve a dead round's work points a reader
    at the artifact that cannot contain it. Of 80 `round_abandoned` rows, zero
    named a dirty path.

    With the real `round.abort` behind it, the close now copies the work into
    the round's state dir, puts the paths on its own row, and says them to the
    item beside the branch — so a reader finds the file without running
    `git status` on a tree that has moved on.
    """
    live = _scratch_live(tmp_path)
    monkeypatch.setattr(R, "LIVE_ROOT", live)
    monkeypatch.setattr(W, "LIVE_ROOT", live)
    monkeypatch.setattr(W, "WORK_ROOT", tmp_path / "work")
    monkeypatch.setattr(R, "abort", _REAL_ABORT)
    (live / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")            # tracked edit
    (live / "app" / "orphan.py").write_text("ORPHAN = 1\n", encoding="utf-8")  # untracked source
    _finished(DEFERRED)

    out = I.reap_abandoned_rounds()
    assert [(r["round_id"], r.get("verb")) for r in out] == [(RID, None)]
    row = _events("round_abandoned")[0]
    assert row["live_dirty_paths"] == ["app/m.py", "app/orphan.py"]
    dest = S.ROUNDS_DIR / RID / "live-dirty"
    assert row["live_dirty_patch"] == str(dest / "dirty.patch")
    assert Path(row["live_dirty_patch"]).is_file(), "the row named a patch that is not on disk"
    assert "+V = 2" in Path(row["live_dirty_patch"]).read_text(encoding="utf-8")
    assert (dest / "app" / "orphan.py").read_text(encoding="utf-8") == "ORPHAN = 1\n"

    note = _abandon_note()
    assert "app/m.py" in note and "app/orphan.py" in note, "the note named neither path"
    assert f"branch `automod/{RID}`" in note, "the branch is still named too"
    assert row["live_dirty_patch"] in note, "the note did not say where the bytes went"


def test_a_clean_live_tree_leaves_the_reapers_note_as_it_was(env, tmp_path, monkeypatch):
    """The old sentence, unchanged, when there is nothing extra to say — this
    must not become a note that claims preserved work on every close."""
    live = _scratch_live(tmp_path)
    monkeypatch.setattr(R, "LIVE_ROOT", live)
    monkeypatch.setattr(W, "LIVE_ROOT", live)
    monkeypatch.setattr(W, "WORK_ROOT", tmp_path / "work")
    monkeypatch.setattr(R, "abort", _REAL_ABORT)
    _finished(DEFERRED)
    I.reap_abandoned_rounds()
    row = _events("round_abandoned")[0]
    assert row["live_dirty_paths"] == [] and "live_dirty_patch" not in row
    note = _abandon_note()
    assert "uncommitted edits" not in note
    assert f"branch `automod/{RID}`" in note
    assert not (S.ROUNDS_DIR / RID / "live-dirty").exists()


def test_a_failed_copy_is_reported_as_failed_and_never_as_a_path(env, monkeypatch):
    """The note names a destination only when one was written. When
    `preserve_live_dirt` could not write — a read-only state dir, a failed
    `git diff` — the honest sentence is that the work was NOT copied, with the
    reason; naming a placeholder destination instead sends the reader hunting
    for a file that never existed, which is the failure this feature exists to
    end, restated.

    The stub hands `live_dirty_patch` and `live_dirty_dir` over as empty
    strings rather than leaving them out. `preserve_live_dirt` omits a key it
    could not fill rather than blanking it, so the empty form is not today's
    shape — `abort` spreads `**preserved` straight into this dict, and the
    decoy is what pins the filter that decides what rides on. Left out, the two
    row assertions below would only catch a reaper that invents keys; offered
    empty, they catch one that copies keys unconditionally and then puts an
    empty destination in the row and in the note."""
    monkeypatch.setattr(R, "abort", lambda rid, reason="": {
        "aborted": rid, "live_dirty_paths": ["app/lost.py"], "live_dirty_patch": "",
        "live_dirty_dir": "", "live_dirty_error": "Read-only file system: '/state'"})
    _finished(DEFERRED)
    I.reap_abandoned_rounds()
    row = _events("round_abandoned")[0]
    assert row["live_dirty_paths"] == ["app/lost.py"]
    assert "live_dirty_patch" not in row and "live_dirty_dir" not in row, (
        "an empty string is not a path; the row must not carry one as a destination")
    assert row["live_dirty_error"] == "Read-only file system: '/state'"
    note = _abandon_note()
    assert "`app/lost.py`" in note, "the path still has to be named even unsaved"
    assert "NOT copied" in note and "Read-only file system" in note
    assert "copied to" not in note, "the note named a destination that was never written"
    assert "None" not in note, "the note named a placeholder instead of a path"


def test_a_directory_that_holds_nothing_is_not_reported_as_where_the_work_went(
        env, monkeypatch):
    """`preserve_live_dirt` makes the `live-dirty/` directory before it runs
    `git diff`, so a close can hand over a real directory and no patch: the
    diff read failed. Pointing a person at that directory as where their edits
    "were copied" is the same overstatement as naming a blank, and harder to
    disprove — the path resolves, and it is empty. The directory still rides on
    the row, because it is real and a later reader may well find files in it;
    what is withheld is the note's claim that the work went there."""
    monkeypatch.setattr(R, "abort", lambda rid, reason="": {
        "aborted": rid, "live_dirty_paths": ["app/m.py"],
        "live_dirty_dir": "/state/rounds/x/live-dirty",
        "live_dirty_error": "git diff HEAD rc=128"})
    _finished(DEFERRED)
    I.reap_abandoned_rounds()
    row = _events("round_abandoned")[0]
    assert row["live_dirty_dir"] == "/state/rounds/x/live-dirty"
    assert "live_dirty_patch" not in row
    note = _abandon_note()
    assert "`app/m.py`" in note
    assert "copied to" not in note, "an empty directory was named as a destination"
    assert "NOT copied" in note and "git diff HEAD rc=128" in note
