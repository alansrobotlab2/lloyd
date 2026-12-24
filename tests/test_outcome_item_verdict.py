"""An item verdict is checked against the landing before it closes anything.

`unnecessary` and `rejected` close an item when the turn ends — no landing to
wait for, no re-triage after — and `parse_outcome` keeps them "as stated
whatever the clauses say". `rejected` was recorded twice in its first two days
(2026-09-16 → 09-18) and was wrong both times: #1242 and #1053 both LANDED, and
both were closed "tried it and rejected it on the evidence" minutes before
their promotions. The settle sweep walks open items only, so neither landing
ever reached its item, and had either promotion failed the item would not have
been offered again.

And a third, the same evening, THROUGH the first cut of the check: #982, a
vault landing the vault review had just graded 4 of 4 met, closed `rejected`
on a summary that was the word "placeholder". That cut listed contradictions
and found none. The rule now is that a verdict which closes an item has to
carry its own evidence.

The three incident outcomes below are the ledger's, not paraphrases.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import _common as C
from workers.sources import autocode as I
import json


# The finalizer objects as recorded (`backlog_implement` / `finished`, 2026-09-18).
OUTCOME_1053 = {
    "landed": True, "acceptance": "rejected", "deferred_to": [], "summary": "", "spawned": [],
    "clause_outcomes": [
        {"clause": n, "outcome": "met", "evidence": f"tests/test_aggregator_auth.py::t{n}",
         "deferred_to": []} for n in (1, 2, 3, 4)],
}
OUTCOME_982 = {
    "landed": True, "acceptance": "rejected", "clause_outcomes": [], "deferred_to": [],
    "summary": "placeholder", "spawned": [], "human_paths": [],
}
OUTCOME_1242 = {
    "landed": False, "acceptance": "rejected", "clause_outcomes": [], "deferred_to": [],
    "summary": ("This turn asks for a transcription, but I cannot state `landed: true` on evidence "
                "I do not have: `automod_land` returned immediately with `landing: "
                "SM_20260918_170516, pid 1018929` and its own instruction was to end the turn "
                "without polling, because the landing restarts the backend."),
    "spawned": [],
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "read_current", lambda: None)
    return d


def _write_item(d: Path, item_id: int, status="up_next") -> Path:
    fm = {"status": status, "priority": "medium", "board": "lloyd", "tags": ["backlog"],
          "created": (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()}
    path = d / f"{item_id}-a-thing.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# A thing\n\nDo it.\n",
                    encoding="utf-8")
    S.append_event({"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
                    "check": "grep -n x", "evidence": "still there",
                    "acceptance": "the check no longer reproduces"}, path=S.LEDGER_PATH)
    return path


def _fm(path: Path) -> dict:
    return B._split_frontmatter(path.read_text(encoding="utf-8"))[0]


class _Item:
    def __init__(self, payload=None):
        self.payload = payload or {}


# ── the rule ────────────────────────────────────────────────────────────────

def test_1053s_outcome_is_met_not_rejected():
    """`landed: true`, four clauses `met`, an empty summary, `rejected`."""
    out, why = B.settle_item_verdict(B.parse_outcome(OUTCOME_1053), landing_seen=True)
    assert out["acceptance"] == "met" and out["item_verdict_refused"] == "rejected"
    assert "no measurement" in why
    # With a summary long enough to be one, it is still a turn that landed and
    # named nothing it failed to do. The outcome's own `landed: true` is
    # enough; the marker need not be seen.
    out, why = B.settle_item_verdict(
        {**B.parse_outcome(OUTCOME_1053), "summary": "the measurement found nothing worth reporting"},
        landing_seen=False)
    assert out["acceptance"] == "met" and "no clause reported not met" in why


@pytest.mark.parametrize("landing_seen", [True, False])
def test_982s_outcome_is_unreported_not_rejected(landing_seen):
    """`landed: true`, no clauses, summary "placeholder" — a degenerate object
    that is perfectly schema-valid. It is refused on what it says about itself,
    whether or not the vault commit was seen."""
    out, why = B.settle_item_verdict(B.parse_outcome(OUTCOME_982), landing_seen=landing_seen)
    assert out["acceptance"] == "" and out["item_verdict_refused"] == "rejected"
    assert "no measurement" in why and "placeholder" in why


def test_unnecessary_means_nothing_landed():
    """The schema's own words: "the item should close without a landing"."""
    parsed = B.parse_outcome({"acceptance": "unnecessary", "landed": True, "deferred_to": [],
                              "spawned": [], "summary": "already true at HEAD",
                              "clause_outcomes": [{"clause": 1, "outcome": "met",
                                                   "evidence": "t", "deferred_to": []}]})
    out, why = B.settle_item_verdict(parsed, landing_seen=False)
    assert out["acceptance"] == "met" and "WITHOUT a landing" in why
    # …and from a turn whose landing is on the ledger while it says otherwise.
    out, why = B.settle_item_verdict({**parsed, "landed": False}, landing_seen=True)
    assert out["item_verdict_refused"] == "unnecessary" and "`landed: false`" in why


def test_1242s_outcome_is_unreported_not_rejected():
    """`landed: false` and no clauses — while its own `automod_land` was in
    flight. Nothing to derive from, so the acceptance is unreported and the
    settle sweep asks the review rung instead."""
    out, why = B.settle_item_verdict(B.parse_outcome(OUTCOME_1242), landing_seen=True)
    assert out["acceptance"] == "" and out["item_verdict_refused"] == "rejected"
    assert out["landed"] is True and "`landed: false`" in why


@pytest.mark.parametrize("structured, landing_seen", [
    # Built it, measured it, no gain, landed nothing: Alan's rule, 2026-09-16. The
    # gain clause is the one the measurement fails, so it is reported `not_met`;
    # every clause `met` with nothing landed is refused since 2026-12-24
    # (tests/test_automod_ar_rejected_unlanded.py).
    ({"acceptance": "rejected", "landed": False, "deferred_to": [], "spawned": [],
      "summary": "MRR 0.500 -> 0.497 over 3 runs; within noise, not adopted",
      "clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "t", "deferred_to": []},
                          {"clause": 2, "outcome": "not_met", "evidence": "eval",
                           "deferred_to": []}]}, False),
    # The premise no longer holds; every clause is already true on the live tree.
    ({"acceptance": "unnecessary", "landed": False, "deferred_to": [], "spawned": [],
      "summary": "", "clause_outcomes": []}, False),
    # (An `unnecessary` carrying a clause reported `met` used to stand — it no
    # longer does. #3729's finish row was exactly that object, and the pair is
    # self-contradictory whatever the ledger says: see
    # `test_unnecessary_with_a_clause_reported_met_is_refused_on_the_object_itself`.)
    # Landed the instrument, rejected the idea: the gain clause is not met and
    # the measurement is there. A landing alone does not void a rejection.
    ({"acceptance": "rejected", "landed": True, "deferred_to": [], "spawned": [],
      "summary": "harness landed; ndcg10 0.611 -> 0.609, inside the 0.006 noise floor",
      "clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "t", "deferred_to": []},
                          {"clause": 2, "outcome": "not_met", "evidence": "eval", "deferred_to": []}]},
     True),
])
def test_a_verdict_the_landing_does_not_contradict_still_stands(structured, landing_seen):
    parsed = B.parse_outcome(structured)
    out, why = B.settle_item_verdict(parsed, landing_seen=landing_seen)
    assert why == "" and out == parsed


def test_a_rejection_with_no_measurement_is_not_a_rejection():
    parsed = B.parse_outcome({"acceptance": "rejected", "landed": False, "deferred_to": [],
                              "spawned": [], "summary": "  ",
                              "clause_outcomes": [{"clause": 1, "outcome": "not_met",
                                                   "evidence": "t", "deferred_to": []}]})
    out, why = B.settle_item_verdict(parsed, landing_seen=False)
    assert out["acceptance"] == "not_met" and "no measurement" in why


def test_an_ordinary_outcome_passes_through_untouched():
    parsed = B.parse_outcome({"acceptance": "met", "landed": True, "deferred_to": [], "spawned": [],
                              "summary": "landed", "clause_outcomes": []})
    assert B.settle_item_verdict(parsed, landing_seen=True) == (parsed, "")
    assert B.settle_item_verdict(None, landing_seen=True) == (None, "")


# ── through `execute`: the item is not closed under a landing ────────────────

def _run_turn(monkeypatch, tmp_path, item_id, structured, *, rid="SM_T", land=True, gate=False):
    """One implement turn through `execute`. `land` writes the marker
    `automod_land` leaves behind before it returns; `gate` writes one rung row of
    the round's gate ladder — the evidence that a landing was OWED. A row of
    `rung: "tests"` and `ok: True`, as `gate.py:2130` appends it, so it is not
    also a review refusal (`_review_note` reads these same rows for `ok: false`
    with `rung: "review"`)."""
    from scripts.automod import round as R, worktree as W
    import app.sessions_io as sio
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    monkeypatch.setattr(W, "worktree_path", lambda r: wt)
    monkeypatch.setattr(R, "abort", lambda r, reason="": {"aborted": r})
    monkeypatch.setattr(sio, "active_sessions_snapshot", lambda: [])
    monkeypatch.setattr(C, "source_inner_voice", lambda source, default=True: False)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    # #3926: a *.running marker now counts as live only when the pid at it
    # is an automod process. These fixtures plant a live pid that is not one
    # (this pytest process, or pid 1), and identity is not their subject —
    # tests/test_automod_marker_identity.py pins that leg. Liveness here stays
    # what it was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))

    async def turn(prompt, **kw):
        S.append_event({"event": "round_start", "round_id": rid, "item_id": item_id,
                        "session_id": "s-turn"}, path=S.LEDGER_PATH)
        if gate:
            S.append_event({"event": "gate", "round_id": rid, "rung": "tests", "ok": True,
                            "detail": "1182 passed", "skipped": False, "seconds": 214.0},
                           path=S.LEDGER_PATH)
        if land:
            # What `automod_land` leaves behind before it returns.
            import os
            S.write_land_marker(rid, pid=os.getpid(), by="automod_land")
        return {"text": "landed\n\nSPAWNED: none\n", "session_id": "s-turn", "stop_reason": "stop",
                "num_turns": 40, "errors": [], "structured": structured, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    asyncio.run(I.execute(_Item({"structured_outcome": True})))
    return [e for e in S.read_events(path=S.LEDGER_PATH)
            if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]


@pytest.mark.parametrize("structured, derived", [(OUTCOME_1053, "met"), (OUTCOME_1242, "")])
def test_a_turn_that_called_automod_land_cannot_close_its_item_as_rejected(
        isolated, monkeypatch, tmp_path, structured, derived):
    p = _write_item(isolated, 1053)
    fin = _run_turn(monkeypatch, tmp_path, 1053, structured)
    fm = _fm(p)
    assert fm["status"] != "done" and B.REJECTED_TAG not in fm.get("tags", []), (
        "closed as tried-and-rejected while its own landing was in flight")
    assert not [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_closed"]
    assert fin["outcome"]["acceptance"] == derived
    assert fin["outcome"]["item_verdict_refused"] == "rejected" and fin["outcome_refused"]


def test_a_vault_turn_that_landed_cannot_close_its_item_as_rejected(isolated, monkeypatch, tmp_path):
    """#982 through `execute`: no round at all, one `vault_land` for the item,
    and the finalizer's "placeholder" object. A vault commit is a landing."""
    import app.sessions_io as sio
    p = _write_item(isolated, 982)
    monkeypatch.setattr(sio, "active_sessions_snapshot", lambda: [])
    monkeypatch.setattr(C, "source_inner_voice", lambda source, default=True: False)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    monkeypatch.setattr(B, "close_settled_items", lambda *a, **k: [])

    async def turn(prompt, **kw):
        S.append_event({"event": "vault_land", "ok": True, "item_id": 982,
                        "commit": "9d0896a073f1e7c3d65ef3e1b22463bf0d192ebe",
                        "paths": ["skills/morning-brief-and-triage/SKILL.md"]}, path=S.LEDGER_PATH)
        return {"text": "landed in the vault\n\nSPAWNED: none\n", "session_id": "s-982",
                "stop_reason": "stop", "num_turns": 210, "errors": [],
                "structured": OUTCOME_982, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    asyncio.run(I.execute(_Item({"structured_outcome": True})))
    fm = _fm(p)
    assert fm["status"] != "done" and B.REJECTED_TAG not in fm.get("tags", []), (
        "closed as tried-and-rejected with its fix live in the vault")
    fin = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert fin["vault_commits"] and fin["outcome"]["item_verdict_refused"] == "rejected"
    assert fin["outcome"]["acceptance"] == "" and "placeholder" in fin["outcome_refused"]


def test_the_same_verdict_with_nothing_landing_still_closes_the_item(isolated, monkeypatch, tmp_path):
    """The control: the guard keys on the landing, not on the word."""
    p = _write_item(isolated, 726)
    structured = {"acceptance": "rejected", "landed": False, "deferred_to": [], "spawned": [],
                  "clause_outcomes": [], "summary": "p50 412 ms -> 409 ms; inside the noise, not adopted"}
    fin = _run_turn(monkeypatch, tmp_path, 726, structured, land=False)
    assert _fm(p)["status"] == "done" and B.REJECTED_TAG in _fm(p)["tags"]
    assert fin["outcome"]["acceptance"] == "rejected" and fin["outcome_refused"] == ""


# ── a verdict from a round that owed a landing (#3756) ────────────────────────
#
# `unnecessary` closes an item with the verb that means *already true*, and the
# branch that wrote it asked only whether a landing had been SEEN — never
# whether one was owed. So a round whose turn budget cut after its gate and
# before `automod_land` booked its item `done` and pasted the sentence
# disproving it into the same close reason. #3729 is the instance, re-measured
# 2026-11-04: its round `SM_20261103_100438` has `round_start`, `gate` rows,
# `item_closed` at 11:02:15, a passing `review`, then `round_aborted` /
# `round_abandoned` at 11:04:33 — and no `promoted` or `item_landed` row
# anywhere, with six commits of its work still only on the kept branch.

OUTCOME_3729 = {
    "landed": False, "acceptance": "unnecessary", "deferred_to": [], "spawned": [],
    "summary": ("Round SM_20261103_100438 built the guard and tested it; NOT landed, because "
                "the gate had not finished when the turn's budget cut — `automod_land` was "
                "never called."),
    "clause_outcomes": [
        {"clause": n, "outcome": "met", "evidence": f"tests/test_memory_index_cap.py::t{n}",
         "deferred_to": []} for n in (1, 2, 3, 4, 5)],
}


def test_a_round_that_owed_a_landing_cannot_close_its_item_as_unnecessary(
        isolated, monkeypatch, tmp_path):
    """Clause 1. #3729's own object, from a round that ran its gate ladder and
    never reached the land step, must leave the item where the loop offers it
    again — not `done`."""
    p = _write_item(isolated, 3729)
    fin = _run_turn(monkeypatch, tmp_path, 3729, OUTCOME_3729, land=False, gate=True)
    assert _fm(p)["status"] != "done", (
        "booked `done`, the verb that means already true, on a round whose landing never ran")
    assert not [e for e in S.read_events(path=S.LEDGER_PATH)
                if e.get("event") == "item_closed"], "an item_closed row for an unlanded round"
    assert fin["outcome"]["acceptance"] != "unnecessary"
    assert fin["outcome"]["item_verdict_refused"] == "unnecessary" and fin["outcome_refused"]


def test_the_same_unnecessary_verdict_with_no_gate_row_still_closes_the_item(
        isolated, monkeypatch, tmp_path):
    """Clause 2. The guard keys on a landing that was OWED, not on the verb and
    not on a round merely existing: a round that opened and never gated committed
    nothing to ship, so the premise-no-longer-holds close still happens. No land
    marker either, as in the `rejected` control above."""
    p = _write_item(isolated, 731)
    structured = {"acceptance": "unnecessary", "landed": False, "deferred_to": [],
                  "spawned": [], "clause_outcomes": [],
                  "summary": "the premise no longer holds: the check is already at HEAD"}
    fin = _run_turn(monkeypatch, tmp_path, 731, structured, land=False)
    assert _fm(p)["status"] == "done", "the guard keyed on a round existing, not on a landing owed"
    assert fin["outcome"]["acceptance"] == "unnecessary" and fin["outcome_refused"] == ""
    assert [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_closed"]


def test_unnecessary_with_a_clause_reported_met_is_refused_on_the_object_itself():
    """Clause 3, the unit level: nothing landed and nothing owed, so this is the
    verdict contradicting itself — "no work was needed" riding on a report that
    the work was done. Refused, and the acceptance comes back off the clauses."""
    parsed = B.parse_outcome(OUTCOME_3729)
    out, why = B.settle_item_verdict(parsed, landing_seen=False)
    assert out["acceptance"] == "met" and out["item_verdict_refused"] == "unnecessary"
    assert "no work was needed" in why and "5 clause(s) met" in why


def test_unnecessary_with_a_clause_reported_met_leaves_the_item_open(isolated, monkeypatch,
                                                                    tmp_path):
    """Clause 3 through `execute`, with no gate row at all. The acceptance
    re-derived from five clauses reported `met` is `met`, `met` is not an item
    verdict, and so nothing closes here."""
    p = _write_item(isolated, 3731)
    fin = _run_turn(monkeypatch, tmp_path, 3731, OUTCOME_3729, land=False)
    assert _fm(p)["status"] != "done"
    assert fin["outcome"]["acceptance"] == "met"
    assert fin["outcome"]["item_verdict_refused"] == "unnecessary"


def test_the_owed_landing_is_recorded_where_a_reader_sees_it(isolated, monkeypatch, tmp_path):
    """Clause 4: legible without reading a verdict verb. The refusal reason on
    the `finished` row names the round that reached its gate without calling the
    land step, and the item's own activity log says a landing is owed — which is
    where #3729's missing landing had to wait for a nightly knowledge pass to be
    noticed, sitting unread inside its close reason."""
    p = _write_item(isolated, 3732)
    fin = _run_turn(monkeypatch, tmp_path, 3732, OUTCOME_3729, land=False, gate=True)
    assert "SM_T" in fin["outcome_refused"], fin["outcome_refused"]
    assert "gate" in fin["outcome_refused"] and "land" in fin["outcome_refused"]
    log = "\n".join(_fm(p)["activity_log"])
    assert "SM_T" in log and "landing is still owed" in log, log


# ── the settle sweep: the review rung stands in for what was not reported ────

def _landing(item_id, rid, commit, outcome, *, clauses=("met", "met"), blocking=False):
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "review", "round_id": rid, "item_id": item_id, "ok": True,
                    "blocking": blocking, "attempt": 1,
                    "clauses": [{"clause": i, "verdict": v} for i, v in enumerate(clauses, 1)]},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": rid, "stop_reason": "stop", "num_turns": 40, "outcome": outcome},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": rid, "commit": commit}, path=S.LEDGER_PATH)
    S.append_event({"event": "settled", "commit": commit}, path=S.LEDGER_PATH)


def test_a_refused_verdict_with_nothing_to_derive_closes_on_the_reviews_all_met(isolated):
    """#1242 as it would go now: the turn's `rejected` is not taken, the
    outcome is unreported, and the review rung graded every clause met."""
    p = _write_item(isolated, 1242)
    refused, _ = B.settle_item_verdict(B.parse_outcome(OUTCOME_1242), landing_seen=True)
    _landing(1242, "SM_1242", "e2fc0754a215", refused, clauses=("met",) * 4)
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1242, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done" and fm["automod_landed"] == "e2fc0754a215"
    assert B.REJECTED_TAG not in fm["tags"]
    assert "review rung graded every acceptance clause met" in fm["activity_log"][-1]
    assert "`rejected` was not taken" in fm["activity_log"][-1]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"][-1]
    assert ev["acceptance_source"] == "code_review" and ev["closed"] is True


def test_a_turn_that_died_without_a_finalizer_closes_on_the_reviews_all_met(isolated):
    p = _write_item(isolated, 900)
    _landing(900, "SM_900", "aaaa1111bbbb", None, clauses=("met", "met", "met"))
    assert B.close_settled_items(S.LEDGER_PATH)[0] == {"item_id": 900, "closed": True,
                                                       "acceptance": "met"}
    assert "the turn ended without reporting an outcome" in _fm(p)["activity_log"][-1]


@pytest.mark.parametrize("clauses, blocking", [
    (("met", "unmet"), False), (("met", "post_landing"), False), (("met", "met"), True)])
def test_the_review_stands_in_only_when_it_graded_every_clause_met(isolated, clauses, blocking):
    p = _write_item(isolated, 901)
    _landing(901, "SM_901", "cccc2222dddd", None, clauses=clauses, blocking=blocking)
    assert B.close_settled_items(S.LEDGER_PATH)[0]["closed"] is False
    assert _fm(p)["status"] == "up_next" and "owed-check decides" in _fm(p)["activity_log"][-1]


def test_an_outcome_the_turn_did_report_is_never_overridden(isolated):
    """The author said a clause is not met; the grader said all met. The
    author's word stands, as it does for a vault landing."""
    p = _write_item(isolated, 902)
    reported = {"acceptance": "not_met", "landed": True, "deferred_to": [], "summary": "",
                "spawned": [], "clause_outcomes": [
                    {"clause": 1, "outcome": "met", "evidence": "t", "deferred_to": []},
                    {"clause": 2, "outcome": "not_met", "evidence": "t", "deferred_to": []}]}
    _landing(902, "SM_902", "eeee3333ffff", reported)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 902, "closed": False, "acceptance": "not_met"}]
    assert _fm(p)["status"] == "up_next"


def test_the_newest_review_of_the_round_is_the_one_that_counts(isolated):
    S.append_event({"event": "review", "round_id": "SM_N", "item_id": 5, "ok": True, "ts": 100.0,
                    "blocking": False, "clauses": [{"clause": 1, "verdict": "met"}]},
                   path=S.LEDGER_PATH)
    assert B.code_review_outcome(S.LEDGER_PATH, "SM_N")["acceptance"] == "met"
    S.append_event({"event": "review", "round_id": "SM_N", "item_id": 5, "ok": True, "ts": 200.0,
                    "blocking": True, "clauses": [{"clause": 1, "verdict": "unmet"}]},
                   path=S.LEDGER_PATH)
    assert B.code_review_outcome(S.LEDGER_PATH, "SM_N") is None
    assert B.code_review_outcome(S.LEDGER_PATH, "SM_other") is None
    assert B.code_review_outcome(S.LEDGER_PATH, "") is None


def test_the_model_is_told_what_landed_means_where_it_answers(isolated, monkeypatch, tmp_path):
    """Three places, by when they are read. The template says how a clause is
    judged, because that shapes the turn's own report. What `landed` means is
    said by `automod_land`'s result — the last thing read before the turn ends
    — and by the finalizer's own prompt, which is read as the object is
    written; neither costs the length-bounded template a character."""
    import inspect
    from agent_mcp import automod as T
    flat = " ".join(I.PROMPT.split())
    assert "`not_met` means the change does not satisfy it, never that it is not promoted yet" in flat
    assert "`landed` is TRUE" in inspect.getsource(T._land_detached)

    _write_item(isolated, 77)
    seen: dict = {}

    async def turn(prompt, **kw):
        seen.update(kw)
        return {"text": "SPAWNED: none\n", "session_id": "s77", "stop_reason": "stop",
                "num_turns": 3, "errors": [], "structured": None, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item({"structured_outcome": True})))
    finalizer = " ".join(str(seen["final_schema_prompt"]).split())
    assert "`landed` is true if you called automod_land on a passed gate" in finalizer
    assert "no reason for `landed: false`, `not_met` or `rejected`" in finalizer
    assert "neither fits a round you landed with every clause met" in finalizer


# ── #5203: a `landed: true` whose only support was a landing marker ─────────
#
# The fixture this file already has redirects `S.ROUNDS_DIR`, `S.LEDGER_PATH` and
# `read_current`, so a marker can be written and killed here exactly as
# `round.land` does it on disk.

#: #5077's round: its land died mid-commit, leaving `land.log` and no
#: `land.running`, and its `backlog_implement` row still reads
#: `landed: true, acceptance: met` with no `landed_mismatch`.
MARKER_ONLY_ROUND = "SM_20261210_162729"

#: #4276's marker pid — `rounds/SM_20261124_152419/land.running` still on disk
#: with a pid that has been gone since 2026-11-24T15:50:50Z.
DEAD_LAND_PID = 1207562


def _write_land_marker(round_id: str, pid: int) -> None:
    """A `land.running` marker in the shape `round.land` writes it."""
    p = Path(S.ROUNDS_DIR) / round_id / "land.running"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"pid": pid, "started_at": 1795535450.05,
                             "started_iso": "2026-11-24T15:50:50Z", "by": "round.land"}),
                 encoding="utf-8")


def _marker_alive(monkeypatch, alive: bool) -> None:
    """One knob for both marker liveness reads, so a claim cannot be green to
    the turn-time support and demoted by a stricter reader."""
    monkeypatch.setattr(S, "land_in_progress",
                        lambda rid: {"pid": DEAD_LAND_PID} if alive else None)
    monkeypatch.setattr(S, "_vault_land_marker_live", lambda rec: alive)


def _green_implement_row(item_id: int, round_id: str, surface: str = "code",
                         ledger=None, *, flattened: bool = False) -> dict:
    """The finalizer's row for a turn that reported `landed: true`, in the
    shape production writes: the outcome NESTED (`autocode.py` puts
    `"outcome": outcome` on the row) with only its siblings flattened.
    `flattened=True` is the other spelling, which one node pins still readable.
    """
    claim = {"landed": True, "acceptance": "met", "vault_commits": []}
    row = {"event": "backlog_implement", "item_id": item_id, "phase": "finished",
           "round_id": round_id, "surface": surface, "outcome_landing_mismatch": ""}
    row.update({f"outcome_{k}": v for k, v in claim.items()} if flattened
               else {"outcome": claim})
    S.append_event(row, path=ledger or S.LEDGER_PATH)
    return row


def _rows(event: str, ledger=None) -> list[dict]:
    return [e for e in B._reverify_rows(ledger or S.LEDGER_PATH)
            if e.get("event") == event]


def test_the_stamp_reaches_the_ledger_row_the_finalizer_writes(isolated):
    """Clause 1's stamp where a later reader looks for it: the finalizer nests
    the outcome it was given, so the retraction-ready state rides on the ledger
    row and not only in the turn's return value."""
    out, mismatch = B.reconcile_outcome_landing(
        {"landed": True, "acceptance": "met"}, round_id=MARKER_ONLY_ROUND,
        item_id=5077, surface="code", events=[], landing_seen=True)
    assert out is not None, out
    S.append_event({"event": "backlog_implement", "item_id": 5077,
                    "phase": "finished", "round_id": MARKER_ONLY_ROUND,
                    "surface": "code", "outcome": out,
                    "outcome_landing_mismatch": mismatch}, path=S.LEDGER_PATH)
    row = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "backlog_implement"][-1]
    assert B._landing_claim_of(row)["landing_unconfirmed"] == MARKER_ONLY_ROUND, row


def test_the_flattened_spelling_of_a_green_claim_is_still_read(isolated, monkeypatch):
    """A row that carries its claim flattened instead of nested must not make
    the reader blind to it (#1527: two spellings, one reader)."""
    _write_land_marker(MARKER_ONLY_ROUND, DEAD_LAND_PID)
    _green_implement_row(5077, MARKER_ONLY_ROUND, flattened=True)
    _marker_alive(monkeypatch, False)
    decision = B.outcome_landing_reverify(5077, ledger=S.LEDGER_PATH)
    assert decision is not None and decision["retracted_landed"] is True, decision


def test_a_landed_claim_supported_only_by_a_marker_is_stamped_not_silenced():
    """Clause 1: `landing_seen` true and the surface's landing lookup empty
    keeps `landed: true` and stamps `landing_unconfirmed` naming the round id."""
    out, mismatch = B.reconcile_outcome_landing(
        {"landed": True, "acceptance": "met", "vault_commits": []},
        round_id=MARKER_ONLY_ROUND, item_id=5077, surface="code", events=[],
        landing_seen=True)
    assert out is not None, out
    assert out["landed"] is True, out
    assert out["landing_unconfirmed"] == MARKER_ONLY_ROUND, out
    assert "landed_mismatch" not in out, out
    assert mismatch == "", mismatch


def test_a_marker_backed_claim_with_a_landing_row_is_still_untouched():
    """The stamp is only for a claim the ledger cannot see: one `promoted` row
    for the round, and the outcome comes back byte-identical."""
    outcome = {"landed": True, "acceptance": "met"}
    rows = [{"event": "promoted", "round_id": MARKER_ONLY_ROUND, "settled": True}]
    out, mismatch = B.reconcile_outcome_landing(
        outcome, round_id=MARKER_ONLY_ROUND, item_id=5077, surface="code",
        events=rows, landing_seen=True)
    assert out is outcome, out
    assert B.LANDING_UNCONFIRMED not in out, out
    assert mismatch == "", mismatch


def test_the_no_marker_arm_still_produces_the_same_landed_mismatch_text():
    """Clause 1's second half: with `landing_seen` false and no landing row the
    demotion text is the one this function produced before #5203, unchanged, and
    the claim is flipped to `landed: False` — no stamp on that path."""
    out, mismatch = B.reconcile_outcome_landing(
        {"landed": True, "acceptance": "met"}, round_id=MARKER_ONLY_ROUND,
        item_id=5077, surface="code", events=[], landing_seen=False)
    assert out is not None, out
    assert out["landed"] is False, out
    assert B.LANDING_UNCONFIRMED not in out, out
    assert mismatch == (
        f"self-report claimed `landed: true` but round {MARKER_ONLY_ROUND} "
        f"(surface code) has no {'/'.join(B.CODE_LANDING_EVENTS)} ledger row "
        f"and no landing in flight"), mismatch
    assert out["landed_mismatch"] == mismatch, out


def test_a_dead_marker_and_no_landing_row_demotes_the_standing_claim(isolated, monkeypatch):
    """Clauses 3 and 4: a reader taking an item id re-runs the marker/pid read
    and the surface's landing lookup, and appends EXACTLY ONE ledger row naming
    the round and the dead pid — read back from a temp ledger."""
    _write_land_marker(MARKER_ONLY_ROUND, DEAD_LAND_PID)
    _green_implement_row(5077, MARKER_ONLY_ROUND)
    _marker_alive(monkeypatch, False)          # the land process died mid-commit

    decision = B.outcome_landing_reverify(5077, ledger=S.LEDGER_PATH)
    assert decision is not None, "a green claim with no landing row must be retracted"
    assert decision["item_id"] == 5077, decision
    assert decision["round_id"] == MARKER_ONLY_ROUND, decision
    assert decision["dead_pid"] == DEAD_LAND_PID, decision
    assert decision["landed"] is False, decision
    assert decision["retracted_landed"] is True, decision
    assert decision["retracted_acceptance"] == "met", decision
    assert MARKER_ONLY_ROUND in decision["landed_mismatch"], decision
    assert str(DEAD_LAND_PID) in decision["landed_mismatch"], decision

    rows = _rows(B.LANDING_REVERIFY_EVENT)
    assert len(rows) == 1, rows
    assert rows[0]["item_id"] == 5077 and rows[0]["round_id"] == MARKER_ONLY_ROUND
    assert rows[0]["dead_pid"] == DEAD_LAND_PID, rows[0]
    assert rows[0]["retracted_landed"] is True, rows[0]

    # Idempotent: touching the item again must not write a second retraction.
    assert B.outcome_landing_reverify(5077, ledger=S.LEDGER_PATH) is None
    assert len(_rows(B.LANDING_REVERIFY_EVENT)) == 1, _rows(B.LANDING_REVERIFY_EVENT)


@pytest.mark.parametrize("why", ["live marker", "no marker", "a landing row"])
def test_the_reader_appends_nothing_when_anything_still_backs_the_claim(
        isolated, monkeypatch, tmp_path, why):
    """Clause 3's other arms: a live marker, an absent marker (the normal state
    of every round that finished), or any landing row — no row, no demotion."""
    if why != "no marker":
        _write_land_marker(MARKER_ONLY_ROUND, DEAD_LAND_PID)
    if why == "a landing row":
        S.append_event({"event": "promoted", "round_id": MARKER_ONLY_ROUND,
                        "settled": True}, path=S.LEDGER_PATH)
    _green_implement_row(5077, MARKER_ONLY_ROUND)
    _marker_alive(monkeypatch, why == "live marker")

    assert B.outcome_landing_reverify(5077, ledger=S.LEDGER_PATH) is None
    assert _rows(B.LANDING_REVERIFY_EVENT) == []


def test_the_path_that_next_touches_a_landed_item_writes_the_retraction(
        isolated, monkeypatch):
    """Clause 4: the demotion is written by the sweep that reads landed/closed
    items' landings, not only as prose in the item body."""
    _write_land_marker(MARKER_ONLY_ROUND, DEAD_LAND_PID)
    _green_implement_row(5077, MARKER_ONLY_ROUND)
    _marker_alive(monkeypatch, False)
    items = B.BACKLOG_DIR / "items"
    items.mkdir(exist_ok=True)

    B._settled_after_reverify(S.LEDGER_PATH)
    assert len(_rows(B.LANDING_REVERIFY_EVENT)) == 1, _rows(B.LANDING_REVERIFY_EVENT)
