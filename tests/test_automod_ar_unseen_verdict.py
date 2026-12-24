"""A turn that ended before its gate's verdict, and what the next round is told.

Two findings of the 2026-12-23 autocode review, both about the same shape — the
gate refusing AFTER its implement turn had ended (50 of 51 reaper-abandoned
rounds that week):

  * a clean `stop` with the gate in flight was read as `spent` when that gate
    refused at a non-review rung, while a `turn_timeout` was `incomplete` — so
    stopping was punished and the Inner Voice rail kept turns polling a running
    gate until the clock cut them (finding 5);
  * the `incomplete` re-offer carried only the branch name, so the next round
    was told "ran out of clock" and re-gated the same failure (finding 2;
    #5328's second round re-paid 4282 s for one test node).
"""

from __future__ import annotations

import pytest

from app.harness import turn_guards as TG
from app.inner_voice import guards as G
from scripts.automod import backlog as B, state as S
from workers.sources import autocode as I


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    return S.LEDGER_PATH


def _row(rec: dict, ts: float) -> None:
    S.append_event({**rec, "ts": ts}, path=S.LEDGER_PATH)


def _round(item_id: int, rid: str, *, stop: str, gate: dict, gate_after_turn: bool) -> None:
    _row({"event": "backlog_implement", "item_id": item_id, "phase": "started"}, 1000.0)
    finished = {"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                "round_id": rid, "stop_reason": stop, "session_id": "s1"}
    gate_row = {"event": "gate", "round_id": rid, "ok": False, **gate}
    if gate_after_turn:
        _row(finished, 2000.0)
        _row(gate_row, 3000.0)
    else:
        _row(gate_row, 1500.0)
        _row(finished, 2000.0)


TESTS_RED = {"rung": "tests", "detail": "1 of 1 failure(s) are new in this round",
             "new_failures": ["tests/test_x.py::test_y"]}


def test_a_stop_whose_gate_refused_after_it_ended_is_not_spent():
    _round(7, "SM_A", stop="stop", gate=TESTS_RED, gate_after_turn=True)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[7]
    assert verdict == "incomplete", (verdict, detail)
    assert "never saw the verdict" in detail
    assert "`automod/SM_A` (pass it as from_branch)" in detail
    assert "refused at the `tests` rung" in detail and "tests/test_x.py::test_y" in detail


def test_a_stop_that_saw_its_refusal_is_still_spent():
    """The author read the verdict and stopped: that is a judgment, unchanged."""
    _round(7, "SM_A", stop="stop", gate=TESTS_RED, gate_after_turn=False)
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "spent"


def test_the_unseen_rule_shares_the_incomplete_budget():
    """Once, like a budget death: a second unseen refusal on the same item spends it."""
    _round(7, "SM_A", stop="stop", gate=TESTS_RED, gate_after_turn=True)
    _row({"event": "backlog_implement", "item_id": 7, "phase": "started"}, 4000.0)
    _row({"event": "backlog_implement", "item_id": 7, "phase": "finished", "round_id": "SM_B",
          "stop_reason": "stop", "session_id": "s2"}, 5000.0)
    _row({"event": "gate", "round_id": "SM_B", "ok": False, **TESTS_RED}, 6000.0)
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "spent"


def test_a_resume_turn_that_saw_the_refusal_moves_the_turn_end():
    """The reaper's resume of the author session (`round_resume_finished`) is the
    round's latest turn end: a refusal before it was seen."""
    _round(7, "SM_A", stop="stop", gate=TESTS_RED, gate_after_turn=True)
    _row({"event": "round_resume_finished", "round_id": "SM_A", "item_id": 7}, 3500.0)
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "spent"


def test_an_external_or_review_refusal_keeps_its_own_branch():
    _round(7, "SM_A", stop="stop", gate_after_turn=True,
           gate={"rung": "review", "review_retry": True, "review_attempt": 1,
                 "review_findings": "clause 2 has no test"})
    assert B.implement_outcomes(S.LEDGER_PATH)[7][0] == "review_retry"


def test_a_timeout_reoffer_carries_the_review_findings_and_the_branch():
    """Before: `incomplete: the turn ran out of clock before reaching a verdict;
    its work is on branch ...` — the findings were decided away by the order of
    the branches (`incomplete` is checked before `review_retry`)."""
    _round(7, "SM_A", stop="turn_timeout", gate_after_turn=True,
           gate={"rung": "review", "review_retry": True, "review_attempt": 1,
                 "detail": "review: 1 met of 2", "review_findings": "clause 2 has no test"})
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[7]
    assert verdict == "incomplete"
    assert "ran out of clock" in detail
    assert "review findings: clause 2 has no test" in detail
    assert "pass it as from_branch" in detail


def test_the_incomplete_banner_says_from_branch_and_to_answer_the_gate():
    _round(7, "SM_20261220_012644", stop="turn_timeout", gate=TESTS_RED, gate_after_turn=True)
    reason = B.reoffer_reason(S.LEDGER_PATH, 7)
    banner = " ".join(I._reoffer_block(reason).split())
    assert 'from_branch="automod/SM_20261220_012644"' in banner, banner
    assert "fix what that gate named before anything else" in banner
    assert "tests/test_x.py::test_y" in banner


# --------------------------------------------------------------------------
# The rail stands down while a gate runs
# --------------------------------------------------------------------------

def test_gate_running_is_read_off_the_gate_tools_answers():
    assert G.gate_running_after("automod_gate", '{"gate_started": "SM_A", "pid": 1}', False)
    assert G.gate_running_after("mcp__lloyd-mcp__automod_gate_wait",
                                '{"running": true, "round_id": "SM_A"}', False)
    assert not G.gate_running_after("automod_gate_wait",
                                    '{"running": false, "verdict": "FAILED at tests"}', True)
    assert not G.gate_running_after("automod_abort", "{}", True)
    assert G.gate_running_after("Bash", "running: true", True), "other tools leave it alone"


def test_a_stall_rescue_with_a_gate_running_never_says_gate_again():
    text = G.stall_rescue_content(unattended=True, round_open=True, gate_running=True)
    assert text == G.UNATTENDED_GATE_RUNNING_CONTENT
    assert "call automod_gate," not in text and "automod_gate_wait" in text
    assert G.stall_rescue_content(unattended=True, round_open=True) == \
        G.UNATTENDED_ROUND_OPEN_CONTENT


@pytest.mark.parametrize("gate_answer,expect_nudge", [
    ('{"gate_started": "SM_A", "pid": 1}', False),
    ('{"running": true, "round_id": "SM_A", "elapsed_s": 300}', False),
    ('{"running": false, "verdict": "FAILED at tests", "gate_finished": true}', True),
])
def test_the_round_open_guard_stands_down_while_the_gate_runs(monkeypatch, gate_answer,
                                                               expect_nudge):
    """A turn that stops with its gate in flight is let go: the reaper lands a
    pass and resumes the session with a refusal. One whose gate has reported is
    still told the round is open."""
    import asyncio

    from app import usage_store
    from app.harness.hooks import HookRegistry
    monkeypatch.setattr(usage_store, "record_inner_voice_observation", lambda **kw: 1)
    chat: list = []
    hooks = HookRegistry()
    TG.install_turn_guards(hooks, session_id="20261224_120000_autocode_ab12", turn_id="t1",
                           platform="worker", source="autocode", chat_messages_handle=chat)

    def run(evt):
        asyncio.new_event_loop().run_until_complete(hooks.fire_on_event(evt))
    run({"type": "tool_result", "name": "automod_start", "content": "{}", "is_error": False})
    run({"type": "tool_result", "name": "automod_gate", "content": gate_answer,
         "is_error": False})
    run({"type": "assistant_message", "text": "The gate is running.", "tool_calls": [],
         "iteration": 9})
    nudged = any(str(m.get("content") or "").endswith(G.UNATTENDED_ROUND_OPEN_CONTENT)
                 for m in chat)
    assert nudged is expect_nudge, chat
