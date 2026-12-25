"""`gate-tests.lock` is a FIFO queue, and a queue that times out is an external blocker.

Gate-tests review finding 2 (2026-12-23): 21 `tests` rungs in 14 days failed on
`LockHeld` after the fixed 2400 s wait, each recorded as the round's own failed rung
with empty data, and SM_20261221_115115 timed out twice while holders that began
waiting after it held the lock (unordered polling). These pin the queue order, its
robustness to dead and stalled waiters, the derived wait, and the external-blocker
shape the autocode reaper reads (`blocker_kind`, `retry_after_s`).
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.automod import gate as G
from scripts.automod import state as S


def _lock(tmp_path, name="gate-tests.lock"):
    return S.Lock(tmp_path / name, owner="test")


# ── the queue (state.Lock) ─────────────────────────────────────────────────

def test_a_later_waiter_cannot_take_a_free_lock_while_an_earlier_one_is_queued(tmp_path):
    first = _lock(tmp_path).enqueue()
    later = _lock(tmp_path)
    with pytest.raises(S.LockHeld) as info:
        later.acquire_wait(0.0, poll=0.01)
    assert info.value.ahead == 1, "the earlier ticket is in front"
    first.close()
    later.acquire_wait(0.0, poll=0.01)
    later.release()


def test_a_dead_waiters_ticket_is_dropped_by_the_next_reader(tmp_path):
    lock = _lock(tmp_path)
    qdir = Path(str(lock.path) + ".queue")
    qdir.mkdir(parents=True)
    # A ticket nobody holds a flock on is a process that exited without closing it.
    dead = qdir / f"{1:020d}-999999-deadbeef.t"
    dead.write_text("{}")
    lock.acquire_wait(0.0, poll=0.01)
    lock.release()
    assert not dead.exists(), "a dead waiter's ticket must not block the queue"


def test_a_dead_waiter_from_another_process_is_dropped(tmp_path):
    path = tmp_path / "gate-tests.lock"
    code = ("import sys; from pathlib import Path; from scripts.automod import state as S; "
            "S.Lock(Path(sys.argv[1])).enqueue(); import os; os._exit(0)")
    subprocess.run([sys.executable, "-c", code, str(path)], check=True,
                   cwd=Path(__file__).resolve().parents[1], timeout=60)
    assert len(os.listdir(str(path) + ".queue")) == 1, "the exited waiter left its file"
    assert S.LockTicket.live_names(path) == []
    S.Lock(path).acquire_wait(0.0, poll=0.01).release()


def test_a_live_but_stalled_waiter_is_passed_over_and_keeps_its_place(tmp_path):
    stalled = _lock(tmp_path).enqueue()
    old = time.time() - S.TICKET_STALE_S - 5
    os.utime(stalled.path, (old, old))
    later = _lock(tmp_path)
    later.acquire_wait(0.0, poll=0.01)      # passed over: it is not polling
    later.release()
    assert stalled.path.exists(), "a live waiter is never removed, only passed over"
    stalled.touch()
    assert S.LockTicket.live_names(stalled.lock_path, fresh_only=True) == [stalled.name]
    stalled.close()


def test_lock_held_says_how_long_it_waited_who_holds_it_and_whos_ahead(tmp_path):
    holder = _lock(tmp_path)
    holder.owner = "gate-SM_HOLDER"
    holder.acquire()
    try:
        with pytest.raises(S.LockHeld) as info:
            _lock(tmp_path).acquire_wait(0.0, poll=0.01)
        assert info.value.holder["owner"] == "gate-SM_HOLDER"
        assert info.value.waited_s >= 0.0 and info.value.ahead == 0
    finally:
        holder.release()


def test_keep_waiting_extends_the_wait_and_hard_max_still_bounds_it(tmp_path):
    holder = _lock(tmp_path)
    holder.acquire()
    asked: list[float] = []
    try:
        with pytest.raises(S.LockHeld):
            _lock(tmp_path).acquire_wait(0.0, poll=0.01, hard_max=0.05,
                                         keep_waiting=lambda w: asked.append(w) or True)
    finally:
        holder.release()
    assert asked, "the policy was asked once the base wait passed"


def test_a_ticket_taken_early_is_the_one_acquire_wait_consumes(tmp_path):
    lock = _lock(tmp_path)
    ticket = lock.enqueue()
    lock.acquire_wait(0.0, poll=0.01, ticket=ticket)
    assert not ticket.path.exists(), "a waiter that got the lock is no longer queued"
    lock.release()


def test_an_unqueued_lock_name_keeps_the_old_poll(tmp_path):
    lock = _lock(tmp_path, "canary.lock")
    lock.acquire_wait(0.0, poll=0.01)
    lock.release()
    assert not Path(str(lock.path) + ".queue").exists()


# ── the gate's side: budgets and the external-blocker shape ────────────────

def _rows(holds):
    return [{"event": "gate", "rung": "tests", "seconds": h + 10.0, "lock_wait_s": 10.0}
            for h in holds]


def test_the_wait_is_sized_from_recent_holds(monkeypatch):
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: _rows(
        [1000.0, 1200.0, 1400.0, 2000.0, 3000.0, 2500.0]))
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: default)
    b = G._tests_lock_budget(G.Gate.__new__(G.Gate))
    assert b["max_wait"] == pytest.approx(2 * b["hold_p90"])
    assert b["max_wait"] > G.Gate.SERIAL_MAX_WAIT
    assert b["hold_ceiling"] == pytest.approx(1.25 * 3000.0)
    assert b["hard_max"] == G.TESTS_LOCK_HARD_MAX_S


def test_too_few_holds_leave_the_constant_in_charge(monkeypatch):
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: _rows([5000.0]))
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: default)
    g = G.Gate.__new__(G.Gate)
    g.SERIAL_MAX_WAIT = 10.0
    assert G._tests_lock_budget(g)["max_wait"] == 10.0


def test_a_blocked_or_reused_row_never_sizes_the_queue():
    rows = [{"event": "gate", "rung": "tests", "seconds": 2400.0, "lock_wait_s": 0.0,
             "external_blocker": True},
            {"event": "gate", "rung": "tests", "seconds": 0.0, "lock_wait_s": 0.0,
             "reused": True},
            {"event": "gate", "rung": "tests", "seconds": 700.0, "lock_wait_s": 100.0}]
    G_tail = G._predating_ledger_tail
    try:
        G._predating_ledger_tail = lambda *a, **k: rows
        assert G._recent_tests_holds() == [600.0]
    finally:
        G._predating_ledger_tail = G_tail


def test_the_suite_timeout_is_configurable_and_derived_with_a_floor_and_cap(monkeypatch):
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None:
                        2500 if key == "suite_timeout_s" else default)
    assert G._suite_timeout() == 2500.0
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: default)
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: _rows([100.0] * 10))
    assert G._suite_timeout() == G.SUITE_TIMEOUT_FLOOR_S
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: _rows([4000.0] * 10))
    assert G._suite_timeout() == G.SUITE_TIMEOUT_CAP_S
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: _rows([2000.0] * 10))
    assert G._suite_timeout() == pytest.approx(3000.0)


def _queue_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(G.S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: [])
    monkeypatch.setattr(G, "_fast_tier", lambda gate: {"ran": False, "skipped": "off"})
    g = G.Gate.__new__(G.Gate)
    g.round_id = "SM_Q"
    g.SERIAL_MAX_WAIT = 0.0
    return g


def test_a_queue_timeout_is_an_external_blocker_with_its_kind_and_a_retry_hint(
        tmp_path, monkeypatch):
    g = _queue_gate(tmp_path, monkeypatch)
    holder = S.Lock(tmp_path / "gate-tests.lock", owner="gate-SM_OTHER").acquire()
    ran: list = []
    monkeypatch.setattr(G, "_holder_progressing", lambda *a: False)
    try:
        ok, detail, data = g._serialized("tests", lambda: ran.append(1))()
    finally:
        holder.release()
    assert ok is False and not ran, "nothing was judged"
    assert data["external_blocker"] is True
    assert data["blocker_kind"] == G.BLOCKER_TESTS_LOCK == "tests_lock_timeout"
    assert 60 <= data["retry_after_s"] <= 3600
    assert "lock_wait_s" in data and data["lock_holder"] == "gate-SM_OTHER"
    assert detail.startswith("tests_lock_timeout") and "not your diff" in detail


def test_a_suite_timeout_is_suite_infra_not_the_rounds_failure(tmp_path, monkeypatch):
    g = _queue_gate(tmp_path, monkeypatch)

    def times_out():
        raise subprocess.TimeoutExpired(["pytest"], 1800)
    ok, detail, data = g._serialized("tests", times_out)()
    assert ok is False and data["external_blocker"] is True
    assert data["blocker_kind"] == "suite_infra" and data["retry_after_s"] == 300
    assert "lock_wait_s" in data
    # And the lock is released for the next gate.
    S.Lock(tmp_path / "gate-tests.lock").acquire().release()


def test_the_blocker_kind_and_retry_hint_ride_the_durable_row(tmp_path, monkeypatch):
    g = _queue_gate(tmp_path, monkeypatch)
    g.report = G.GateReport(round_id="SM_Q", base="b" * 40, head="")
    g._reuse = lambda name: None
    g._quiet_skip = lambda name, data, ok=True: False
    g._reuse_save = lambda name, data: None
    rows: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e: rows.append(dict(e)))

    def times_out():
        raise subprocess.TimeoutExpired(["pytest"], 1800)
    assert g._rung("tests", g._serialized("tests", times_out)) is False
    row = [r for r in rows if r.get("rung") == "tests"][0]
    assert row["external_blocker"] is True and row["blocker_kind"] == "suite_infra"
    assert row["retry_after_s"] == 300 and row["external_reason"] == "suite infrastructure"


def test_a_free_lock_runs_the_rung_and_records_the_wait(tmp_path, monkeypatch):
    g = _queue_gate(tmp_path, monkeypatch)
    ok, _detail, data = g._serialized("tests", lambda: (True, "green", {"passed": 1}))()
    assert ok is True and data["passed"] == 1 and data["lock_wait_s"] >= 0.0
    held = open(tmp_path / "gate-tests.lock", "a")
    try:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)   # released after
    finally:
        held.close()


def test_a_probe_that_never_slept_reports_no_queue_wait():
    """The ticket's bookkeeping takes real milliseconds; that is not a queue."""
    from scripts.automod import vault_guards as VG
    assert VG._queued_seconds(0.0) == 0.0
    assert VG._queued_seconds(VG.PROBE_LOCK_POLL_S - 0.1) == 0.0
    assert VG._queued_seconds(VG.PROBE_LOCK_POLL_S) == VG.PROBE_LOCK_POLL_S
    assert VG._queued_seconds(12.34) == 12.3


# ── #5420: settle-before-suite after taking gate-tests.lock ────────────────

def _settle_gate(tmp_path, monkeypatch, min_s=0.01, max_s=0.05):
    """A minimal Gate stub for _settle_before_suite / _competing_rounds tests.

    The module constants `SETTLE_BEFORE_SUITE_MIN_S` / `_MAX_S` are patched to
    milliseconds so the settle loop finishes fast instead of waiting the
    production budget (20-120 s).
    """
    monkeypatch.setattr(G, "SETTLE_BEFORE_SUITE_MIN_S", min_s)
    monkeypatch.setattr(G, "SETTLE_BEFORE_SUITE_MAX_S", max_s)
    monkeypatch.setattr(G, "SETTLE_BEFORE_SUITE_POLL_S", 0.005)
    monkeypatch.setattr(G.S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    monkeypatch.setattr(G, "_predating_ledger_tail", lambda *a, **k: [])
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default=None: default)
    monkeypatch.setattr(G, "_run", lambda *a, **k: type("R", (), {
        "stdout": "head_same", "returncode": 0})())
    g = G.Gate.__new__(G.Gate)
    g.round_id = "SM_SETTLE"
    g.live = tmp_path
    g._restart_from_preflight = False
    return g


def test_settle_waits_bounded_while_competing_round_unlanded(tmp_path, monkeypatch):
    """Clause 1: after taking the lock, wait a bounded time while another round
    has a just-passed gate or a live land marker, derived from lock-hold samples."""
    g = _settle_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G.S, "round_gates_unlanded",
                        lambda exclude="": ["SM_OTHER"])
    monkeypatch.setattr(G.S, "landing_lock", lambda path=None: None)
    data = G._settle_before_suite(g, None)
    assert data["settle_rounds"] == ["SM_OTHER"]
    assert data["settle_wait_s"] >= 0.0
    assert data["settle_wait_s"] <= 0.1  # bounded by the patched MAX_S
    assert not getattr(g, "_restart_from_preflight", False)


def test_settle_detects_live_land_marker(tmp_path, monkeypatch):
    """Clause 1: a live land-* lock holder is also a competing round."""
    g = _settle_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G.S, "round_gates_unlanded", lambda exclude="": [])
    monkeypatch.setattr(G.S, "landing_lock", lambda path=None: {
        "owner": "land-SM_LANDING", "pid": os.getpid()})
    data = G._settle_before_suite(g, None)
    assert "SM_LANDING" in data["settle_rounds"]


def test_settle_no_competing_rounds_returns_immediately(tmp_path, monkeypatch):
    """Clause 1: with no competing rounds, no wait and no restart."""
    g = _settle_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G.S, "round_gates_unlanded", lambda exclude="": [])
    monkeypatch.setattr(G.S, "landing_lock", lambda path=None: None)
    data = G._settle_before_suite(g, None)
    assert data["settle_rounds"] == []
    assert data["settle_wait_s"] == 0.0
    assert not getattr(g, "_restart_from_preflight", False)


def test_settle_head_moved_sets_restart_from_preflight(tmp_path, monkeypatch):
    """Clause 2: if live HEAD moved during the settle wait, signal a restart
    from preflight so every rung before tests is judged on the rebased tree."""
    g = _settle_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(G.S, "round_gates_unlanded",
                        lambda exclude="": ["SM_OTHER"])
    monkeypatch.setattr(G.S, "landing_lock", lambda path=None: None)
    heads = iter(["old_head_111", "new_head_222"])
    monkeypatch.setattr(G, "_run", lambda *a, **k: type("R", (), {
        "stdout": next(heads), "returncode": 0})())
    data = G._settle_before_suite(g, None)
    assert data.get("head_moved_during_settle") is not None
    assert data["restart_from_preflight"] is True
    assert getattr(g, "_restart_from_preflight", False) is True


def test_settle_budget_is_bounded_and_derived(tmp_path, monkeypatch):
    """Clause 3: the wait is bounded, derived from recent lock-hold samples,
    never unbounded. The budget constants bracket every derived value."""
    # Production constants are sane.
    assert G.SETTLE_BEFORE_SUITE_MIN_S > 0
    assert G.SETTLE_BEFORE_SUITE_MAX_S >= G.SETTLE_BEFORE_SUITE_MIN_S
    # With a tiny patched window, the wait never exceeds the cap.
    g = _settle_gate(tmp_path, monkeypatch, min_s=0.01, max_s=0.05)
    monkeypatch.setattr(G.S, "round_gates_unlanded",
                        lambda exclude="": ["SM_OTHER"])
    monkeypatch.setattr(G.S, "landing_lock", lambda path=None: None)
    data = G._settle_before_suite(g, None)
    assert data["settle_wait_s"] <= 0.1


def test_lock_timeout_remains_external_blocker_not_failed_rung(tmp_path, monkeypatch):
    """Clause 3: a bounded-wait timeout is an external_blocker with
    blocker_kind and retry_after_s, never the round's own failed rung."""
    g = _queue_gate(tmp_path, monkeypatch)
    holder = S.Lock(tmp_path / "gate-tests.lock", owner="gate-SM_OTHER").acquire()
    ran = []
    monkeypatch.setattr(G, "_holder_progressing", lambda *a: False)
    monkeypatch.setattr(G, "_settle_before_suite",
                        lambda *a, **k: {"settle_wait_s": 0.0, "settle_rounds": []})
    try:
        ok, detail, data = g._serialized("tests", lambda: ran.append(1))()
    finally:
        holder.release()
    assert ok is False and not ran
    assert data["external_blocker"] is True
    assert data["blocker_kind"] == G.BLOCKER_TESTS_LOCK
    assert "retry_after_s" in data
    assert not data.get("restart_from_preflight", False)


def test_restart_from_preflight_retains_lock_and_signals(tmp_path, monkeypatch):
    """Clause 2: when HEAD moved during settle, the tests rung KEEPS the lock
    (preserving the FIFO place) and returns a restart signal rather than
    running the suite on a stale base."""
    g = _queue_gate(tmp_path, monkeypatch)
    g._restart_from_preflight = False
    ran = []

    def fake_settle(gate, lock):
        gate._restart_from_preflight = True
        return {"settle_wait_s": 5.0, "settle_rounds": ["SM_OTHER"],
                "head_moved_during_settle": {"from": "a", "to": "b"},
                "restart_from_preflight": True}

    monkeypatch.setattr(G, "_settle_before_suite", fake_settle)
    ok, detail, data = g._serialized("tests", lambda: ran.append(1))()
    assert ok is False
    assert not ran, "the suite must not run on a stale base"
    assert data.get("restart_from_preflight") is True
    assert "restart_from_preflight" in detail
    # The lock is RETAINED, not released: the round keeps its FIFO place
    # across the preflight restart. The second pass reuses gate._tests_lock.
    assert g._tests_lock is not None, "lock must be retained across restart"
    # A second Lock on the same path must block: our gate still holds it.
    import fcntl
    fd = os.open(tmp_path / "gate-tests.lock", os.O_RDWR)
    try:
        with pytest.raises(OSError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    g._tests_lock.release()
    g._tests_lock = None


def test_gate_run_restarts_from_preflight_with_lock_retained(tmp_path, monkeypatch):
    """Clause 2, driven through Gate.run itself: when the tests rung signals
    restart_from_preflight, Gate.run re-runs the ladder from preflight so every
    earlier rung is judged on the rebased tree, and the second tests pass
    reuses the retained lock instead of enqueueing behind its own hold."""
    g = _queue_gate(tmp_path, monkeypatch)
    # Gate.run needs these attributes (normally set by Gate.__init__).
    g.skip_smoke = True
    g.base = "old-head"
    g.worktree = tmp_path
    g.live = tmp_path
    g.report = G.GateReport(round_id=g.round_id, base=g.base, head="old-head")
    g._tests_lock = None
    g._restart_from_preflight = False
    calls = {"preflight": 0, "static": 0, "tests": 0}

    def fake_preflight():
        calls["preflight"] += 1
        return True, "ok", {"base": "new-head" if calls["preflight"] > 1 else "old-head"}

    def fake_static():
        calls["static"] += 1
        return True, "ok", {}

    # The restart signal comes from _settle_before_suite (called inside
    # _tests_under_queue AFTER acquiring the lock, BEFORE fn() runs).
    settle_calls = {"n": 0}

    def fake_settle(gate, lock):
        settle_calls["n"] += 1
        if settle_calls["n"] == 1:
            gate._restart_from_preflight = True
            return {"settle_wait_s": 0.01, "settle_rounds": ["SM_OTHER"],
                    "head_moved_during_settle": {"from": "a", "to": "b"},
                    "restart_from_preflight": True}
        return {"settle_wait_s": 0.01, "settle_rounds": []}

    monkeypatch.setattr(G, "_settle_before_suite", fake_settle)

    def fake_tests():
        calls["tests"] += 1
        # On the first pass fn() never runs (restart signal fires first).
        # On the second pass the lock is reused and the suite runs.
        assert g._tests_lock is not None, "lock must be retained from first pass"
        return True, "ok", {"lock_reused_after_restart": True}

    # Disable rung reuse so the mocked rungs actually execute (the real cache
    # would answer REUSED for rungs with no committed delta in the test tree).
    monkeypatch.setattr(G, "_gate_cfg",
                        lambda key, default=None: False if key == "reuse_rungs" else default)
    monkeypatch.setattr(g, "rung_preflight", fake_preflight)
    monkeypatch.setattr(g, "rung_static", fake_static)
    monkeypatch.setattr(g, "rung_tests", fake_tests)
    # Stub out all other rungs to no-ops.
    for name in ("vet", "code_rules", "recovery", "pyright", "prose_consumers",
                 "frontend", "prompt_surface", "review", "venv",
                 "judgment_replay", "canary_boot", "canary_smoke", "drill"):
        monkeypatch.setattr(g, f"rung_{name}", lambda: (True, "skip", {"skipped": True}))
    monkeypatch.setattr(g, "start_live_strays", lambda: None)
    monkeypatch.setattr(g, "end_live_strays", lambda: None)
    monkeypatch.setattr(g, "_start_review_prefetch", lambda: None)
    monkeypatch.setattr(g, "_discard_review_prefetch", lambda *a, **k: None)
    monkeypatch.setattr(g, "_review_hold_answer", lambda: None)
    monkeypatch.setattr(G, "pre_replay_block", lambda *a, **k: {})
    monkeypatch.setattr(G, "pre_replay_report_line", lambda *a, **k: "")
    monkeypatch.setattr(G, "engine_reachable", lambda *a, **k: (False, "test"))

    report = g.run()
    assert calls["preflight"] == 2, "preflight must run twice (initial + restart)"
    assert calls["static"] == 2, "static must be re-judged on the rebased tree"
    assert calls["tests"] == 1, "fn() runs once: first pass restarts before fn()"
    tests_rungs = [r for r in report.rungs if r.name == "tests"]
    assert len(tests_rungs) == 2
    first, second = tests_rungs
    assert first.ok is False
    assert first.data.get("restart_from_preflight") is True
    assert second.ok is True
    assert second.data.get("lock_reused_after_restart") is True
    assert report.ok is True

