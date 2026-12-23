"""Three ways an item sat on the board with nothing that would ever move it.

Measured on the live board 2026-12-23, with the pool idle and autocode logging
"nothing ready: no confirmed item in the implement pool" for hours:

1. **Contractless confirmations.** 23 items in `up_next`, each confirmed by a triage
   verdict whose `acceptance` was empty — 21 with no clause either (the finalizer's
   `check` read `PLACEHOLDER`, `class`, `see check`, `none`, `:`), two (#4950, #5301)
   with clauses but no prose. `ready_confirmed` refused all 23, `desired_statuses`
   filed them `up_next` anyway, and triage counted them read. `has_contract` is now
   the one predicate; `retriage_contractless_confirmations` sends the clause-less ones
   back through triage; the triage writer refuses to record one.
2. **Self-deferral.** #4652, #4988, #5329 landed with clauses "deferred to" their own
   id, so "close this when that closes" waited on itself. `parse_outcome(self_id=)`
   drops the self id at the source; the close sweep and `desired_statuses` read a
   stored one as `not_met`, owed-check's decision.
3. **Carrier-guard refusals nothing retried.** Owed-check settled every human-only step
   on seven items and ruled them closed; the carrier guard refused because it did not
   read the item's own `owed_settled`, and nothing came back. A step this item's
   owed-check discharged no longer needs a carrier, and `retry_carrier_refused_closes`
   retries the refused close.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, owed as O, state as S
from workers.sources import autotriage as AT

NOW = time.time()


def _clear():
    S._rows_cache.clear()
    S._rows_reads.clear()
    if hasattr(B, "_clear_caches"):
        B._clear_caches()


@pytest.fixture()
def board(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    ledger = tmp_path / "state" / "promotions.jsonl"
    ledger.parent.mkdir()
    ledger.write_text("", encoding="utf-8")
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", ledger)
    monkeypatch.setattr(B, "implement_claimed_ids", lambda: set())
    monkeypatch.setattr(B, "triage_claimed_ids", lambda: set())
    monkeypatch.setattr(O, "CITE_ROOTS", {"vault": tmp_path / "no-vault",
                                          "repo": tmp_path / "no-repo"})
    monkeypatch.setattr(O, "_cite_revision", lambda: "")
    _clear()
    yield d, ledger
    _clear()


def write_item(d: Path, item_id: int, *, status="up_next", tags=("backlog",), extra=None) -> Path:
    fm = {"type": "backlog", "segment": "backlog", "status": status, "priority": "medium",
          "board": "lloyd", "blocked": False, "assigned": False, "tags": list(tags),
          "created": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()}
    fm.update(extra or {})
    path = d / f"{item_id}-item-{item_id}.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# Item {item_id}\n\n"
                    "Body.\n", encoding="utf-8")
    return path


_TICK = [0]


def rows(ledger: Path, *events: dict) -> None:
    """Append rows in order; every row gets a later `ts` than any written before it."""
    with ledger.open("a", encoding="utf-8") as f:
        for e in events:
            _TICK[0] += 1
            f.write(json.dumps({"ts": e.pop("ts", NOW - 10_000 + _TICK[0]), **e}) + "\n")
    _clear()


def confirmed(item_id: int, *, acceptance="", clauses=(), check="grep -n x") -> dict:
    return {"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
            "verdict_source": "structured", "surface": "code", "check": check,
            "evidence": "measured", "acceptance": acceptance,
            "acceptance_clauses": list(clauses), "human_clauses": []}


def fm_of(path: Path) -> dict:
    return B._split_frontmatter(path.read_text(encoding="utf-8"))[0]


# ── 1. Contractless confirmations ──────────────────────────────────────────

def test_has_contract_counts_prose_or_clauses_and_nothing_else():
    assert B.has_contract({"acceptance": "The check no longer reproduces."})
    assert B.has_contract({"acceptance": "", "acceptance_clauses": ["x is true — tests/t.py"]})
    assert not B.has_contract({"acceptance": "", "acceptance_clauses": []})
    assert not B.has_contract({"acceptance": "  -> ", "acceptance_clauses": []})
    assert B.has_contract({"acceptance": ""}, {"acceptance_clauses": ["from front matter"]})


def test_the_reconciler_files_up_next_exactly_what_the_dispatcher_offers(board):
    """The disagreement itself: 23 items `up_next` that `ready_confirmed` refused."""
    d, ledger = board
    write_item(d, 1)  # prose contract
    write_item(d, 2)  # clauses, no prose (#4950's shape)
    write_item(d, 3)  # neither (#4668's shape)
    rows(ledger, confirmed(1, acceptance="The check passes."),
         confirmed(2, clauses=["clause one — tests/a.py", "clause two — tests/b.py"]),
         confirmed(3, check="PLACEHOLDER"))
    desired = B.desired_statuses(ledger)
    ready = {i.id for i, _ in B.ready_confirmed(ledger)}
    pool = {iid for iid, want in desired.items() if want[0] == B.IMPLEMENT_POOL_STATUS}
    assert ready == {1, 2}, ready
    assert pool == ready, (pool, ready)
    assert desired[3][0] == "draft" and "no contract" in desired[3][1], desired[3]


def test_a_contractless_confirmation_goes_back_through_triage_once_released(board):
    d, ledger = board
    # Self-filed, as most of the 23 were: quarantine must not swallow it on the way back.
    p = write_item(d, 3, tags=("backlog", "spawned-by-owed"))
    rows(ledger, confirmed(3, check="see check"))
    assert B.triaged_ids(ledger).get(3) == "confirmed"

    out = B.retriage_contractless_confirmations(ledger)
    _clear()
    assert [r["item_id"] for r in out] == [3]
    assert fm_of(p)["status"] == B.TRIAGE_POOL_STATUS
    mark = B.last_retriage(ledger, 3)
    assert mark["kind"] == B.CONTRACTLESS_RETRIAGE_KIND and mark["voided_check"] == "see check"
    assert 3 not in B.triaged_ids(ledger), "the mark voids the verdict"
    assert 3 not in B.confirmed_verdicts(ledger, with_archives=True)
    assert [i.id for i in B.triage_pool(ledger)[0]] == [3], "triage reads it again"
    # It is not a spent attempt's second life: that budget is untouched.
    assert B.retriage_counts(ledger).get(3, 0) == 0
    # And the second triage is told what was refused.
    assert "recorded no contract" in AT._retriage_line(mark)
    # Idempotent: the voided verdict leaves nothing to re-mark.
    assert B.retriage_contractless_confirmations(ledger) == []


def test_contractless_retriage_leaves_attempted_human_only_and_contracted_items_alone(board):
    d, ledger = board
    write_item(d, 4)
    write_item(d, 5)
    write_item(d, 6)
    rows(ledger, confirmed(4), confirmed(5, acceptance="human-only: needs sudo"),
         confirmed(6, acceptance="The check passes."),
         {"event": "backlog_implement", "item_id": 4, "phase": "started",
          "round_id": "SM_x", "slot": 0})
    assert B.retriage_contractless_confirmations(ledger, dry_run=True) == []


def test_a_third_contractless_confirmation_is_owed_a_decision_not_another_loop(board):
    d, ledger = board
    p = write_item(d, 7)
    for n in range(B.CONTRACTLESS_RETRIAGE_CAP):
        rows(ledger, confirmed(7), {"event": "backlog_retriage", "item_id": 7,
                                    "kind": B.CONTRACTLESS_RETRIAGE_KIND})
    rows(ledger, confirmed(7))
    out = B.retriage_contractless_confirmations(ledger)
    assert out == [{"item_id": 7, "capped": True, "attempts": B.CONTRACTLESS_RETRIAGE_CAP}]
    assert [e["kind"] for e in O.entries_of(fm_of(p))] == ["decide"]
    _clear()
    assert B.retriage_counts(ledger).get(7, 0) == 0


def test_triage_fills_the_prose_from_clauses_and_refuses_a_verdict_with_neither():
    structured = {"verdict": "confirmed", "surface": "code", "check": "c", "evidence": "e",
                  "acceptance": "", "acceptance_clauses": ["one — tests/a.py", "two — tests/b.py"],
                  "human_clauses": [], "spawned": []}
    parsed = AT.parse_verdict("", structured)
    assert parsed["acceptance"].startswith("(1) one") and "(2) two" in parsed["acceptance"]
    assert not AT.contractless_confirmation(parsed)

    bare = {**structured, "acceptance_clauses": [], "check": "PLACEHOLDER"}
    assert AT.contractless_confirmation(AT.parse_verdict("", bare))
    # The text block can still supply the contract the finalizer dropped.
    text = "VERDICT: confirmed\nSURFACE: code\nCHECK: c\nEVIDENCE: e\nACCEPTANCE: The check passes.\n"
    rescued = AT.parse_verdict(text, bare)
    assert rescued["source"] == "regex" and rescued["acceptance"] == "The check passes."
    # A non-confirmed verdict needs no contract.
    assert not AT.contractless_confirmation({**bare, "verdict": "stale"})


# ── 2. Self-deferral ───────────────────────────────────────────────────────

CLAUSES = ["grep -n stale_cite app/x.py finds nothing — tests/test_x.py",
           "the witness file is tracked at vault HEAD — tests/test_y.py"]


def _outcome(deferred_to, clause_deferred=()):
    return {"landed": True, "acceptance": "deferred", "summary": "s", "spawned": [],
            "deferred_to": list(deferred_to),
            "clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "e", "deferred_to": []},
                                {"clause": 2, "outcome": "deferred", "evidence": "e",
                                 "deferred_to": list(clause_deferred)}]}


def test_parse_outcome_drops_the_items_own_id_from_every_deferral():
    only_self = B.parse_outcome(_outcome([5329], [5329]), self_id=5329)
    assert only_self["deferred_to"] == [] and only_self["acceptance"] == "not_met"
    mixed = B.parse_outcome(_outcome([5329, 77], [5329]), self_id=5329)
    assert mixed["deferred_to"] == [77] and mixed["acceptance"] == "deferred"
    # Without a self id nothing changes (every other caller).
    assert B.parse_outcome(_outcome([5329]))["deferred_to"] == [5329]


def test_a_stored_self_only_deferral_is_owed_checks_decision(board, monkeypatch):
    d, ledger = board
    monkeypatch.setattr(B, "items_with_unfinished_rounds", lambda *a, **k: set())
    write_item(d, 4652, status="draft",
               extra={B.LANDED_MARKER: "abc123", "acceptance_clauses": CLAUSES})
    write_item(d, 4873, status="draft",
               extra={B.LANDED_MARKER: "def456", "acceptance_clauses": CLAUSES})
    write_item(d, 4877, status="up_next")
    rows(ledger, confirmed(4652, acceptance="A."), confirmed(4873, acceptance="B."),
         {"event": "backlog_implement", "item_id": 4652, "phase": "started", "round_id": "SM_a"},
         {"event": "backlog_implement", "item_id": 4652, "phase": "finished", "round_id": "SM_a",
          "outcome": _outcome([4652], [4652])},
         {"event": "promoted", "item_id": 4652, "round_id": "SM_a", "commit": "abc123"},
         {"event": "item_landed", "item_id": 4652, "closed": False, "acceptance": "deferred",
          "commit": "abc123", "reason": "the round deferred the acceptance check to #4652"},
         {"event": "backlog_implement", "item_id": 4873, "phase": "started", "round_id": "SM_b"},
         {"event": "backlog_implement", "item_id": 4873, "phase": "finished", "round_id": "SM_b",
          "outcome": _outcome([4877])},
         {"event": "promoted", "item_id": 4873, "round_id": "SM_b", "commit": "def456"},
         {"event": "item_landed", "item_id": 4873, "closed": False, "acceptance": "deferred",
          "commit": "def456", "reason": "the round deferred the acceptance check to #4877"})
    desired = B.desired_statuses(ledger)
    status, why, owed = desired[4652]
    assert (status, owed) == ("draft", True) and "only to this item itself" in why, desired[4652]
    # A real handoff still waits on the other item.
    assert "waiting on other items" in desired[4873][1], desired[4873]


# ── 3. Carrier-guard refusals ──────────────────────────────────────────────

def step(item_id: int) -> str:
    """One step per item: items naming the same step carry it for each other."""
    return f"Post-landing only: the nightly run for #{item_id} must not go red."


def _carrier(d, item_id, settled=None, owed=None):
    extra = {"human_clauses": [step(item_id)]}
    if settled is not None:
        extra[O.SETTLED_KEY] = settled
    if owed is not None:
        extra["owed"] = owed
    return write_item(d, item_id, status="draft", extra=extra)


def test_a_step_this_items_owed_check_discharged_needs_no_carrier(board):
    d, _ = board

    def settled(iid, outcome="settled", evidence="measured green on 2026-12-09"):
        return {"what": step(iid), "outcome": outcome, "at": "2026-12-10T00:00:00Z",
                **({"evidence": evidence} if evidence else {})}

    def uncarried(iid, rows_):
        p = _carrier(d, iid, rows_)
        return O.uncarried_human_steps(fm_of(p), path=p)

    assert uncarried(1, [settled(1)]) == []
    assert uncarried(5, [settled(5, "ruling", "decided: no")]) == []
    # #3812's shape: never an owed entry, so nothing discharged it.
    assert uncarried(2, None) == [step(2)]
    # A bare word is not a discharge, and a later `work` re-arms the step.
    assert uncarried(3, [settled(3, evidence="")]) == [step(3)]
    assert uncarried(4, [settled(4), settled(4, "work", "not armed yet")]) == [step(4)]


def test_a_refused_close_is_retried_once_the_guard_would_allow_it(board):
    d, ledger = board
    def settled(iid):
        return [{"what": step(iid), "outcome": "settled", "at": "2026-12-10T00:00:00Z",
                 "evidence": "measured"}]
    ok = _carrier(d, 4988, settled(4988))
    still_owed = _carrier(d, 4989, settled(4989),
                          owed=[{"what": "another check", "kind": "check"}])
    unsettled = _carrier(d, 4808)

    def refused(iid):
        return {"event": "owed_check", "item_id": iid, "session_id": f"s{iid}",
                "summary": "settled; close", "result": {"carrier_guard": [step(iid)]}}
    rows(ledger, refused(4988), refused(4989), refused(4808),
         {"event": "owed_check", "item_id": 1, "result": {"carrier_guard": []}})

    out = O.retry_carrier_refused_closes(ledger)
    assert [(r["item_id"], r["closed"]) for r in out] == [(4988, True)], out
    assert fm_of(ok)["status"] == "done" and fm_of(ok)["closed_by"] == "owed-check"
    assert fm_of(still_owed)["status"] == "draft", "owed-check still has a question there"
    assert fm_of(unsettled)["status"] == "draft", "the guard still holds an unsettled step"
