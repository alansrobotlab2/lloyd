"""What the review rung does with the grade it started beside the tests rung
(2026-12-24, findings 2 and 3).

Finding 2: a prefetch whose grade failed was joined as the rung's answer. Finding 3:
a prefetch was thrown away whenever the tests rung carried any pre-existing failure
(53 of them in a week, 104 of 111 thrown-away grades having run to a full verdict),
and a verdict nobody delivered was never looked for again. The fixtures follow
`tests/test_gate_concurrent_review.py`: the real `run` and review rung, every other
rung a stub, the grader a fake, nothing on a network.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from scripts.automod import backlog as B, gate as G, review as RV, state as S

HEAD = "c" * 40
MET = {"premise": "sound", "summary": "does what it says",
       "clauses": [{"clause": 1, "verdict": "met", "evidence_path": "app/x.py",
                    "evidence_line": 1, "test_node_id": "tests/test_x.py::test_it",
                    "how_verified": "ran", "note": "ran it"}],
       "test_honesty": [], "seams_unverified": []}


def _on_red(node):
    return {**MET, "clauses": [{**MET["clauses"][0], "test_node_id": node}]}


class _Grader:
    """A fake `RV.grade`; `answers` are handed out in call order (the last repeats)."""

    def __init__(self, *answers):
        self.answers = list(answers) or [{"ok": True, "structured": MET}]
        self.calls: list[dict] = []
        self.started = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, **kw):
        with self._lock:
            self.calls.append(kw)
            n = len(self.calls)
            ans = dict(self.answers[min(n, len(self.answers)) - 1])
        sid = f"sess_{n}"
        if kw.get("on_session"):
            kw["on_session"](sid)
        self.started.set()
        return {"error": "", "session_id": sid, "structured_error": "", "text": "",
                "stop_reason": "stop", "duration_s": 1.0, **ans}


class _Gate(G.Gate):
    def __init__(self, tmp_path, tests):
        super().__init__("SM_PJ", tmp_path, "a" * 40, item_id=7, live_root=tmp_path)
        self.report.changed_paths = ["app/x.py", "tests/test_x.py"]
        self._tests = tests

    def _ok(name):  # noqa: N805 — a stub factory
        def rung(self):
            return True, "ok", {}
        return rung

    rung_preflight = _ok("preflight")
    rung_vet = _ok("vet")
    rung_static = _ok("static")
    rung_frontend = _ok("frontend")
    rung_prompt_surface = _ok("prompt_surface")
    rung_venv = _ok("venv")
    rung_canary_boot = _ok("canary_boot")
    rung_canary_smoke = _ok("canary_smoke")
    rung_drill = _ok("drill")

    def rung_tests(self, only=None):
        return self._tests(self)

    def _review_snapshot(self, head, suffix=""):
        return None, f"stub snapshot{suffix}"

    def _drop_snapshot(self, wt):
        pass

    def _patch_id(self):
        return "p" * 40


@pytest.fixture
def armed(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text("1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_it():\n    assert 1\n")
    (tmp_path / "backlog").mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", tmp_path / "backlog")
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    monkeypatch.setattr(S, "GATE_CANARY_LOCK_PATH", tmp_path / "gate-canary.lock")
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(G.W, "head", lambda wt: HEAD)
    monkeypatch.setattr(G, "grader_served_model", lambda alias="primary": "served-x")
    events: list[dict] = []
    prior: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(prior))
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["the thing happens once"], "path": ""})
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    monkeypatch.setattr(RV, "cancel_grader", lambda sid, **k: True)
    monkeypatch.setattr(RV, "operator_hold_armed", lambda: "")
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    automod["gate"] = {**(automod.get("gate") or {}), "concurrent_review": True,
                       "reuse_rungs": False}
    monkeypatch.setitem(CONFIG, "automod", automod)
    return {"tmp": tmp_path, "events": events, "prior": prior, "mp": monkeypatch}


def _reviews(events):
    return [e for e in events if e.get("event") == "review"]


def _green(**extra):
    def tests(g):
        return True, "pytest passed", {"passed": 10, "failed": 0, **extra}
    return tests


def _after_grader(grader, **extra):
    def tests(g):
        grader.started.wait(10)
        return True, "pytest passed", {"passed": 10, "failed": 0, **extra}
    return tests


# ── finding 2: a failed prefetch is no prefetch ──────────────────────────

def test_a_failed_prefetch_is_graded_again_not_joined(armed):
    grader = _Grader({"ok": False, "structured": None, "error": "HTTP 500: boom"},
                     {"ok": True, "structured": MET})
    armed["mp"].setattr(RV, "grade", grader)
    report = _Gate(armed["tmp"], _after_grader(grader)).run()
    assert report.ok, [(r.name, r.detail) for r in report.rungs]
    assert len(grader.calls) == 2
    rev = _reviews(armed["events"])
    assert len(rev) == 1 and rev[0]["ok"] is True and rev[0]["review_concurrent"] is False
    assert "its grade failed (HTTP 500: boom)" in rev[0]["review_prefetch_discarded"]


def test_a_timed_out_prefetch_whose_session_finished_is_joined(armed, monkeypatch):
    sessions = armed["tmp"] / "sessions"
    sessions.mkdir()
    (sessions / "sess_1.json").write_text(json.dumps({"messages": [
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}],
         "stats": {"num_turns": 9, "structured": MET}, "structured": MET}]}))
    grader = _Grader({"ok": False, "structured": None, "error": "review exceeded 600.0s",
                      "blocker_kind": RV.BLOCKER_GRADER_TIMEOUT,
                      "sessions_dir": str(sessions)})
    armed["mp"].setattr(RV, "grade", grader)
    report = _Gate(armed["tmp"], _after_grader(grader)).run()
    assert report.ok, [(r.name, r.detail) for r in report.rungs]
    assert len(grader.calls) == 1, "the late verdict is the answer: no second turn"
    rev = _reviews(armed["events"])
    assert rev[0]["review_concurrent"] is True and rev[0]["late_verdict"]["recovered"] is True


# ── finding 3: join over pre-existing failures the verdict does not cite ─

RED = ["tests/test_old.py::test_red"]


def test_a_prefetch_that_cites_no_pre_existing_node_is_joined(armed):
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    report = _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    assert report.ok, [(r.name, r.detail) for r in report.rungs]
    assert len(grader.calls) == 1, "no serial re-grade for a verdict that leans on no red node"
    rev = _reviews(armed["events"])
    assert rev[0]["review_concurrent"] is True and "review_prefetch_discarded" not in rev[0]


def test_a_prefetch_that_cites_one_is_graded_again_told(armed):
    grader = _Grader({"ok": True, "structured": _on_red(RED[0])},
                     {"ok": True, "structured": MET})
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    assert len(grader.calls) == 2 and grader.calls[1]["pre_existing_failures"] == RED
    rev = _reviews(armed["events"])
    assert "cites 1 node(s)" in rev[0]["review_prefetch_discarded"]
    assert RED[0] in rev[0]["review_prefetch_discarded"]


def test_switched_off_any_pre_existing_failure_discards_as_before(armed):
    from app.config import CONFIG
    automod = dict(CONFIG["automod"])
    automod["gate"] = {**automod["gate"], "concurrent_review_join_red": False}
    armed["mp"].setitem(CONFIG, "automod", automod)
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    _Gate(armed["tmp"], _after_grader(grader, pre_existing_failures=RED)).run()
    assert len(grader.calls) == 2
    assert "not told about" in _reviews(armed["events"])[0]["review_prefetch_discarded"]


def test_cited_pre_existing_reads_citations_the_way_the_veto_does():
    obj = {"clauses": [{"test_node_id": "tests/test_old.py::test_red, tests/test_x.py::test_it"},
                       {"test_node_id": "tests/test_old.py"}, {"test_node_id": ""}]}
    assert RV.cited_pre_existing(obj, RED) == ["tests/test_old.py::test_red",
                                               "tests/test_old.py"]
    assert RV.cited_pre_existing(obj, []) == [] and RV.cited_pre_existing(None, RED) == []


# ── finding 3: a verdict paid for is read by the next gate of the question ─

def _join_prefetch_threads():
    for t in threading.enumerate():
        if t.name.startswith("review-prefetch-"):
            t.join(10)


def _red(g):
    return False, "pytest failed (failed=1)", {"failed": 1, "new_failures": ["tests/t.py::x"]}


def test_a_gate_that_stopped_at_tests_leaves_its_verdict_for_the_next(armed):
    (armed["tmp"] / "round").mkdir()
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)

    def red_after_grade(g):
        grader.started.wait(10)
        return _red(g)

    assert _Gate(armed["tmp"], red_after_grade).run().ok is False
    _join_prefetch_threads()
    assert len(grader.calls) == 1 and _reviews(armed["events"]) == []
    store = json.loads((armed["tmp"] / "round" / "gate-state" / "review-verdicts.json").read_text())
    (entry,) = store.values()
    assert entry["session_id"] == "sess_1" and entry["structured"] == MET

    # The re-gate of the same patch: green this time, and no grading turn bought.
    report = _Gate(armed["tmp"], _green()).run()
    _join_prefetch_threads()
    assert report.ok, [(r.name, r.detail) for r in report.rungs]
    assert len(grader.calls) == 1, "the booked verdict answered the question"
    rev = _reviews(armed["events"])
    assert rev[0]["session_id"] == "sess_1"
    assert rev[0]["review_verdict_reused"]["session_id"] == "sess_1"
    assert rev[0]["review_verdict_reused"]["grader_model_served"] == "served-x"


def test_a_delivered_verdict_is_never_delivered_twice(armed):
    (armed["tmp"] / "round").mkdir()
    grader = _Grader()
    armed["mp"].setattr(RV, "grade", grader)
    assert _Gate(armed["tmp"], _green()).run().ok
    _join_prefetch_threads()
    armed["prior"].extend(_reviews(armed["events"]))   # the pass is now on the ledger
    armed["prior"][-1]["patch_id"] = ""                # ...but not as a patch-id reuse
    g = _Gate(armed["tmp"], _green())
    ctx = g._review_prepare()
    assert g._recall_verdict(ctx, []) is None


def test_a_booked_session_without_a_verdict_is_read_off_its_file(armed):
    (armed["tmp"] / "round").mkdir()
    sessions = armed["tmp"] / "sessions"
    sessions.mkdir()
    g = _Gate(armed["tmp"], _green())
    ctx = g._review_prepare()
    g._remember_verdict(ctx, {"session_id": "late_1", "sessions_dir": str(sessions),
                              "pre_existing_shown": []})
    assert g._recall_verdict(ctx, []) is None, "still running: nothing to reuse"
    (sessions / "late_1.json").write_text(json.dumps({"messages": [
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}],
         "stats": {"num_turns": 4, "structured": MET}, "structured": MET}]}))
    got = g._recall_verdict(ctx, [])
    assert got["ok"] is True and got["structured"] == MET
    assert got["verdict_reused"]["via"] == "session"
    # A verdict that leans on a node the next tests rung passed over as pre-existing,
    # which its grader was not told about, is not reused.
    g._remember_verdict(ctx, {"session_id": "late_1", "structured": _on_red(RED[0])})
    assert g._recall_verdict(ctx, RED) is None


def test_no_round_dir_no_booking(armed):
    g = _Gate(armed["tmp"], _green())
    ctx = g._review_prepare()
    g._remember_verdict(ctx, {"session_id": "s", "structured": MET})
    assert not (armed["tmp"] / "round").exists()


# ── a prefetch's timed-out turn is not cancelled in its thread ───────────

def test_the_prefetch_asks_run_grader_not_to_cancel_and_the_join_cancels_on_fallback(
        armed, monkeypatch):
    cancelled: list[str] = []
    monkeypatch.setattr(RV, "cancel_grader", lambda sid, **k: cancelled.append(sid) or True)
    monkeypatch.setattr(RV, "late_verdict_wait_s", lambda: 0.0)
    grader = _Grader({"ok": False, "structured": None, "error": "review exceeded 600.0s",
                      "blocker_kind": RV.BLOCKER_GRADER_TIMEOUT,
                      "sessions_dir": str(armed["tmp"] / "nowhere")},
                     {"ok": True, "structured": MET})
    armed["mp"].setattr(RV, "grade", grader)
    report = _Gate(armed["tmp"], _after_grader(grader)).run()
    assert report.ok
    assert grader.calls[0]["cancel_on_timeout"] is False, "the prefetch's turn is left running"
    assert "cancel_on_timeout" not in grader.calls[1], "the serial grade keeps the default"
    assert cancelled == ["sess_1"], "cancelled once the rung fell back to a serial grade"
