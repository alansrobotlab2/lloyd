"""The review rung reads the verdicts it already paid for (2026-12-24, finding 1).

The gate's client hung up at `REVIEW_TIMEOUT_S` while the grader was inside a long
Bash test run; the backend kept the turn going, and in 34 of 35 timed-out grades of
the nine days to 2026-12-24 the grader's session file went on to hold a complete
structured verdict nobody read. These nodes pin: the clock is kept apart from the
SSE stream, a timeout is followed by a bounded read of the session file, a verdict
found there is the answer, and a timeout that stands is reported as one and counted
on its head. Nothing here reaches a network: `_post_stream` and `cancel_grader` are
replaced, and the session files live under `tmp_path`.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from scripts.automod import gate as G, review as RV

STRUCTURED = {"premise": "sound", "summary": "5 met",
              "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "app/x.py",
                           "evidence_line": 1, "test_node_id": "tests/test_x.py::test_it",
                           "how_verified": "ran", "note": "ran it"}],
              "test_honesty": [], "seams_unverified": []}


def _session(tmp_path: Path, sid: str, *, final: dict | None = None) -> Path:
    """A grader session file in the shape `app/routers/messages.py` persists:
    the prompt, a tool row, and (when `final`) the final assistant row whose
    `stats` carries `num_turns`."""
    msgs = [{"id": "u", "role": "user", "content": [{"type": "text", "text": "grade"}]},
            {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": ""}],
             "stats": {"input_tokens": 10, "iteration": 1}},
            {"id": "t1", "role": "tool", "content": [{"type": "text", "text": "ok"}]}]
    if final is not None:
        stats = {"num_turns": 13, "duration_ms": 1_315_057,
                 "structured": final.get("structured"),
                 "structured_error": final.get("structured_error", "")}
        row = {"id": "f", "role": "assistant",
               "content": [{"type": "text", "text": final.get("text", "Done.")}],
               "stats": stats}
        if final.get("structured"):
            row["structured"] = final["structured"]
        msgs.append(row)
    p = tmp_path / f"{sid}.json"
    p.write_text(json.dumps({"session_id": sid, "messages": msgs}), encoding="utf-8")
    return p


# ── reading the session file ───────────────────────────────────────────────

def test_a_finished_session_yields_its_structured_verdict(tmp_path):
    _session(tmp_path, "s1", final={"structured": STRUCTURED})
    got = RV.session_verdict(tmp_path, "s1")
    assert got["finished"] is True and got["structured"] == STRUCTURED


def test_a_running_session_yields_nothing_yet(tmp_path):
    _session(tmp_path, "s2")
    assert RV.session_verdict(tmp_path, "s2") is None
    assert RV.session_verdict(tmp_path, "missing") is None


def test_a_half_written_session_reads_as_not_yet(tmp_path):
    (tmp_path / "s3.json").write_text('{"messages": [', encoding="utf-8")
    assert RV.session_verdict(tmp_path, "s3") is None


def test_a_turn_that_ended_without_a_verdict_is_a_finished_answer(tmp_path):
    _session(tmp_path, "s4", final={"structured": None,
                                    "structured_error": "finalizer failed: output is not JSON"})
    got = RV.session_verdict(tmp_path, "s4")
    assert got["finished"] is True and got["structured"] is None
    assert "not JSON" in got["structured_error"]


# ── the late read ──────────────────────────────────────────────────────────

class _Clock:
    """`time.monotonic` and `time.sleep` for the late read, with no real waiting.
    `on_sleep` runs on each sleep, which is where a test makes the verdict land."""

    def __init__(self, monkeypatch, on_sleep=None):
        self.now = 1000.0
        self.slept: list[float] = []
        self.on_sleep = on_sleep
        monkeypatch.setattr(RV.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(RV.time, "sleep", self._sleep)

    def _sleep(self, s):
        self.slept.append(s)
        self.now += s
        if self.on_sleep:
            self.on_sleep(len(self.slept))


def _timed_out(tmp_path, sid):
    return {"ok": False, "error": "review exceeded 600.0s", "session_id": sid,
            "structured": None, "structured_error": "", "text": "",
            "sessions_dir": str(tmp_path), "blocker_kind": RV.BLOCKER_GRADER_TIMEOUT}


def test_a_verdict_that_lands_during_the_wait_is_the_answer(tmp_path, monkeypatch):
    _session(tmp_path, "late")
    clock = _Clock(monkeypatch, on_sleep=lambda n: n == 3 and _session(
        tmp_path, "late", final={"structured": STRUCTURED}))
    rep = _timed_out(tmp_path, "late")
    assert RV.await_late_verdict(rep, budget_s=300, poll_s=10) is True
    assert rep["ok"] is True and rep["error"] == "" and rep["structured"] == STRUCTURED
    assert "blocker_kind" not in rep, "a recovered grade is not a blocked one"
    assert rep["late_verdict"]["recovered"] is True and rep["late_verdict"]["via"] == "session"
    assert rep["late_verdict"]["waited_s"] == 30.0 and clock.slept == [10, 10, 10]


def test_the_wait_is_bounded_and_a_timeout_that_stands_says_so(tmp_path, monkeypatch):
    _session(tmp_path, "never")
    clock = _Clock(monkeypatch)
    rep = _timed_out(tmp_path, "never")
    assert RV.await_late_verdict(rep, budget_s=60, poll_s=10) is False
    assert rep["ok"] is False and "review exceeded" in rep["error"]
    assert rep["late_verdict"] == {"recovered": False, "waited_s": 60.0, "finished": False}
    assert sum(clock.slept) == 60


def test_a_turn_that_ended_without_a_verdict_ends_the_wait_at_once(tmp_path, monkeypatch):
    _session(tmp_path, "nov", final={"structured": None,
                                     "structured_error": "output truncated at 8192"})
    clock = _Clock(monkeypatch)
    rep = _timed_out(tmp_path, "nov")
    assert RV.await_late_verdict(rep, budget_s=300) is False
    assert clock.slept == [] and "output truncated" in rep["error"]
    assert rep["late_verdict"]["finished"] is True


def test_a_zero_budget_is_one_look(tmp_path, monkeypatch):
    _session(tmp_path, "now", final={"structured": STRUCTURED})
    clock = _Clock(monkeypatch)
    rep = _timed_out(tmp_path, "now")
    assert RV.await_late_verdict(rep, budget_s=0) is True and clock.slept == []


# ── run_grader end to end, transport replaced ─────────────────────────────

@pytest.fixture
def silent_stream(monkeypatch):
    """A stream that sends one event and then nothing — a grader inside a long Bash
    call — until the test ends. Released at teardown so no reader thread outlives it."""
    release = threading.Event()
    cancelled: list[str] = []

    def _stream(url, payload, timeout):
        yield "token", {"text": "thinking"}
        release.wait(30)

    monkeypatch.setattr(RV, "_post_stream", _stream)
    monkeypatch.setattr(RV, "cancel_grader", lambda sid, **k: cancelled.append(sid) or True)
    monkeypatch.setattr(RV, "operator_hold_armed", lambda: "")
    monkeypatch.setattr(RV, "record_review_run", lambda **k: None)
    yield cancelled
    release.set()


def test_the_clock_fires_with_no_event_arriving_and_the_session_answers(
        tmp_path, monkeypatch, silent_stream):
    """The stream goes quiet after one event; before 2026-12-24 the wall clock was
    checked only when the NEXT event arrived, so a quiet stream waited out the socket."""
    monkeypatch.setattr(RV, "write_session", lambda *a, **k: "graded")
    _session(tmp_path, "graded", final={"structured": STRUCTURED})
    rep = RV.run_grader(prompt="p", item_id=1, round_id="SM_T", backend="http://test.invalid",
                        sessions_dir=tmp_path, timeout=0.05, late_wait_s=5)
    assert rep["ok"] is True and rep["structured"] == STRUCTURED
    assert rep["late_verdict"]["recovered"] is True
    assert silent_stream == [], "a recovered grade is not cancelled"


def test_an_unrecovered_timeout_is_a_grader_timeout_and_its_turn_is_cancelled(
        tmp_path, monkeypatch, silent_stream):
    monkeypatch.setattr(RV, "write_session", lambda *a, **k: "stuck")
    _session(tmp_path, "stuck")
    rep = RV.run_grader(prompt="p", item_id=1, round_id="SM_T", backend="http://test.invalid",
                        sessions_dir=tmp_path, timeout=0.05, late_wait_s=0)
    assert rep["ok"] is False and rep["error"] == "review exceeded 0.05s"
    assert rep["blocker_kind"] == RV.BLOCKER_GRADER_TIMEOUT
    assert silent_stream == ["stuck"]


def test_a_prefetch_timeout_is_left_running_for_the_join(tmp_path, monkeypatch, silent_stream):
    monkeypatch.setattr(RV, "write_session", lambda *a, **k: "pf")
    _session(tmp_path, "pf")
    rep = RV.run_grader(prompt="p", item_id=1, round_id="SM_T", backend="http://test.invalid",
                        sessions_dir=tmp_path, timeout=0.05, late_wait_s=0,
                        cancel_on_timeout=False)
    assert rep["blocker_kind"] == RV.BLOCKER_GRADER_TIMEOUT and silent_stream == []


def test_a_quick_grade_is_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(RV, "_post_stream", lambda *a, **k: iter(
        [("done", {"response": "r", "stop_reason": "stop", "structured": STRUCTURED})]))
    monkeypatch.setattr(RV, "write_session", lambda *a, **k: "quick")
    monkeypatch.setattr(RV, "operator_hold_armed", lambda: "")
    monkeypatch.setattr(RV, "record_review_run", lambda **k: None)
    monkeypatch.setattr(RV, "cancel_grader", lambda *a, **k: pytest.fail("no cancel"))
    rep = RV.run_grader(prompt="p", item_id=1, round_id="SM_T", backend="http://test.invalid",
                        sessions_dir=tmp_path)
    assert rep["ok"] is True and "late_verdict" not in rep and "blocker_kind" not in rep


@pytest.mark.parametrize("err,timeout", [
    ("review exceeded 600.0s", True), ("TimeoutError: timed out", True),
    ("URLError: The read operation timed out", True),
    ("HTTP 503: landing", False), ("turn ended without a structured review", False)])
def test_what_counts_as_a_grader_timeout(err, timeout):
    assert RV.is_grader_timeout(err) is timeout


# ── run_tests.sh and the prompt ──────────────────────────────────────────

def test_run_tests_caps_one_call_and_says_what_to_do_instead(tmp_path):
    text = RV.write_run_tests(tmp_path, worktree=tmp_path, python=Path("/py"), env={},
                              call_timeout_s=300).read_text()
    assert "timeout -k 10 300 " in text and "exec " not in text
    assert "run single node ids" in text and "exit $rc" in text


def test_a_zero_cap_is_the_old_script(tmp_path):
    text = RV.write_run_tests(tmp_path, worktree=tmp_path, python=Path("/py"), env={},
                              call_timeout_s=0).read_text()
    assert "timeout" not in text and "exec " in text


def test_the_prompt_tells_the_grader_to_run_nodes_not_files():
    p = RV.build_prompt(contract={"id": 1, "title": "t", "body": "b", "clauses": ["the flag defaults to off"]},
                        diff="", diff_truncated=False, changed_tests=["tests/test_x.py"],
                        test_counts={}, worktree=Path("/wt"), run_tests=Path("/rt.sh"),
                        run_tests_timeout_s=300)
    assert "runs every changed test file in full" in p
    assert "`file.py::test_name`" in p and "stopped after 300 s" in p


# ── the rung ──────────────────────────────────────────────────────────────

class _Gate(G.Gate):
    def __init__(self, tmp_path):
        super().__init__("SM_LATE", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
        self.report.changed_paths = ["app/x.py", "tests/test_x.py"]
        self.report.rungs.append(G.RungResult("tests", True, "ok", 1.0, {"passed": 10}))

    def _review_snapshot(self, head, suffix=""):
        return None, "stub snapshot"

    def _drop_snapshot(self, wt):
        pass

    def _patch_id(self):
        return "p" * 40


@pytest.fixture
def rung(tmp_path, monkeypatch):
    events: list[dict] = []
    prior: list[dict] = []
    calls: list[dict] = []
    answer = {"res": None}

    def grade(**kw):
        calls.append(kw)
        return dict(answer["res"])

    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(prior))
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(G.W, "head", lambda p: "h" * 40)
    monkeypatch.setattr(G, "grader_served_model", lambda alias="primary": "served-x")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["the thing happens once"],
        "path": "", "amendments": [], "human_clauses": []})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    return {"events": events, "prior": prior, "calls": calls, "answer": answer, "tmp": tmp_path}


def test_a_timeout_that_stands_is_named_and_keeps_the_attempt(rung):
    rung["answer"]["res"] = {"ok": False, "error": "review exceeded 600.0s", "session_id": "s",
                             "structured": None, "blocker_kind": RV.BLOCKER_GRADER_TIMEOUT,
                             "late_verdict": {"recovered": False, "waited_s": 300.0}}
    ok, detail, data = _Gate(rung["tmp"]).rung_review()
    assert ok is False and data["external_blocker"] is True
    assert data["blocker_kind"] == "grader_timeout"
    assert data["external_reason"] == "grader timed out" and data["retry_after_s"] == 120
    ev = rung["events"][-1]
    assert ev["blocker_kind"] == "grader_timeout" and ev["blocking"] is False
    assert ev["late_verdict"]["recovered"] is False


def test_an_operator_hold_says_so_with_a_long_retry(rung):
    rung["answer"]["res"] = {"ok": False, "operator_hold": "alan", "session_id": "",
                             "error": f"{RV.OPERATOR_HOLD_ERROR} (holder alan)",
                             "structured": None}
    ok, _detail, data = _Gate(rung["tmp"]).rung_review()
    assert data["blocker_kind"] == "operator_hold" and data["external_reason"] == "operator hold"
    assert data["retry_after_s"] == 1800


def _timeout_row(head):
    return {"event": "review", "round_id": "SM_LATE", "ok": False, "blocking": False,
            "head": head, "error": "review exceeded 600.0s", "blocker_kind": "grader_timeout"}


def test_two_timeouts_on_one_head_end_the_round_without_a_third_turn(rung):
    rung["prior"].extend([_timeout_row("h" * 40), _timeout_row("h" * 40)])
    rung["answer"]["res"] = {"ok": True, "structured": STRUCTURED, "session_id": "s"}
    ok, detail, data = _Gate(rung["tmp"]).rung_review()
    assert ok is False and data["review_exhausted"] is True
    assert data["review_timeouts_on_head"] == 2 and "timed out 2 times" in detail
    assert rung["calls"] == [], "the ceiling answers without a grading turn"


def test_old_timeout_rows_count_too_and_another_head_does_not(rung):
    old = {"event": "review", "round_id": "SM_LATE", "ok": False, "blocking": False,
           "head": "h" * 40, "error": "TimeoutError: timed out"}
    rung["prior"].extend([old, _timeout_row("g" * 40)])
    rung["answer"]["res"] = {"ok": True, "structured": STRUCTURED, "session_id": "s"}
    _ok, _detail, data = _Gate(rung["tmp"]).rung_review()
    assert "review_exhausted" not in data and len(rung["calls"]) == 1


def test_a_hold_row_is_not_a_timeout():
    hold = {"event": "review", "ok": False, "error": RV.OPERATOR_HOLD_ERROR,
            "operator_hold": "alan"}
    assert RV.row_is_grader_timeout(hold) is False
    assert RV.row_is_grader_timeout({"ok": False, "error": "review exceeded 600.0s"}) is True
