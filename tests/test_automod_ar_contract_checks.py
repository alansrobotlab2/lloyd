"""A confirmation's contract is checked before it enters `up_next`.

The 2026-12-23 triage review: clause count no longer predicts whether a round
lands, scope does (small 68% promoted, medium 56%, large 37%), and triage had
no capacity figure; a clause with no pointer the grader can check was
downgraded from `met` to `partial` 130 times; and a re-triage mostly re-issued
the contract its round had failed. `autotriage.contract_defects` names those
three, and `_repair_contract` hands the verdict back once in the same session.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import _common as C
from workers.sources import autotriage as M


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    S.ledger_rows_reset()
    B._derived_cache.clear()
    return d


class _Item:
    def __init__(self, payload=None):
        self.payload = payload or {}


def write_item(d, item_id, *, size=None, tags=("backlog",)):
    created = (datetime.now(timezone.utc) - timedelta(days=50)).isoformat()
    fm = {"status": "draft", "priority": "medium", "created": created, "board": "lloyd",
          "tags": list(tags)}
    if size:
        fm.update({"size": size, "worth": "medium"})
    (d / f"{item_id}-item.md").write_text(
        f"---\n{yaml.dump(fm)}---\n\n# Item {item_id}\n\nDo it.\n", encoding="utf-8")


def _block(clauses, size="small", verdict="confirmed"):
    numbered = "\n".join(f"{n}. {c}" for n, c in enumerate(clauses, 1))
    return (f"...analysis...\n\nVERDICT: {verdict}\nSURFACE: code\nSIZE: {size}\n"
            f"CHECK: grep -n foo\nEVIDENCE: still there.\nACCEPTANCE: foo is gone\n"
            f"ACCEPTANCE_CLAUSES:\n{numbered}\nHUMAN_CLAUSES: none\nSPAWNED: none\n")


def _turns(*texts):
    async def fake(prompt, **kw):
        fake.calls.append({"prompt": prompt, **kw})
        text = texts[min(len(fake.calls), len(texts)) - 1]
        if isinstance(text, Exception):
            raise text
        return {"text": text, "session_id": "sess_1", "stop_reason": "stop",
                "num_turns": 7, "errors": []}
    fake.calls = []
    return fake


def _triage_row():
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "backlog_triage"][-1]


# ── the pure checks ─────────────────────────────────────────────────────────

def test_untestable_clauses():
    clauses = ["a retry fires once — tests/test_workers_pool.py",
               "the node passes: tests/test_x.py::test_a",
               "test_the_thing_holds passes in tests/test_y.py",
               "the card renders — web/src/components/Card.test.tsx",
               "post-landing",
               B._RED_TREE_NO_ESCAPE,
               "the docs say so — architecture/backlog.md"]
    assert B.untestable_clauses(clauses, "code") == [5]
    assert B.untestable_clauses(["post-landing"], "vault") == []
    assert B.untestable_clauses(["post-landing"], "external") == []


def test_reissued_contract():
    old = ["The retry fires once — tests/a.py", "the log says so — tests/b.py"]
    assert B.reissued_contract(["the log says so - tests/b.py", "the retry fires once — tests/a.py"], old)
    assert not B.reissued_contract(["the retry fires once — tests/a.py"], old)
    assert not B.reissued_contract([], [])


def test_stated_size_reads_the_last_block_and_does_not_swallow_a_field():
    text = _block(["x — tests/test_x.py"], size="large")
    assert M._stated_size(text) == "large"
    parsed = M.parse_verdict(text)
    assert parsed["surface"] == "code" and parsed["check"] == "grep -n foo"
    assert M._stated_size("VERDICT: stale\nSIZE: none\n") == ""


def test_contract_defects_names_each_check(isolated):
    write_item(isolated, 7, size="large")
    item = B.item_by_id(7)
    good = M.parse_verdict(_block(["x — tests/test_x.py"]))
    assert [d["code"] for d in M.contract_defects(good, item, ledger=S.LEDGER_PATH,
                                                  size_stated="small")] == []
    # The sweep's size stands when the turn states none.
    assert [d["code"] for d in M.contract_defects(good, item, ledger=S.LEDGER_PATH)] == ["large"]
    bad = M.parse_verdict(_block(["x — tests/test_x.py", "post-landing"]))
    assert [d["code"] for d in M.contract_defects(bad, item, ledger=S.LEDGER_PATH,
                                                  size_stated="small")] == ["untestable"]
    stale = {**bad, "verdict": "stale"}
    assert M.contract_defects(stale, item, ledger=S.LEDGER_PATH) == []


def _retriaged(iid, previous, *, external=False):
    S.append_event({"event": "backlog_implement", "item_id": iid, "phase": "started",
                    "round_id": "SM_1", "ts": 10.0}, path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": "SM_1", "rung": "preflight" if external else "tests",
                    "ok": False, "ts": 11.0,
                    **({"external_blocker": "dirty"} if external else {})}, path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_retriage", "item_id": iid, "round_id": "SM_1", "ts": 12.0,
                    B.RETRIAGE_PREVIOUS_CLAUSES_KEY: previous}, path=S.LEDGER_PATH)


def test_a_reissued_contract_is_a_defect_unless_the_failure_was_external(isolated):
    write_item(isolated, 7)
    clauses = ["x — tests/test_x.py", "y — tests/test_y.py"]
    _retriaged(7, clauses)
    parsed = M.parse_verdict(_block(clauses))
    codes = [d["code"] for d in M.contract_defects(parsed, B.item_by_id(7), ledger=S.LEDGER_PATH,
                                                   size_stated="small")]
    assert codes == ["reissued"]
    write_item(isolated, 8)
    S.ledger_rows_reset()
    B._derived_cache.clear()
    S.LEDGER_PATH.unlink()
    _retriaged(8, clauses, external=True)
    assert M.contract_defects(parsed, B.item_by_id(8), ledger=S.LEDGER_PATH,
                              size_stated="small") == []


# ── the hand-back ───────────────────────────────────────────────────────────

def test_an_untestable_contract_is_handed_back_in_the_same_session(isolated, monkeypatch):
    write_item(isolated, 7)
    fake = _turns(_block(["foo is gone — tests/test_foo.py", "post-landing"]),
                  _block(["foo is gone — tests/test_foo.py"]))
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(M.execute(_Item({"max_turns": 90})))
    assert out["verdict"] == "confirmed"
    assert len(fake.calls) == 2
    second = fake.calls[1]
    assert second["session_id"] == "sess_1", "the follow-up is the same session"
    assert "clause(s) 2 name no test file" in second["prompt"]
    assert second["final_schema"] is B.TRIAGE_VERDICT_SCHEMA
    row = _triage_row()
    assert row["acceptance_clauses"] == ["foo is gone — tests/test_foo.py"]
    assert row["contract_defects"] == ["untestable"]
    assert row["contract_repaired"] is True and row["contract_defects_after"] == []
    assert row["num_turns"] == 14


def test_a_failed_hand_back_records_the_original_verdict(isolated, monkeypatch):
    write_item(isolated, 7)
    fake = _turns(_block(["foo is gone", "bar is gone"]), RuntimeError("engine down"))
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(M.execute(_Item({"max_turns": 90})))
    assert out["verdict"] == "confirmed"
    row = _triage_row()
    assert row["acceptance_clauses"] == ["foo is gone", "bar is gone"]
    assert row["contract_repaired"] is False and "engine down" in row["contract_repair_error"]
    assert row["contract_defects_after"] == ["untestable"]


def test_a_large_item_is_asked_for_a_slice_and_may_retire_instead(isolated, monkeypatch):
    write_item(isolated, 7)
    retire = ("VERDICT: stale\nSURFACE: code\nSIZE: none\nCHECK: c\nEVIDENCE: not worth a round\n"
              "ACCEPTANCE: none\nACCEPTANCE_CLAUSES: none\nHUMAN_CLAUSES: none\nSPAWNED: none\n")
    fake = _turns(_block(["foo is gone — tests/test_foo.py"], size="large"), retire)
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(M.execute(_Item({"max_turns": 90})))
    assert "sized `large`" in fake.calls[1]["prompt"]
    assert out["verdict"] == "stale"
    row = _triage_row()
    assert row["contract_defects"] == ["large"] and row["contract_defects_after"] == []


def test_the_switch_turns_the_hand_back_off(isolated, monkeypatch):
    write_item(isolated, 7)
    fake = _turns(_block(["foo is gone"]))
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    asyncio.run(M.execute(_Item({"max_turns": 90, "contract_repair": False})))
    assert len(fake.calls) == 1
    row = _triage_row()
    assert row["contract_defects"] == ["untestable"] and row["contract_repaired"] is False


def test_a_clean_contract_costs_no_second_turn(isolated, monkeypatch):
    write_item(isolated, 7)
    fake = _turns(_block(["foo is gone — tests/test_foo.py"]))
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    asyncio.run(M.execute(_Item({"max_turns": 90})))
    assert len(fake.calls) == 1
    row = _triage_row()
    assert "contract_defects" not in row and row["size_stated"] == "small"


def test_no_hand_back_without_time_left(isolated, monkeypatch):
    write_item(isolated, 7)
    monkeypatch.setattr(C, "turn_timeout_for", lambda source, default=3600.0: 60.0)
    out = asyncio.run(M._repair_contract(B.item_by_id(7), "s", [{"code": "large", "say": "x"}],
                                         turn_started=__import__("time").monotonic()))
    assert "no time left" in out["error"]


# ── the capacity figure ─────────────────────────────────────────────────────

def test_the_origin_carries_a_measured_capacity_line(isolated):
    write_item(isolated, 7)
    for k, secs in enumerate((900.0, 1500.0, 1800.0)):
        rid = f"SM_{k}"
        base = 1000.0 * (k + 1)
        S.append_event({"event": "gate", "round_id": rid, "rung": "preflight", "ok": True,
                        "ts": base, "seconds": 1.0}, path=S.LEDGER_PATH)
        S.append_event({"event": "gate", "round_id": rid, "rung": "tests", "ok": True,
                        "ts": base + secs - 10, "detail": "ran"}, path=S.LEDGER_PATH)
        S.append_event({"event": "gate", "round_id": rid, "rung": "review", "ok": True,
                        "ts": base + secs}, path=S.LEDGER_PATH)
    origin = M.render_prompt(B.item_by_id(7), ledger=S.LEDGER_PATH).split("</origin>", 1)[0]
    assert "capacity: an implement round has" in origin
    assert "median 25 min" in origin and "over the last 3 full gates" in origin
    flat = " ".join(M.PROMPT.split())
    assert "Size the contract to one round, not to the clause cap." in flat
    assert "SIZE: <if confirmed: small|medium|large" in M.PROMPT


def test_no_gate_history_no_capacity_line(isolated):
    write_item(isolated, 7)
    origin = M.render_prompt(B.item_by_id(7), ledger=S.LEDGER_PATH).split("</origin>", 1)[0]
    assert "capacity:" not in origin


def test_items_filed_by_the_first_turn_stay_claimed_after_a_hand_back(isolated, monkeypatch):
    write_item(isolated, 7)
    first = _block(["foo is gone"]).replace("SPAWNED: none", "SPAWNED: #9")
    fake = _turns(first, _block(["foo is gone — tests/test_foo.py"]))
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    asyncio.run(M.execute(_Item({"max_turns": 90})))
    row = _triage_row()
    assert 9 in (row["spawned"] + row["merged"] + row["spawned_unverified"])
