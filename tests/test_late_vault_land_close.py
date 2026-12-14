"""A vault land that commits after its implement turn ended still closes its item.

#4730 (2026-11-30) is the instance these tests are seeded from. Its implement turn
finished at 19:22:39Z with `round_id: null` and `vault_commits: []`, having booked its
note into `human_paths` and `owed` as "committed in the working tree only: … HEAD is
still cc88ded48 (#4312)". The `automod_vault_land` that turn asked for committed at
19:58:57Z — 36 minutes later, `guards.seconds: 2534.6` of which `lock_wait_s: 1634.4`,
past the 120 s handback that ended the turn — as `31b9e4c57`, which is HEAD of the
vault and left the path clean. Three things did not happen after that:

  * `item_landed` was never written for the item. `close_settled_items` had a caller
    and it ran: `_housekeeping_passes` calls it on the source's own 900 s clock, and
    the queue's `last_housekeeping` watermark read 20:11:11Z, twelve minutes AFTER the
    land. It saw nothing, because `settled_landings` reads the finished row's
    `vault_commits` snapshot, found `[]`, and its only rescue for an empty snapshot was
    #2691's `held_by_head_landing` — which correctly answers None, because that
    predicate is about a land that was REFUSED and this one succeeded.
  * the `owed` entry asserting the bytes were never committed was never retracted, so
    the owed job is still told to make a commit that has happened.
  * #4730 spent an implement slot, then a triage slot, after the work was durable.

So the fix is a join, not a caller: `late_vault_landing` resolves an item's newest
successful land off the ledger when the snapshot is empty, and the owed pass writes off
a `kind: path` entry that HEAD has since falsified.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import pytest
import yaml

from app import paths
from scripts.automod import backlog as B, owed as O, state as S
from workers.sources import owed_check as OC

# #4730's own ledger stamps, so the seeded triple is the measured one and not a
# reconstruction: the land post-dates the finished row by 2178.3 s.
FINISHED_TS = 1_796_066_559.65804      # 2026-11-30T19:22:39.658Z
LAND_TS = 1_796_068_737.932639         # 2026-11-30T19:58:57.932Z
SESSION = "20261130_111142_autocode_8b71"
NOTE = "knowledge/synthesis/2026-11-15-the-dose-is-not-the-level-loaded-memory-kinetics.md"
CLAUSES = [f"clause {i}" for i in range(1, 6)]
MET5 = [{"clause": i, "verdict": "met"} for i in range(1, 6)]


def _ev(**kw):
    S.append_event(kw, path=S.LEDGER_PATH)


def _events(kind):
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == kind]


def _fm(path):
    return B._split_frontmatter(path.read_text(encoding="utf-8"))[0]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(O, "CITE_ROOTS", {"vault": tmp_path / "no-vault",
                                          "repo": tmp_path / "no-repo"})
    monkeypatch.setattr(O, "_cite_revision", lambda: "")
    return d


def write_item(d: Path, item_id, *, status="up_next", clauses=None, extra=None) -> Path:
    fm = {"status": status, "priority": "medium", "board": "lloyd", "tags": ["backlog"],
          "created": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}
    if clauses:
        fm["acceptance_clauses"] = list(clauses)
    fm.update(extra or {})
    path = d / f"{item_id}-a-thing.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
                    encoding="utf-8")
    return path


def _met_outcome():
    """The finalizer #4730 did write: `met`, one clause row per clause of the
    contract, each with its own evidence. A real report, not a claim-less word."""
    return {"landed": True, "acceptance": "met",
            "clause_outcomes": [{"clause": i, "outcome": "met",
                                 "evidence": f"{NOTE}:98 — seeded clause {i}",
                                 "deferred_to": [], "how_verified": "read",
                                 "note": f"seeded {i}"} for i in range(1, 6)],
            "deferred_to": [], "spawned": [],
            "human_paths": [{"path": NOTE,
                             "reason": "committed in the working tree only: the vault "
                                       "land never ran, HEAD is still cc88ded48"}],
            "summary": "the note is applied in the working tree and booked as owed"}


def _late_land_turn(item_id, *, sha="31b9e4c57c680e87f323e75592745a06c18043d6", graded=MET5,
                    finished_ts=FINISHED_TS, land_ts: float | None = LAND_TS, surface="vault",
                    vault_commits=(), outcome=None, session=SESSION):
    """One vault turn as #4730's was recorded, with the land written AFTER the
    finished row — the order the ledger has, because the land outlived the turn."""
    _ev(event="backlog_triage", item_id=item_id, verdict="confirmed", surface=surface,
        acceptance=";", acceptance_clauses=list(CLAUSES), ts=finished_ts - 900)
    _ev(event="backlog_implement", phase="finished", item_id=item_id, round_id=None,
        surface=surface, vault_commits=list(vault_commits), session_id=session,
        ts=finished_ts, outcome=outcome if outcome is not None else _met_outcome())
    if land_ts is not None:
        _ev(event="vault_land", ok=True, item_id=item_id, commit=sha, paths=[NOTE],
            review="pass", review_clauses=list(graded if graded is not None else []),
            session_id=session, ts=land_ts)


# ── clause 1: the join resolves a land the snapshot never named ─────────────

def test_a_land_that_committed_after_its_turn_ended_is_a_landing(isolated):
    """The item's own acceptance check, seeded verbatim. Before #4734's join this
    asserted nothing: `settled_landings` had NO row for an item whose note has been
    on `main` since 19:58:57Z, because the finished row said `vault_commits: []` and
    #2691's branch is about a refused land."""
    write_item(isolated, 4730, clauses=CLAUSES)
    _late_land_turn(4730)
    landed = {d["item_id"]: d for d in B.settled_landings(S.LEDGER_PATH)}
    assert 4730 in landed, "a committed late land reached no branch of the join at all"
    row = landed[4730]
    assert row["commit"] == "31b9e4c57c680e87f323e75592745a06c18043d6"
    assert row["vault"] is True, "it landed on the vault, not on a code promotion"
    assert row.get("kind") is None, "a committed landing carries no `kind`; only #2691's does"
    assert row["outcome"]["acceptance"] == "met"


def test_the_sweep_writes_the_item_landed_row_the_late_land_never_got(isolated):
    """The same turn, closed by the sweep the fleet already runs. `item_landed` is
    the row whose absence is half of the bug: without it the item stays open, gets
    re-triaged, and the next reader is told to make a commit that has happened."""
    p = write_item(isolated, 4730, clauses=CLAUSES)
    _late_land_turn(4730)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 4730, "closed": True, "acceptance": "met"}], out
    fm = _fm(p)
    assert fm["status"] == "done"
    assert fm["automod_landed"] == "31b9e4c57c680e87f323e75592745a06c18043d6"
    rows = _events("item_landed")
    assert len(rows) == 1 and rows[0]["item_id"] == 4730, \
        "the triple the item is cited for is exactly `grep item_landed | grep 4730` returning 0"
    assert rows[0]["vault"] is True


def test_the_late_land_triple_cannot_occur_after_the_fix(isolated):
    """The triple stated as a check: land later than the finished row, the path
    committed at that sha, and no `item_landed` row. All three held on #4730 at
    20:13Z; this proves they are mutually exclusive now, and that the two conditions
    that are NOT the bug still read as they did."""
    write_item(isolated, 4730, clauses=CLAUSES)
    _late_land_turn(4730)
    lands = [e for e in _events("vault_land") if e.get("item_id") == 4730]
    fins = [e for e in _events("backlog_implement")
            if e.get("item_id") == 4730 and e.get("phase") == "finished"]
    assert len(lands) == 1 and len(fins) == 1
    assert lands[0]["ts"] > fins[0]["ts"], "the land must post-date the turn's end"
    assert fins[0]["vault_commits"] == [], "and the turn's snapshot must still be empty"
    assert not [e for e in _events("item_landed") if e.get("item_id") == 4730], \
        "before the sweep runs, no landing has been noted yet"
    B.close_settled_items(S.LEDGER_PATH)
    assert [e for e in _events("item_landed") if e.get("item_id") == 4730], \
        "the same pass on the same ledger must now note it"


def test_an_empty_snapshot_beside_a_land_that_pre_dates_the_turn_stays_unexplained(isolated):
    """The edge that keeps the rescue honest. `vault_commits: []` beside a land the
    finalizer had already seen is a different mystery — the turn chose not to record
    it, or the land belongs to an earlier attempt — and inventing a landing from it
    would close an item on a row the writer had in front of it."""
    write_item(isolated, 4731, clauses=CLAUSES)
    _late_land_turn(4731, land_ts=FINISHED_TS - 60.0)
    assert B.settled_landings(S.LEDGER_PATH) == []
    assert B.close_settled_items(S.LEDGER_PATH) == []
    assert _fm(isolated / "4731-a-thing.md")["status"] == "up_next"


def test_a_land_naming_a_different_item_is_never_borrowed(isolated):
    """Attribution: rows are joined by `item_id`, so a land belonging to another item
    cannot close this one. #4731's land is real, successful and later than #4730's
    turn — and still nothing may be read from it."""
    write_item(isolated, 4730, clauses=CLAUSES)
    write_item(isolated, 4731, clauses=CLAUSES)
    _late_land_turn(4730, land_ts=None)
    _ev(event="vault_land", ok=True, item_id=4731, commit="deadbeef", paths=[NOTE],
        review="pass", review_clauses=list(MET5), session_id="other-session", ts=LAND_TS)
    assert B.settled_landings(S.LEDGER_PATH) == []
    assert B.late_vault_landing(_events("vault_land"), 4730,
                                session_id=SESSION, after_ts=FINISHED_TS) is None


def test_a_late_land_on_a_session_that_carried_two_items_is_attributed_by_item(isolated):
    """The other side of the same rule: a land row that names an item is matched by
    that item ALONE, never by the session it shares with the rest of the turn — a
    continued session carries several items, and 681 of the ledger's `vault_land` rows
    carry an `item_id` across 344 distinct sessions."""
    write_item(isolated, 4730, clauses=CLAUSES)
    write_item(isolated, 4731, clauses=CLAUSES)
    _late_land_turn(4730, land_ts=None)
    _ev(event="vault_land", ok=True, item_id=4731, commit="cafe0001", paths=[NOTE],
        review="pass", review_clauses=list(MET5), session_id=SESSION, ts=LAND_TS)
    landed = B.settled_landings(S.LEDGER_PATH)
    assert [d["item_id"] for d in landed] == [4731] or landed == []
    assert 4730 not in {d["item_id"] for d in landed}, \
        "#4731's successful land must not close #4730"
    assert B.late_vault_landing(_events("vault_land"), 4730, session_id=SESSION,
                                after_ts=FINISHED_TS) is None


# ── guard: #2691's refused-with-held_by branch still fires ─────────────────

def test_a_refused_late_land_still_produces_a_held_by_head_row(isolated):
    """#2691 and #3186 are closed precedents the item names, and the new read has to
    be additive: a refusal whose paths HEAD already holds is still a `held_by_head`
    landing, and the new predicate must answer None for it rather than claim it."""
    p = write_item(isolated, 2684, clauses=CLAUSES)
    _ev(event="backlog_implement", phase="finished", item_id=2684, round_id="",
        surface="vault", vault_commits=[], session_id=SESSION, ts=FINISHED_TS,
        outcome={"landed": False, "acceptance": "not_met",
                 "clause_outcomes": [{"clause": i, "outcome": "met", "evidence": "x"}
                                     for i in range(1, 5)]
                 + [{"clause": 5, "outcome": "not_met", "evidence": "the land refused"}],
                 "deferred_to": [], "spawned": [], "summary": "the land was refused"})
    _ev(event="vault_review", item_id=2684, kind="pass", blocking=False,
        clauses=list(MET5), ts=FINISHED_TS + 30)
    _ev(event="vault_land", ok=False, item_id=2684, commit=None, paths=[NOTE],
        held_by={NOTE: "cc88ded48a1b2c3d4e5f60718293a4b5c6d7e8f9"}, review="skipped",
        session_id=SESSION, ts=FINISHED_TS + 60)
    rows = B.settled_landings(S.LEDGER_PATH)
    assert [d["item_id"] for d in rows] == [2684], rows
    assert rows[0]["kind"] == B.HELD_BY_HEAD
    assert rows[0]["commit"] == "cc88ded48a1b2c3d4e5f60718293a4b5c6d7e8f9"
    assert B.late_vault_landing(_events("vault_land"), 2684, session_id=SESSION,
                                after_ts=FINISHED_TS) is None, \
        "an `ok: false` refusal is #2691's shape, never a late landing"
    got = {g["item_id"]: g for g in B.close_settled_items(S.LEDGER_PATH)}
    assert got[2684]["closed"] is True, "#3186: a `not_met` about a raise decides nothing here"
    assert "HEAD already holds every path" in _fm(p)["activity_log"][-1]


def test_an_ungraded_vault_review_does_not_make_a_late_land_close_anything(isolated):
    """The new read is additive, so every downstream rule still applies to the land it
    resolves: #2263 clause 5 refuses to close a vault item whose grader returned no
    per-clause verdicts, whether the sha came from the snapshot or from the ledger."""
    write_item(isolated, 2260, clauses=CLAUSES)
    _late_land_turn(2260, graded=None)
    landed = {d["item_id"]: d for d in B.settled_landings(S.LEDGER_PATH)}
    assert landed[2260]["outcome"]["acceptance"] == "not_met", landed[2260]
    got = {g["item_id"]: g for g in B.close_settled_items(S.LEDGER_PATH)}
    assert got[2260]["closed"] is False, "an ungraded grader must not close on the join's word"
    row = [e for e in _events("item_landed") if e.get("item_id") == 2260][-1]
    assert "never graded" in row["reason"], row["reason"]
    assert row["commit"] == "31b9e4c57c680e87f323e75592745a06c18043d6", \
        "the late land is still the landing on record; only its grading is refused"


# ── clause 2: a kind:path entry HEAD has falsified is written off ─────────

def _git(root: Path, *args, date: str | None = None) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "seed", "GIT_AUTHOR_EMAIL": "s@e",
           "GIT_COMMITTER_NAME": "seed", "GIT_COMMITTER_EMAIL": "s@e"}
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                   text=True, env=env)


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A real git tree standing in for the vault, plus a non-repo standing in for the
    Lloyd checkout, so nothing here can ask the live trees a question."""
    root = tmp_path / "vault"
    root.mkdir()
    _git(root, "init", "-q")
    monkeypatch.setattr(paths, "VAULT_ROOT", root)
    monkeypatch.setattr(paths, "LLOYD_HOME", tmp_path / "not-a-repo")
    return root


def _seed_note(root: Path, *, committed: str) -> str:
    """The note committed at a chosen instant, exactly as #4730's was: one file, one
    commit, clean tree afterwards."""
    (root / "knowledge" / "synthesis").mkdir(parents=True, exist_ok=True)
    (root / NOTE).write_text("# The dose is not the level\n\nline 98 says 0.42.\n",
                             encoding="utf-8")
    _git(root, "add", "--", NOTE)
    _git(root, "commit", "-q", "-m", f"#4730: replace the line-98 figure ({committed})",
         date=committed)
    return committed


SINCE = "2026-11-30T19:22:39.643735"          # naive UTC, as `add_owed` stamps it
PATH_ENTRY = {"what": f"apply `{NOTE}`: committed in the working tree only, "
                      "HEAD is still cc88ded48", "kind": "path", "since": SINCE}


def _owed_item(d: Path, item_id: int, entries: list[dict], *, status="done") -> Path:
    """An item whose only debt is `entries` — #4730's shape is `status: done` with one
    `kind: path` row, closed by hand at 20:18:03Z while the entry stayed actionable."""
    return write_item(d, item_id, status=status, extra={"owed": entries})


def test_a_path_entry_head_has_falsified_is_settled_with_the_commit_as_evidence(isolated, vault):
    """The half the landing join cannot reach: #4730's `owed` row is still actionable
    today (`O.entries_of` returns it) while HEAD *is* the land it says never happened.
    It goes to `owed_settled` naming the commit that disproved it — retracted, not
    quietly filtered out of the queue."""
    sha = _seed_note(vault, committed="2026-11-30T19:58:57+00:00")
    p = _owed_item(isolated, 4730, [dict(PATH_ENTRY)])
    assert len(O.entries_of(_fm(p))) == 1, "the entry is actionable before the retraction"
    retracted = O.settle_committed_path_entries(p)
    assert len(retracted) == 1 and retracted[0]["outcome"] == "settled"
    fm = _fm(p)
    assert "owed" not in fm or fm["owed"] in ([], None), fm.get("owed")
    assert O.entries_of(fm) == [], "the owed queue must stop offering a false ask"
    row = fm["owed_settled"][-1]
    assert row["what"] == PATH_ENTRY["what"]
    assert sha[:12] in row["evidence"], row["evidence"]
    assert "19:58:57" in row["evidence"], "the evidence names the commit's own instant"
    assert "retracted" in fm["activity_log"][-1]


@pytest.mark.parametrize("arm", ["never-committed", "committed-before-the-entry",
                                 "dirty-in-the-working-tree"])
def test_a_path_entry_git_has_not_falsified_stays_owed(isolated, vault, arm):
    """Fail owed, every time. A path git has never seen, a commit OLDER than the debt
    (that is the commit the debt was written ABOUT, not one that discharged it), and a
    path with uncommitted bytes — the entry's own claim still true — all leave the
    debt standing."""
    if arm == "committed-before-the-entry":
        _seed_note(vault, committed="2026-11-30T18:00:00+00:00")
    elif arm == "dirty-in-the-working-tree":
        _seed_note(vault, committed="2026-11-30T19:58:57+00:00")
        (vault / NOTE).write_text("# edited but not committed\n", encoding="utf-8")
        assert subprocess.run(["git", "-C", str(vault), "status", "--porcelain", "--", NOTE],
                              capture_output=True, text=True).stdout.strip()
    else:
        assert not (vault / NOTE).exists()
    p = _owed_item(isolated, 4731, [dict(PATH_ENTRY)])
    before = p.read_text()
    assert O.settle_committed_path_entries(p) == []
    assert p.read_text() == before, "an entry nobody can disprove must not move"
    assert len(O.entries_of(_fm(p))) == 1


def test_a_check_entry_naming_a_path_is_never_read_as_a_landing_claim(isolated, vault):
    """`kind` gates the whole measurement: a `check` entry that quotes a filename in
    its prose is not a claim that the path is uncommitted, and must not be written off
    because the file happens to exist in git."""
    _seed_note(vault, committed="2026-11-30T19:58:57+00:00")
    p = _owed_item(isolated, 4732, [{"what": f"apply `{NOTE}`: confirm the figure",
                                     "kind": "check", "since": SINCE}])
    before = p.read_text()
    assert O.settle_committed_path_entries(p) == []
    assert p.read_text() == before


def test_the_owed_check_pass_retracts_a_falsified_path_entry(isolated, vault, monkeypatch):
    """The seam: the worker process reaching the scripts module. One entry git
    falsifies, one the session answers — so the pass writes off the first without the
    model being told anything about it, and the row counts it."""
    from workers.sources import _common as C
    _seed_note(vault, committed="2026-11-30T19:58:57+00:00")
    p = _owed_item(isolated, 4733, [
        dict(PATH_ENTRY),
        {"what": "confirm the dose-rate row is published", "kind": "check", "since": SINCE}])

    async def fake(prompt, **kw):
        return {"structured": {"entries": [{"n": 2, "outcome": "settled",
                                            "evidence": "row published 2026-11-30"}],
                               "summary": "the published row settles the check"},
                "session_id": "sess_owed", "stop_reason": "stop"}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(OC.execute(cast(OC.QueueItem, _Job({"apply": True}))))
    assert out["status"] == "success", out
    assert "retracted 1 path entry a later commit falsified" in out["summary"], out["summary"]
    row = [e for e in _events("owed_check") if e.get("item_id") == 4733][-1]
    assert row["path_retracted"] == 1, row
    fm = _fm(p)
    assert [e["what"] for e in O.entries_of(fm, derived=False)] == [], \
        "both debts are off the list: one answered, one retracted"
    assert len(fm["owed_settled"]) == 2, fm["owed_settled"]


def test_a_dry_run_retracts_nothing(isolated, vault, monkeypatch):
    """`apply: false` is the whole write ban, and the retraction is a write: the dry
    pass may not silently clear a debt a person has not seen."""
    from workers.sources import _common as C
    _seed_note(vault, committed="2026-11-30T19:58:57+00:00")
    p = _owed_item(isolated, 4734, [dict(PATH_ENTRY),
                                    {"what": "confirm the row", "kind": "check",
                                     "since": SINCE}])

    async def fake(prompt, **kw):
        return {"structured": {"entries": [{"n": 2, "outcome": "settled",
                                            "evidence": "measured"}], "summary": "seen"},
                "session_id": "sess_dry", "stop_reason": "stop"}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    before = p.read_text()
    out = asyncio.run(OC.execute(cast(OC.QueueItem, _Job({"apply": False}))))
    assert out["status"] == "success"
    assert "retracted" not in out["summary"]
    assert p.read_text() == before, "a dry run still writes nothing"
    assert [e for e in _events("owed_check") if e.get("item_id") == 4734][-1]["path_retracted"] == 0


class _Job:
    def __init__(self, payload):
        self.payload = payload


# ── #5203 clause 2: a landing row keeps precedence over the new stamp ───────
#
# `round_landing_rows` only counts a `vault_land` when `ok` is truthy, so the
# `held_by` refusal row needs its own guard — `_held_by_refusal_support` — and
# both joins are exercised here rather than assumed.

#: #5199's vault turn opened NO round — its rows carry `round_id: null` — and
#: its land refused because HEAD already held the named paths (`ok: false` with
#: a `held_by` map), after which the item closed through `held_by_head` with
#: every clause met. The pid is the one a real dead marker still carries:
#: `rounds/SM_20261124_152419/land.running`, pid 1207562, gone since
#: 2026-11-24T15:50:50Z.
_VAULT_RID = None            # round_id: null
_VAULT_DEAD_PID = 1207562


def _vault_marker(monkeypatch, alive: bool) -> None:
    """The vault land marker read and its liveness, both pinned."""
    monkeypatch.setattr(S, "read_vault_land_marker",
                        lambda item_id=None, session_id=None: {"pid": _VAULT_DEAD_PID})
    monkeypatch.setattr(S, "_vault_land_marker_live", lambda rec: alive)


def test_an_ok_vault_land_row_bars_the_landing_unconfirmed_stamp():
    """A `vault_land` with `ok: true` and a non-empty commit is the landing: the
    outcome comes back byte-identical, with no `landing_unconfirmed` key."""
    rows = [{"event": "vault_land", "item_id": 5199, "round_id": _VAULT_RID,
             "ok": True, "commit": "6a167ad2d"}]
    outcome = {"landed": True, "acceptance": "met", "vault_commits": ["6a167ad2d"]}
    out, mismatch = B.reconcile_outcome_landing(
        outcome, round_id=_VAULT_RID, item_id=5199, surface="vault",
        events=rows, landing_seen=True)
    assert out is outcome, out
    assert out is not None, out
    assert B.LANDING_UNCONFIRMED not in out, out
    assert mismatch == "", mismatch


def test_a_held_by_refusal_row_bars_the_landing_unconfirmed_stamp():
    """The item's newest `vault_land` being `ok: false` with a `held_by` map is
    precedence too: no stamp and no mismatch — #5199's shape exactly."""
    rows = [{"event": "vault_land", "item_id": 5199, "round_id": _VAULT_RID,
             "ok": False, "commit": "",
             "held_by": {"backlog/5199-x.md": "6a167ad2d"}}]
    outcome = {"landed": True, "acceptance": "met", "vault_commits": []}
    out, mismatch = B.reconcile_outcome_landing(
        outcome, round_id=_VAULT_RID, item_id=5199, surface="vault",
        events=rows, landing_seen=True)
    assert out is not None, out
    assert B.LANDING_UNCONFIRMED not in out, out
    assert mismatch == "", mismatch


@pytest.mark.parametrize("shaping", ["ok + commit", "held_by"])
def test_a_landing_row_bars_the_retraction_too(isolated, monkeypatch, shaping):
    """The same two shapes at verify time: the marker's pid gone and a landing
    row beside the claim appends nothing and returns nothing, so an item that
    legitimately landed is never demoted. Each arm carries its own item id, so
    the `held_by` arm is not sitting on the `ok: true` row its sibling wrote —
    and with the `held_by` guard removed this node goes red. The reader needs
    only the ledger and the marker, so no item file is in this fixture."""
    item = 5199 if shaping == "ok + commit" else 5198
    _ev(event="backlog_implement", item_id=item, phase="finished",
        round_id=_VAULT_RID, surface="vault",
        outcome={"landed": True, "acceptance": "met", "vault_commits": []},
        outcome_landing_mismatch="")
    _ev(event="vault_land", item_id=item, round_id=_VAULT_RID,
        **({"ok": True, "commit": "6a167ad2d"} if shaping == "ok + commit" else
           {"ok": False, "commit": "",
            "held_by": {f"backlog/{item}-x.md": "6a167ad2d"}}))
    _vault_marker(monkeypatch, False)

    assert B.outcome_landing_reverify(item, ledger=S.LEDGER_PATH) is None, shaping
    assert _events(B.LANDING_REVERIFY_EVENT) == [], (shaping, _events("vault_land"))


def test_no_landing_row_at_all_does_get_retracted(isolated, monkeypatch):
    """The same fixture with the supporting row removed, so the two nodes above
    are proof of precedence and not of an inert reader."""
    _ev(event="backlog_implement", item_id=5199, phase="finished",
        round_id=_VAULT_RID, surface="vault",
        outcome={"landed": True, "acceptance": "met", "vault_commits": []},
        outcome_landing_mismatch="")
    _vault_marker(monkeypatch, False)
    decision = B.outcome_landing_reverify(5199, ledger=S.LEDGER_PATH)
    assert decision is not None and decision["landed"] is False, decision
    assert decision["dead_pid"] == _VAULT_DEAD_PID, decision
    assert len(_events(B.LANDING_REVERIFY_EVENT)) == 1, _events("landing_reverify")
