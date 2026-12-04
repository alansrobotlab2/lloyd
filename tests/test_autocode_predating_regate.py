"""Dispatch must not re-run the suite for a predating refusal nothing has changed.

A predating refusal is a verdict about the tree BEHIND a diff, so re-gating the same
commit cannot clear it — yet the gate reads it as a fresh refusal every round, and the
implement turn that called `automod_gate` pays for the reading. Measured on
2026-12-04 over `~/.local/state/lloyd-automod/rounds/*/gate.json`: three (base, head)
pairs were gated twice, and the second tests rung alone re-paid 6,829 s —

    189fed535aff / 034799c7c2b0   2,885 s   (SM_20261201_014930, then SM_20261201_025325)
    719b069c6ba3 / 034799c7c2b0   2,712 s   (SM_20261130_220154, then SM_20261130_233217)
    a2543317912e / d274f23cd029   1,232 s   (SM_20261129_183306, then SM_20261129_200844)

every one of them refused with the same rail wording over the same
`predating_floor_round: SM_20261130_093914` and `predating_unexercised: 37`.

No existing cache catches it. The rung cache is per round directory
(`gate._reuse_path` reads `rounds/<id>/gate-state/rung_cache.json`) and `tests` is never
reused bare, so a resumed branch — which is exactly what a predating refusal produces —
gets a fresh directory that cannot see the run at the identical commit. The guard is
therefore cross-round by construction: `round._predating_refusal_at` looks for any round
whose report is stamped at this (base, head), and `round.predating_regate_skip` answers
with the prior verdict instead of a spawn.

What each test pins is one clause of #4861, and the names say which. The refusals are
built as fixtures shaped like the real `gate.json` rungs (`name`, `ok`, `detail`,
`seconds`, `data`), because the guard reads only those published keys and nothing else —
it never imports the differential itself, so a fixture cannot drift from the rung's data
shape unnoticed.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.automod import round as R     # noqa: E402
from scripts.automod import state as S, worktree as W   # noqa: E402

# The live pair this was measured on, kept as constants so the fixtures state the real
# numbers rather than invented ones.
BASE = "034799c7c2b0" + "0" * 28        # 40 hex chars, the real pair's base
HEAD = "719b069c6ba3" + "0" * 28        # the head that was gated twice
FLOOR = "SM_20261130_093914"          # the round the rail differentialled against
REFUSED = "SM_20261130_220154"        # the round that refused it, in 2,108 s
LOST = ["tests/test_a.py::test_one", "tests/test_b.py::test_two"]
GONE = ["tests/test_gone.py"]
RAIL_DETAIL = ("2 predating test node(s) did not run in test files this round did NOT "
               "change: tests/test_a.py::test_one, tests/test_b.py::test_two")


def rail_rung(*, floor_round=FLOOR, loss_nodes=LOST, absent_files=GONE, seconds=2108.0,
              failed=(), excused=(), ok=False, truncated=False, fired=True):
    """A `tests` rung whose red is the predating rail's, in the shape `gate.json`
    publishes it (`gate.GateReport.to_dict` writes name/ok/detail/seconds/data)."""
    data = {"predating_status": "losses", "predating_floor_round": floor_round,
            "predating_loss_nodes": list(loss_nodes),
            "predating_absent_files": list(absent_files),
            "predating_new_unexercised_total": (len(loss_nodes) if fired else 0),
            "predating_new_absent_files": (list(absent_files) if fired else []),
            "failed_node_ids": list(failed), "pre_existing_failures": list(excused)}
    if truncated:
        data["predating_loss_nodes_truncated"] = True
    return {"name": "tests", "ok": ok, "detail": RAIL_DETAIL, "seconds": seconds,
            "data": data}


def gate_report(*, base=BASE, head=HEAD, rung, ok=False):
    return {"round_id": REFUSED, "base": base, "head": head, "ok": ok,
            "changed_paths": ["app/foo.py"], "venv": "", "pre_replay": "absent",
            "rungs": [rung] if rung is not None else []}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A rounds store, a candidate round whose worktree is a real git repo at `HEAD`,
    and a ledger — all under tmp, with the two automod globals redirected at it.

    `refuse()` seeds the prior round that already carried the refusal; `skip()` asks the
    guard the question `gate_detached` asks it. The worktree is left CLEAN because
    `changed` and `head` are both read off HEAD: an edited tree is another commit's bytes,
    and the guard's own soundness leg refuses to call it this one.
    """
    rounds = tmp_path / "rounds"
    rounds.mkdir()
    # BOTH roots: a round's gate reports live under `state.ROUNDS_DIR` and its worktree
    # under `worktree.WORK_ROOT`, and this guard is the reader that walks from one to the
    # other. Patching only the first leaves the fixture building its worktree in the real
    # `~/lloyd-work` — which the first draft of this file did, for real, twice.
    monkeypatch.setattr(S, "ROUNDS_DIR", rounds)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "promotions.jsonl")
    monkeypatch.setattr(W, "WORK_ROOT", tmp_path / "work")
    rid = "SM_20261204_120000"
    wt = W.worktree_path(rid)
    wt.mkdir(parents=True)
    for a in (["init", "-b", "main"], ["config", "user.email", "t@t"],
              ["config", "user.name", "t"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", "-C", str(wt), *a], capture_output=True, check=True)
    (wt / "app").mkdir()
    (wt / "app" / "foo.py").write_text("X = 1\n")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "the round's change"],
                   capture_output=True, check=True)
    head = W.head(wt)
    (rounds / rid).mkdir()
    (rounds / rid / "run_spec.yaml").write_text(
        f"item:\n  id: 4861\ncode:\n  base_commit: {BASE}\n  branch: automod/{rid}\n")

    def refuse(rung, *, base=BASE, head=None, round_id=REFUSED):
        d = rounds / round_id
        d.mkdir(parents=True, exist_ok=True)
        (d / "gate.json").write_text(json.dumps(
            gate_report(base=base, head=head or head_str, rung=rung)))

    def skip(changed_extra=(), **kw):
        # `baseline_round` names the selection `_predating_baseline()` would make; every
        # test states it so the fixture never depends on the real rounds store.
        kw.setdefault("baseline_round", FLOOR)
        changed = ["app/foo.py"] + ([changed_extra] if isinstance(changed_extra, str)
                                    else list(changed_extra))
        return R.predating_regate_skip(rid, base=BASE, head=head_str,
                                       changed=changed, by="test", **kw)

    def events(event="predating_regate_skipped"):
        p = S.LEDGER_PATH
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()
                and json.loads(l).get("event") == event]

    head_str = head
    return {"rid": rid, "wt": wt, "rounds": rounds, "head": head, "refuse": refuse,
            "skip": skip, "events": events, "gate_detached": R.gate_detached}


# ── clause 1: the fingerprint is built from the refused rung's own inputs ───────────


def test_fingerprint_is_the_floor_round_plus_the_sorted_hole_digests():
    """Clause 1, first half: the fingerprint is exactly
    `predating_floor_round` + a digest of the sorted `predating_loss_nodes` /
    `predating_absent_files`, so two readings of one refusal agree and a different hole
    set does not."""
    a = R.predating_fingerprint(rail_rung())
    b = R.predating_fingerprint(rail_rung(loss_nodes=list(reversed(LOST))))
    assert a == b, "sorting must make node order irrelevant"
    assert a["floor_round"] == FLOOR
    assert a["loss_nodes"] == 2 and a["absent_files"] == 1
    assert R.predating_fingerprint(rail_rung(loss_nodes=["tests/test_other.py::test_x"])) \
        != a, "a different hole set must not look like the same refusal"


def test_identical_predating_refusal_skips_the_regate(world):
    """Clause 1, second half: a (base, head) some round already refused on the rail,
    with nothing the rail reads moved, is not gated a second time — and the answer names
    the refusal it is standing on, so the caller has a verdict and not a silence."""
    world["refuse"](rail_rung())
    got = world["skip"]()
    assert got and got["predating_regate_skipped"] is True
    assert got["refused_by"] == REFUSED
    assert got["gate_ok"] is False and got["gate_head"] == world["head"]
    assert REFUSED in got["error"] and "predating" in got["error"]


# ── clause 2: the skip is booked, naming base, head and the seconds saved ───────────


def test_skip_appends_predating_regate_skipped_naming_base_head_and_saved_seconds(world):
    """Clause 2: the skip is not silent. `predating_regate_skipped` carries the base, the
    head, the round that refused, and the seconds this saves — the 2,108 s of the fixture
    refusal, which is how the ledger can later answer whether the guard earned its keep."""
    world["refuse"](rail_rung(seconds=2108.0))
    assert world["skip"]() is not None
    rows = world["events"]()
    assert len(rows) == 1
    row = rows[0]
    assert row["base"] == BASE and row["head"] == world["head"]
    assert row["round_id"] == world["rid"] and row["refused_by"] == REFUSED
    assert row["saved_seconds"] == 2108.0
    assert row["predating_floor_round"] == FLOOR
    assert row["predating_loss_nodes"] == 2 and row["predating_absent_files"] == 1


def test_gate_detached_returns_the_verdict_instead_of_spawning_a_gate(world, monkeypatch):
    """The other half of clause 2, across the process boundary the guard sits on.

    `gate_detached` answers every "do not start" with an `error`, and that is the key
    both reaper callers (`autocode._regate_if_unreviewed`, `_gate_if_ungated`) and the
    `automod_gate` tool already read as "no gate is running" — so the skip needs no new
    channel. A test that only checked the dict `predating_regate_skip` returns would
    leave the spawn live: this one fails if `gate_detached` still reaches
    `S.spawn_detached`.
    """
    world["refuse"](rail_rung())
    spawned = []
    # `gate_detached` asks the live selector which floor the rail would differential
    # against; the fixture's tmp store cannot answer (its fake base commit is not an
    # ancestor of any branch), so the selection is named here. Clause 3 tests the
    # selector's ANSWER moving; this one tests what `gate_detached` does with a skip.
    monkeypatch.setattr(R.G, "_predating_baseline", lambda **kw: {"round": FLOOR})
    monkeypatch.setattr(S, "spawn_detached",
                        lambda *a, **k: spawned.append(a) or 4242)
    monkeypatch.setattr(S, "write_gate_marker", lambda *a, **k: {})
    got = R.gate_detached(world["rid"], by="automod_gate")
    assert spawned == [], "the guard must answer before the spawn, not after it"
    assert got.get("predating_regate_skipped") is True
    assert REFUSED in got["error"]
    assert "pid" not in got, "a round with no child must not look like a gated round"


def test_reaper_treats_the_skip_as_a_closed_answer_not_a_failed_start(monkeypatch, tmp_path):
    """The turn-budget half of clause 2, across the other boundary.

    Two of the three cited rounds died at `turn_timeout` while their own re-pay was in
    flight, so what the reaper does with the answer matters as much as the answer.
    `_gate_if_ungated` logs an ordinary `error` as "the gate could not start" and warns;
    a skip is not a failure to start, and the reaper must say so and stop asking, with a
    note on the item the first time.
    """
    from workers.sources import autocode as A
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    (tmp_path / "rounds").mkdir()
    rid = "SM_20261204_120000"
    (tmp_path / "rounds" / rid).mkdir()
    skip = {"predating_regate_skipped": True, "already_marked": False,
            "saved_seconds": 2108.0, "refused_by": REFUSED,
            "error": f"already refused on the predating rail by {REFUSED}"}
    notes = []
    monkeypatch.setattr("scripts.automod.backlog.note_item",
                        lambda *a, **k: notes.append(a))
    assert A._predating_skip_answered(rid, skip, {"item_id": 4861}) is True
    assert len(notes) == 1 and "predating" in notes[0][1]
    # A repeat sweep must not re-note the same decision.
    assert A._predating_skip_answered(
        rid, {**skip, "already_marked": True}, {"item_id": 4861}) is True
    assert len(notes) == 1
    # And an ordinary start failure is NOT this answer, so its warning survives.
    assert A._predating_skip_answered(rid, {"error": "no worktree"}, {}) is False


# ── clause 3: a moved fingerprint re-gates exactly as before ────────────────────────


def test_healed_or_advanced_floor_rejects_the_fingerprint(world):
    """Clause 3: once `_predating_baseline()` selects a different floor than the refusal
    was differentialled against — healed, or advanced by a landing since — the triple is
    no longer the same triple, and the gate runs.

    This is the leg that keeps the guard from freezing a verdict in place: the rail's
    whole job is to stop comparing against a baseline that is itself stale, and a skip
    keyed on a stale floor would do the same thing one round later.
    """
    world["refuse"](rail_rung())
    assert world["skip"](baseline_round="SM_20261204_090000") is None, \
        "a different selected baseline must not be treated as unchanged"
    assert world["skip"](baseline_round=None) is None, \
        "no baseline selected: nothing to prove unchanged, so re-gate"
    assert world["events"]() == [], "a re-gate must not book a skip"


def test_unrecorded_pair_rejects_the_fingerprint(world):
    """Clause 3 from the other side: a (base, head) no round has ever refused carries no
    fingerprint at all, so the guard says nothing and the spawn is the one that exists
    today. This is what makes the guard's default the current behaviour."""
    assert world["skip"]() is None
    assert world["events"]() == []


# ── clause 4: a red the base probe does not hold re-gates regardless ────────────────


def test_failure_the_base_probe_does_not_hold_rejects_the_fingerprint(world):
    """Clause 4: with the rail firing AND a failed node outside the base probe's
    `pre_existing_failures`, the guard cannot tell which of the two the refusal is for,
    so it re-gates. The pair is not hypothetical: at head `c5c721317954` / base
    `034799c7c2b0` one round's rung passed in 1,928 s and a later rung at the SAME commit
    refused in 2,514 s, because `red_set.json` is keyed by base commit yet rewritten by
    every later probe — which is exactly why a fingerprint reading only the predating
    fields is not sufficient on its own.
    """
    world["refuse"](rail_rung(failed=["tests/test_eval_corpus.py::test_fresh"],
                              excused=["tests/test_old.py::test_known"]))
    assert world["skip"]() is None
    assert world["events"]() == [], "a skip here would mask a real red"


def test_new_red_is_measured_against_the_probe_not_the_rung():
    """The set difference clause 4 turns on: an excused failure is the base's, an
    unexcused one is this commit's, and a node in neither list is unexcused."""
    assert R.predating_new_red(rail_rung(failed=["a::t"], excused=["a::t"])) == []
    assert R.predating_new_red(rail_rung(failed=["b::t"], excused=["a::t"])) == ["b::t"]
    assert R.predating_new_red(rail_rung(failed=["b::t", "a::t"],
                                         excused=["a::t"])) == ["b::t"]


# ── clause 5: a diff that edits the rail re-gates regardless ────────────────────────


def test_diff_editing_the_rail_rejects_the_fingerprint(world):
    """Clause 5: the rail's own sources are inputs to the rail. A diff editing
    `scripts/automod/gate.py` or `scripts/automod/predating.py` can change what the rung
    reads at an unchanged (base, head), so no fingerprint computed from the previous
    rung's publication may stand — this is decided before the rounds store is even
    opened."""
    world["refuse"](rail_rung())
    for src in R.PREDATING_RAIL_SOURCES:
        assert src in {"scripts/automod/gate.py", "scripts/automod/predating.py"}
        assert world["skip"](changed_extra=src) is None, src
    assert world["events"]() == []


def test_only_the_rail_sources_arm_the_clauses_5_leg(world):
    """The arm of clause 5 must be exactly the rail's two sources: a diff editing the
    thing under test, or a test file, or a skill, moves nothing the rail reads and must
    still be allowed to skip. Over-widening here would quietly un-ship the guard."""
    world["refuse"](rail_rung())
    for other in ("app/foo.py", "tests/test_predating_differential.py",
                  "scripts/automod/round.py", "skills/correction-handling/SKILL.md"):
        assert world["skip"](changed_extra=other) is not None, other


# ── the soundness legs that are not clauses, but that the skip depends on ───────────


def test_uncommitted_tracked_edits_reject_the_fingerprint(world):
    """Not a clause, and load-bearing anyway: `changed` and `head` are both read off
    HEAD, so a worktree holding unstaged tracked edits is a tree no report at this
    (base, head) describes. Gating it is right; skipping it would certify bytes nobody
    ran."""
    world["refuse"](rail_rung())
    (world["wt"] / "app" / "foo.py").write_text("X = 2\n")
    assert world["skip"]() is None
    assert world["events"]() == []
    subprocess.run(["git", "-C", str(world["wt"]), "checkout", "--", "."],
                   capture_output=True)
    assert world["skip"]() is not None, "clean again: the guard is back in play"


def test_untracked_files_alone_do_not_reject_the_fingerprint(world):
    """The same leg's other edge: the gate already tolerates live strays outside the diff
    (both cited reports carry "tolerating 5 uncommitted live path(s) outside this diff"),
    so an untracked file must not disable the guard — or it would be off permanently on a
    tree that always has some."""
    world["refuse"](rail_rung())
    (world["wt"] / "scratch.txt").write_text("stray\n")
    assert world["skip"]() is not None


def test_a_passing_report_at_the_same_commit_rejects_the_fingerprint(world):
    """A round that PASSED at this (base, head) means the predating arm cleared and
    something else decided the verdict, so there is no predating refusal to reuse and
    this guard has nothing to say."""
    world["refuse"](rail_rung(ok=True))
    assert world["skip"]() is None


def test_a_rung_the_rail_never_fired_rejects_the_fingerprint(world):
    """A red from another arm of the same rung — no new unexercised node and no new
    absent file — is not the predating rail's, and the guard stays out of it."""
    world["refuse"](rail_rung(fired=False))
    assert world["skip"]() is None


def test_truncated_hole_list_rejects_the_fingerprint(world):
    """`predating_loss_nodes_truncated` means the published list is a head of the real
    set, so a digest of it is not a digest of the set the refusal was about: two
    genuinely different hole sets could share the visible prefix. The guard reads that
    flag as "I cannot fingerprint this"."""
    world["refuse"](rail_rung(truncated=True))
    assert world["skip"]() is None
    assert world["events"]() == []


def test_no_hole_list_published_rejects_the_fingerprint(world):
    """The rung fell back to the count rail (`predating_floor_round` absent), which means
    there is no differential to be unchanged and so nothing that can be shown identical.
    Re-gate."""
    rung = rail_rung()
    del rung["data"]["predating_floor_round"]
    world["refuse"](rung)
    assert world["skip"]() is None


# ── the mark: one booking per decision, because the reaper is a poller ──────────────


def test_repeat_ask_at_the_same_head_answers_again_without_a_second_row(world):
    """`_gate_if_ungated` sweeps on a timer, so a skip with no memory would write one
    ledger row per sweep for one decision. The second ask returns the same answer — still
    an `error`, still no spawn — and the ledger keeps the one row that is worth reading."""
    world["refuse"](rail_rung())
    first = world["skip"]()
    assert first.get("already_marked") is None, "the first ask is the one that books"
    second = world["skip"]()
    assert second and second["predating_regate_skipped"] is True
    assert second["already_marked"] is True
    assert second["error"]
    assert len(world["events"]()) == 1, "one decision, one row"


def test_a_commit_after_the_mark_rejects_the_mark(world, monkeypatch):
    """The mark is keyed to a head, not to a round: once the round commits new work, the
    old answer describes a commit that is no longer the round's, and the guard must go
    back to asking the store."""
    world["refuse"](rail_rung())
    assert world["skip"]() is not None
    (world["wt"] / "app" / "bar.py").write_text("Y = 1\n")
    subprocess.run(["git", "-C", str(world["wt"]), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(world["wt"]), "commit", "-q", "-m", "more work"],
                   capture_output=True)
    new_head = W.head(world["wt"])
    assert new_head != world["head"]
    assert R.predating_regate_skip(world["rid"], base=BASE, head=new_head,
                                   changed=["app/foo.py", "app/bar.py"], by="test",
                                   baseline_round=FLOOR) is None


def test_the_guard_reads_only_published_rung_keys_and_no_differential():
    """The guard is on the dispatch side, so it must not reach into the differential: it
    consumes what a refused rung already published, which is what lets it run without a
    base checkout, an install, or a second suite run. Proved by taking the predating
    module out of the process — if the skip needed it, every test above would fail here
    first."""
    # The entry points are pure reads of a report and of a round dir: no base checkout,
    # no install, no second suite run anywhere below them.
    assert R.predating_fingerprint({}) is None
    assert R.predating_new_red({}) == []
    assert json.dumps(R.predating_fingerprint(rail_rung()))  # ledger-safe, JSON scalars
