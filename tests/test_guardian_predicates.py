"""Guardian failure predicates — the arithmetic of when to roll back.

These are pure functions of a snapshot dict precisely so every branch is
table-testable without a running system. What used to be named here as the proof
that the guardian *acts* — a drill script under `scripts/` — has never existed in
git history, so this file was the only place that script was ever referenced. The
drill that does exist is the automod gate's `drill` rung,
`scripts/automod/rehearse.py`, and it deliberately does NOT file: it passes
`--no-external-alerts` (`agent-services/guardian/guardian.py:3642`) so a rehearsal
cannot put a phantom item on the board, which is what
`test_the_drill_passes_no_external_alerts` pins.

So the filing path is proven here, not by a drill:
`test_the_guardians_captured_body_files_itself_through_the_real_route` replays the
guardian's own POST body through the real
`app/routers/backlog.py::backlog_task_create` and asserts the task file the route
wrote. This file proves the guardian *decides* correctly.

Process-info dicts here are shaped like real `getAllProcessInfo` output,
including the `start`/`now`/`spawnerr`/`group` fields the predicate reads.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

GUARDIAN_DIR = Path(__file__).resolve().parent.parent / "agent-services" / "guardian"
sys.path.insert(0, str(GUARDIAN_DIR))

import detect  # noqa: E402


NOW = 1_788_710_000.0


def info(state="RUNNING", *, start_ago=3600.0, spawnerr="", pid=1234):
    return {
        "name": "lloyd-backend", "group": "lloyd-mc", "statename": state,
        "start": NOW - start_ago, "now": NOW, "pid": pid, "spawnerr": spawnerr,
    }


def down(proc, *, streak=0, grace=45.0, history=None, intentional=False):
    return detect.process_down(
        proc, now=NOW, grace=grace,
        probe_fail_streak=streak, probe_threshold=3,
        start_history=history if history is not None else [NOW - 3600],
        crash_loop_starts=3, crash_loop_window=180.0,
        intentional_stop=intentional,
    )


# ---------------------------------------------------------------------------
# supervisord state is consulted first
# ---------------------------------------------------------------------------

def test_fatal_is_down_regardless_of_probes():
    is_down, reason = down(info("FATAL", spawnerr="exited too quickly"), streak=0)
    assert is_down
    assert "FATAL" in reason


def test_fatal_with_a_healthy_port_is_still_down_unlike_the_ui_helper():
    """The guardian must invert `app.supervisor_client._health`'s priority.

    That function's own comment says "Port being open is the strongest signal —
    trust it over supervisord state", which is right for the Services page and
    catastrophic for a watchdog: a FATAL backend whose :8080 is still held by a
    zombie worker would read "healthy" and the crash would never be noticed.
    Asserted side by side so the divergence stays deliberate.
    """
    from app.supervisor_client import _health

    assert _health("failed", True) == "healthy"          # the UI helper's answer
    is_down, _ = down(info("FATAL"), streak=0)           # the guardian's answer
    assert is_down


def test_stopped_without_an_intentional_stop_is_down():
    is_down, reason = down(info("STOPPED"))
    assert is_down and "STOPPED" in reason


def test_stopped_during_an_intentional_stop_is_not_down():
    is_down, _ = down(info("STOPPED"), intentional=True)
    assert not is_down


def test_unknown_to_supervisord_is_down():
    is_down, reason = down(None)
    assert is_down and "unknown" in reason


# ---------------------------------------------------------------------------
# Boot grace
# ---------------------------------------------------------------------------

def test_a_freshly_started_process_failing_probes_is_starting_not_down():
    is_down, reason = down(info(start_ago=3.0), streak=10)
    assert not is_down
    assert reason == "starting"


def test_after_the_grace_window_a_failing_probe_streak_is_down():
    # `down()` feeds the refused/http-error streak, which keeps the short budget.
    is_down, reason = down(info(start_ago=600.0), streak=3)
    assert is_down and "refused" in reason


def test_two_failed_probes_are_not_enough():
    is_down, _ = down(info(start_ago=600.0), streak=2)
    assert not is_down


# ---------------------------------------------------------------------------
# Crash loop that never reaches FATAL
# ---------------------------------------------------------------------------

def test_crash_loop_fires_even_when_every_sample_says_running():
    """The `startsecs`-too-small pathology.

    supervisord marks the process RUNNING before it can serve, so a boot
    failure counts as an unexpected exit and autorestart retries forever
    without ever parking in FATAL. Sampling `statename` shows RUNNING most of
    the time; distinct spawn timestamps do not lie.
    """
    history = [NOW - 150, NOW - 100, NOW - 50]
    is_down, reason = down(info(start_ago=50.0), history=history)
    assert is_down and "crash loop" in reason


def test_three_starts_spread_beyond_the_window_is_not_a_crash_loop():
    history = [NOW - 5000, NOW - 3000, NOW - 50]
    is_down, _ = down(info(start_ago=50.0), history=history)
    assert not is_down


def test_repeated_identical_start_timestamps_are_one_spawn():
    history = [NOW - 50, NOW - 50, NOW - 50]
    is_down, _ = down(info(start_ago=50.0), history=history)
    assert not is_down


# ---------------------------------------------------------------------------
# MCP degradation is usually not fatal
# ---------------------------------------------------------------------------

def test_zero_tools_is_fatal():
    fatal, why = detect.mcp_degraded_is_fatal({"tools": 0, "degraded_modules": []}, [])
    assert fatal and "zero tools" in why


def test_a_module_degraded_since_last_known_good_is_fatal():
    fatal, why = detect.mcp_degraded_is_fatal(
        {"tools": 100, "degraded_modules": ["facts"]}, [])
    assert fatal and "facts" in why


def test_pre_existing_degradation_is_only_a_warning():
    """Thunderbird closed must not roll back Lloyd's code."""
    fatal, why = detect.mcp_degraded_is_fatal(
        {"tools": 84, "degraded_modules": ["thunderbird"]}, ["thunderbird"])
    assert not fatal and "pre-existing" in why


def test_no_degradation_is_ok():
    fatal, _ = detect.mcp_degraded_is_fatal({"tools": 124, "degraded_modules": []}, [])
    assert not fatal


# ---------------------------------------------------------------------------
# Log signatures
# ---------------------------------------------------------------------------

CHRONIC_LINE = ("2026-09-06 08:06:14,321 [ERROR] lloyd-workers.scheduled_task: "
                "autonomy scheduler may be stalled: oldest claimable queue item is 1266 min old")
CHRONIC_LINE_2 = ("2026-09-06 09:11:02,001 [ERROR] lloyd-workers.scheduled_task: "
                  "autonomy scheduler may be stalled: oldest claimable queue item is 1300 min old")


def test_varying_numbers_collapse_to_one_signature():
    a = detect.parse_log_line(CHRONIC_LINE)
    b = detect.parse_log_line(CHRONIC_LINE_2)
    assert a["signature"] == b["signature"]


def test_warnings_are_never_errors():
    line = ("2026-09-06 08:06:14,321 [WARNING] lloyd-server: discord_alert "
            "(no channel/token configured): autonomy scheduler may be stalled")
    assert detect.extract_events(line) == []


def test_a_chronic_signature_cannot_fire():
    """The exact production failure mode this detector had to survive."""
    events = detect.extract_events("\n".join([CHRONIC_LINE] * 20))
    chronic = {events[0]["signature"]}
    fired, why = detect.error_spike(
        events, chronic=chronic, changed_paths=[],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert not fired and "no novel" in why


def test_a_novel_signature_over_threshold_fires():
    line = "2026-09-06 09:00:00,000 [ERROR] lloyd-harness: brand new explosion"
    events = detect.extract_events("\n".join([line] * 5))
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=[],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert fired and "x5" in why


def test_four_occurrences_below_threshold_do_not_fire():
    line = "2026-09-06 09:00:00,000 [ERROR] lloyd-harness: brand new explosion"
    events = detect.extract_events("\n".join([line] * 4))
    fired, _ = detect.error_spike(
        events, chronic=set(), changed_paths=[],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert not fired


def test_an_error_naming_a_changed_path_fires_at_a_lower_threshold():
    """Causal evidence, not correlation — and it costs nothing to check."""
    line = ('2026-09-06 09:00:00,000 [ERROR] lloyd-harness: failed in '
            'app/harness/loop.py during dispatch')
    events = detect.extract_events("\n".join([line] * 2))
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=["app/harness/loop.py"],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert fired and "changed path" in why

    # Same two events, but the promotion touched something else.
    fired2, _ = detect.error_spike(
        events, chronic=set(), changed_paths=["workers/pool.py"],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert not fired2


def test_distinct_novel_tracebacks_fire():
    tb = ("Traceback (most recent call last):\n"
          '  File "{path}", line 1, in <module>\n'
          "{exc}: boom\n")
    text = "\n".join(
        tb.format(path=f"/x/{i}.py", exc=name)
        for i, name in enumerate(["ValueError", "KeyError", "TypeError"]))
    events = detect.extract_events(text)
    assert len(events) == 3
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=[],
        novel_threshold=99, fatal_distinct_threshold=3, changed_path_threshold=99)
    assert fired and "distinct novel fatal" in why


def test_one_traceback_is_one_event_not_one_per_frame():
    text = ("Traceback (most recent call last):\n"
            '  File "/a.py", line 1, in f\n'
            '  File "/b.py", line 2, in g\n'
            '  File "/c.py", line 3, in h\n'
            "ValueError: boom\n")
    assert len(detect.extract_events(text)) == 1


# One exception chain is one event (F2). The live mcp.err carries two-level
# `BlockingIOError -> LockHeld` chains from routine lock contention; counted
# per header, one three-level chain was "3 distinct novel fatal signatures".
CHAIN_3 = (
    "Traceback (most recent call last):\n"
    '  File "/home/u/lloyd/scripts/automod/state.py", line 10, in acquire\n'
    "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "BlockingIOError: [Errno 11] Resource temporarily unavailable\n"
    "\n"
    "During handling of the above exception, another exception occurred:\n"
    "\n"
    "Traceback (most recent call last):\n"
    '  File "/home/u/lloyd/scripts/automod/state.py", line 14, in acquire\n'
    "    raise LockHeld(path)\n"
    "state.LockHeld: lock is held\n"
    "\n"
    "The above exception was the direct cause of the following exception:\n"
    "\n"
    "Traceback (most recent call last):\n"
    '  File "/home/u/lloyd/scripts/automod/state.py", line 30, in start\n'
    "    acquire()\n"
    '  File "/home/u/lloyd/agent_mcp/automod_tools.py", line 50, in automod_start\n'
    "    raise RuntimeError('busy') from e\n"
    "RuntimeError: busy\n"
)


def test_one_chained_exception_is_one_event_named_by_its_final_exception():
    events = detect.extract_events(CHAIN_3)
    assert len(events) == 1
    assert events[0]["message"] == "RuntimeError: busy"
    assert events[0]["frame"] == "/home/u/lloyd/agent_mcp/automod_tools.py"
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=[],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert not fired, why


def test_a_chain_whose_message_spans_lines_is_still_one_event():
    """Review fix 7: a ValidationError's field lines sit between its exception
    line and "During handling..."; the chain still folds."""
    text = ("Traceback (most recent call last):\n"
            '  File "/x/models.py", line 3, in load\n'
            "pydantic_core._pydantic_core.ValidationError: 1 validation error for Item\n"
            "name\n"
            "  Field required [type=missing, input_value={}, input_type=dict]\n"
            "    For further information visit https://errors.pydantic.dev/2/v/missing\n"
            "\n"
            "During handling of the above exception, another exception occurred:\n"
            "\n"
            "Traceback (most recent call last):\n"
            '  File "/x/route.py", line 9, in handler\n'
            "RuntimeError: bad item\n")
    events = detect.extract_events(text)
    assert [e["message"] for e in events] == ["RuntimeError: bad item"]


def test_two_chains_and_a_plain_traceback_are_three_events():
    plain = ("Traceback (most recent call last):\n"
             '  File "/x.py", line 1, in f\n'
             "KeyError: 'k'\n")
    events = detect.extract_events(CHAIN_3 + CHAIN_3 + plain)
    assert [e["message"] for e in events] == [
        "RuntimeError: busy", "RuntimeError: busy", "KeyError: 'k'"]


def test_a_traceback_passing_through_a_changed_file_does_not_name_it():
    """Only the raising frame counts; a hot file mid-stack is not causal."""
    events = detect.extract_events(CHAIN_3 * 2)
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=["scripts/automod/state.py"],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert not fired, why
    fired, why = detect.error_spike(
        events, chronic=set(), changed_paths=["agent_mcp/automod_tools.py"],
        novel_threshold=5, fatal_distinct_threshold=3, changed_path_threshold=2)
    assert fired and "changed path" in why


def test_a_traceback_is_dated_by_the_nearest_preceding_stamp():
    text = ("2026-09-06 08:59:59,000 [INFO] lloyd-x: hello\n"
            "2026-09-06 09:00:01,000 [ERROR] lloyd-x: failed\n" + CHAIN_3)
    tb = [e for e in detect.extract_events(text) if e["level"] == "TRACEBACK"]
    assert tb[0]["hour"] == "2026-09-06 09"
    assert detect.extract_events(CHAIN_3)[0]["hour"] == ""


# ---------------------------------------------------------------------------
# CUSUM
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------

def test_a_large_row_drop_is_damage():
    hit, why = detect.data_damage(12000, 9000, 0.05)
    assert hit and "dropped" in why


def test_a_small_delta_is_not_damage():
    hit, _ = detect.data_damage(12000, 11800, 0.05)
    assert not hit


def test_growth_is_not_damage():
    hit, _ = detect.data_damage(12000, 13000, 0.05)
    assert not hit


def test_missing_baseline_never_fires():
    assert detect.data_damage(None, 100, 0.05)[0] is False
    assert detect.data_damage(0, 0, 0.05)[0] is False


# ── an unreadable knowledge graph is not an intact one (#1525) ──────────────
# `detect.data_damage` above is a pure predicate over two numbers, and those four
# nodes are all it ever had. The defect lived one level up: the predicate answers
# "no baseline" both for a missing baseline and for a count that could not be
# taken, `evaluate_data_damage` threw that reason away, and so a store that could
# not be opened at all — the shape a moved data root leaves behind — reached the
# journal as "data intact". These call the real method on a real Guardian with
# only the counters' inputs substituted, so what is exercised is the reporting,
# not a stub's return value.

def _kg_store(path, rows: int) -> str:
    """A knowledge-graph store with `rows` rows, at `path`."""
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY, src TEXT, dst TEXT)")
    con.executemany("INSERT INTO edges (src, dst) VALUES (?, ?)",
                    [(f"e{i}", f"t{i}") for i in range(rows)])
    con.commit()
    con.close()
    return str(path)


def _damage_guardian(tmp_path, monkeypatch, *, kg_db: str, current: dict):
    """A Guardian whose only real behaviour is `evaluate_data_damage`."""
    import types

    import guardian as G

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(G.policy, "KG_DB", kg_db)
    # The vault half is fixed at "unchanged", so every assertion below is about
    # the graph read and cannot be satisfied by a vault finding.
    monkeypatch.setattr(G, "count_vault_files", lambda root: 400)
    return g, dict(current)


def test_a_graph_that_cannot_be_opened_is_reported_unreadable_not_intact(tmp_path,
                                                                          monkeypatch):
    """The store is absent, which is what a root that moved looks like to this
    watchdog, and it is the case #1525 names as the risk of the restated path."""
    missing = str(tmp_path / "moved-away" / "kg.sqlite")
    g, current = _damage_guardian(
        tmp_path, monkeypatch, kg_db=missing,
        current={"kg_rows": 1000, "vault_files": 400})

    hit, why = g.evaluate_data_damage(current)

    assert hit is False, "an unreadable store is not evidence of damage to roll back"
    assert "UNREADABLE" in why, f"reported {why!r} for a store it never opened"
    assert "data intact" not in why, why
    assert missing in why, f"the reason must name the store it could not read: {why!r}"


def test_a_store_whose_read_raises_is_reported_unreadable_too(tmp_path, monkeypatch):
    """The file is there and is not a database: `count_kg_rows` swallows that into
    the same None, so the reporting has to carry it — the second failure shape
    `except Exception: return None` hid."""
    junk = tmp_path / "kg.sqlite"
    junk.write_bytes(b"not a database, just bytes with a sqlite suffix")
    g, current = _damage_guardian(
        tmp_path, monkeypatch, kg_db=str(junk),
        current={"kg_rows": 1000, "vault_files": 400})

    hit, why = g.evaluate_data_damage(current)

    assert hit is False and "UNREADABLE" in why and "data intact" not in why, why


def test_the_healthy_read_still_reports_data_intact(tmp_path, monkeypatch):
    """The positive control, in both directions. `data intact` has to survive a
    store that really was counted, or the node above could be satisfied by a
    reason that always complains; and the same call has to still fire on a real
    drop, or `data intact` would be a constant and the tripwire a decoration."""
    store = _kg_store(tmp_path / "kg.sqlite", 950)
    g, current = _damage_guardian(
        tmp_path, monkeypatch, kg_db=store,
        current={"kg_rows": 1000, "vault_files": 400})

    assert g.evaluate_data_damage(current) == (False, "data intact")

    _kg_store(tmp_path / "dropped.sqlite", 900)
    g2, _ = _damage_guardian(
        tmp_path, monkeypatch, kg_db=str(tmp_path / "dropped.sqlite"),
        current={"kg_rows": 1000, "vault_files": 400})
    hit, why = g2.evaluate_data_damage({"kg_rows": 1000, "vault_files": 400})
    assert hit and "knowledge graph rows" in why and "dropped 10.0%" in why, why


def test_a_missing_path_is_reported_as_no_path(tmp_path, monkeypatch):
    """`policy.KG_DB` empty is the shape of a resolver that produced nothing at
    all; the reason has to say that rather than name a file."""
    g, current = _damage_guardian(
        tmp_path, monkeypatch, kg_db="",
        current={"kg_rows": 1000, "vault_files": 400})

    hit, why = g.evaluate_data_damage(current)

    assert hit is False and "UNREADABLE" in why, why
    assert "no path given" in why, why


def test_the_unreadable_reason_says_which_branch_named_the_path(tmp_path, monkeypatch):
    """The reason carries the branch that produced the path, not just the path.

    On the deployed box the resolver and the fallback literal name the SAME file —
    the fallback root and the production data root are both
    `/home/alansrobotlab/lloyd-data` — so a printed path alone can never tell "the
    data root moved" apart from "the resolver could not be loaded", which are two
    incidents with two different fixes. `policy.kg_db_path` returns the branch
    beside the path precisely so this line can say which one the watchdog was in.
    """
    import guardian as G

    missing = str(tmp_path / "moved-away" / "kg.sqlite")
    g, current = _damage_guardian(
        tmp_path, monkeypatch, kg_db=missing,
        current={"kg_rows": 1000, "vault_files": 400})

    monkeypatch.setattr(G.policy, "KG_DB_SOURCE", G.policy.KG_SOURCE_FALLBACK)
    hit, why = g.evaluate_data_damage(current)
    assert hit is False and "UNREADABLE" in why, why
    assert G.policy.KG_SOURCE_FALLBACK in why, (
        f"a degraded path was reported as if the resolver had answered: {why!r}")

    monkeypatch.setattr(G.policy, "KG_DB_SOURCE", G.policy.KG_SOURCE_RESOLVER)
    hit2, why2 = g.evaluate_data_damage(current)
    assert hit2 is False and G.policy.KG_SOURCE_RESOLVER in why2, why2
    assert G.policy.KG_SOURCE_FALLBACK not in why2, (
        f"the branch label is a constant, not an appendage: {why2!r}")


def _observing_guardian(tmp_path, monkeypatch, *, kg_db: str, store_rows: int | None):
    """A Guardian inside an observation window whose liveness is healthy.

    `restart: False` so the error leg is skipped and only the data leg can fire:
    the error log belongs to services a non-restarting landing never restarted,
    and this test is about the store read. `store_rows=None` means no file at
    that path at all — what a moved data root leaves behind.

    The four subsystem probes `tick()` runs before its decision
    (`drain_logs`, `check_vault`, `check_data`, `check_memory`) are stubbed, not
    left running: `check_data` acts on the machine's real data root, and on a box
    whose tripwire is armed it writes the halt marker, pauses workers and pages —
    none of which a store-read test is entitled to do. The one leg under test is
    the data-damage evaluation, which is called directly by `tick()` and stays
    real.
    """
    import time
    import types

    import guardian as G

    store = tmp_path / "kg.sqlite"
    if store_rows is not None:
        _kg_store(store, store_rows)
    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    current = {"commit": "b" * 40, "errors_until_ts": time.time() + 600,
               "restart": False, "kg_rows": 1000, "vault_files": 400}
    monkeypatch.setattr(g.state, "current", lambda: current)
    monkeypatch.setattr(g.state, "is_broken", lambda: False)
    monkeypatch.setattr(g.state, "pause_remaining", lambda cap: 0.0)
    monkeypatch.setattr(g, "collect", lambda: {"now": NOW, "supervisord": "ok",
                                              "procs": {}, "probes": {}})
    monkeypatch.setattr(g, "evaluate_liveness", lambda snap: (False, "healthy"))
    monkeypatch.setattr(g, "heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(g, "drain_logs", lambda: None)
    monkeypatch.setattr(g, "check_vault", lambda: None)
    monkeypatch.setattr(g, "check_data", lambda: None)
    monkeypatch.setattr(g, "check_memory", lambda: None)
    # #4569 seats `check_cert_expiry` above the tick's early returns; a temp repo
    # holds no tailnet pair, so it would page about that on every tick driven below.
    monkeypatch.setattr(g, "check_cert_expiry", lambda *a, **k: None)
    rolled: list = []

    def _record_rollback(*a, **k):
        # Records the call and returns the bool the real `do_rollback` returns. A
        # one-line lambda wrapping a mutating call would return that call's own
        # truthiness, which no reader can check and no assertion here reads: every
        # assertion below looks at `rolled`, never at this bool.
        rolled.append(a)
        return True

    monkeypatch.setattr(g, "do_rollback", _record_rollback)
    monkeypatch.setattr(G.policy, "KG_DB", kg_db)
    monkeypatch.setattr(G, "count_vault_files", lambda root: 400)

    lines: list = []
    monkeypatch.setattr(G, "log", lambda msg: lines.append(msg))
    return g, rolled, lines


def test_an_unreadable_graph_reaches_the_journal_and_rolls_back_nothing(tmp_path,
                                                                       monkeypatch):
    """Clause 3's second half, one level up: the tick call site.

    `evaluate_data_damage` returned the right reason and `tick()` read it only
    under `if damaged:`, so the unreadable verdict — the one thing that would
    have shown a moved root — died in a local, and the journal carried neither
    `data intact` nor a warning: silence, which is what made the original defect
    unseeable. `count_kg_rows`'s docstring promises the path reaches the log
    line; this node is what makes that promise checkable. No rollback either
    way: a store this process cannot open is not evidence that the promoted
    commit deleted rows.
    """
    import guardian as G

    missing = str(tmp_path / "moved-away" / "kg.sqlite")
    g, rolled, lines = _observing_guardian(tmp_path, monkeypatch,
                                           kg_db=missing, store_rows=None)

    assert g.tick() == "observing"
    assert rolled == [], "an unreadable store must not revert a promotion"
    unreadable = [ln for ln in lines if "inconclusive" in ln]
    assert unreadable, f"the store read was never logged; the tick said: {lines!r}"
    assert G.KG_UNREADABLE_MARK in unreadable[0], unreadable[0]
    assert missing in unreadable[0], (
        f"the log line must name the store it could not open: {unreadable[0]!r}")


def test_a_counted_graph_stays_silent_in_the_journal(tmp_path, monkeypatch):
    """The control: the log line has to be about the unreadable read, not about
    observing. 950 rows against a 1000-row baseline is inside the 5% floor, so
    the tick is healthy and must add no data line at all — otherwise the node
    above would pass on an unconditional log and `observing` would always look
    like a store that could not be read."""
    import guardian as G

    g, rolled, lines = _observing_guardian(tmp_path, monkeypatch,
                                           kg_db=str(tmp_path / "kg.sqlite"),
                                           store_rows=950)

    assert g.tick() == "observing"
    assert rolled == []
    assert not [ln for ln in lines if G.KG_UNREADABLE_MARK in ln], lines
    assert not [ln for ln in lines if "data" in ln], lines


# ---------------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    ("took 1.5s to finish", "took 92.1s to finish"),
    ("sha abc1234def5678", "sha 99ff00aa11bb22"),
    ("read /home/alan/lloyd/app/x.py", "read /home/alan/lloyd/app/y.py"),
])
def test_normalization_collapses_varying_parts(a, b):
    assert detect.normalize_message(a) == detect.normalize_message(b)


# ---------------------------------------------------------------------------
# When rollback is appropriate at all
#
# These guard the two cases where the correct action is to alert rather than to
# rewrite history. Both are about the same thing: a rollback is only ever the
# right answer for a commit the loop promoted and is still observing.
# ---------------------------------------------------------------------------

def _guardian(tmp_path, monkeypatch, *, current, head, lkg):
    """A Guardian with I/O stubbed, for exercising tick()'s decision path."""
    import types

    import guardian as G
    import rollback as RB

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(g.state, "current", lambda: current)
    monkeypatch.setattr(g.state, "lkg", lambda: {"commit": lkg})
    monkeypatch.setattr(g.state, "rollback_target", lambda: (lkg, "test"))
    monkeypatch.setattr(g.state, "is_broken", lambda: False)
    monkeypatch.setattr(g.state, "pause_remaining", lambda cap: 0.0)
    monkeypatch.setattr(RB, "head_commit", lambda repo: head)
    monkeypatch.setattr(g, "collect", lambda: {"now": NOW, "supervisord": "ok",
                                               "procs": {}, "probes": {}})
    monkeypatch.setattr(g, "evaluate_liveness", lambda snap: (True, "backend FATAL"))
    monkeypatch.setattr(g, "heartbeat", lambda *a, **k: None)
    # #4569 seats `check_cert_expiry` above the tick's early returns; a temp repo
    # holds no tailnet pair, so its page would become `alerts[0]` for the nodes below
    # that index the first alert. Nothing here is about certificates.
    monkeypatch.setattr(g, "check_cert_expiry", lambda *a, **k: None)

    # Each stub records its own call and nothing else. Every assertion below
    # reads `rolled` / `alerts`; the bools are there only because the real methods
    # return bool, so they are written out as defs with an explicit return rather
    # than wrapped in a lambda whose value a reader would have to reason about.
    rolled: list = []
    alerts: list = []

    def _record_rollback(*a):
        rolled.append(a)
        return True

    monkeypatch.setattr(g, "do_rollback", _record_rollback)
    monkeypatch.setattr(g, "alert", lambda *a, **k: alerts.append(a))
    return g, rolled, alerts


def test_a_crash_with_nothing_under_observation_does_not_revert(tmp_path, monkeypatch):
    """The case that actually bites.

    HEAD legitimately differs from last-known-good most of the time — a human
    commit, a nightly job. Reverting on a crash then would destroy work no
    promotion ever asked the guardian to judge.
    """
    g, rolled, alerts = _guardian(tmp_path, monkeypatch,
                                  current=None, head="b" * 40, lkg="a" * 40)
    assert g.tick() == "down_unobserved"
    assert rolled == [], "reverted a commit that no promotion was observing"
    assert alerts and "no promotion to revert" in alerts[0][1]


def test_a_crash_while_observing_a_promotion_does_revert(tmp_path, monkeypatch):
    g, rolled, _ = _guardian(tmp_path, monkeypatch,
                             current={"commit": "b" * 40, "errors_until_ts": 0},
                             head="b" * 40, lkg="a" * 40)
    assert g.tick() == "rolling_back"
    assert rolled and rolled[0][0] == "crash"


# ---------------------------------------------------------------------------
# Settle — the only path that advances last-known-good
#
# The promoter deliberately never writes LKG. If this path is wrong, "last
# known good" silently stops meaning "observed healthy in production" and a
# later rollback aims at a commit that was never watched.
# ---------------------------------------------------------------------------

def _settle_guardian(tmp_path, monkeypatch, current, *, degraded=None, streaks=None):
    import types

    import guardian as G
    import probes as P

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(P, "probe", lambda url, t: {
        "ok": True, "status": 200,
        "body": {"status": "ok", "degraded_modules": degraded or []},
        "error": None, "latency_ms": 1.0})
    written: dict = {}
    monkeypatch.setattr(g.state, "set_lkg",
                        lambda commit, **kw: written.update({"commit": commit, **kw}))
    cleared: list = []
    monkeypatch.setattr(g.state, "clear_current", lambda: cleared.append(True))
    monkeypatch.setattr(G.gstate, "append_event", lambda *a, **k: None)
    for attr, value in (streaks or {}).items():
        setattr(g, attr, value)
    g.maybe_settle(current)
    return written, cleared


def test_settle_advances_last_known_good_once_the_window_closes(tmp_path, monkeypatch):
    written, cleared = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "errors_until_ts": NOW - 1_000_000})
    assert written["commit"] == "b" * 40
    assert cleared, "the observation record must be cleared once settled"


def test_settle_does_not_fire_before_the_window_closes(tmp_path, monkeypatch):
    import time
    written, cleared = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "errors_until_ts": time.time() + 600})
    assert written == {} and not cleared


def test_settle_does_not_fire_on_a_record_with_no_window(tmp_path, monkeypatch):
    """A `landing` record has null timestamps — nothing has been deployed."""
    written, _ = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "state": "landing", "errors_until_ts": None})
    assert written == {}


def test_settle_snapshots_the_mcp_degradation_baseline(tmp_path, monkeypatch):
    """So a module already degraded at settle cannot trigger a later rollback."""
    written, _ = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "errors_until_ts": NOW - 1_000_000},
        degraded=["thunderbird"])
    assert written["health"]["mcp_degraded_modules"] == ["thunderbird"]


@pytest.mark.parametrize("streaks", [
    {"probe_timeout": {"lloyd-mc:lloyd-backend": 1}},
    {"probe_fail": {"lloyd-mc:lloyd-mcp": 1}},
    {"probe_http": {"lloyd-mc:lloyd-backend": 2}},
    {"mcp_fatal_streak": 1},
])
def test_settle_waits_while_a_probe_streak_is_open(tmp_path, monkeypatch, streaks):
    """A backend hung past the window is not last-known-good (F3)."""
    written, cleared = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "errors_until_ts": NOW - 1_000_000}, streaks=streaks)
    assert written == {} and not cleared


def test_a_settle_held_by_flapping_probes_warns_once_and_never_rolls_back(
        tmp_path, monkeypatch):
    """Review fix 4: timeout and 503 reset each other; past 900s, one warning."""
    import types

    import guardian as G
    import policy
    import probes as P

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(P, "probe", lambda url, t: pytest.fail("settle must not proceed"))
    clock = [5000.0]
    monkeypatch.setattr(G.time, "monotonic", lambda: clock[0])
    alerts: list = []
    g.alert = lambda level, title, body, **kw: alerts.append(level)
    g.do_rollback = lambda *a, **k: pytest.fail("a held settle is not a rollback")
    current = {"commit": "b" * 40, "errors_until_ts": NOW - 1_000_000}
    prog = "lloyd-mc:lloyd-backend"
    for i in range(int(policy.SETTLE_DEFER_ALERT_SECONDS // 15) + 10):
        g.probe_timeout = {prog: 3} if i % 2 else {prog: 0}
        g.probe_http = {prog: 0} if i % 2 else {prog: 1}
        g.maybe_settle(current)
        clock[0] += 15.0
    assert alerts == ["warn"]


def test_a_stopped_synthesiser_does_not_hold_a_settle(tmp_path, monkeypatch):
    """agent-tts is not restarted by a promotion; its refusals are not evidence."""
    written, _ = _settle_guardian(
        tmp_path, monkeypatch,
        {"commit": "b" * 40, "errors_until_ts": NOW - 1_000_000},
        streaks={"probe_fail": {"agent-tts": 40}})
    assert written["commit"] == "b" * 40


def test_settle_ignores_a_record_with_no_commit(tmp_path, monkeypatch):
    written, _ = _settle_guardian(
        tmp_path, monkeypatch, {"errors_until_ts": NOW - 1_000_000})
    assert written == {}


# ---------------------------------------------------------------------------
# Why a probe failed matters more than that it failed
#
# Regression tests for a real false-positive rollback on 2026-09-06. An
# autoresearch round started 77 bench trials at 11:29:18; /health shares its
# event loop with that work, missed three consecutive 2s probes, and at
# 11:30:39 the guardian reverted a perfectly good promotion. A watchdog that
# reverts good code whenever the machine gets busy is worse than none.
# ---------------------------------------------------------------------------

def down2(proc, *, refused=0, timed_out=0, grace=45.0, seconds=None):
    # A timed-out tick costs the 10s probe plus the 5s sleep.
    return detect.process_down(
        proc, now=NOW, grace=grace,
        probe_fail_streak=refused, probe_threshold=3,
        probe_timeout_streak=timed_out,
        probe_timeout_seconds=timed_out * 15.0 if seconds is None else seconds,
        probe_timeout_budget=300.0, probe_timeout_min_ticks=4,
        start_history=[NOW - 3600],
        crash_loop_starts=3, crash_loop_window=180.0,
    )


def test_a_busy_backend_timing_out_is_not_dead():
    """The exact shape of the 11:30 false positive: three missed probes."""
    is_down, reason = down2(info(start_ago=600.0), timed_out=3)
    assert not is_down, reason


def test_timeouts_still_fire_eventually():
    """Unresponsive for five minutes is death, not busyness."""
    is_down, reason = down2(info(start_ago=600.0), timed_out=20)
    assert is_down and "unresponsive" in reason


def test_the_timeout_budget_is_seconds_not_ticks():
    """24 ticks of 15s each were 360s, not the "2 min" the comment claimed."""
    assert not down2(info(start_ago=600.0), timed_out=19)[0]         # 285s
    assert down2(info(start_ago=600.0), timed_out=20)[0]             # 300s
    # One stalled guardian tick cannot span the budget on its own.
    assert not down2(info(start_ago=600.0), timed_out=2, seconds=600.0)[0]


def test_the_guardian_times_a_timeout_streak_from_its_first_failure(tmp_path, monkeypatch):
    import time as T
    import types

    import guardian as G

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    clock = [1000.0]
    monkeypatch.setattr(G.time, "monotonic", lambda: clock[0])
    prog = "lloyd-mc:lloyd-backend"

    def tick(kind):
        snap = {"now": T.time(),
                "procs": {prog: {"statename": "RUNNING", "start": T.time() - 3600}},
                "probes": {prog: {"ok": kind == "ok", "kind": kind, "status": None,
                                  "body": None, "error": None}}}
        down, why = g.evaluate_liveness(snap)
        clock[0] += 15.0
        return down

    assert [tick("timeout") for _ in range(20)] == [False] * 20  # 0..285s
    assert tick("timeout") is True                                 # 300s
    tick("ok")
    assert g.probe_timeout_since == {} and not g.probe_streaks_open()
    assert tick("timeout") is False


def test_the_timeout_budget_is_the_reviewed_five_minutes():
    """It may outlast the 300s window because settle defers on an open streak."""
    import policy

    assert policy.PROBE_TIMEOUT_BUDGET_SECONDS == 300.0
    assert policy.PROBE_TIMEOUT_MIN_TICKS == 4


def test_a_refused_connection_is_death_on_the_short_budget():
    """Nothing listening means the process is gone — no patience required."""
    is_down, reason = down2(info(start_ago=600.0), refused=3)
    assert is_down and "refused" in reason


def test_refused_and_timeout_budgets_are_independent():
    assert not down2(info(start_ago=600.0), refused=2, timed_out=7)[0]
    assert down2(info(start_ago=600.0), refused=3, timed_out=0)[0]


def test_the_probe_classifies_a_refusal_separately_from_a_timeout():
    import probes

    # Nothing listening on this port.
    result = probes.probe("http://127.0.0.1:9/health", 0.5)
    assert not result["ok"]
    assert result["kind"] in ("refused", "timeout"), result


def test_the_timeout_budget_covers_a_realistic_busy_window():
    """77 bench trials took ~90s of loop pressure; the budget must exceed it."""
    import policy

    assert policy.PROBE_TIMEOUT_BUDGET_SECONDS >= 100
    assert policy.PROBE_TIMEOUT_SECONDS >= 10, (
        "a 2s timeout is shorter than a loaded event loop's scheduling delay")


def test_the_supervisor_rpc_timeout_exceeds_stopwaitsecs():
    """A blocking stopProcess(wait=True) legitimately takes stopwaitsecs.

    At the old 5s client timeout the guardian logged "stop: error: timed out"
    for a stop that was working, and proceeded without knowing whether the
    writers were down — which is the one thing the stop-before-reset ordering
    exists to guarantee.
    """
    import policy

    assert policy.SUPERVISOR_RPC_TIMEOUT > 15.0


# ---------------------------------------------------------------------------
# A rehearsal must not look like a production incident
#
# The drill runs a REAL guardian against a throwaway repo. Without scoping, its
# test rollbacks land in the live vault daily note and file real backlog tasks.
# That happened on 2026-09-06: two drill rollbacks (26574f87, ddd6d1d0) were
# written to the daily note naming commits that exist only in a deleted scratch
# clone, and reading that note later suggested the audit trail had lost events.
# ---------------------------------------------------------------------------

def test_external_channels_are_suppressible(tmp_path):
    import notify

    vault = tmp_path / "obsidian" / "memory"
    vault.mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(tmp_path / "obsidian"), external=False)
    res = n.alert("critical", "drill rollback", "should stay local",
                  trigger="crash", commit="a" * 40)

    assert set(res) == {"ledger", "alert_file"}, res
    assert list(vault.glob("*.md")) == [], "a drill wrote into the vault"
    assert "backlog" not in res and "desktop" not in res


def test_external_channels_fire_by_default(tmp_path):
    import notify

    (tmp_path / "obsidian" / "memory").mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(tmp_path / "obsidian"),
                        backend_url="http://127.0.0.1:1")
    res = n.alert("warn", "real rollback", "body")
    assert "vault" in res and res["vault"] is True


def test_no_test_reaches_the_users_screen(tmp_path, monkeypatch):
    """`external=False` was never the whole mute.

    The toast and the journal line only need a session bus, so any in-process
    test that builds a default `Notifier` paints the user's screen — which is
    how `Lloyd guardian: real rollback / body` appeared on 2026-09-07, once
    per gate run, with the literal word "body" as the detail because
    "real rollback"/"body" are fixture strings from
    `test_guardian_predicates.py` and `test_guardian_speak.py`. Asserting on
    the *command* rather than the returned bool: `_run` reports True whenever
    it managed to spawn `notify-send`, so a bool is not evidence of either
    delivery or suppression.
    """
    import notify

    seen: list[list[str]] = []

    def _record_run(cmd, timeout=5.0):
        # Records the command it was handed. The bool mirrors what the real `_run`
        # returns once it has spawned something; nothing here reads it, because the
        # node below asserts on the command list, not the bool.
        seen.append(list(cmd))
        return True

    monkeypatch.setattr(notify, "_run", _record_run)
    (tmp_path / "obsidian" / "memory").mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(tmp_path / "obsidian"),
                        backend_url="http://127.0.0.1:1")

    res = n.alert("critical", "real rollback", "body")

    flat = " ".join(" ".join(c) for c in seen)
    assert "notify-send" not in flat, f"a test toasted the user: {flat}"
    assert "systemd-cat" not in flat, f"a test wrote to the live journal: {flat}"
    assert res["desktop"] is False and res["journal"] is False, res
    assert res["vault"] is True, "the in-suite mute must not reach the vault scope"


def test_the_room_channels_are_switches_not_dead_code(tmp_path, monkeypatch):
    """The mirror-image risk: an env gate that is always False makes the two
    tests above pass for the wrong reason, and the real guardian silently
    stops notifying. Opt one test back in and require both commands."""
    import notify

    seen: list[list[str]] = []

    def _record_run(cmd, timeout=5.0):
        # Records the command and reports success, which is the real `_run`'s
        # answer once `notify-send` has been spawned — the `res[... ] is True`
        # assertions below are only reachable through that return value.
        seen.append(list(cmd))
        return True

    monkeypatch.setattr(notify, "_run", _record_run)
    monkeypatch.setenv("LLOYD_DESKTOP_ALERTS", "1")
    monkeypatch.setenv("LLOYD_JOURNAL_ALERTS", "1")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    (tmp_path / "obsidian" / "memory").mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(tmp_path / "obsidian"),
                        backend_url="http://127.0.0.1:1")

    res = n.alert("critical", "real rollback", "the detail text")

    flat = " ".join(" ".join(c) for c in seen)
    assert "notify-send" in flat and "-u critical" in flat, flat
    assert "Lloyd guardian: real rollback" in flat, flat
    assert "the detail text" in flat, "the toast lost its body"
    assert "systemd-cat" in flat, flat
    assert res["desktop"] is True and res["journal"] is True, res


def test_the_drill_passes_no_external_alerts(tmp_path):
    """The flag is only useful if rehearse.py actually sends it."""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent /
           "scripts" / "automod" / "rehearse.py").read_text()
    assert "--no-external-alerts" in src


def test_repeated_identical_alerts_are_suppressed(tmp_path, monkeypatch):
    """A persistent condition ticks every 5s; five identical notices in 30
    seconds bury the one that matters."""
    import types

    import guardian as G
    import policy

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "s"),
        guardian_state=str(tmp_path / "g"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0, no_external_alerts=True,
    )
    g = G.Guardian(args)
    sent: list = []
    monkeypatch.setattr(g.notifier, "alert",
                        lambda *a, **k: sent.append(a[1]) or {})

    for _ in range(5):
        g.alert("error", "Service down, but no promotion to revert", "body")
    assert len(sent) == 1, f"expected 1 fan-out, got {len(sent)}"

    # A different condition still gets through immediately.
    g.alert("error", "Something else entirely", "body")
    assert len(sent) == 2

    # And the same one fires again once the window has passed.
    g._alert_seen["Service down, but no promotion to revert"] -= policy.ALERT_REPEAT_SECONDS + 1
    g.alert("error", "Service down, but no promotion to revert", "body")
    assert len(sent) == 3


# ---------------------------------------------------------------------------
# An alert that asks for a human must land in a queue (backlog #775)
#
# `Notifier.alert` filed a backlog task only on `level == "critical" or trigger`.
# The guardian's three "cannot act on this" sites all fire `level="error"` with
# no trigger — two of them ending in the words "this needs a human" — so the one
# channel that becomes work a human later sees was skipped, while the four
# surfaces that did fire (ALERT.md is last-writer-wins, the vault note lands in a
# 300-section daily note, toast and voice are ephemeral) were none of them a
# queue. Measured: 15 "Service down, but no promotion to revert" rows in
# promotions.jsonl from 2026-09-06 to 2026-09-14, and no backlog item for any of
# them. Every observable below is the *dict key*, not its bool: the POST goes to
# a dead port, so `"backlog" in res` proves the routing decision while
# `res["backlog"] is False` would only prove the backend was down.
# ---------------------------------------------------------------------------

# Hand-written, modelled on the sentence at guardian.py's unobserved-liveness
# site — it is NOT read out of guardian.py, so rewording that call site would
# leave clause 1's test green on its own. Two other tests are what actually
# guard the prose: `test_the_three_sites_that_cannot_act_all_ask_for_a_human`
# requires each of the three sites to pass the flag, and requires
# `notify.asks_for_a_human` to still match text that is really in guardian.py, so
# the fallback cannot rot into dead code while this constant keeps filing.
NEEDS_HUMAN_BODY = (
    "lloyd-mc:lloyd-backend: STOPPED without an intentional stop\n\n"
    "HEAD is 1234abcd and no self-modification is being observed, so this is "
    "infrastructure rather than a bad change. Not rewriting history — this needs "
    "a human."
)

# Clause 2's no-spam fixture: title and body transcribed verbatim from the
# `supervisord was unreachable` site in guardian.py — the one cannot-act-shaped
# alert the guardian files at `level="error"` with no trigger and no declaration,
# *after* it has already fixed the problem by restarting
# `agent-supervisord.service`, and which fires again on every tick the supervisor
# stays unreachable. It is the fixture that makes clause 2 bite: a route keyed on
# severity alone would file a board item for this one every
# `policy.ALERT_REPEAT_SECONDS` forever. `test_the_no_spam_fixture_is_live` keeps
# the transcription honest.
SUPERVISORD_RESTART = (
    "supervisord was unreachable",
    "Restarted agent-supervisord.service. No code was reverted — an unreachable "
    "supervisor is infrastructure, not a bad promotion.",
)


def _routing_notifier(tmp_path):
    """A Notifier that cannot deliver, so the returned keys carry no other
    variable. `memory/` has to exist or the vault channel fails too and its
    False reads as part of the result under test."""
    import notify

    (tmp_path / "obsidian" / "memory").mkdir(parents=True, exist_ok=True)
    return notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                           vault_root=str(tmp_path / "obsidian"),
                           backend_url="http://127.0.0.1:1")


def test_needs_human_alert_is_routed_to_a_backlog_task(tmp_path):
    """Clause 1. An error-level alert whose body declares it needs a human is
    routed to `_backlog_task`. Before this change the gate read level and
    trigger only, so this exact call returned ledger/journal/desktop/voice/vault
    and no `backlog` key — which is why 15 real notices filed nothing."""
    res = _routing_notifier(tmp_path).alert(
        "error", "Service down, but no promotion to revert", NEEDS_HUMAN_BODY)

    assert "backlog" in res, f"needs-a-human alert filed no task: {sorted(res)}"


def test_plain_error_alert_still_files_no_backlog_task(tmp_path):
    """Clause 2. The route is a declaration, not a severity, and the fixture is
    the loudest self-healing alert the guardian owns: the `supervisord was
    unreachable` site, which files at `level="error"` with no trigger and no
    declaration *after* it has restarted `agent-supervisord.service` itself and
    returns `infra_down`. It re-fires for as long as the supervisor stays
    unreachable, so a gate keyed on severity alone would hand the board a new
    item every `ALERT_REPEAT_SECONDS` for a condition the guardian already
    fixed — which is the failure this clause exists to rule out."""
    res = _routing_notifier(tmp_path).alert("error", *SUPERVISORD_RESTART)

    assert "backlog" not in res, f"an unlabelled error alert reached the board: {res}"


def _str_constants(src: str) -> dict[str, str]:
    """Module-level `NAME = "string"` bindings of a source file, by name."""
    import ast

    out: dict[str, str] = {}
    for node in ast.iter_child_nodes(ast.parse(src)):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    out[tgt.id] = node.value.value
    return out


def _title_arg(node, consts: dict[str, str]):
    """The string a call passes as its title — spelled out, or named (#3019).

    The two latch-backed alert titles are module constants now, because
    `Guardian.reconcile_stranded_alert` has to recognise them from ALERT.md's H1
    without ever having raised them, and a second copy of a title is how a
    reconciliation quietly stops sealing anything. The two nodes that read call sites
    for exactly those titles therefore move from "the literal is spelled at the call
    site" to "the title argument resolves to this literal" — resolved through
    guardian.py's own assignments, so only a real binding satisfies it."""
    import ast

    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def test_the_no_spam_fixture_is_live():
    """Clause 2's bite depends on its fixture being a live site. The title and
    body above are transcribed from guardian.py, not read out of it, so a reword
    would leave this file asserting about a sentence no longer in the tree. The
    clause rules out a severity-only gate only while that site is still
    error-level, still carries no `needs_human` flag, and still never says the
    phrase — all four are checked here. Parsed rather than text-matched because
    the claims are about argument *positions* (which argument is the level, which
    the body), which a slice of source text cannot answer."""
    import ast

    import notify

    src = (Path(__file__).resolve().parent.parent /
           "agent-services" / "guardian" / "guardian.py").read_text()
    consts = _str_constants(src)
    site = None
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "alert"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
                and len(node.args) >= 3
                and _title_arg(node.args[1], consts) == SUPERVISORD_RESTART[0]):
            site = node
    assert site is not None, "the `supervisord was unreachable` call site is gone"
    assert ast.literal_eval(site.args[0]) == "error", (
        "that site is no longer error-level, so it stops separating a "
        "severity-only gate from a declaration-only one")
    assert ast.literal_eval(site.args[2]) == SUPERVISORD_RESTART[1], (
        "guardian.py reworded that alert; re-transcribe SUPERVISORD_RESTART "
        "instead of editing this assert to match")
    assert not any(k.arg == "needs_human" for k in site.keywords), (
        "the site now declares itself, so it is no longer the unlabelled case")
    assert not notify.asks_for_a_human(*SUPERVISORD_RESTART), (
        "the fixture text now trips the prose fallback, so clause 2's negative "
        "case has quietly become a positive one")


def test_the_supervisord_restart_alert_carries_evidence_to_the_ledger(tmp_path, monkeypatch):
    """Clause 4 of #1178, the supervisord half. Every `supervisord was
    unreachable` row in the ledger carried `evidence: ""`, so the 2026-09-15
    oomd kill of the whole unit (620 processes) and a slow socket left the same
    record. The site must hand `notify.alert(evidence=)` what it saw — the
    streak, the probe's own error string and the restart's rc — and the row
    must carry it. Run through the real Notifier with external channels off so
    the assertion is on the ledger file, not on a stub's kwargs; `systemctl` is
    intercepted, because the real call would restart production's supervisor."""
    import subprocess
    import types

    import gstate
    import guardian as G
    import policy

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "s"),
        guardian_state=str(tmp_path / "g"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0, no_external_alerts=True,
    )
    g = G.Guardian(args)
    for quiet in ("drain_logs", "check_vault", "check_data", "check_memory"):
        monkeypatch.setattr(g, quiet, lambda: None)
    monkeypatch.setattr(g, "collect", lambda: {
        "now": NOW, "supervisord": "unreachable", "procs": {}, "probes": {},
        "supervisord_error": "[Errno 111] Connection refused (/tmp/agent-supervisor.sock)"})
    ran: list = []

    def _fake_run(argv, **kw):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(G.subprocess, "run", _fake_run)
    g.sup_down_streak = policy.SUPERVISORD_DOWN_STREAK - 1

    assert g.tick() == "infra_down"
    assert ran == [["systemctl", "--user", "restart", policy.SUPERVISORD_UNIT]]

    rows = [r for r in gstate.read_events(g.state.ledger)
            if r.get("event") == "alert" and r.get("title") == SUPERVISORD_RESTART[0]]
    assert len(rows) == 1, rows
    evidence = rows[0]["evidence"]
    assert evidence, "the ledger row still carries no evidence"
    assert "Connection refused" in evidence, evidence
    assert f"{policy.SUPERVISORD_DOWN_STREAK} consecutive ticks" in evidence, evidence
    assert "rc=0" in evidence, evidence
    assert rows[0]["body"] == SUPERVISORD_RESTART[1], "the body is the no-spam fixture; evidence rides beside it"


def test_needs_human_flag_routes_an_alert_that_never_says_so(tmp_path):
    """Clause 3. The family has three members and only two say the words.
    "Guardian self-test failed" — fired 2026-09-10T13:26:58Z and
    2026-09-15T20:34:52Z per the guardian ledger — contains no such phrase, so
    prose matching alone covers two of three and breaks on every reword. The
    explicit flag is what covers the whole family."""
    res = _routing_notifier(tmp_path).alert(
        "error", "Guardian self-test failed",
        "The watchdog can no longer perform one of its own preconditions.",
        needs_human=True)

    assert "backlog" in res, f"needs_human=True did not route: {sorted(res)}"


def test_critical_and_trigger_routing_is_unchanged(tmp_path):
    """Clause 4. The two routes that already worked are untouched: `critical`
    (every `escalate()`) and a `trigger`-carrying rollback still file."""
    n = _routing_notifier(tmp_path)

    assert "backlog" in n.alert("critical", "Rollback floor breached",
                                "target predates the floor"), "critical stopped filing"
    assert "backlog" in n.alert("error", "Rolled back to last known good",
                                "reverted a1b2c3d4", trigger="crash"), \
        "a triggered rollback stopped filing"


def test_drill_alert_stays_local_even_while_asking_for_a_human(tmp_path):
    """Clause 4, second half. `external=False` returns above every external
    channel, and the new route must sit *behind* that return: on 2026-09-06 two
    drill rollbacks landed in the live vault daily note naming commits that only
    existed in a deleted scratch clone."""
    import notify

    vault = tmp_path / "obsidian" / "memory"
    vault.mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(tmp_path / "obsidian"), external=False)

    res = n.alert("error", "drill: service down", NEEDS_HUMAN_BODY, needs_human=True)

    assert set(res) == {"ledger", "alert_file"}, res
    assert list(vault.glob("*.md")) == [], "a drill wrote into the vault"


def test_the_needs_human_route_is_covered_by_repeat_suppression(tmp_path, monkeypatch):
    """Clause 5. Suppression lives in `Guardian.alert`, above the notifier, so a
    route added inside `Notifier.alert` inherits it only if the flag survives the
    wrapper's `**kw` forwarding — and the observable is filings, not fan-outs. A
    condition that lasts days ticks every 5 s and re-announces once per
    `policy.ALERT_REPEAT_SECONDS`; each of those must stay one board item.

    The body carries no prose marker on purpose, and the title is the self-test
    site's, which never says the words either: this is the one test that drives
    the *flag* through the real wrapper, so a `Guardian.alert` that stopped
    forwarding `**kw` would file nothing here and go red. Give it a marker in the
    body and the prose fallback routes the alert, the assert still sees one
    filing, and the flag becomes untested.

    The real `Notifier.alert` runs here (journal, toast and voice are env-muted
    for the suite by conftest; the vault root and the backend are pointed away
    from production, and `_backlog_task` is the one channel counted instead of
    POSTed)."""
    import types

    import guardian as G
    import policy

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "s"),
        guardian_state=str(tmp_path / "g"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0, no_external_alerts=True,
    )
    g = G.Guardian(args)
    g.notifier.external = True
    g.notifier.vault_root = tmp_path / "obsidian"
    (tmp_path / "obsidian" / "memory").mkdir(parents=True)
    filed: list = []

    def _file(title, text, commit, tag):
        """Counts the filing. The bool mirrors `_backlog_task`'s real return so
        the stub cannot be the reason an assertion passes — `filed` is the
        observable here, and it is what the asserts below read."""
        filed.append(title)
        return True

    monkeypatch.setattr(g.notifier, "_backlog_task", _file)

    for _ in range(3):
        g.alert("error", "Guardian self-test failed",
                "The watchdog can no longer perform one of its own preconditions.",
                needs_human=True)
    assert len(filed) == 1, (
        f"{len(filed)} tasks filed: a repeat inside one ALERT_REPEAT_SECONDS "
        "window re-files the board")

    # The window expiring files the next one, so this is suppression, not a mute.
    g._alert_seen["Guardian self-test failed"] -= policy.ALERT_REPEAT_SECONDS + 1
    g.alert("error", "Guardian self-test failed",
            "The watchdog can no longer perform one of its own preconditions.",
            needs_human=True)
    assert len(filed) == 2, f"an expired window must file again, got {len(filed)}"


@contextlib.contextmanager
def _stub_board(tmp_path, reply: dict | None = None, *, board_dir=None,
                board_read: str = "ok"):
    """A loopback stand-in for the backend's backlog routes, yielding the server and
    a `seen` dict recording what arrived: `path` and `body` for the last POST, every
    POST body in `posts`, and the list reads in `gets`.

    Two modes, and what differs between them is which half of the seam is real.

    * `board_dir=None` — POST answers the caller's hand-written `reply` and writes
      nothing. That has to stay: the shapes #1612 pins (`{"success": false}`, an id
      of `true`, no id at all) are ones the endpoint cannot send, and the whole point
      of those tests is a reply that lies about the file. The read is answered with an
      empty list — a readable board carrying nothing — so a filing test in this mode
      is not accidentally suppressed by #2080's guard.
    * `board_dir` given — **both** routes are the real ones. `backlog_task_create`
      writes a task file into that directory and its own reply goes back over the
      socket; `backlog_tasks` serialises whatever is in it. A file on that board is
      then evidence the guardian filed, and the absence of one evidence it did not,
      which is the only evidence #2080's clauses can use: `{"success": true, "id": N}`
      is the same process vouching for itself. `app.routers.backlog._BACKLOG_DIR` is
      redirected for the duration of the block and restored after it.

    `board_read` means something only with `board_dir`: `fail` answers the list read
    with a 500 while POST still works — the shape of a read that cannot be trusted,
    which is what clause 3 is about, and the seeded item stays on disk throughout so
    a working read WOULD have suppressed — `not-a-list` answers a JSON object, and
    `ok` runs the route.

    The read never writes `seen["path"]`, because #1612's tests read that key as
    "the filing request landed" and a GET that set it would make a guardian that only
    ever reads look like one that files."""
    import asyncio
    import json
    import threading
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import app.routers.backlog as BR

    seen: dict = {"posts": [], "gets": []}
    board = None if board_dir is None else Path(board_dir)
    saved_dir = BR._BACKLOG_DIR
    saved_boards = BR._backlog_board_map
    if board is not None:
        # Both halves of the real route run in here, so both of the corpus reads the
        # real route does have to be redirected — not just `_BACKLOG_DIR`. The create
        # consults `_backlog_board_map()` for the board name, and left alone that is a
        # scan of the whole live vault inside every node that files, which makes a test
        # about a temp directory answer differently depending on what is on the board
        # that day. Patched to empty the same way
        # `tests/test_backlog_okf_frontmatter.py::http_board` does it; the READ route
        # resolves the board by NAME from `fm["board"]`, so an empty id map costs it
        # nothing and it still answers from `board_dir`.
        BR._BACKLOG_DIR = board
        BR._backlog_board_map = lambda: {}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):  # noqa: N802
            body = json.loads(
                self.rfile.read(int(self.headers["Content-Length"])).decode())
            seen["path"] = self.path
            seen["body"] = body
            seen["posts"].append(body)
            if board is None:
                self._send(200, json.dumps(reply).encode())
                return
            response = asyncio.run(BR.backlog_task_create(_CapturedRequest(body)))
            self._send(response.status_code, response.body)

        def do_GET(self):  # noqa: N802
            seen["gets"].append(self.path)
            if board is None:
                self._send(200, b"[]")
            elif board_read == "fail":
                self._send(500, b'{"detail": "board unavailable"}')
            elif board_read == "not-a-list":
                self._send(200, b'{"detail": "board unavailable"}')
            else:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                args = {key: (query.get(key) or [""])[0]
                        for key in ("board_id", "status", "q", "done_since")}
                response = BR.backlog_tasks(**args)
                self._send(response.status_code, response.body)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (tmp_path / "obsidian" / "memory").mkdir(parents=True, exist_ok=True)
        yield server, seen
    finally:
        server.shutdown()
        server.server_close()
        BR._BACKLOG_DIR = saved_dir
        BR._backlog_board_map = saved_boards


#: The signature every #2080 test repeats. `Guardian self-test failed` is the alert
#: whose three copies (#1279, #1280, #1398) the item names, so the fixture is the
#: title the fix was written for rather than a made-up one.
DUPLICATE_TITLE = "Guardian self-test failed"


def _board_notifier(server, tmp_path):
    import notify

    return notify.Notifier(
        ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
        vault_root=str(tmp_path / "obsidian"),
        backend_url=f"http://127.0.0.1:{server.server_address[1]}")


def test_the_needs_human_route_posts_the_payload_the_board_reads(tmp_path):
    """Crosses the one process boundary this fix opens traffic to: the guardian
    process POSTs to `/api/backlog/task-create`, and the board's task file is
    written from that body's `name`/`description`/`status`. Keys are not
    validated leniently in the caller's favour — a payload sending `title`/`body`
    instead of `name`/`description` still gets 2xx, and the board keeps a task
    called "New Task" that says nothing — so `"backlog" in res` is not evidence
    across this seam. The evidence is `seen["body"]`.

    `res["backlog"]` is asserted last, for what it can prove and no more: the
    reply carries the real endpoint's shape, `{"success": true, "id": 999}`, so the
    value is `_backlog_task` accepting a filing. What makes that a decision rather
    than a constant is `test_no_board_reply_lacking_a_positive_integer_id_reads_as_delivered`,
    which fails this same call on nine replies that carry no positive integer id."""
    with _stub_board(tmp_path, {"success": True, "id": 999}) as (server, seen):
        res = _board_notifier(server, tmp_path).alert(
            "error", "Service down, but no promotion to revert", NEEDS_HUMAN_BODY)

    assert seen.get("path") == "/api/backlog/task-create", seen
    assert seen["body"]["name"] == ("[guardian] Service down, but no promotion "
                                    "to revert"), "the `name` key drifted"
    assert seen["body"]["status"] == "draft", (
        "autotriage reads `draft` alone, and an untriaged item at the implement "
        "pool's status is a dead state (#1990); `backlog_task_create` also 400s a "
        "status outside _VALID_STATUSES")
    assert seen["body"]["board"] == "lloyd", (
        "the board is named, not inherited from the route's default (#1990)")
    assert seen["body"]["priority"] == "high"
    assert tuple(seen["body"][k] for k in ("board", "status", "priority")) == (
        "lloyd", "draft", "high")
    # #1990's own grep, pinned: no create payload under the guardian posts the
    # implement pool's status, and the comment beside the payload says why.
    dead = '"status": ' + '"up_next"'
    guardian_dir = Path(__file__).resolve().parent.parent / "agent-services" / "guardian"
    offenders = [p.name for p in sorted(guardian_dir.glob("*.py"))
                 if dead in p.read_text(encoding="utf-8")]
    assert offenders == [], offenders
    source = (guardian_dir / "notify.py").read_text(encoding="utf-8")
    block = source[source.index("# Field names match app/routers/backlog.py"):
                   source.index("payload = json.dumps(")]
    assert "TRIAGE_POOL_STATUS" in block and "ready_confirmed" in block
    assert "confirmed triage verdict" in " ".join(block.replace("#", " ").split())
    assert "needs a human" in seen["body"]["description"], (
        "the filed task lost the sentence that asked for the human")
    assert res["backlog"] is True, f"a 2xx filing read as a failure: {res}"


def test_a_defaulted_name_from_the_board_reads_as_a_failed_filing(tmp_path):
    """The other side of that same seam. A drifted payload is not an error: the
    endpoint answers 2xx and files a task called "New Task", which is how a
    routing fix that posts the wrong keys would quietly report delivered forever.

    #1612 moved the verdict off the reply's `name` — the endpoint never echoes one,
    so reading it was reading a field that is always absent — onto `success` and a
    positive integer `id`. This reply still reads as a failure, because it carries
    no id. What it no longer proves is the drift itself: a payload that posts the
    wrong keys gets an id for the empty task it created, and production will not
    catch that either — payload-drift detection declined 2026-09-29 (#1703): the
    echo variant shipped at 7da1e0e4 and was inert because task-create replies only
    {success, id}, and a read-back buys the same verdict one request later on the
    alert path. What pins the seam instead is the written-file assertion in
    `test_the_guardians_captured_body_files_itself_through_the_real_route`, which
    reads the task file the real route wrote; weaken that and live detection is
    owed again.
    `test_no_board_reply_lacking_a_positive_integer_id_reads_as_delivered` is where
    the reason this returns False is pinned."""
    with _stub_board(tmp_path, {"success": True, "name": "New Task"}) as (server, seen):
        res = _board_notifier(server, tmp_path).alert(
            "error", "Service down, but no promotion to revert", NEEDS_HUMAN_BODY)

    assert seen["body"]["name"].startswith("[guardian] "), seen
    assert res["backlog"] is False, (
        "a board that answered with someone else's task was reported as a "
        "delivered guardian filing")


# ── The guardian-to-board contract, replayed through the real route (#1703) ───
#
# `notify.py` and `app/routers/backlog.py` run in different processes and share one
# thing: a JSON shape. Until #1703 each half was pinned only against a stand-in for
# the other — the tests above POST into `_stub_board`, which answers a hand-written
# dict and never writes a file, while the route-side tests
# (`tests/test_backlog_okf_frontmatter.py`, `tests/test_backlog_route_cache.py`)
# POST payloads they wrote themselves and name `notify.py` only in a docstring. So
# an edit to either side that desynchronised the keys passed the gate green: the two
# sets of fixtures never met. These tests meet them in one run — the guardian's
# captured bytes go into the real route.


class _CapturedRequest:
    """The one thing `backlog_task_create` asks of its argument: `await request.json()`.

    It holds on to the object it was handed — `received` — so a test can assert the
    route was given the guardian's captured body *itself*. Rebuilding the payload
    from a literal would satisfy every other assertion in the file and leave this
    seam unpinned, which is the failure mode the whole section exists to close.
    """

    def __init__(self, payload: dict):
        self.received = payload

    async def json(self) -> dict:
        return self.received


def _replay_on_the_route(payload: dict, board_dir, monkeypatch):
    """Feed `payload` to the real `backlog_task_create` and return (request, reply dict).

    Two monkeypatches, both required: `_BACKLOG_DIR` is where the file lands (the
    real one is the live vault board), and `_backlog_board_map()` is a corpus scan of
    the whole vault that the route consults for the board name — patched to empty
    exactly as `tests/test_backlog_okf_frontmatter.py::http_board` does it, so a
    guardian create carrying no `board` key resolves to `DEFAULT_BOARD` without
    reading the real corpus.
    """
    import asyncio
    import json

    import app.routers.backlog as BR

    monkeypatch.setattr(BR, "_BACKLOG_DIR", board_dir)
    monkeypatch.setattr(BR, "_backlog_board_map", lambda: {})
    request = _CapturedRequest(payload)
    response = asyncio.run(BR.backlog_task_create(request))
    assert response.status_code == 200, response.body
    return request, json.loads(response.body)


def _filed_task(path):
    """(front matter dict, first line of the body) for a file the route wrote."""
    import re

    import yaml

    fence = re.compile(r"\A---\n(.*?)\n---\n", re.S)
    text = path.read_text(encoding="utf-8")
    match = fence.match(text)
    assert match, f"{path.name} opens with no front matter fence:\n{text[:200]}"
    return yaml.safe_load(match.group(1)), text[match.end():].lstrip().splitlines()[0]


def _assert_reply_reads_as_a_filing(reply: dict) -> None:
    """The verdict `notify.py:547-551` reaches, stated once, for both of its tests.

    `_backlog_task` returns True only on `success is True` AND an `id` that is an
    `int`, not a `bool`, and greater than zero. Shared by the route replay below and
    by `test_a_reply_of_success_false_with_a_positive_id_fails_the_verdict`, whose
    whole point is that a positive id is not enough — a reply of
    `{"success": false, "id": 7}` has to fail *this* assertion, not a looser one
    written beside it.
    """
    assert reply.get("success") is True, f"`success` is not True: {reply!r}"
    row_id = reply.get("id")
    assert (isinstance(row_id, int) and not isinstance(row_id, bool)
            and row_id > 0), f"`id` is not a positive non-bool int: {reply!r}"


def test_the_guardians_captured_body_files_itself_through_the_real_route(
        tmp_path, monkeypatch):
    """Clauses 1-3 of #1703: one payload, generated by the guardian, read by the route.

    The request is produced by the real thing — `Notifier.alert` over the loopback
    seam in `_stub_board`, whose `seen["body"]` is the decoded JSON the guardian
    actually sent — and those bytes, unedited, are what the real
    `backlog_task_create` receives. Nothing here copies a dict.

    The reply is then asserted with the same helper the guardian's own decision uses
    (clause 2), and the file the route wrote is asserted too (clause 3), because the
    reply alone cannot see key drift: the endpoint defaults a nameless create to
    `"New Task"` (`app/routers/backlog.py:707`) and answers 200 with an id either
    way. The second half of this test demonstrates that on the same route — a payload
    sending `title`/`body` instead of `name`/`description` still gets `success: true`
    and a positive id, and writes `# New Task` with none of the alert's text. Only
    the file assertion tells those two filings apart (by H1 and body: both land at
    `status: draft` since #1990), which is why it is in the test, and it
    is the only guard either side of the seam will ever have: payload-drift
    detection declined 2026-09-29 (#1703): the echo variant shipped at 7da1e0e4 and
    was inert because task-create replies only {success, id}, and a read-back buys
    the same verdict one request later on the alert path. This test's written-file
    assertion is what pins that seam, so weakening it leaves production blind to key
    drift and makes live detection owed again.
    """
    with _stub_board(tmp_path, {"success": True, "id": 999}) as (server, seen):
        res = _board_notifier(server, tmp_path).alert(
            "error", "Service down, but no promotion to revert", NEEDS_HUMAN_BODY)
    assert res["backlog"] is True, f"the guardian did not report a filing: {res}"
    assert seen.get("path") == "/api/backlog/task-create", seen

    request, reply = _replay_on_the_route(
        seen["body"], tmp_path / "board", monkeypatch)
    assert request.received is seen["body"], (
        "the route was handed something other than the guardian's captured body, so "
        "what follows describes a payload the guardian never sent")
    _assert_reply_reads_as_a_filing(reply)

    written = sorted((tmp_path / "board").glob("*.md"))
    assert len(written) == 1, f"the route wrote {len(written)} files: {written}"
    fm, h1 = _filed_task(written[0])
    assert h1 == "# [guardian] Service down, but no promotion to revert", (
        f"the filed item's H1 is not the alert's title: {h1!r}")
    assert fm["status"] == "draft", fm
    assert fm["board"] == "lloyd", fm
    assert fm["priority"] == "high", fm
    assert "needs a human" in written[0].read_text(encoding="utf-8"), (
        "the `description` key did not reach the file's body, so the alert text the "
        "board shows a human is not the alert text the guardian wrote")

    # The falsifying half, on the same route and the same helpers: the drifted keys
    # the reply cannot see. `status` is absent because a payload renamed wholesale
    # sends no status either, and the route defaults that field to `draft`.
    drifted_payload = {"title": seen["body"]["name"],
                       "body": seen["body"]["description"]}
    drifted_request, drifted_reply = _replay_on_the_route(
        drifted_payload, tmp_path / "board-drifted", monkeypatch)
    assert drifted_request.received is drifted_payload
    _assert_reply_reads_as_a_filing(drifted_reply)
    drifted = sorted((tmp_path / "board-drifted").glob("*.md"))
    assert len(drifted) == 1, drifted
    drifted_fm, drifted_h1 = _filed_task(drifted[0])
    assert drifted_h1 == "# New Task", (
        "the drifted payload was supposed to show the reply's blindness to a "
        f"defaulted name, got {drifted_h1!r}")
    assert drifted_fm["status"] == "draft", drifted_fm
    # Since #1990 the intended filing lands at `draft` too, so status no longer
    # tells the two apart. What does: the H1, and the alert text in the body.
    assert drifted_fm["status"] == fm["status"]
    assert drifted_h1 != h1
    assert "needs a human" not in drifted[0].read_text(encoding="utf-8"), (
        "the drifted payload's `body` key reached the file, so the body no longer "
        "discriminates a drifted filing")


def test_a_reply_of_success_false_with_a_positive_id_fails_the_verdict(tmp_path):
    """Clause 4 of #1703: a positive id is not a filing on its own.

    `{"success": false, "id": 7}` is the reply the pre-#1612 guard accepted — it read
    a `name` the endpoint never sends, took the `if name else True` default, and
    never consulted `success`. It is also not in the existing parametrised reply
    table further down this file, which pairs a false `success` with no id at all
    (`test_a_board_reply_saying_it_failed_is_not_delivered_though_it_was_2xx`); the
    id on the row is what makes it a distinct case, since the id is now one of the
    two fields the verdict is made of.

    Both halves are asserted: the guardian's own verdict across the loopback seam is
    False, and the shared assertion the route replay is graded by
    (`_assert_reply_reads_as_a_filing`) fails on it. Proving only the first would
    leave clause 2's assertion free to pass a reply the guardian rejects.
    """
    reply = {"success": False, "id": 7}

    assert _board_verdict(tmp_path, reply) is False, (
        "a board that answered it failed, while handing back an id, read as a "
        "delivered guardian filing")

    with pytest.raises(AssertionError, match="not True"):
        _assert_reply_reads_as_a_filing(reply)


# ── The retired owed pointer (#1827) ──────────────────────────────────────────
#
# Three passages used to hand a decision to a round that would never come: the
# guardian's filing call in `agent-services/guardian/notify.py`, and the two
# docstrings of the tests that pin the guardian-to-board seam. Each said the
# payload-drift check was owed to the closed item whose number is in
# `RETIRED_ITEM` below — spelt in two pieces here because the acceptance grep for
# that phrase covers this file too, and this file has to search for it without
# carrying it. #1703 ruled on it on 2026-09-29 and both parents are `done`, so the
# comments were the only surface still asking. What is left to protect is the
# retraction: a future edit that writes the phrase again, or that empties the
# passages it replaced, has to go red.

RETIRED_ITEM = 1612
RETIRED_POINTER = re.compile(r"ruling 2 on #" + str(RETIRED_ITEM))

# The ruling each replaced passage has to carry, verbatim apart from wrapping.
RULING = ("payload-drift detection declined 2026-09-29 (#1703): the echo variant "
          "shipped at 7da1e0e4 and was inert because task-create replies only "
          "{success, id}, and a read-back buys the same verdict one request later "
          "on the alert path")
# The one-line note the retraction owes the next reader: the decline is only
# sound while the seam stays pinned, and this names what un-pins it.
OWED_AGAIN = "owed again"
SEAM_TEST = "test_the_guardians_captured_body_files_itself_through_the_real_route"


# The three passages #1827 rewrote, addressed by the function whose body carries
# them rather than by a line number: this test sits below two of them, so a range
# quoted here moved in the very diff that wrote it. `None` as a path means this
# file — the two test docstrings.
PASSAGES = (
    ("agent-services/guardian/notify.py", "_backlog_task",
     "the guardian's filing call"),
    (None, "test_a_defaulted_name_from_the_board_reads_as_a_failed_filing",
     "the reply-side drift test"),
    (None, SEAM_TEST, "the route-replay seam test"),
)


def _flat(text):
    """Source text with each line's leading `#` dropped, every run of whitespace
    collapsed and case folded, so a sentence that wraps across comment lines still
    matches the sentence it was written as. Matching raw bytes would make this test
    pass or fail on wrapping width, which is not what any of these clauses is about.

    Comments have to be unwrapped rather than skipped, because in `notify.py` the
    ruling *is* a comment: stripping comments out would leave nothing to find.
    """
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        lines.append(stripped.lstrip("#").strip() if stripped.startswith("#")
                     else stripped)
    return re.sub(r"\s+", " ", " ".join(lines)).lower()


def _func_source(path, name):
    """The source segment of function `name` in `path`, or "" if there is none.

    Located by AST, not by slicing on the name: a mention of a function's name in a
    docstring is not its body, and the whole point here is to grade the body."""
    import ast

    src = path.read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(src, node) or ""
    return ""


def _asserts(path, name):
    """The source of every `assert` statement inside function `name` in `path`.

    Read off the AST rather than by searching the function's text, because that
    function's own docstring *describes* the strings its assertions must contain: a
    substring hit could then be prose that outlived the check it names, which is the
    failure #1827 is retracting, one store closer to home. An `ast.Assert` is the
    check, and nothing else."""
    import ast

    src = path.read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return [re.sub(r"\s+", " ", ast.get_source_segment(src, n) or "")
                    for n in ast.walk(node) if isinstance(n, ast.Assert)]
    return []


def _comments(path):
    """Every comment token in `path`, unwrapped and collapsed — the prose a reader
    of the source sees and the interpreter never does. Clause 4 of #1827 says the
    ruling added to `notify.py` is a comment, so it has to be findable HERE."""
    import io
    import tokenize

    text = path.read_text(encoding="utf-8")
    kept = [tok.string.lstrip("#").strip()
            for tok in tokenize.generate_tokens(io.StringIO(text).readline)
            if tok.type == tokenize.COMMENT]
    return re.sub(r"\s+", " ", " ".join(kept)).lower()


def _string_literals(path):
    """Every string literal in `path`'s syntax, collapsed — the other half of the
    clause-4 check. A ruling parked in a docstring or a constant would be found
    here and not in `_comments`, and would be a behaviour change in the file the
    clause forbids one in: adjacent literals are already one `ast.Constant` here,
    so wrapping the sentence across lines cannot smuggle it past this."""
    import ast

    parts = [node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    return re.sub(r"\s+", " ", " ".join(parts)).lower()


def test_the_retired_owed_pointer_is_gone_and_the_closed_ruling_is_in_its_place():
    """#1827: an instruction must not outlive the decision that closed it.

    Both directions are asserted, because either half alone is satisfiable by an
    empty file. Absence (clause 1): the retired pointer appears nowhere in the two
    files the acceptance grep names — the same two files, never the whole tree,
    because that wording beside a different item number is a different decision and
    lives elsewhere in the repo, and a fleet-wide red here would be this test
    reporting someone else's open question. Re-adding it anywhere in either file
    fails here first.

    Presence (clauses 2 and 3): for each of the three replaced passages — located
    by the function that carries it, `PASSAGES` — the closed ruling sentence, the
    name of the test that owns the seam, and the note about what would make live
    detection owed again. Addressing the passages rather than the files is what
    stops the presence checks being satisfied by this test's own constants, which
    live in the same file: a passage emptied of the ruling goes red even though
    `RULING` is still a string further down.

    Three more assertions keep the credit from being decorative.

    Clause 4 says the ruling added to `notify.py` is a comment and nothing else, so
    it is read twice: once out of the comment tokens, where the sentence has to be,
    and once out of the string literals, where it must not be — prose in a docstring
    or a constant is still a non-comment hunk and still describes a check nobody
    runs from the call site. `_comments`/`_string_literals`, not one flattened blob,
    because a sentence is prose in exactly one of those stores and the whole clause
    is about which.

    The seam all three passages credit is then checked at its own assertions —
    `_asserts`, the `ast.Assert` nodes of `SEAM_TEST` — for the two written-file
    checks it is credited with: the filed H1 equal to the alert title, and the
    falsifying `== "# New Task"`. Not by searching the function's text: that function's
    docstring already *describes* both strings, so a substring match there stays green
    after the assertion itself is deleted, which is this item's whole failure mode
    reproduced one store closer to home.

    `SEAM_TEST` is named rather than given a line range for the same reason: the
    range the acceptance clauses were written against moved when this round edited the
    two docstrings above it, so a quoted range would have been false as it was typed.
    """
    repo = Path(__file__).resolve().parent.parent
    notify = repo / "agent-services" / "guardian" / "notify.py"
    here = Path(__file__).resolve()

    for label, path in (("the guardian's filing call", notify),
                        ("this contract test file", here)):
        assert path.is_file(), f"{label} is not on disk at {path}"
        hit = RETIRED_POINTER.search(_flat(path.read_text(encoding="utf-8")))
        assert hit is None, (
            f"{label} tells a future round the payload-drift check is owed (found "
            f"{hit.group(0)!r}). #1703 declined it on 2026-09-29 and both parents "
            "are done; what belongs in that sentence is the ruling, not the ask")

    for rel, func, label in PASSAGES:
        path = here if rel is None else repo / rel
        segment = _func_source(path, func)
        assert segment, f"{label}: no function {func!r} in {path}, so no passage"
        flat = _flat(segment)
        assert not RETIRED_POINTER.search(flat), (
            f"{label} still hands the decision to a future round")
        assert RULING.lower() in flat, (
            f"{label} no longer states the closed ruling, so a reader of it learns "
            f"only that something is missing. Expected: {RULING}")
        assert SEAM_TEST.lower() in flat, (
            f"{label} does not name {SEAM_TEST} as what pins the seam it declined "
            "to police in production")
        assert OWED_AGAIN in flat, (
            f"{label} lost the note that weakening the written-file assertion makes "
            "live drift detection owed again")

    notify_comments = _comments(notify)
    assert RULING.lower() in notify_comments, (
        "the ruling in notify.py is not sitting in a comment, so clause 4's "
        "no-non-comment-hunk rule is already broken: " + RULING)
    assert SEAM_TEST in notify_comments, (
        "notify.py names the seam test outside its comments, which would make a "
        "production module depend on a test file")
    notify_literals = _string_literals(notify)
    assert RULING.lower() not in notify_literals, (
        "the #1827 ruling is a docstring or string constant in notify.py, not a "
        "comment — prose in a string is code the clause forbids, and prose in the "
        "module docstring is prose no reader of the filing call ever reaches")

    seam_asserts = _asserts(here, SEAM_TEST)
    assert seam_asserts, (
        f"{SEAM_TEST} is gone from this file or holds no assertion at all, so the "
        "seam every replaced passage credits has no owner left to credit")
    assert any('== "# [guardian] Service down, but no promotion to revert"' in a
               for a in seam_asserts), (
        "the filed file's H1 is no longer asserted there, so the reply's blindness "
        "to key drift is now invisible at test time as well as in production — and "
        "three comments would still be crediting it")
    assert any('== "# New Task"' in a for a in seam_asserts), (
        "the falsifying half of the seam test is gone: without the drifted "
        "payload's defaulted H1, the H1 assertion above it proves nothing")


def test_the_module_docstring_names_the_drill_that_exists_not_the_phantom():
    """Clause 5 of #1703: the file's own header may not cite a script that never was.

    `git log --all --oneline -- '*guardian_drill*'` returns nothing and no tracked
    path matches it — until #1703 this docstring was the sole reference to that file
    anywhere in the tree, which is the sort of claim a reader trusts and a future
    round then writes a test against. The replacement sentence has to hold up too, so
    the script it does name is checked to exist and to send the flag it is cited as
    sending. The check is scoped to the module docstring rather than the whole file
    because this test has to spell the phantom's name to rule it out.
    """
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    doc = sys.modules[__name__].__doc__ or ""
    assert "guardian_drill" not in doc, (
        "the module docstring cites scripts/guardian_drill.py again; `git log --all "
        "-- '*guardian_drill*'` is empty — that script has never existed")
    assert "scripts/automod/rehearse.py" in doc, (
        "the docstring does not name the drill that really runs the guardian")
    assert "--no-external-alerts" in doc, (
        "the docstring does not record that the drill deliberately does not file")
    assert "guardian.py:3642" in doc, (
        "the docstring does not point at where that flag is parsed")
    assert (repo / "scripts" / "automod" / "rehearse.py").is_file(), (
        "scripts/automod/rehearse.py, named by the docstring, is not on disk")
    guardian_src = (repo / "agent-services" / "guardian" /
                    "guardian.py").read_text(encoding="utf-8")
    assert "--no-external-alerts" in guardian_src, (
        "guardian.py no longer parses the flag the docstring says the drill passes")
    assert ("test_the_guardians_captured_body_files_itself_through_the_real_route"
            in doc), "the docstring does not name the test that proves the filing"


def test_the_three_sites_that_cannot_act_all_ask_for_a_human():
    """Two things the unit tests cannot see. (1) The flag only routes if the call
    sites send it: `Guardian.alert` forwards `**kw` unchanged, so a site that
    omits it is routed by prose alone — and the self-test sentence has no prose
    to route on. (2) The prose fallback still matches a live sentence, so it
    cannot quietly become dead code while a hand-written body keeps clause 1
    green. A call site is not reachable from a unit test without a live
    supervisor and a promoted commit, so this reads guardian.py's source instead
    of executing it — the same trade `test_the_drill_passes_no_external_alerts`
    makes for the drill's flag, tightened to call nodes for the reason below.

    The sites come from the AST, not from splitting the text on `self.alert(`.
    Text splitting also yields a chunk for every *mention* of that string, and the
    600 characters after the `escalate()` call run past its closing paren into the
    repeat-suppression comment in the `def alert` wrapper below it — which quotes
    the title `"Service down, but no promotion to revert"`. That phantom site
    carries no flag, so an `any()` over chunks passed while telling the truth
    about only one of two matches, and a filter on the level literal did not
    remove it because `escalate` really does call with `"critical"`. A parsed call
    node is the call site: `ast.get_source_segment` returns its own arguments and
    nothing else. `self.notifier.alert(...)` is a different receiver and is
    excluded, which is what we want — this is about the guardian's own sites."""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent /
           "agent-services" / "guardian" / "guardian.py").read_text()
    consts = _str_constants(src)
    sites = []
    # (segment, resolved title) beside the bare segments: two of these titles are
    # module constants since #3019, so a text search for the quoted literal would
    # report a live call site as gone. The title below is what the call actually
    # passes, read out of guardian.py's own bindings.
    with_titles: list[tuple[str, "str | None"]] = []
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "alert"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"):
            seg = ast.get_source_segment(src, node)
            sites.append(seg)
            with_titles.append((seg, _title_arg(node.args[1], consts)
                                if len(node.args) >= 2 else None))
    # The denominator beside the count: guardian.py has 9 `self.alert(` call sites
    # today. A drop means the extractor stopped matching a real shape — an alert
    # reached through `self.alert` renamed or called off an alias would otherwise
    # vanish from this test in silence, and a route nobody calls is exactly the
    # defect this file exists to catch. Growth is normal, so this is a floor.
    assert len(sites) >= 9, f"only {len(sites)} `self.alert(` call sites parsed"

    for title in ("Failure with nothing to revert",
                  "Guardian self-test failed",
                  "Service down, but no promotion to revert"):
        at_title = [s for s, t in with_titles if t == title]
        assert at_title, f"the {title!r} alert call site is gone"
        assert all("needs_human=True" in s for s in at_title), (
            f"{title!r} still asks for a human in prose only, so it files nothing")

    # The prose fallback has to have something left to match. `NEEDS_HUMAN_BODY`
    # is hand-written, so a test built only on it would keep passing after every
    # sentence in guardian.py was reworded and the fallback route was matching
    # nothing in the tree. This is the check that says the route is still live,
    # and it runs on real call sites for the reason above.
    import notify

    assert any(notify.asks_for_a_human("", s) for s in sites), (
        "`asks_for_a_human` matches no alert text in guardian.py: the prose was "
        "reworded everywhere, so delete the fallback from `Notifier.alert` rather "
        "than leave a route nothing can take")


# ---------------------------------------------------------------------------
# #1536 — one runtime-data incident is one daily-note section, and it gets
# retracted on the surface it was written to.
#
# `memory/2026-09-25.md` holds 21 of its 22 `## ` sections as copies of ONE
# "Runtime data is being written into the code tree" incident — one per
# STRAY_CHECK_SECONDS tick it outlived — and zero lines saying it cleared. The
# repeat guard that was supposed to stop it cannot: ALERT_REPEAT_SECONDS is 900.0
# and the check interval is 3600.0, so every finding passed straight through.
# Each fixture below advances the clock by exactly one check interval, so the
# 900 s guard is exercised under the arithmetic that made it inert in production.
# ---------------------------------------------------------------------------

class _StrayDetector:
    """A `stray_in_tree` stand-in that counts its calls and can be made to fail.

    The count is why this is a class and not the lambda it replaces. Clause 4 of
    #2056 is "one stray check invokes `stray_in_tree` exactly once", and a fixture
    whose detector returns a constant cannot observe a second call: the re-read
    hands back the same list, both edges pick the same branch, and every assertion
    about the alert and the clear still holds while the check now measures the tree
    twice. `calls` is read AFTER the tick, so what is pinned is the number of
    measurements a check makes, not the answer it got.

    `fails` is the other half: #2056's live incident is a check whose detector
    raised, so the failure has to be drivable from the test and not merely possible.
    """

    def __init__(self, strays=()):
        self.calls = 0
        self.fails = False
        self.strays = list(strays)
        self.repo = None

    def __call__(self, repo):
        self.calls += 1
        self.repo = repo                       # the tree the check actually measured
        if self.fails:
            raise RuntimeError("simulated stray check failure")
        return list(self.strays)

    def set(self, strays):
        self.strays = list(strays)


def _stray_incident_with(tmp_path, monkeypatch, detector):
    """The #1536 incident harness driven by `detector` instead of a fixed list.

    Returns the guardian, its daily note, `tick`, the `resolve` recorder AND the
    detector, so a test can count its calls or make it raise between ticks.

    `resolve` is WRAPPED, not replaced, and deliberately so. Clause 4 says the
    retraction goes through the notifier "as a resolve, not a new alert" — a test
    that stubbed `resolve` out could only see that it was called, and would still
    pass if the resolve stopped sealing the section. Here the real method seals it,
    and the tests read the note to prove the seal happened.

    The note path is today's file, built the way `_vault_note` builds it. Not a
    fixed date: a fixed date would put the test's sections in a file
    `_daily_open_at` never looked at, and the nodes that count sections would pass
    for the wrong reason on any day but one.
    """
    import guardian as gmod
    import notify
    from datetime import datetime as _dt

    vault = tmp_path / "obsidian"
    (vault / "memory").mkdir(parents=True)
    clock = {"t": 1_700_000_000.0}
    monkeypatch.setattr(gmod.time, "time", lambda: clock["t"])
    monkeypatch.setattr(gmod.datawatch, "stray_in_tree", detector)
    # #3210 adds a third, independently-measured condition to this hourly check, and both of
    # its inputs are made per-test here for the same reason `state_dir=tmp_path` is. The
    # arrivals leg reads `datawatch.DATA_ROOT` and persists its baseline under
    # `policy.GUARDIAN_STATE`, and conftest gives a whole pytest SESSION one scratch data
    # root: left shared, a name another test put at that root's top level ARRIVES in this
    # test's tick, which is how `test_the_hourly_check_moves_residue_and_raises_no_incident`
    # went flaky at SM_20261023_230422's gate — one test's file became the next test's human
    # decision. Pointed at `tmp_path`, the first tick here is always the leg's silent arm.
    (tmp_path / "lloyd-data").mkdir(exist_ok=True)
    monkeypatch.setattr(gmod.datawatch, "DATA_ROOT", str(tmp_path / "lloyd-data"))
    monkeypatch.setattr(gmod.policy, "GUARDIAN_STATE", str(tmp_path / "guardian-state"))
    # The detector is synthetic and `policy.REPO` is not: left real, the inert-residue
    # move would `lstat` — and could unlink — a name in the production checkout.
    # `tests/test_guardian_inert_stray.py` drives it against a tree of its own.
    monkeypatch.setattr(gmod.datawatch, "quarantine_inert", lambda *a, **k: [])

    g = gmod.Guardian.__new__(gmod.Guardian)   # no supervisor, no probes, no ledger
    g.notifier = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                                 vault_root=str(vault),
                                 backend_url="http://127.0.0.1:1")
    g.data = types.SimpleNamespace(armed=True)
    g._alert_seen = {}
    g.last_alert = ""
    note = vault / "memory" / f"{_dt.now().strftime('%Y-%m-%d')}.md"
    clears: list[tuple[str, bool]] = []
    real_resolve = g.notifier.resolve            # the real method, wrapped not replaced

    def _resolve(title, note_text, *, measured_root=""):
        # `measured_root` is a pass-through, not a subject: #3792 clause 1 put the root
        # into the shipped call from `_runtime_data_incident`, and this wrapper records
        # which headings the walk reached and whether each sealed — a claim that is the
        # same whether or not the clearance carries a root.
        ok = real_resolve(title, note_text, measured_root=measured_root)
        clears.append((title, ok))
        return ok

    g.notifier.resolve = _resolve

    def tick(new_strays=None):
        """One stray-check interval later, with the detector now seeing `new_strays`."""
        if new_strays is not None:
            detector.set(new_strays)
        clock["t"] += gmod.policy.STRAY_CHECK_SECONDS
        g._runtime_data_incident(clock["t"])

    return g, note, tick, clears, detector


def _stray_incident(tmp_path, monkeypatch, strays):
    """A guardian whose stray check reads `strays`, writing to a throwaway vault.

    Everything between the finding and the note is the real thing: the check
    branch, `Guardian.alert`'s repeat guard, `Notifier.alert`'s fan-out, and
    `_vault_note`'s write. Only the detector is synthetic — `stray_in_tree`
    returns whatever the test says, because the live tree returns `[]` since
    `9e98d0df` and the incident has to be manufactured to be observed.

    The #2056 nodes that need to count the detector's calls or make it raise go
    through `_stray_incident_with` with a `_StrayDetector` instead; this wrapper is
    the four-value form the #1536 nodes were written against.
    """
    g, note, tick, clears, _ = _stray_incident_with(
        tmp_path, monkeypatch, _StrayDetector(strays))
    return g, note, tick, clears


def _sections(note, title):
    """Bodies of the daily note's `## Self-mod guardian: {title}` sections."""
    import notify

    text = note.read_text(encoding="utf-8") if note.exists() else ""
    return [text[a:b] for (t, a, b) in notify.Notifier._daily_sections(text)
            if t == title]


def test_two_stray_checks_of_one_incident_leave_one_daily_note_section(tmp_path, monkeypatch):
    """#1536 clause 1: the day log's volume tracks incidents, not duration.

    Two checks one interval apart, the same two strays both times. The note gains
    exactly ONE heading, and the second interval is proven not to be a repeat the
    900 s guard swallowed: the clock moved 3600 s, `ALERT_REPEAT_SECONDS` is 900 s,
    so both firings really did reach the notifier (that inequality is the whole
    reason 21 copies landed on 2026-09-25).
    """
    import guardian as gmod

    assert gmod.policy.STRAY_CHECK_SECONDS > gmod.policy.ALERT_REPEAT_SECONDS, (
        "the fixture's premise: the check interval outruns the repeat guard")
    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db", "eval/baselines"])
    tick()
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, f"{len(secs)} sections for one incident:\n{note.read_text()}"
    assert "workers.db" in secs[0] and "eval/baselines" in secs[0], secs[0]


def test_the_stray_alert_names_where_a_new_tooling_directory_is_classified(
        tmp_path, monkeypatch):
    """#1541: the widened check reports any top-level entry git does not track,
    so a new `.mypy_cache` alarms exactly like a new writer until a person says
    which it is — that residual is the price of an open set and cannot be paid
    with a longer list.

    What CAN be closed is the alert giving only one instruction. `stray_in_tree`
    is now tree-driven, so the body has to carry the other branch as well: the
    name of the exclusion constant and the file it lives in. Without them the
    cheapest way to stop an hourly false alarm is to delete a tooling directory
    or switch the check off."""
    import guardian as gmod

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["runs"])
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, f"{len(secs)} sections:\n{note.read_text()}"
    assert "runs" in secs[0], secs[0]
    assert "KNOWN_GOOD_TOPLEVEL" in secs[0], (
        "the alert names no place a tooling directory can be classified")
    assert "agent-services/guardian/datawatch.py" in secs[0], secs[0]


def test_a_shrinking_stray_set_rewrites_the_one_section_and_drops_the_gone_path(
        tmp_path, monkeypatch):
    """#1536 clause 2: the single section names what the LATEST check found.

    The 21 copies on 2026-09-25 were 21 different snapshots, so `~/lloyd/workers.db`
    appeared in the note long after the file was gone and a reader could not tell a
    live firing from a dead one. One check later `workers.db` has left the set: it
    must disappear from the body, `eval/baselines` must survive, and the heading
    count must still be one.
    """
    import guardian as gmod

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db", "eval/baselines"])
    tick()
    tick(["eval/baselines"])

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, f"{len(secs)} sections:\n{note.read_text()}"
    assert "workers.db" not in secs[0], "a cleared path is still being ordered about"
    assert "eval/baselines" in secs[0], secs[0]


def test_the_set_emptying_writes_one_cleared_line_and_stays_silent_after(
        tmp_path, monkeypatch):
    """#1536 clause 3: the retraction lands on the surface the alarm used.

    Three empty checks after a live one: exactly one `cleared:` line, the open
    marker gone, and the heading still there above it — the point is not to erase
    the incident but to contradict its imperative instructions where they were
    written, since the 2026-09-25 note's only surviving record of a half-resolved
    condition is 21 copies of "Find the writer, move the data across".
    """
    import guardian as gmod
    import notify

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db"])
    tick()
    tick([])
    tick([])
    tick([])

    text = note.read_text(encoding="utf-8")
    assert text.count(f"{notify.DAILY_CLEARED_PREFIX} ") == 1, text
    assert notify.DAILY_STILL_OPEN not in text, "the section still claims to be open"
    assert len(_sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)) == 1, text
    assert "no runtime stores inside the code tree" in text, text
    # The other half of "does not repeat it": all three all-clear checks reached
    # `resolve` for EVERY heading this incident could be open under (#3124) and each
    # reported the note as cleared, so silence comes from an idempotent no-op and not
    # from a swallowed error — the heartbeat reads that True, and a False every hour
    # would read as a broken notifier. Two titles per check is the walk, not two
    # retractions: only the heading with an open section writes anything.
    #
    # Scoped to the two headings THIS incident could be open under. #3210 added a third
    # condition to this hourly check with a heading of its own, and a clear under THAT
    # heading is not a second retraction of this incident — folding it into this walk is the
    # #3124 error (a sentence about stores and shadows sealing a section about a name
    # appearing). Its own rate is pinned in tests/test_guardian_datawatch.py, where the tick
    # pattern is the subject rather than borrowed from this harness.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == \
        list(gmod.RUNTIME_DATA_ALERT_TITLES) * 3, clears
    assert [ok for _, ok in clears] == [True] * len(clears), clears


def test_a_stray_finding_after_a_clear_opens_a_new_section(tmp_path, monkeypatch):
    """#1536 clause 4: coalescing closes an incident, it does not mute the alert.

    A fix that only ever wrote one section per title would hide the SECOND
    incident, which is worse than the repetition it removed. Clear the set, then
    let a stray reappear: two headings, the older one closed with its own
    `cleared:` line, the new one open — so the count of headings is the count of
    incidents.
    """
    import guardian as gmod
    import notify

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db"])
    tick()
    tick([])
    tick(["sessions"])

    text = note.read_text(encoding="utf-8")
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 2, f"{len(secs)} sections for two incidents:\n{text}"
    assert text.count(f"{notify.DAILY_CLEARED_PREFIX} ") == 1, text
    assert secs[0].rstrip().startswith(secs[0].rstrip().splitlines()[0])
    assert f"\n{notify.DAILY_CLEARED_PREFIX} " in secs[0], secs[0]
    assert notify.DAILY_STILL_OPEN not in secs[0], "the closed incident reopened"
    assert secs[1].rstrip().endswith(notify.DAILY_STILL_OPEN), secs[1]
    assert "sessions" in secs[1] and "workers.db" not in secs[1], secs[1]


#: A clearance written by a process whose `datawatch.DATA_ROOT` was NOT this check's,
#: spelled the way `agent-services/guardian/guardian.py` writes one — the same sentence
#: with the sealing process's own data root in the `under <root>` clause. An automod
#: round's `home/lloyd-data` is the live shape: `scripts/automod/worktree.py` symlinks
#: the round's `home/obsidian` at the real vault while its `LLOYD_DATA` is the round's
#: own directory, so a round that finds nothing seals the live guardian's section in the
#: live note. `memory/2026-10-29.md` is that artefact: five sections for one incident,
#: each sealed by a clearance naming a different `SM_*/home/lloyd-data`.
FOREIGN_SEAL_CLEARANCE = (
    "no runtime stores inside the code tree of {repo}, and no database with zero data "
    "rows shadowing a populated store under {foreign} — absent with no move recorded by "
    "the guardian, so the instructions above are stale and nothing here accounts for a "
    "path that was named and is now gone")


def _foreign_seal(gmod, g, foreign):
    """Seal the live section the way a process on ANOTHER data root does.

    `Notifier.resolve(title, note_text)` takes no root, and the daily note is shared
    state, so calling it with a clearance naming a root this check never measured is
    exactly the write such a process performs — no stub, no new seam.
    """
    g.notifier.resolve(
        gmod.RUNTIME_DATA_ALERT_TITLE,
        FOREIGN_SEAL_CLEARANCE.format(repo=gmod.policy.REPO, foreign=foreign))


def test_a_clearance_from_a_foreign_root_labels_the_next_section(tmp_path, monkeypatch):
    """#3628 clause 1: a seal from another root is named, not silently obeyed.

    Tick 1 finds a stray and opens one section. A process measuring a DIFFERENT data
    root then seals it with a clearance of the ordinary shape, and tick 2 re-alerts the
    still-true finding. #1536 clause 4 is right that a fresh section is now owed —
    openness is a fact about the note, and the marker is gone — but that section as it
    stands reads "this incident honestly cleared and came back", which is false: nothing
    on THIS root ever cleared. The new section therefore carries one line beginning
    `cross-root seal:` naming both the sealing root and the root this check measured.

    The clearance also names `policy.REPO`, which the honest clearance names too, so
    what is detected is the measured root being ABSENT from the clearance, not a second
    path being present in it.
    """
    import guardian as gmod
    import notify

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db"])
    measured = str(tmp_path / "lloyd-data")     # the root this harness hands the check
    foreign = "/home/alansrobotlab/lloyd-work/SM_FAKE0000_000000/home/lloyd-data"

    tick()
    _foreign_seal(gmod, g, foreign)
    tick(["sessions"])

    text = note.read_text(encoding="utf-8")
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 2, f"one section, so the seal was never honoured:\n{text}"
    seals = [ln for ln in secs[1].splitlines()
             if ln.startswith(notify.DAILY_CROSS_ROOT_PREFIX)]
    assert len(seals) == 1, f"expected one label in the new section:\n{secs[1]}"
    assert seals[0].startswith(f"{notify.DAILY_CROSS_ROOT_PREFIX} "), seals[0]
    assert foreign in seals[0], f"the sealing root is not named: {seals[0]}"
    assert measured in seals[0], f"the measured root is not named: {seals[0]}"
    # The label is dated with this tick's own stamp: without it a reader cannot tell a
    # fresh cross-root seal from an old one. The designator it requires is any TRUE one
    # — `Z` or a numeric offset — because #3932 replaced this line's typed-literal `Z`
    # (a `-0800` wall clock wearing a UTC designator, 8 h ahead of itself) with the
    # machine's real offset, and a node that demanded a literal `Z` would pin the bug
    # back into the suite. `test_both_cross_root_lines_are_stamped_within_five_seconds`
    # below is the node that grades which instant the designator names.
    assert re.search(rf"{re.escape(notify.DAILY_CROSS_ROOT_PREFIX)} "
                     r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})",
                     seals[0]), seals[0]
    # The sealed section is left exactly as the foreign seal wrote it: no label, and its
    # marker stays replaced.
    assert notify.DAILY_CROSS_ROOT_PREFIX not in secs[0], secs[0]
    assert notify.DAILY_STILL_OPEN not in secs[0], "a sealed section reopened"
    assert text.count(f"{notify.DAILY_CLEARED_PREFIX} ") == 1, text


# ── #3932: a cross-root line's designator has to name the clock it is on ─────

#: One automod round's data root and code tree — the shape the five `cleared:` lines on
#: `memory/2026-10-29.md` name — beside the live data root the section they closed
#: measured. Both absolute, because `notify._absolute_roots` keeps only tokens that
#: start with `/`.
_MEASURED_ROOT = "/home/alansrobotlab/lloyd-data"
_FOREIGN_ROUND = "/home/alansrobotlab/lloyd-work/SM_FAKE0000_000000/home/lloyd-data"
_FOREIGN_TREE = "/home/alansrobotlab/lloyd-work/SM_FAKE0000_000000/home/lloyd"

#: A date, a time to the second, and then whatever designator the line carries: `Z` or a
#: numeric UTC offset. Used only to LOCATE the stamp on the line; the claim under test is
#: made by `datetime.fromisoformat` on what it finds, which is the call a downstream
#: reader makes.
_ANY_ISO_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})")


def _stamped_pair_note(tmp_path):
    """One daily note carrying BOTH of #3932's lines, with the write window of each.

    Returns `(text, marker_window, label_window)`, each window a `(start, end)` pair of
    aware UTC instants measured around the shipped call that wrote that line — the only
    way "within 5 seconds of the instant the line was written" can be checked without
    trusting the line's own digits for its own age.

    Both lines come out of one note because the two sites are one incident's two halves:
    `resolve()` stamps a `cross-root clearance:` marker onto the `cleared:` line it
    writes, and the next firing's `_vault_note` stamps a `cross-root seal:` label for
    that very clearance. The path is the shipped one end to end — `alert` fans out,
    `resolve` seals with a root it did not measure, `_vault_note` re-prints — and only
    the backend URL is synthetic (a closed port, so no board POST can reach the live one).
    """
    import notify
    from datetime import datetime, timezone

    vault = tmp_path / "obsidian"
    (vault / "memory").mkdir(parents=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(vault),
                        backend_url="http://127.0.0.1:1")   # nothing listens
    title = "Runtime data is being written into the code tree"
    finding = ("These exist inside the tree again:\n"
               "  /home/alansrobotlab/lloyd/.t")
    assert n.alert("error", title, finding, coalesce=True)["vault"] is True

    clearance = (f"no runtime stores inside the code tree of {_FOREIGN_TREE}, and no "
                 f"database with zero data rows shadowing a populated store under "
                 f"{_FOREIGN_ROUND} — absent with no move recorded by the guardian, so "
                 "the instructions above are stale and nothing here accounts for a path "
                 "that was named and is now gone")
    before_seal = datetime.now(timezone.utc)
    assert n.resolve(title, clearance, measured_root=_FOREIGN_ROUND) is True
    after_seal = datetime.now(timezone.utc)
    assert n._vault_note(title, finding + "\n  (still there)", coalesce=True,
                         measured_root=_MEASURED_ROOT) is True
    after_label = datetime.now(timezone.utc)

    note = next((vault / "memory").glob("*.md"))
    return (note.read_text(encoding="utf-8"),
            (before_seal, after_seal),
            (after_seal, after_label))


def _line_stamp(line: str, prefix: str) -> str:
    """The first ISO stamp on `line`, which must open with `prefix`.

    Located from the prefix forward, because the clearance's own prose names a root
    before the marker does and a whole-line search could land on the wrong token.
    """
    assert line.startswith(prefix), f"{line!r} does not open with {prefix!r}"
    hit = _ANY_ISO_STAMP.search(line, len(prefix))
    assert hit, f"no ISO stamp after that prefix: {line!r}"
    return hit.group(0)


def test_both_cross_root_lines_are_stamped_within_five_seconds(tmp_path):
    """#3932 clause 1: each line's designator names the instant it was written.

    The defect is a typed literal, not a wrong clock: `notify._stamp()` answers a naive
    local `datetime.now()`, and both sites appended a literal `Z` to its `strftime`
    digits. The live witness is `~/obsidian/memory/2026-11-07.md:25`, which prints
    `cross-root clearance: 2026-11-07T08:09:06Z` for a write whose own `stat` says
    `2026-11-07 08:09:06.006400946 -0800` — the digits are the `-0800` wall clock, so
    the real instant was `16:09:06Z` and the line claimed to be 8 hours in the future.

    Each assertion decodes the stamp with `datetime.fromisoformat`, which honours the
    designator on the line itself, and requires it to fall inside the ±5 s window that
    brackets the shipped call which wrote it. Before #3932 both stamps land 8 h outside
    their own window while every byte around them is unchanged, which is the whole point:
    nothing but the designator is being corrected.
    """
    import notify
    from datetime import datetime, timedelta

    text, seal_window, label_window = _stamped_pair_note(tmp_path)

    cleared = [ln for ln in text.splitlines()
               if ln.startswith(f"{notify.DAILY_CLEARED_PREFIX} ")
               and notify.DAILY_CROSS_ROOT_CLEAR_PREFIX in ln]
    assert len(cleared) == 1, (
        f"expected one marked clearance line (notify.py:1042):\n{text}")
    cut = cleared[0].find(notify.DAILY_CROSS_ROOT_CLEAR_PREFIX)
    marker = cleared[0][cut:]

    labels = [ln for ln in text.splitlines()
              if ln.startswith(f"{notify.DAILY_CROSS_ROOT_PREFIX} ")]
    assert len(labels) == 1, (
        f"expected one cross-root seal label (notify.py:1626):\n{text}")

    for line, prefix, (start, end), site in (
            (marker, notify.DAILY_CROSS_ROOT_CLEAR_PREFIX, seal_window,
             "the `cross-root clearance:` marker at notify.py:1042"),
            (labels[0], notify.DAILY_CROSS_ROOT_PREFIX, label_window,
             "the `cross-root seal:` label at notify.py:1626")):
        raw = _line_stamp(line, prefix)
        parsed = datetime.fromisoformat(raw)
        assert parsed.tzinfo is not None, (
            f"{raw!r} on {site} carries no designator a reader can honour, so its "
            "age is a guess")
        tolerance = timedelta(seconds=5)
        assert start - tolerance <= parsed <= end + tolerance, (
            f"{raw!r} on {site} is not within 5 seconds of the write that produced it "
            f"(that call ran between {start.isoformat()} and {end.isoformat()} UTC) — a "
            "designator that names the wrong clock is the 8-hour claim "
            "`~/obsidian/memory/2026-11-07.md:25` still makes")


def test_a_clearance_from_the_measured_root_leaves_the_next_section_untouched(
        tmp_path, monkeypatch):
    """#3628 clause 2: the honest reopen is byte-identical to today's format.

    The same harness, the same two incidents, and an all-clear from THIS root: the
    second section is what `_vault_note` has written since #1536 — heading, body, one
    `_(still open on the next check)_` — with no label anywhere in the note. The
    comparison is against the SAME alert text written into a note that never saw a
    clearance and with no root handed over at all, which is the only way "byte-identical
    to today's format" can be checked without pasting today's format into the test and
    letting it drift.

    The first assertion is the other half of clause 3: the leg handed the notifier the
    root it measured, so there is something to compare.
    """
    import guardian as gmod
    import notify
    from datetime import datetime as _dt

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db"])
    measured = str(tmp_path / "lloyd-data")
    fired: list[tuple] = []
    real_vault_note = g.notifier._vault_note

    def spy(title, text, *, coalesce=False, measured_root=""):
        fired.append((title, text, coalesce, measured_root))
        return real_vault_note(title, text, coalesce=coalesce,
                               measured_root=measured_root)

    g.notifier._vault_note = spy
    tick()
    assert fired[-1][3] == measured, (
        "the stray/shadow leg did not hand the notifier the root it measured")
    tick([])                      # the honest all-clear, naming THIS root
    tick(["sessions"])            # a second incident under the same title

    text = note.read_text(encoding="utf-8")
    assert notify.DAILY_CROSS_ROOT_PREFIX not in text, (
        f"an honest reopen grew a label:\n{text}")
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 2, text
    assert secs[1].rstrip().endswith(notify.DAILY_STILL_OPEN), secs[1]

    clean = tmp_path / "clean-vault"
    (clean / "memory").mkdir(parents=True)
    plain = notify.Notifier(ledger=tmp_path / "plain.jsonl", state_dir=tmp_path,
                            vault_root=str(clean), backend_url="http://127.0.0.1:1")
    title, body, coalesce, _root = fired[-1]
    assert plain._vault_note(title, body, coalesce=coalesce) is True
    fresh = _sections(clean / "memory" / f"{_dt.now().strftime('%Y-%m-%d')}.md", title)
    assert len(fresh) == 1, fresh
    assert secs[1] == fresh[0], (
        "the reopened section is not byte-identical to an unlabelled append:\n"
        f"{secs[1]!r}\n{fresh[0]!r}")


def test_the_cross_root_label_appears_once_per_section(tmp_path, monkeypatch):
    """#3628 clause 4: one label per section, across a refresh.

    The next check of the same incident REFRESHES the open section in place. That
    rewrite must keep the label the section already carries — losing it is how the note
    stops saying the seal was foreign — and must not append a second copy of it, nor
    restore the `_(still open on the next check)_` marker into the section the foreign
    seal has already closed.
    """
    import guardian as gmod
    import notify

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, ["workers.db"])
    foreign = "/home/alansrobotlab/lloyd-work/SM_FAKE0000_000000/home/lloyd-data"

    tick()
    _foreign_seal(gmod, g, foreign)
    tick(["sessions"])
    tick(["sessions"])            # same incident: a refresh, not a new section

    text = note.read_text(encoding="utf-8")
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 2, f"the refresh opened a third section:\n{text}"
    assert secs[1].count(notify.DAILY_CROSS_ROOT_PREFIX) == 1, secs[1]
    assert secs[1].rstrip().endswith(notify.DAILY_STILL_OPEN), secs[1]
    assert secs[1].count(f"{notify.DAILY_STILL_OPEN}\n") == 1, secs[1]
    assert secs[0].count(notify.DAILY_CROSS_ROOT_PREFIX) == 0, secs[0]
    assert notify.DAILY_STILL_OPEN not in secs[0], "writing the label re-opened the seal"
    assert text.count(f"{notify.DAILY_CLEARED_PREFIX} ") == 1, text


def test_coalescing_is_scoped_to_the_runtime_data_title(tmp_path, monkeypatch):
    """#1536 clause 5, as amended by #3793: coalescing stays scoped to the runtime title.

    Two firings of a DIFFERENT title one interval apart — the same cadence, the same
    notifier, `coalesce` left at its default — still do NOT grow a coalescing section or
    an open marker, and the runtime title still refreshes in place. That scoping is what
    this node was written to own, and it still holds.

    What changed is the byte count of the second firing. This node used to pin "two
    firings append two sections", in the name of not generalising the coalescing fix to
    every alert. #3793 generalises the *silencing* half on purpose, because on
    `memory/2026-11-04.md` three sections of one such alert took 5,146 B of 6,872 B and
    on `memory/2026-10-29.md` five took 11,250 B of 12,809 B. The hazard clause 5 named —
    a recurring notice going unread while it is still true — is answered by the fold
    line, which arrives on every firing after the first with the count and the newest
    stamp on it (the body's own instant when it carries one, the write instant when it
    does not). The fold's own contract is pinned in
    `tests/test_guardian_daily_note_fold.py`; what is asserted here is only that a
    non-coalescing alert still writes no marker and still gets its section folded rather
    than re-pasted, seen through `alert()` on a tick cadence.
    """
    import guardian as gmod
    import notify

    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, [])
    for n in range(2):
        g.alert("error", "Supervisord keeps dying", f"attempt {n}")
        tick([])

    text = note.read_text(encoding="utf-8")
    assert len(_sections(note, "Supervisord keeps dying")) == 1, (
        f"the second firing pasted a second body instead of folding:\n{text}")
    folds = [ln for ln in text.splitlines()
             if ln.startswith(notify.DAILY_FOLD_HEAD)
             and ln[len(notify.DAILY_FOLD_HEAD):].partition('": ')[0]
             == "Supervisord keeps dying"]
    assert len(folds) == 1 and "1 earlier fire" in folds[0], (
        f"the second firing left no trace of itself on the page, which is a silence:\n"
        f"{text}")
    assert notify.DAILY_STILL_OPEN not in text, "a non-coalescing alert grew a marker"
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE) == []
    # The keyword's own default, since `alert` passes the flag explicitly: a caller
    # that says nothing must get the old append, not a coalescing section.
    assert g.notifier._vault_note("Plain notice", "body") is True
    assert notify.DAILY_STILL_OPEN not in note.read_text(encoding="utf-8")[len(text):], (
        "`_vault_note`'s default coalesces, so every alert in the file silently did too")


# ── #2056: a check that could not measure must not write an all-clear ─────────
#
#  Live on 2026-10-02: `journalctl --user -u lloyd-guardian --since 2026-10-01`
#  ALERTs "Runtime data is being written into the code tree" at 01:48:27, 02:48:29
#  and 03:48:32, each naming `/home/alansrobotlab/lloyd/workers.db`, whose inode
#  109003752 has birth = ctime = mtime 2026-10-02 01:01:36.605 and which
#  `stray_in_tree(policy.REPO)` still returns. `memory/2026-10-02.md` carries three
#  sections under that one title, two of them ending in a `cleared:` retraction and
#  the third still `_(still open on the next check)_`. So two all-clears were sealed
#  over an incident the alert branch was re-raising an hour later, and each spurious
#  seal is also why #1536's one-section contract broke that day: `_daily_open_at`
#  returns an open section only while it ends in `DAILY_STILL_OPEN`, so once a clear
#  had replaced the marker the next alert found nothing open and appended.
#
#  The hole is NOT a second `stray_in_tree()` call — line 983 makes exactly one and
#  both edges read that variable. It is the `except` two lines above: the check
#  catches the detector's exception, logs `stray check failed (continuing)`, and
#  substitutes `strays = []`. `elif not strays:` then consumes that SUBSTITUTION as
#  if it were a measurement, and `notifier.resolve` seals a live incident. Which of
#  the two paths (a raising detector, or a check that genuinely saw an empty tree
#  between two checks that did not) wrote tonight's two lines is not decidable from
#  disk — `grep -h "stray check failed" ~/lloyd-data/logs` finds no guardian log file
#  at all — so the nodes below pin both edges of the predicate rather than one.

def test_a_failed_stray_check_clears_nothing_and_keeps_the_note_open(tmp_path, monkeypatch):
    """#2056 clause 1: a failed measurement is not an all-clear.

    The detector raises on the second and third checks, so the check never learns
    whether the tree is clean. Two things must survive that: no `resolve` for the
    runtime-data title, and the section's `_(still open on the next check)_` marker.
    The marker is asserted and not assumed — clause 1's symptom is that the marker is
    GONE, replaced by a retraction, which is the same loss-of-openness #1967 was
    about and the reason `_daily_open_at` stopped finding a section to update.

    This node is red before the fix: the substituted empty list satisfies
    `elif not strays:` and the resolve fires twice.
    """
    import guardian as gmod
    import notify

    det = _StrayDetector(["workers.db"])
    g, note, tick, clears, detector = _stray_incident_with(tmp_path, monkeypatch, det)
    tick()
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE), "the alert did not open a section"

    detector.fails = True
    tick()
    tick()

    # Scoped to the two headings THIS check measures. #3210 added a third condition to the
    # same hourly method with its own measurement and its own heading, and its own leg
    # measured cleanly on these ticks, so its retraction is legitimate — the #2056 rule is
    # "a failed measurement retracts nothing", not "no leg of the method may speak while one
    # leg failed". What would be a regression is a clear under either heading this check did
    # not measure, which is exactly what the first line below pins and the second records.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == [], (
        f"a check that raised retracted the incident: {clears}")
    text = note.read_text(encoding="utf-8")
    assert notify.DAILY_STILL_OPEN in text, "the still-open marker did not survive"
    assert f"{notify.DAILY_CLEARED_PREFIX} " not in text, text
    assert len(_sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)) == 1, (
        f"a failed check wrote {len(_sections(note, gmod.RUNTIME_DATA_ALERT_TITLE))} "
        f"sections for one incident:\n{text}")


def test_a_finding_while_disarmed_neither_alerts_nor_retracts(tmp_path, monkeypatch):
    """#2056 clause 2: the clear is the negation of the alert, not its `else`.

    The alert fires on `strays and self.data.armed` (`guardian.py:987`); the clear
    fired on `not strays` (`:1015`), which is not that predicate's negation — an
    `else`-shaped clear treats any state the alert did not fire in as evidence the
    incident is over, including the states the alert declined to speak about. Two
    cells pin the partition here, both with the tree reporting a stray:

      * armed, strays present  → the alert fires, the clear does not;
      * disarmed, strays present → NEITHER fires, because a paused guardian has
        earned no statement in either direction about an incident it has not closed.

    The second cell is the one the `else` shape gets wrong: with `armed` False the
    alert branch is skipped by its own conjunct, and a clear sitting in the `else`
    would then retract a finding the guardian is still holding. It is also the cell
    the item's clause names, and it is checked on the SAME tick the finding was made,
    so a clear cannot be reached by waiting out a repeat guard.

    This one is a PIN, green before the fix and green after: the current `elif not
    strays:` happens to get these two cells right. It is here because the fix rewrites
    the branch into `else:`, and an `else` is exactly where a correct partition can
    quietly become an incorrect one. The nodes that are red before the fix are the
    failed-measurement and retraction-text ones below.
    """
    import guardian as gmod

    det = _StrayDetector(["workers.db"])
    g, note, tick, clears, detector = _stray_incident_with(tmp_path, monkeypatch, det)

    g.data.armed = True
    tick()
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE), "armed + strays did not alert"
    # Scoped to the headings this cell is about. #3210's arrivals condition is a separate
    # measurement with a partition of its own — its alert is `arrivals and armed`, its clear
    # is `measured and not arrivals and armed` — and on this tick it measured an empty arrival
    # set while armed, so its own retraction firing here says nothing about the stray clear
    # this node pins. The disarmed cell below, where NEITHER leg may speak, is the cell an
    # `else`-shaped clear gets wrong, and it still asserts on the full list.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == [], (
        f"armed + strays retracted: {clears}")

    g.data.armed = False
    g._alert_seen.clear()          # drop the repeat guard: this cell's subject is the
    before = g.last_alert          # predicate, not the 900 s throttle
    tick()

    assert clears == [], (
        f"the clear fired while the detector was reporting a stray (armed False): {clears}")
    # `alert` assigns `last_alert` on EVERY path — the fanned-out one and the
    # suppressed-repeat one — so an unchanged value proves the alert branch was never
    # entered, which is what the cell needs. Asserting the title is absent from
    # `last_alert` instead would be red on the cell above's own alert.
    assert g.last_alert == before, (
        "a disarmed guardian entered its alert branch after all, so the cell above no "
        f"longer tests the clear branch's partner: {g.last_alert}")


def test_the_cleared_line_names_the_tree_the_check_measured(tmp_path, monkeypatch):
    """#2056 clause 3: `on the latest check` is not auditable by a later reader.

    The live line — verbatim in both retractions in `memory/2026-10-02.md` — is
    "no runtime stores inside the code tree on the latest check". It says a check
    ran and found nothing; it does not say of WHICH root, and a reader trying to
    reconstruct tonight's three sections has to take the guardian's word for which
    tree it measured. So the tree is named from the same value the detector received
    (`policy.REPO`, captured by `_StrayDetector.repo`), which makes the retraction a
    statement about a measurable thing rather than a timestamp.
    """
    import guardian as gmod
    import notify

    det = _StrayDetector(["workers.db"])
    g, note, tick, clears, detector = _stray_incident_with(tmp_path, monkeypatch, det)
    tick()
    detector.set([])
    tick()

    # Two entries because the all-clear walks every heading this incident could have been
    # opened under (#3124), and only the one with an open section writes anything: the claim
    # below is about the sealed section, which stays exactly one. Scoped to the two headings
    # THIS incident could sit under; #3210's arrivals heading is a third condition of the same
    # hourly method, and its retraction is that leg's own subject
    # (tests/test_guardian_datawatch.py), not a third retraction of this incident.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == \
        list(gmod.RUNTIME_DATA_ALERT_TITLES), clears
    assert all(ok for _, ok in clears), clears
    line = next(ln for ln in note.read_text(encoding="utf-8").splitlines()
                if ln.startswith(notify.DAILY_CLEARED_PREFIX))
    assert detector.repo, "the detector never received a tree, so there is nothing to name"
    assert detector.repo in line, (
        f"the retraction does not name the tree it measured ({detector.repo}): {line}")
    assert detector.repo == gmod.policy.REPO, (
        "the check measured something other than policy.REPO, so this node's premise "
        f"that the line names that root is wrong: {detector.repo}")
    assert "on the latest check" not in line, (
        f"the un-auditable phrasing is still what a reader finds: {line}")


def test_one_stray_check_makes_exactly_one_detector_call_both_edges_share(tmp_path, monkeypatch):
    """#2056 clause 4: one measurement per check, consumed by whichever edge fires.

    Counted, not inferred from behaviour: `_StrayDetector.calls` is read after each
    tick. A re-read would return the same list on the happy path and every assertion
    above would still hold, so the ONLY thing that keeps "a clear can never be
    computed over a set the alert did not use" true is that there is one set to
    compute over. Three ticks, three outcomes — alert, clear, and a check that raised
    — and the count is one in all three, because the third is the case where a
    second attempt ("retry the detector, it probably was a transient") would be the
    most tempting way to manufacture a measurement out of nothing.
    """
    import guardian as gmod

    det = _StrayDetector(["workers.db"])
    g, note, tick, clears, detector = _stray_incident_with(tmp_path, monkeypatch, det)

    tick()
    assert detector.calls == 1, f"the alerting check measured the tree {detector.calls} times"
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE), "the alert edge did not fire"

    detector.set([])
    tick()
    assert detector.calls == 2, (
        f"the clearing check measured the tree {detector.calls - 1} times, so the two "
        "edges of one check can be reading different measurements")
    # One detector call per check, one all-clear walk per check — and the walk carries every
    # heading, not one per condition (#3124), so its length is not a second measurement.
    # Scoped to the headings THIS check owns: #3210's arrivals leg is a separate measurement
    # of a separate condition in the same hourly method, and its retraction (or its silence
    # on the pass that armed) is that leg's own subject, pinned in
    # tests/test_guardian_datawatch.py. Counting it in here would make a node about ONE
    # MEASUREMENT OF THE TREE depend on how many times a different leg spoke.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == \
        list(gmod.RUNTIME_DATA_ALERT_TITLES), clears
    assert all(ok for _, ok in clears), clears

    detector.fails = True
    tick()
    assert detector.calls == 3, (
        f"a check whose detector raised measured the tree {detector.calls - 2} times; one "
        "failed measurement is the answer, and calling again is how a check starts "
        "reporting a verdict it cannot justify")
    # Still exactly one walk's worth of resolves: the raised check retracts nothing, so this
    # check's own headings have not grown since the tick above (#2056's claim, unchanged by
    # #3124's walk, and scoped to the same two headings as the assertion above).
    assert len([t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES]) == \
        len(gmod.RUNTIME_DATA_ALERT_TITLES), clears


# ── #2308: a retained stray reaches the backlog channel ──────────────────────
#
# `notify.py`'s gate opens the one channel that becomes work on four conditions:
# `level == "critical"`, a `trigger`, `needs_human=True`, or the #775 prose fallback
# `asks_for_a_human`. The stray site passed none of them — `level="error"`, no trigger,
# no flag, and the Retained paragraph never says `needs a human` — so every firing was
# a ledger row, a toast, a daily-note section and nothing else: 46 firings of this
# title in `~/.local/state/lloyd-automod/promotions.jsonl` since 2026-09-25, all
# `level:"error"`, all `trigger:""`, and no `[guardian]` item of that name on the board.
#
# The route has to be the flag, and the flag has to come from the watch list: a
# retained store is precisely the case the body says neither offered response applies
# to, while a name off the list has its answer (`KNOWN_GOOD_TOPLEVEL`) printed in the
# same paragraph.

def _stray_filing(tmp_path, monkeypatch, strays):
    """The stray incident harness with the backlog channel counted, not delivered.

    Two things are added over `_stray_incident_with`, and only these two:

    * `_backlog_task`, the channel that files the item. It keeps the shipped four
      positional parameters and returns True, so `filed` is the observable and a stub
      that answered nothing cannot be the reason an assert passed — the pattern the
      #2221 self-test node above this file's stray region uses. The real method also
      holds the #2080 open-duplicate guard, so two ticks of one incident count two
      calls here; that guard is pinned across its own seam by
      `test_an_open_copy_of_the_title_stops_the_next_filing`.
    * `Notifier.alert`, WRAPPED and not replaced, recording the level, title, body
      and keyword arguments the shipped call site actually passed. Clause 3 is about
      which of those routes the filing, so it can only be read off the real call.

    Everything between the finding and those two points is the shipped code: the check
    branch, `Guardian.alert`'s repeat guard, `Notifier.alert`'s gate and `_vault_note`'s
    write. Returns the guardian, the note path, `tick`, the detector, `filed`, `sends`.
    """
    g, note, tick, clears, detector = _stray_incident_with(
        tmp_path, monkeypatch, _StrayDetector(strays))
    filed: list[str] = []
    sends: list[tuple] = []

    def _file(title, text, commit, tag):
        filed.append(title)
        return True

    real_alert = g.notifier.alert          # bound before the wrap, so no recursion

    def _alert(level, title, body, **kw):
        sends.append((level, title, body, kw))
        return real_alert(level, title, body, **kw)

    monkeypatch.setattr(g.notifier, "_backlog_task", _file)
    monkeypatch.setattr(g.notifier, "alert", _alert)
    return g, note, tick, detector, filed, sends


def test_a_retained_stray_files_one_backlog_task(tmp_path, monkeypatch):
    """#2308 clause 1: a retained stray reaches the board, not only the daily note.

    `workers.db` is on `datawatch.RUNTIME_NAMES`, the check's own watch list, and the
    alert body says of such a name that neither response it offers applies. That is a
    condition only a person can close, and nothing on the board recorded it for any of
    the 46 firings.
    """
    import guardian as gmod

    g, note, tick, detector, filed, sends = _stray_filing(
        tmp_path, monkeypatch, ["workers.db"])
    tick()

    assert filed == [gmod.RUNTIME_DATA_ALERT_TITLE], (
        f"a retained stray filed {filed}: the one channel a human reads is the one "
        "that stayed empty through all 46 firings")
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE), (
        "routing the alert to the board took away the daily-note section it had")


def test_a_stray_of_only_non_watch_list_names_files_nothing(tmp_path, monkeypatch):
    """#2308 clause 2: the route is the watch list, not the finding.

    `.mypy_cache` is not in `RUNTIME_NAMES`, and its paragraph OFFERS the response —
    add the name to `KNOWN_GOOD_TOPLEVEL in agent-services/guardian/datawatch.py`;
    deleting the directory is not the fix — so the guardian still has an action and the
    board gets no item. The alert itself still fires and still coalesces; only the
    filing is withheld.
    """
    import guardian as gmod

    g, note, tick, detector, filed, sends = _stray_filing(
        tmp_path, monkeypatch, [".mypy_cache"])
    tick()

    assert filed == [], f"a non-watch-list stray filed {filed}"
    assert len(sends) == 1 and sends[0][1] == gmod.RUNTIME_DATA_ALERT_TITLE, sends
    assert sends[0][3].get("needs_human") is not True, (
        f"the call site asked for a human over a name it offers to classify: "
        f"{sends[0][3]}")
    assert _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE), (
        "withholding the filing withheld the alert too")


def test_the_retained_stray_filing_is_routed_by_the_flag_not_by_the_body(
        tmp_path, monkeypatch):
    """#2308 clause 3: which of notify.py's four routes does the filing.

    `asks_for_a_human` is False for this body and stays False: the Retained paragraph
    says the guardian has no applicable response without ever saying `needs a human`,
    which is the gap #775's flag exists to close. A filing that survives that assertion
    can therefore only have come from `needs_human=True` on the call — the same body
    bytes either way.
    """
    import guardian as gmod
    import notify

    g, note, tick, detector, filed, sends = _stray_filing(
        tmp_path, monkeypatch, ["workers.db"])
    tick()

    assert len(sends) == 1, f"{len(sends)} alerts reached the notifier"
    level, title, body, kw = sends[0]
    assert title == gmod.RUNTIME_DATA_ALERT_TITLE, title
    assert level == "error", level
    assert notify.asks_for_a_human(title, body) is False, (
        "the body now declares a human in prose, so this node no longer separates the "
        "call-site flag from #775's fallback")
    assert kw.get("needs_human") is True, (
        f"the stray call site passed {kw}, so nothing carries the flag")
    assert filed == [gmod.RUNTIME_DATA_ALERT_TITLE], filed


def test_one_stray_tick_files_one_task_whatever_the_set_holds(tmp_path, monkeypatch):
    """#2308 clause 4: one filing per check, and the note stays coalesced.

    A mixed set is the production shape — every one of the 46 firings reported
    `workers.db` — and one retained name is enough to make the whole check
    un-actionable, so a two-name set files ONE item: not one per name, and not one for
    the tooling name it can still classify.

    The second tick pins the half of the call this round must not disturb:
    `coalesce=True` still holds, so one incident is still one section. It does still
    call `_backlog_task` again, because the #2080 open-duplicate guard lives inside the
    method this fixture counts.
    """
    import guardian as gmod

    g, note, tick, detector, filed, sends = _stray_filing(
        tmp_path, monkeypatch, ["workers.db", ".mypy_cache"])
    tick()

    assert filed == [gmod.RUNTIME_DATA_ALERT_TITLE], (
        f"one check over a two-name set filed {filed}")

    tick()
    assert len(sends) == 2, (
        f"the second tick never reached the notifier ({len(sends)} sends): the "
        "fixture's premise is that 3600 s outruns ALERT_REPEAT_SECONDS")
    assert len(filed) == 2, f"the second tick stopped filing: {filed}"
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, f"{len(secs)} sections for one incident:\n{note.read_text()}"


def test_a_retained_stray_writes_one_task_file_on_the_board(tmp_path, monkeypatch):
    """#2308 clause 1 across the process boundary it opens: the tick POSTs, and the
    board's own route writes the item.

    The counted stub in `_stray_filing` proves the guardian ASKED for a filing; it
    cannot prove a task exists, because a 2xx is the endpoint vouching for itself and
    the `[guardian] ` prefix that names the item is added inside `_backlog_task`, where
    no counting node can see it. Here the loopback is answered by
    `app/routers/backlog.py`'s real `task-create` and `tasks` routes over a temp board,
    so the observable is a task FILE carrying `[guardian] Runtime data is being written
    into the code tree` — the string the item names — and its absence is evidence the
    guardian did not file.
    """
    import guardian as gmod

    board = tmp_path / "board"
    g, note, tick, clears, detector = _stray_incident_with(
        tmp_path, monkeypatch, _StrayDetector(["workers.db"]))
    with _stub_board(tmp_path, board_dir=board) as (server, seen):
        g.notifier.backend_url = f"http://127.0.0.1:{server.server_address[1]}"
        tick()

        assert seen["gets"], "the #2080 board read never ran, so nothing was consulted"
        assert len(seen["posts"]) == 1, (
            f"one retained stray produced {len(seen['posts'])} POSTs: {seen['posts']}")
        posted = seen["posts"][0]
        assert posted["name"] == f"[guardian] {gmod.RUNTIME_DATA_ALERT_TITLE}", posted
        assert posted["board"] == "lloyd", posted

    written = _board_files(board)
    assert len(written) == 1, f"the retained tick wrote {written}"
    assert f"[guardian] {gmod.RUNTIME_DATA_ALERT_TITLE}" in (
        written[0].read_text(encoding="utf-8")), written[0].read_text(encoding="utf-8")


# ── #1590: retracting an alarm across the day boundary ───────────────────────
#
# Every fixture above builds its note path from `_dt.now()`, so each one proves the
# same-day contract and none of them can see a day change. These four drive the real
# `Notifier` with the date it keys its daily notes on moved forward — the smallest seam
# that reproduces the defect: an alert raised at 23:05 and all-cleared at 00:05 lives in
# two files, and `resolve` read only the second one.

def _day_notifier(tmp_path, day):
    """A real `Notifier` over a throwaway vault, standing on `day`.

    `_today` is the only date the notifier consults, so overriding that one method moves
    every daily-note path it builds — writer and retractor together. Nothing else on the
    notifier is stubbed: `_vault_note` and `resolve` are the shipped methods, so what these
    tests assert is what the hourly all-clear does to the files.
    """
    import notify

    vault = tmp_path / "obsidian"
    (vault / "memory").mkdir(parents=True, exist_ok=True)
    n = notify.Notifier(ledger=tmp_path / "l.jsonl", state_dir=tmp_path,
                        vault_root=str(vault), backend_url="http://127.0.0.1:1")
    n._today = lambda: day          # per instance; the class is left alone
    # The seam has to reach the shipped path builder, not just the local clock: if
    # `_daily_note` stopped consulting `_today`, every test below would silently write to
    # the real today's file and its assertions would be about a file nothing wrote.
    assert n._daily_note().name == f"{day.isoformat()}.md", n._daily_note()
    return n


def _note_of(vault_root: Path, day) -> Path:
    return Path(vault_root) / "memory" / f"{day.strftime('%Y-%m-%d')}.md"


def test_resolve_seals_an_alarm_written_the_previous_day(tmp_path):
    """#1590 clause 1: an alarm written on day D is retracted on day D+1.

    The alert is coalesced on D, the all-clear runs on D+1. The assertion is on D's file,
    not today's: exactly one `cleared:` line, and no standing open marker — the marker is
    REPLACED, because a note that still ends in it still claims the incident is open, which
    is the one question a retraction exists to change. `resolve` returning True here is the
    claim it could not previously justify: before the fix it returned True having opened a
    file with no open section in it, and day D's section went on instructing a reader to
    delete a git-tracked path.
    """
    import notify
    from datetime import date, timedelta

    day = date(2026, 9, 25)
    n = _day_notifier(tmp_path, day)
    title = "Runtime data left in the tree"
    n._vault_note(title, "move `eval/baselines` out of the tree", coalesce=True)
    note_d = _note_of(n.vault_root, day)
    assert note_d.read_text().rstrip().endswith(notify.DAILY_STILL_OPEN), "fixture: open on D"

    n._today = lambda: day + timedelta(days=1)
    assert n.resolve(title, "nothing further to move") is True

    text = note_d.read_text(encoding="utf-8")
    assert text.count(f"\n{notify.DAILY_CLEARED_PREFIX} ") == 1, text
    assert "nothing further to move" in text, text
    assert notify.DAILY_STILL_OPEN not in text, (
        "day D still claims the incident is open: the marker was left standing")


def test_one_resolve_seals_an_open_section_on_each_side_of_midnight(tmp_path):
    """#1590 clause 2: an incident that spans midnight leaves no open section behind.

    The coalescing writer keys on the same date as the retractor, so after midnight it
    cannot find yesterday's section and appends a fresh one: one incident, two open
    sections, in two files. One all-clear must seal BOTH — the probe measured one per day
    surviving every retraction, each still carrying the imperative instructions. Asserted
    as "no section for that title inside the window ends in the marker", across every dated
    note in the window, because sealing only the newest is the bug.
    """
    import notify
    from datetime import date, timedelta

    day = date(2026, 9, 25)
    n = _day_notifier(tmp_path, day)
    title = "Runtime data left in the tree"
    n._vault_note(title, "move `eval/baselines` out of the tree", coalesce=True)
    n._today = lambda: day + timedelta(days=1)
    n._vault_note(title, "move `eval/baselines` out of the tree", coalesce=True)

    notes = [_note_of(n.vault_root, day), _note_of(n.vault_root, day + timedelta(days=1))]
    open_before = [p for p in notes
                   if n._daily_open_at(p.read_text(encoding="utf-8"), title) is not None]
    assert len(open_before) == 2, (
        "fixture premise: an incident that crossed midnight opened one section per day")

    assert n.resolve(title, "nothing further to move") is True

    for p in notes:
        text = p.read_text(encoding="utf-8")
        assert n._daily_open_at(text, title) is None, f"{p.name} still open:\n{text}"
        assert text.count(f"\n{notify.DAILY_CLEARED_PREFIX} ") == 1, f"{p.name}:\n{text}"


def test_resolve_reports_false_for_an_alarm_older_than_the_scan_window(tmp_path):
    """#1590 clause 3: reach is finite, and the return says so.

    Two halves, both required. An open section in a note older than `DAILY_SCAN_DAYS` is
    beyond any retraction's reach, so `resolve` must return False rather than report a
    question it did not answer closed — and it must NOT rewrite that note, because silently
    sealing an alarm nobody verified is the same unqualified success in a different costume.
    Then the other half, which the first half must not break: with nothing open anywhere in
    the window, every all-clear still returns True. That is the idempotent-silence contract
    the hourly caller depends on, and it is why the answer cannot simply be False.
    """
    import notify
    from datetime import date, timedelta

    assert notify.DAILY_SCAN_DAYS >= 2, (
        "the window has to be able to reach yesterday, or this test proves nothing")
    day = date(2026, 9, 25)
    n = _day_notifier(tmp_path, day)
    title = "Runtime data left in the tree"
    stale_day = day - timedelta(days=notify.DAILY_SCAN_DAYS)
    n._today = lambda: stale_day
    n._vault_note(title, "move `eval/baselines` out of the tree", coalesce=True)
    old_note = _note_of(n.vault_root, stale_day)
    stale_before = old_note.read_text(encoding="utf-8")
    assert stale_before.rstrip().endswith(notify.DAILY_STILL_OPEN), "fixture: open, out of reach"

    n._today = lambda: day
    assert n.resolve(title, "nothing further to move") is False, (
        "an alarm outside the scan window was reported as retracted")
    assert old_note.read_text(encoding="utf-8") == stale_before, (
        "a note beyond the window was rewritten instead of reported")

    # ...and with nothing open in the window at all, the same call is silent success.
    for p in (n.vault_root / "memory").iterdir():
        text = p.read_text(encoding="utf-8")
        (p.parent / p.name).write_text(text.replace(notify.DAILY_STILL_OPEN, ""),
                                       encoding="utf-8")
    assert n.resolve(title, "nothing further to move") is True


def test_the_windowed_scan_leaves_same_day_behaviour_untouched(tmp_path):
    """#1590 clause 4: one live check and three all-clears, on one day, as the tree does it.

    Two things the widened scan could break, both asserted. First the shape
    `test_the_set_emptying_writes_one_cleared_line_and_stays_silent_after` proves through the
    whole guardian, restated at the notifier so the scan cannot change it from underneath:
    exactly ONE `cleared:` line after three all-clears, True on every one, and the open
    marker gone. A `False` for "nothing open in the window" would fail this, and
    re-appending a second retraction each hour would too.

    Second, the reach the scan newly has: an open section for a DIFFERENT title on an
    earlier day inside the same window must survive untouched. Retracting one incident's
    alarm is not retracting every alarm in range — seal by file rather than by title and
    the same-day result above still looks perfect while a live incident is marked cleared.
    """
    import notify
    from datetime import date, timedelta

    day = date(2026, 9, 25)
    n = _day_notifier(tmp_path, day)
    title = "Runtime data left in the tree"
    other = "Vault write landed an invalid skill"
    yesterday_note = _note_of(n.vault_root, day - timedelta(days=1))
    n._today = lambda: day - timedelta(days=1)
    n._vault_note(other, "the installed skill still owns this signature", coalesce=True)
    other_before = yesterday_note.read_text(encoding="utf-8")
    assert other_before.rstrip().endswith(notify.DAILY_STILL_OPEN), "fixture: other is open"
    n._today = lambda: day
    n._vault_note(title, "move `eval/baselines` out of the tree", coalesce=True)

    clears = [n.resolve(title, "nothing further to move") for _ in range(3)]
    assert clears == [True, True, True], clears
    text = _note_of(n.vault_root, day).read_text(encoding="utf-8")
    assert text.count(f"\n{notify.DAILY_CLEARED_PREFIX} ") == 1, text
    assert notify.DAILY_STILL_OPEN not in text, text

    assert yesterday_note.read_text(encoding="utf-8") == other_before, (
        "the scan sealed another title's open incident in a note it reached")


# ── #1612: the backlog verdict comes from success + id, never a name ─────────
#
# The two seam tests above (`test_the_needs_human_route_posts_the_payload_the_board_reads`
# and `test_a_defaulted_name_from_the_board_reads_as_a_failed_filing`) still hold,
# but neither can tell a deciding guard from a constant True: the first passes the
# only shape that may be True, the second passes a shape with no id in it, so both
# were green while `_backlog_task` returned True for every 2xx. These pin the
# decision itself, one reply shape per assertion, over the same loopback seam.

def _board_verdict(tmp_path, reply: dict) -> bool:
    """`_backlog_task`'s own verdict on one board reply, across the loopback seam.

    Called directly rather than through `alert()` because the clauses name this
    function, and `alert()` only copies its result into `results["backlog"]` — the
    POST and the JSON reply, which are the boundary, are unchanged by that. The
    request it makes is asserted too: a stub that answered any request would let a
    verdict stand for a filing the guardian never sent.
    """
    with _stub_board(tmp_path, reply) as (server, seen):
        verdict = _board_notifier(server, tmp_path)._backlog_task(
            "Service down, but no promotion to revert", NEEDS_HUMAN_BODY, "", "")
    assert seen.get("path") == "/api/backlog/task-create", seen
    assert seen["body"]["name"].startswith("[guardian] "), seen
    return verdict


def test_a_board_reply_with_the_success_and_id_the_endpoint_sends_is_delivered(tmp_path):
    """Clause 1 of #1612. This is `app/routers/backlog.py:765` verbatim —
    `JSONResponse({"success": True, "id": task_id})`, `task_id = max_id + 1`, and
    the only 2xx the endpoint has; every error path raises HTTPException, which
    `urlopen` turns into an `HTTPError` the caller already returns False for.

    It has to stay True. The bug was a guard that always said yes, and a fix that
    always said no would leave this channel reporting a filing that happened,
    which is #775's silence wearing the opposite sign.
    """
    assert _board_verdict(tmp_path, {"success": True, "id": 999}) is True


def test_a_board_reply_saying_it_failed_is_not_delivered_though_it_was_2xx(tmp_path):
    """Clause 2 of #1612. The old branch read a `name` the endpoint never sends and
    ended `if name else True`, so `success` was never consulted and this 200 came
    back delivered. A channel that reports its own failure as success is how
    needs-a-human alerts stop existing without anyone noticing.
    """
    assert _board_verdict(tmp_path, {"success": False}) is False


@pytest.mark.parametrize("reply", [
    {},                                     # an empty body
    {"success": True},                      # success, but no row id
    {"success": True, "id": None},          # a null id: no task file was written
    {"success": True, "name": "New Task"},  # the drifted-payload reply, no id
    {"success": True, "id": 0},             # 0 is not a row
    {"success": True, "id": -3},            # neither is a negative one
    {"success": True, "id": "999"},         # the endpoint's id is an int
    {"success": True, "id": True},          # bool IS an int subclass, and True > 0
    {"id": 999},                            # a row id with no success flag
], ids=["empty-body", "success-no-id", "null-id", "defaulted-name-no-id",
        "zero-id", "negative-id", "string-id", "bool-id", "id-without-success"])
def test_no_board_reply_lacking_a_positive_integer_id_reads_as_delivered(tmp_path, reply):
    """Clause 3 of #1612: no path through `_backlog_task` returns True without a
    positive integer id.

    Eight of these came back True before the fix: the `name` that branch inspected
    is absent from every one of them, and an absent name took the `else True` arm,
    so each reported a filing that filed nothing. The ninth, the `defaulted-name`
    reply, is the one shape the old guard could fail, and it belongs here because
    it still fails — now for the reason the clause gives, which is that it carries
    no id. The last five are what "positive integer" holds the guard to:
    `backlog_task_create` answers with `max_id + 1`, so a zero, a negative, a
    string or a `bool` is not that value, and an id with no `success` is not that
    reply either.
    """
    assert _board_verdict(tmp_path, reply) is False


# ---------------------------------------------------------------------------
# #2057 — the stray alert may print only what this check measured.
#
# `~/.local/state/lloyd-guardian/ALERT.md` (642 B at triage, mtime 2026-10-02
# 03:48) asserted "Something still resolves a data path off the code" and then
# ordered two actions for a retained `workers.db`: delete the in-tree copy, or add
# the name to `KNOWN_GOOD_TOPLEVEL`. Neither sentence had a number behind it — the
# whole body was one constant string (`guardian.py:996-1014`), and `stray_in_tree`
# returns bare names — so the alert stated a cause it had not measured and offered
# the one remedy the standing class rule calls wrong for a retained store. Its cost
# was multiplied by the same text: `grep -c 'remove the in-tree copy'` per daily
# note gave 3 on 2026-10-02, 8 on 2026-09-30, 3 on 2026-09-29, zero on the others.
#
# Every node below judges the alert body as the bytes that reach the two surfaces a
# reader meets — the daily-note section and ALERT.md — over a scratch tree the test
# owns, because a measurement quoted from the live tree would be a second claim
# rather than the check's own number.
# ---------------------------------------------------------------------------

_STRAY_EPOCH = 1_700_000_000.0   # the clock `_stray_incident` starts on


def _measured_stray_incident(tmp_path, monkeypatch, strays, files):
    """`_stray_incident` with `policy.REPO` moved onto a scratch tree.

    `files` maps a name to `(size_bytes, mtime)` and is written before the check
    runs, so the numbers the alert prints are this test's own constants. A name in
    `strays` with no entry is a path `lstat` cannot answer: clause 1 says it is
    printed as unmeasurable, so it belongs in the set and not on the filesystem.
    """
    import os

    import guardian as gmod

    tree = tmp_path / "tree"
    tree.mkdir()
    for name, (size, mtime) in files.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)
        os.utime(path, (mtime, mtime))
    monkeypatch.setattr(gmod.policy, "REPO", str(tree))
    g, note, tick, clears = _stray_incident(tmp_path, monkeypatch, strays)
    return g, note, tick, clears, tree


def _alert_md(g) -> str:
    """ALERT.md as the next process will read it.

    The acceptance check is stated against that file, and `Notifier._alert_file`
    writes it above the `external` gate, so a body that only reached the daily note
    would pass three nodes here and still leave the live artefact stale."""
    return (g.notifier.state_dir / "ALERT.md").read_text(encoding="utf-8")


def test_the_stray_alert_prints_the_size_and_mtime_it_measured(tmp_path, monkeypatch):
    """#2057 clause 1: every named path carries the check's own `lstat` numbers.

    Three shapes in one set. A measurable file, 5 bytes at a mtime this test wrote,
    so the printed figure is a constant and not a re-read of whatever the tree
    happens to hold. A name the filesystem has no entry for — the race the check can
    actually lose, a stray deleted between `stray_in_tree` and the stat — which has
    to be printed as unmeasurable and stay on the list, not vanish from it. And a
    dangling symlink: `stray_in_tree` reports on `lexists` so it is a stray, `lstat`
    answers for it when `stat` would say `ENOENT`, and its `st_size` is the length of
    its target path, so the row has to name it as a link or "87 bytes" reads as 87
    bytes of data — a number that needs a story is the thing this item is about.

    The stamp carries a UTC offset, because a naive local time here is read as UTC by
    the next reader (#1912). The rows are also read back from `_measure_strays`
    itself, which is where "mtime is None exactly when the render says unmeasurable"
    lives — the fact the writer claim two nodes down depends on.
    """
    from datetime import datetime

    import guardian as gmod

    mtime = 1_760_000_000
    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db", "gone.db", "dangling.db"],
        {"workers.db": (5, mtime)})
    (tree / "dangling.db").symlink_to(tree / "not-there")
    tick()

    stamp = datetime.fromtimestamp(mtime).astimezone().isoformat()
    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    assert f"{tree}/workers.db — 5 bytes, mtime {stamp}" in secs[0], secs[0]
    printed_row = next(ln for ln in secs[0].splitlines() if "workers.db —" in ln)
    assert re.search(r"mtime \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?[+-]\d\d:\d\d$",
                     printed_row), (
        "the offset the alert prints is not the machine's, or is naive — a naive "
        f"local time here is read as UTC by the next reader (#1912): {printed_row}")
    assert f"{tree}/gone.db — unmeasurable" in secs[0], (
        "a path the stat cannot answer was dropped from the list instead of "
        f"printed as unmeasurable:\n{secs[0]}")
    assert f"{tree}/dangling.db — unmeasurable" not in secs[0], secs[0]
    assert f"symlink → {tree / 'not-there'}" in secs[0], (
        f"a symlink's size is its target path's length; the row does not say so:\n"
        f"{secs[0]}")
    assert f"workers.db — 5 bytes, mtime {stamp}" in _alert_md(g), (
        "the file the next process reads has no measured number in it")

    rows = gmod._measure_strays(str(tree), ["workers.db", "gone.db", "dangling.db"])
    assert [r[0] for r in rows] == ["workers.db", "gone.db", "dangling.db"], rows
    assert [r[2] is None for r in rows] == [False, True, False], rows
    assert rows[0][2] == mtime and rows[0][1].startswith("5 bytes"), rows
    assert rows[1][1].startswith("unmeasurable"), rows


def test_a_retained_stray_alert_offers_neither_deletion_nor_the_exclusion_list(
        tmp_path, monkeypatch):
    """#2057 clause 2: for a `RUNTIME_NAMES` member both offers are withheld.

    `workers.db` is a retained store (`datawatch.py:67`), so "remove the in-tree
    copy" orders someone to delete a store — and 0 bytes made it look deletable,
    which is exactly the response the standing class rule exists to stop — while
    the `KNOWN_GOOD_TOPLEVEL` offer asks a name-list to close a property the check
    holds over the open set of the tree's top level. In their place the body has to
    say what the name is: retained, already on the watch list, open set.
    """
    import guardian as gmod

    assert "workers.db" in gmod.datawatch.RUNTIME_NAMES, "the fixture's premise"
    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db"], {"workers.db": (0, 1_760_000_000)})
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    for text in (secs[0], _alert_md(g)):
        assert "remove the in-tree copy" not in text, text
        assert "KNOWN_GOOD_TOPLEVEL" not in text, text
    assert "Retained (workers.db)" in secs[0], secs[0]
    assert "watch list" in secs[0] and "RUNTIME_NAMES" in secs[0], secs[0]
    assert "not offered for deletion" in secs[0], secs[0]
    assert "no name-list closes" in secs[0], secs[0]


def test_the_exclusion_list_offer_names_only_the_non_retained_paths(
        tmp_path, monkeypatch):
    """#2057 clause 3: a mixed set routes the tooling half without touching the store.

    The #1541 routing sentence has to survive — with no place to classify a new
    `.mypy_cache` the cheapest answer to an hourly alarm is to switch the check off
    — but it may name only the non-retained path. Paragraph-scoped, because the
    whole body legitimately mentions both names: the offer and the retained
    warning must never share a paragraph, which is what makes "you could delete or
    allowlist this one" unreadable for a store.
    """
    import guardian as gmod

    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db", "runs"],
        {"workers.db": (0, 1_760_000_000)})
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    paras = secs[0].split("\n\n")
    offered = [p for p in paras if "KNOWN_GOOD_TOPLEVEL" in p]
    assert len(offered) == 1, f"the offer appears {len(offered)} times:\n{secs[0]}"
    assert "runs" in offered[0], offered[0]
    assert "workers.db" not in offered[0], (
        f"a retained store is offered for the exclusion list:\n{offered[0]}")
    assert "remove the in-tree copy" not in secs[0], secs[0]
    retained = [p for p in paras if p.startswith("Retained (workers.db)")]
    assert len(retained) == 1, secs[0]
    assert "KNOWN_GOOD_TOPLEVEL" not in retained[0], retained[0]
    assert f"{tree}/runs — unmeasurable" in secs[0], secs[0]


def test_the_writer_claim_appears_only_on_an_mtime_inside_the_observed_window(
        tmp_path, monkeypatch):
    """#2057 clause 4, the only reading that carries the cause.

    The stray is written 60 s before this check, and the previous check ran one
    interval earlier, so the mtime falls inside a window the guardian itself
    observed: this is the one case in which "something still resolves a data path
    off the code" is a measurement rather than a memory. The window's end is the
    clock reading this node derives from `_stray_incident`'s own arithmetic, and
    asserting it appears in the body is also what proves the alert printed the
    `now` the check was handed rather than a timestamp of its own.
    """
    import guardian as gmod

    now = _STRAY_EPOCH + gmod.policy.STRAY_CHECK_SECONDS
    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db"],
        {"workers.db": (0, now - 60.0)})
    g._strays_prev_check_at = now - gmod.policy.STRAY_CHECK_SECONDS
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    assert gmod._stamp(now) in secs[0], (
        f"the alert did not print the window it was given "
        f"(expected end {gmod._stamp(now)}):\n{secs[0]}")
    assert "still resolves a data path off the code" in secs[0], secs[0]
    assert "Written inside the window this check observed" in secs[0], secs[0]


def test_an_older_mtime_prints_the_window_and_says_the_writer_is_not_identified(
        tmp_path, monkeypatch):
    """#2057 clause 4, the case the live incident is actually in.

    `~/lloyd/workers.db` was 0 bytes with mtime 2026-10-02 01:01:36 against an alert
    that fired at 03:48 — outside any window an hourly check could have watched it
    happen. So the body prints both window bounds and the size and mtime that
    exclude them, and states plainly that this check did not identify a writer: the
    triage recorded that `paths.WORKERS_DB` refutes "move the data across", while a
    post-cutover mtime still leaves the writer hypothesis open, and neither
    conclusion is the alert's to draw from a number it did not watch change.
    """
    import guardian as gmod

    now = _STRAY_EPOCH + gmod.policy.STRAY_CHECK_SECONDS
    prev = now - gmod.policy.STRAY_CHECK_SECONDS
    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db"],
        {"workers.db": (0, now - 7200.0)})
    g._strays_prev_check_at = prev
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    assert "still resolves a data path off the code" not in secs[0], secs[0]
    assert "does not identify a writer" in secs[0], secs[0]
    assert gmod._stamp(prev) in secs[0], (
        "the window's start is not printed, so the reader cannot see the exclusion")
    assert gmod._stamp(now) in secs[0], secs[0]
    assert "0 bytes" in secs[0], secs[0]


def test_the_first_stray_check_has_no_window_and_claims_no_writer(
        tmp_path, monkeypatch):
    """#2057 clause 4, the boundary case: a first check has no previous one.

    With no earlier reading there is no interval to fall inside, so the alert says
    it is the first check and prints no cause. The alternative — borrowing the
    process start or the file's own age as a window — would be the same invented
    mechanism this item exists to remove, and would fire on the very first hourly
    check of every guardian restart.
    """
    import guardian as gmod

    g, note, tick, clears, tree = _measured_stray_incident(
        tmp_path, monkeypatch, ["workers.db"],
        {"workers.db": (0, _STRAY_EPOCH + 3_000_000_000.0)})
    # The state a real `Guardian.__init__` leaves behind — `None`, pinned on a real
    # construction by tests/test_data_home.py::test_a_fresh_guardian_has_no_previous_stray_check.
    # Set here rather than left absent so this node exercises production's value and
    # not the fact that `__new__` skipped the initialiser.
    g._strays_prev_check_at = None
    tick()

    secs = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(secs) == 1, secs
    assert "still resolves a data path off the code" not in secs[0], secs[0]
    assert "first stray check" in secs[0], secs[0]
    # The premise above (`not hasattr`) is why this node is the no-window arm: after
    # one call the reading exists, and the next check would have a window.
    assert g._strays_prev_check_at == _STRAY_EPOCH + gmod.policy.STRAY_CHECK_SECONDS, (
        "the check did not record its own reading, so the next one has no window")


def test_the_committed_alert_witness_carries_the_defect_and_the_new_body_carries_a_number(
        tmp_path, monkeypatch):
    """#2057 clause 5: the alert's own bytes are the witness, before and after.

    `tests/fixtures/guardian/2057-stray-alert.sample` is
    `~/.local/state/lloyd-guardian/ALERT.md` copied byte for byte — 642 bytes, which
    is the figure the item and its triage both quote, so this node re-derives a quoted
    number from committed bytes rather than from a pointer into a live store. (The
    vault path the clause names, `backlog/data/workers.db`, is a separate tree no
    commit in this repo can contain, and the bytes already at it are #1949's
    schema-only witness, 126,976 B of mtime 2026-09-30 23:27, whose
    `count(*) from sqlite_master` is 12; overwriting that with the 9.2 MB live DB to
    re-derive a 19 this item never quotes would retire another item's evidence, so the
    vault copy is recorded as owed instead.)

    The stray that artefact names was measured by the check that raised it, and that
    is the input rebuilt here:

        $ stat -c '%n %s bytes mtime=%y' /home/alansrobotlab/lloyd/workers.db
        /home/alansrobotlab/lloyd/workers.db 0 bytes mtime=2026-10-02 01:01:36.605042322 -0700

    So the file is created 0 bytes with that exact mtime, and the body rendered for it
    is graded against the witness beside it: the old bytes carry both wrong offers and
    no measurement at all, the new ones print the size and mtime, withhold both
    offers, and — 01:01 against a 03:48 alert, an hour's interval apart — say the
    writer is not identified. The incident's own numbers, not synthetic ones.
    """
    import os
    from datetime import datetime

    import guardian as gmod

    witness = (Path(__file__).resolve().parent
               / "fixtures" / "guardian" / "2057-stray-alert.sample").read_bytes()
    assert len(witness) == 642, (
        f"the committed witness is no longer the 642 B ALERT.md the item quotes: "
        f"{len(witness)} B")
    text = witness.decode("utf-8")
    assert "/home/alansrobotlab/lloyd/workers.db" in text, text
    assert "remove the in-tree copy" in text, "the witness is not the pre-fix artefact"
    assert "KNOWN_GOOD_TOPLEVEL" in text, "the witness is not the pre-fix artefact"
    assert "still resolves a data path off the code instead of" in text, text
    assert "bytes, mtime" not in text, (
        "the witness already prints a measurement, so it cannot pin the defect")

    when = datetime.fromisoformat("2026-10-02 01:01:36.605042-07:00").timestamp()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "workers.db").write_bytes(b"")
    os.utime(tree / "workers.db", (when, when))
    # The incident's own two stamps, both readable in the witness above: the stub's
    # mtime is 01:01:36 and the body's `written:` line is 04:48:34, 13,618 s apart, so
    # `now` renders 04:48:34 and the previous reading one `STRAY_CHECK_SECONDS`
    # earlier renders 03:48:34 — the hour the triage recorded the file at. The
    # 01:01:36 mtime is 2h47m below that window's start, which is why this body is the
    # writer-not-identified one.
    now = when + 13618.0
    body = gmod._stray_alert_body(str(tree), ["workers.db"], now,
                                  now - gmod.policy.STRAY_CHECK_SECONDS)
    assert "03:48:34" in body and "04:48:34" in body, (
        f"the window printed is not the incident's two stamps: {body}")
    assert "workers.db — 0 bytes, mtime 2026-10-02T01:01:36" in body, body
    for phrase in ("remove the in-tree copy", "KNOWN_GOOD_TOPLEVEL",
                   "still resolves a data path off the code"):
        assert phrase not in body, f"{phrase} survived into the new body:\n{body}"
    assert "does not identify a writer" in body, body


# ── the guardian asks the board before it files (#2080) ────────────────────────
#
# `_backlog_task` POSTed unconditionally and `backlog_task_create` computed
# `max_id + 1` and wrote, so a signature that fired twice while its first item was
# still open left two items on the board. The five the item names are the evidence:
# #1279, #1280 and #1398 all carry the H1 `# [guardian] Guardian self-test failed`
# and all three stayed `draft` until 2026-09-24, and #1346/#1350 are the same story
# 70 minutes apart. These tests drive the filing path against a board made of the
# real routes over a temp directory — the create that seeds it and the list the
# guardian reads are both `app/routers/backlog.py` — because every clause's
# observable is a task FILE, and `{"success": true, "id": N}` is only the backend
# vouching for itself.
#
# Re-counting the live board proves nothing here and is deliberately not done: all
# five duplicates are `done` today, so the open-duplicate count that was supposed to
# demonstrate the fix is zero whether or not the fix exists.

#: The second filing-path signature, used by the positive control so that BOTH of
#: its firings satisfy that clause's precondition ("no open item of THAT name") while
#: still writing two files. Two firings of ONE title against a live board is not a
#: control, it is clause 1's suppression.
SECOND_TITLE = "Service down, but no promotion to revert"


def _board_files(board_dir) -> list:
    """The task files on the stub board, sorted. The observable every clause names
    ("writes no task file", "exactly two") is this list, not the HTTP reply."""
    return sorted(Path(board_dir).glob("*.md"))


def _seed_open_item(board_dir, title: str, monkeypatch):
    """Put an OPEN `[guardian] <title>` item on the board and return its path.

    Filed by `backlog_task_create` from the payload `notify.py::_backlog_task` builds
    rather than written by hand, so the seeded row's `name`, `board` and `status` are
    the real route's output and the read under test answers from the same store the
    create writes — which is how it is in production.
    """
    _replay_on_the_route({
        "name": f"[guardian] {title}"[:120],
        "description": NEEDS_HUMAN_BODY,
        "board": "lloyd",
        "status": "draft",
        "priority": "high",
    }, board_dir, monkeypatch)
    written = _board_files(board_dir)
    assert len(written) == 1, f"the seed filing wrote {written}"
    return written[0]


def _close_item_on_board(path) -> None:
    """Close one board file the way a person closing an item does: its `status`."""
    text = path.read_text(encoding="utf-8")
    assert "\nstatus: draft\n" in text, f"{path.name} has no `status: draft` to close"
    path.write_text(text.replace("\nstatus: draft\n", "\nstatus: done\n", 1),
                    encoding="utf-8")


def _age_the_filing_record(tmp_path, name: str, seconds: float) -> None:
    """Move the guardian's own record of a filing `seconds` into the past.

    #4428's cooldown is aged by rewriting the stamp in
    `notify.BACKLOG_FILING_STATE_NAME` rather than by freezing a clock across a module:
    that stamp IS the clock, written by `gstate.now_iso()` and read by
    `notify._stamp_age_seconds`, and nothing else in the guardian decides the window. The
    format is spelled here as `%Y-%m-%dT%H:%M:%SZ` so this read goes red loudly if the
    writer's shape ever moves, instead of ageing nothing and leaving a "past the cooldown"
    node silently testing the cooldown itself.
    """
    import json
    from datetime import datetime, timedelta

    import notify

    path = Path(tmp_path) / notify.BACKLOG_FILING_STATE_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    entry = data["filed"][name]
    stamp = datetime.strptime(entry["filed_at"], "%Y-%m-%dT%H:%M:%SZ")
    entry["filed_at"] = (stamp - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(data), encoding="utf-8")


def _skip_record(tmp_path) -> dict:
    """The guardian's on-disk record of what it suppressed, read back.

    The state-dir file name comes from `notify.BACKLOG_SKIP_STATE_NAME` rather than
    being re-typed here, so renaming it moves this read instead of leaving it
    asserting a path nothing writes.
    """
    import json

    import notify

    path = Path(tmp_path) / notify.BACKLOG_SKIP_STATE_NAME
    assert path.exists(), (
        f"{path} does not exist: a suppressed filing left nothing countable behind")
    return json.loads(path.read_text(encoding="utf-8"))


def test_an_open_copy_of_the_title_stops_the_next_filing(tmp_path, monkeypatch):
    """Clause 1, across the seam: the guardian GETs the board's own list route and,
    finding its own title open, issues no POST and writes no file.

    The seed is a real create, so this is the production sequence — the alert that
    filed #1279 firing again the next day — and not a stub told what to say.
    `seen["posts"]` is the whole of the assertion: a POST is the only way a task file
    appears, and the list read in `seen["gets"]` is what makes the silence a decision
    rather than a broken client."""
    board = tmp_path / "board"
    seeded = _seed_open_item(board, DUPLICATE_TITLE, monkeypatch)

    with _stub_board(tmp_path, board_dir=board) as (server, seen):
        res = _board_notifier(server, tmp_path).alert(
            "error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)

    assert seen["gets"], "no board read was made, so nothing was consulted"
    assert seen["gets"][0].startswith("/api/backlog/tasks?"), seen["gets"]
    assert "board_id=lloyd" in seen["gets"][0], (
        f"the read is not scoped to the board the item files on: {seen['gets'][0]}")
    assert seen["posts"] == [], (
        f"an open copy of the title did not stop the POST: {seen['posts']}")
    assert _board_files(board) == [seeded], (
        f"a second task file appeared beside the open seed: {_board_files(board)}")
    assert res["backlog"] is False, (
        f"a suppressed filing reported itself as delivered: {res}")


def test_with_neither_title_open_two_firings_write_two_task_files(tmp_path):
    """Clause 2, and the reason clause 1 is not simply a POST that stopped working.

    Two DIFFERENT titles, because the clause's precondition is per-firing — no open
    item of THAT name — and a file only appears if the real route ran and wrote it. A
    second firing of the SAME title is not this node's case: its first filing is open
    on the board by then, which is clause 1; `test_closing_the_open_copy_lets_the_next_filing_through`
    is where one title fires twice and both files are expected.
    `res["backlog"] is True` on its own would be satisfied by a stub; the H1, board,
    status and priority read off the two files are what show a filing-path alert
    still reaching the board intact, which is everything the suppression below is not
    allowed to break."""
    board = tmp_path / "board"

    with _stub_board(tmp_path, board_dir=board) as (server, seen):
        notifier = _board_notifier(server, tmp_path)
        first = notifier.alert("error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY,
                               needs_human=True)
        second = notifier.alert("error", SECOND_TITLE, NEEDS_HUMAN_BODY,
                                needs_human=True)

    assert (first["backlog"], second["backlog"]) == (True, True), (first, second)
    assert len(seen["posts"]) == 2, seen["posts"]
    files = _board_files(board)
    assert len(files) == 2, f"the board holds {len(files)} files, expected two: {files}"
    written = {}
    for path in files:
        fm, h1 = _filed_task(path)
        written[h1] = fm
    assert set(written) == {f"# [guardian] {DUPLICATE_TITLE}",
                            f"# [guardian] {SECOND_TITLE}"}, written
    for fm in written.values():
        assert (fm["board"], fm["status"], fm["priority"]) == ("lloyd", "draft", "high"), fm


@pytest.mark.parametrize("board_read", ["fail", "not-a-list"],
                         ids=["list-read-answers-500", "list-read-answers-an-object"])
def test_a_board_that_cannot_be_read_still_gets_the_filing(tmp_path, monkeypatch,
                                                           board_read):
    """Clause 3: an unreadable board fails OPEN, so a backend outage cannot mute the
    channel #775 exists to keep alive.

    An open copy of the title is on disk for both cases, which is what makes this a
    test of the read rather than of an empty board: with the read working, each of
    these firings is clause 1 and files nothing. What differs is only the answer the
    read gets — a 500, or a JSON object where the route sends a list — and in both
    the POST goes out exactly once and a task file appears.
    """
    board = tmp_path / "board"
    _seed_open_item(board, DUPLICATE_TITLE, monkeypatch)

    with _stub_board(tmp_path, board_dir=board, board_read=board_read) as (server, seen):
        res = _board_notifier(server, tmp_path).alert(
            "error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)

    assert len(seen["gets"]) == 1, seen["gets"]
    assert len(seen["posts"]) == 1, (
        f"a board read that failed suppressed a filing ({board_read}): {seen['posts']}")
    assert len(_board_files(board)) == 2, (
        f"a failed board read left the alert with no task file: {_board_files(board)}")
    assert res["backlog"] is True, res


def test_a_suppressed_filing_is_recorded_and_survives_a_restart(tmp_path, monkeypatch):
    """Clause 4: the skip leaves a record naming the signature, and a second
    `Notifier` over the same state dir — a guardian that restarted mid-incident —
    files zero for the title that is still open.

    The record is checked twice, and the second read is the one that makes it
    countable rather than write-only: two suppressed firings from two different
    `Notifier` objects advance the same count, which an in-memory set could not.
    The filing count stays at zero across both, which is the property a restart is
    supposed to preserve.
    """
    board = tmp_path / "board"
    seeded = _seed_open_item(board, DUPLICATE_TITLE, monkeypatch)
    name = f"[guardian] {DUPLICATE_TITLE}"

    with _stub_board(tmp_path, board_dir=board) as (server, seen):
        _board_notifier(server, tmp_path).alert(
            "error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)
        record = _skip_record(tmp_path)
        assert name in record["suppressed"], (
            f"the skip record does not name the signature: {record}")
        assert record["suppressed"][name]["count"] == 1, record

        _board_notifier(server, tmp_path).alert(
            "error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)

    assert seen["posts"] == [], f"a restarted guardian filed anyway: {seen['posts']}"
    assert _board_files(board) == [seeded], _board_files(board)
    assert _skip_record(tmp_path)["suppressed"][name]["count"] == 2, (
        "two suppressed firings across a restart did not both reach the record")


def test_closing_the_open_copy_lets_the_next_filing_through(tmp_path, monkeypatch):
    """Clause 5: this is suppression and not a mute, which is the half of the design
    a watermark-shaped record is most likely to get wrong.

    One title, four firings, one board: the first files, the second is silenced because
    its own item is open, the third is silenced by #4428 because the item has been closed
    and the alert's bytes are the ones THIS guardian posted for it, and the fourth files
    again once the cooldown has run. The closed file and the new one are told apart by
    their own `status`, so the assertion cannot be satisfied by the second filing having
    happened earlier, nor by a third file nobody filed.

    This node is the second witness for #4428, and the one its triage did not name: it
    pinned "close the item and the next firing files" unconditionally, which is the
    behaviour four close→refiling gaps (#3227→#3231, #3551→#3558, #1346→#1350,
    #4239→#4244) showed to be the harm. The guarantee it exists for is NOT weakened here:
    the fourth firing is that same guarantee, one window later. What changed is WHEN a
    closed item stops holding the family silent — not on the close, and not forever.
    """
    import notify

    board = tmp_path / "board"
    name = f"[guardian] {DUPLICATE_TITLE}"

    with _stub_board(tmp_path, board_dir=board) as (server, seen):
        notifier = _board_notifier(server, tmp_path)
        notifier.alert("error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)
        assert len(_board_files(board)) == 1, "the first firing filed nothing"

        notifier.alert("error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)
        assert len(_board_files(board)) == 1, (
            "the second firing filed a duplicate while the first item was open")

        _close_item_on_board(_board_files(board)[0])
        notifier.alert("error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)
        assert len(_board_files(board)) == 1, (
            "#4428: an alert whose bytes are the ones this guardian posted for the row "
            "that was just closed re-filed it inside the cooldown")
        assert _skip_record(tmp_path)["suppressed"][name]["count"] == 2, (
            "the cooldown suppression is not as countable as the open-row one: "
            f"{_skip_record(tmp_path)}")

        _age_the_filing_record(tmp_path, name,
                               notify.BACKLOG_FILING_COOLDOWN_SECONDS + 60)
        notifier.alert("error", DUPLICATE_TITLE, NEEDS_HUMAN_BODY, needs_human=True)

    files = _board_files(board)
    assert len(files) == 2, (
        f"closing the open copy must let exactly one filing through, got {files}")
    assert len(seen["posts"]) == 2, seen["posts"]
    by_status = {}
    for path in files:
        fm, h1 = _filed_task(path)
        assert h1 == f"# [guardian] {DUPLICATE_TITLE}", h1
        by_status.setdefault(fm["status"], []).append(path.name)
    assert sorted(by_status) == ["done", "draft"], by_status
    assert len(by_status["draft"]) == 1, by_status


#: The vault commit the alert witness landed on, and the dated path it landed at. The
#: item's clause names the promotions ledger's retired working-tree location, which
#: #2050 owed-5, #2054 and #2064 ruled must not hold a copy again; the extract went to
#: the dated-witness path this box uses for exactly that purpose instead, and the
#: figures below are unchanged by the move because the bytes are the same rows.
#: Read from the object store at a pinned commit rather than from the tree: a tree
#: under `backlog/data/` is the retention sweep's to prune, and history is the copy
#: that cannot be rewritten under a reader's feet.
ALERT_WITNESS_COMMIT = "d3c3bae3"
ALERT_WITNESS_PATH = "backlog/data/2026-10-02.2080-alert-witness.jsonl"
#: Every `"event": "alert"` row of the promotion ledger, verbatim. `wc -l` on these
#: bytes is the 57, and the per-title counts inside them are the figures #2080's
#: argument rests on: the signature that fires 46 times and files nothing, the
#: self-test title whose three open copies are the item's premise, and the
#: needs-human title whose two firings produced no item at all.
WITNESS_ALERT_ROWS = 57
WITNESS_STRAY_FIRINGS = 46
WITNESS_SELF_TEST_FIRINGS = 3
WITNESS_SERVICE_DOWN_FIRINGS = 2


def test_the_committed_alert_witness_is_the_rows_the_item_counts():
    """Clause 6: the alert-frequency figures this item quotes now have committed bytes
    behind them, and this node recomputes every one of them from those bytes.

    Before this, each number was a sentence about a runtime file —
    `~/.local/state/lloyd-automod/promotions.jsonl` — that grows ~2 MB a day and whose
    rows a reader cannot hold, so the claim "the noisiest signature fires constantly
    and files nothing" could not be checked by anyone but a process on this box. The
    witness is the ledger's alert rows copied verbatim and unfiltered within that one
    event, which is the population every quoted figure is a count over.

    The row set and the counts come from ONE read of ONE commit, so they cannot
    describe two ledgers. And the counts are the interesting half: 46 of the 57 rows
    are the stray-data signature, and zero items were ever filed for it — which is
    why suppression here acts only on repeat rollback-trigger and needs-human
    signatures, and why the live board could not have demonstrated this fix.
    """
    import collections
    import json
    import subprocess

    from app import paths

    shown = subprocess.run(
        ["git", "-C", str(paths.VAULT_ROOT), "show",
         f"{ALERT_WITNESS_COMMIT}:{ALERT_WITNESS_PATH}"],
        capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`git show {ALERT_WITNESS_COMMIT}:{ALERT_WITNESS_PATH}` failed: "
        f"{shown.stderr.strip()}")
    # The figures come from the PINNED COMMIT, never from the working tree: a file
    # under `backlog/data/` is the retention sweep's to prune, exactly as the
    # promotions mirror this extract replaces was, and a node that read the tree would
    # go red on the day a housekeeping round tidies it. If the copy IS on disk it must
    # agree with the commit, so a dirty or edited working copy cannot drift unnoticed;
    # if it has been pruned, history is still the witness and the node stays green.
    on_disk = Path(paths.VAULT_ROOT) / ALERT_WITNESS_PATH
    if on_disk.exists():
        checked = subprocess.run(
            ["git", "-C", str(paths.VAULT_ROOT), "status", "--porcelain", "--",
             ALERT_WITNESS_PATH],
            capture_output=True, text=True)
        assert checked.stdout.strip() == "", (
            f"the witness on disk differs from the committed bytes: {checked.stdout!r}")
        assert on_disk.read_bytes().decode() == shown.stdout, (
            "the working copy and the commit disagree")

    lines = [l for l in shown.stdout.splitlines() if l.strip()]
    assert len(lines) == WITNESS_ALERT_ROWS, (
        f"{len(lines)} witness rows, not the {WITNESS_ALERT_ROWS} `wc -l` reports")
    rows = [json.loads(l) for l in lines]
    assert all(r.get("event") == "alert" for r in rows), (
        "the witness holds a non-alert row, so it is not the population the "
        f"figures were counted over: {sorted({r.get('event') for r in rows})}")

    titles = collections.Counter(r.get("title") for r in rows)
    assert titles[DUPLICATE_TITLE] == WITNESS_SELF_TEST_FIRINGS, titles
    assert titles[SECOND_TITLE] == WITNESS_SERVICE_DOWN_FIRINGS, titles
    assert titles["Runtime data is being written into the code tree"] \
        == WITNESS_STRAY_FIRINGS, titles
    assert sum(titles.values()) == WITNESS_ALERT_ROWS, (
        f"{sum(titles.values())} titled rows out of {WITNESS_ALERT_ROWS}: a row "
        "without a title would make the counts above a partial sum")


# #2221 clauses 3 and 4 — the second firing family, and the age of a quoted state.
#
# Clause 3 is the same shape as clause 1 one level up: the alert exists and its body even
# carries a retry condition ("unreachable for N consecutive ticks"), but the DAILY NOTE it
# writes was not coalesced, so 7 such blocks across the dated notes can never be retracted
# by `resolve`, which seals only a body ending in the open marker. Testing the body's own
# streak text is therefore not enough — the test has to look at the note.
SUP_TITLE = "supervisord was unreachable"


def _statvfs(used_inodes: int, *, inodes: int = 1_048_576,
             used_blocks: int = 1_101_005, blocks: int = 33_292_288):
    """A `statvfs` answer with this box's /tmp geometry: 1,048,576 inodes over 126 GiB.

    The inode count is what fills here while the bytes stay nearly empty (4.2 of
    126 GiB used), which is the reading `df -h` hides. Same fake shape as
    `tests/test_guardian_tmpwatch.py::_statvfs`; the readings callers pass are ones
    `df -i /tmp` has actually reported on this machine.
    """
    def fake(_path):
        return types.SimpleNamespace(f_files=inodes, f_ffree=inodes - used_inodes,
                                     f_blocks=blocks, f_bfree=blocks - used_blocks,
                                     f_frsize=4096)
    return fake


def _note_watching(tmp_path, monkeypatch, *, states, liveness):
    """A Guardian driven tick by tick with its daily note under `tmp_path`.

    `states` is the `collect()` answer per tick ("unreachable" or "ok") and `liveness`
    answers `evaluate_liveness` per tick, so one harness covers both families. `alert`
    forwards to the REAL notifier because the artefact under test is the note; the
    `subprocess.run` stub stands in for the `systemctl --user restart` the unreachable
    branch performs, and `vault_root` moves off the live vault — a test that journalled a
    fabricated outage into `~/obsidian/memory/` would be creating the exact kind of
    uncleared alarm this item exists to clear.
    """
    import types

    import guardian as G
    import policy as GP
    import rollback as RB

    (tmp_path / "memory").mkdir(parents=True, exist_ok=True)
    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(g.state, "current", lambda: None)
    monkeypatch.setattr(g.state, "lkg", lambda: {"commit": "0" * 40})
    monkeypatch.setattr(g.state, "rollback_target", lambda: ("0" * 40, "test"))
    monkeypatch.setattr(g.state, "is_broken", lambda: False)
    monkeypatch.setattr(g.state, "pause_remaining", lambda cap: 0.0)
    monkeypatch.setattr(RB, "head_commit", lambda repo: "0" * 40)
    monkeypatch.setattr(g, "heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(g, "do_rollback", lambda *a: True)
    monkeypatch.setattr(g.notifier, "vault_root", tmp_path)

    # The /tmp the tick measures is the one this test hands it, not the host's.
    # `check_tmp` (guardian.py:1316-1332) calls `notifier.alert(..., coalesce=True)` on
    # every reading over `tmpwatch.WARN_FRACTION` (0.80), and a coalesced section is a
    # SECOND `DAILY_STILL_OPEN` in the note. That is what put the three #2290 nodes red
    # on 2026-10-06 while the box sat at 81% (`df -i /tmp`: 848,936 of 1,048,576) — the
    # nodes read the note, not the reading, so the host's weather decided this file's
    # colour. Every other host read inside a tick is already the test's (`collect`,
    # `evaluate_liveness`, the subprocess runner); this is that same stub set covering
    # the one probe that was missed. `check_tmp` itself still runs, for real, on the
    # reading below.
    monkeypatch.setattr(g.tmp, "statvfs", _statvfs(10_000))
    # The same reason, the second probe, added by #3882: the vault half of the tick reads
    # the vault's off-vault backup repository (`vaultwatch.snapshot_age_state`) and, since
    # that item, RETRACTS its title on a fresh reading and raises on a stale one. A fixture
    # that never planted a repository leaves that reading stale, and a stale reading is a
    # COALESCED section — a second `DAILY_STILL_OPEN` in the note, and a `cleared:` line
    # whenever the host's own stream happens to go fresh again. The whole-note counts below
    # are the supervisor family's, so the tick is handed a healthy stream, which is what
    # this box is: the nodes see the note one family wrote, and the snapshot leg still
    # runs, for real, on the reading below.
    monkeypatch.setattr(G.vaultwatch, "snapshot_age_state", lambda *_a, **_k: {
        "repo": "/fixture/vault.git", "sha": "0" * 40, "committed_at": 1, "age": 60.0,
        "max_age": 10_800.0, "fresh": True, "owned": True, "beat_age": 60.0,
        "text": "/fixture/vault.git commit 00000000 is 1 m old"})
    # The `systemctl --user restart` the unreachable branch performs, and every other
    # subprocess the tick makes — the stray check reads `.stdout`, so the stand-in carries
    # the fields those readers touch, or an unrelated check logs a failure per tick.
    monkeypatch.setattr(G.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=b"",
                                                              stderr=b""))
    # The repeat window is about how often a HUMAN is fanned out to; the note's shape is
    # the notifier's own behaviour, and one tick's interval must not decide it.
    monkeypatch.setattr(GP, "ALERT_REPEAT_SECONDS", 0.0)

    reads = {"n": 0}
    seen: list[tuple[tuple, dict]] = []

    # The counter advances on `collect`, which every tick calls exactly once, and NOT on
    # `evaluate_liveness`: an unreachable-supervisor tick returns before the liveness read
    # is ever reached, so a read-counted counter would sit at zero through the whole
    # outage and answer "ok" on the tick that must still be unreachable.
    def _collect():
        state = states[min(reads["n"], len(states) - 1)]
        reads["n"] += 1
        return {"now": 1_700_000_000.0 + 5.0 * reads["n"], "supervisord": state,
                "procs": {}, "probes": {}}

    def _liveness(snap):
        return liveness(max(reads["n"] - 1, 0))

    def _alert(*a, **k):
        seen.append((a, k))
        g.notifier.alert(*a, **k)

    monkeypatch.setattr(g, "collect", _collect)
    monkeypatch.setattr(g, "evaluate_liveness", _liveness)
    monkeypatch.setattr(g, "alert", _alert)
    return g, seen


def _memory_note(tmp_path):
    notes = sorted((tmp_path / "memory").glob("*.md"))
    assert len(notes) == 1, f"expected one daily note, got {[str(n) for n in notes]}"
    return notes[0].read_text(encoding="utf-8")


def test_the_supervisord_unreachable_section_is_coalesced_and_sealed_on_answer(
        tmp_path, monkeypatch):
    """#2221 clause 3: the supervisor answering again retracts the section it wrote.

    Three unreachable ticks is `policy.SUPERVISORD_DOWN_STREAK`, the threshold the alert
    needs before it fires at all; the fourth tick is the one where `supervisorctl` answers.
    The retraction must be one `cleared:` line and the marker must be gone — the reason
    `coalesce=True` is on the alert call rather than a `resolve` added to the recovery
    branch alone is that the second has nothing to seal without the first.
    """
    import notify as N

    g, seen = _note_watching(
        tmp_path, monkeypatch,
        states=["unreachable"] * 3 + ["ok"],
        liveness=lambda n: (False, "everything RUNNING"))

    g.tick()
    g.tick()
    g.tick()

    fired = [k for a, k in seen if a[1] == SUP_TITLE]
    assert fired, f"three unreachable ticks must alert, saw {[a[1] for a, _ in seen]}"
    assert fired[0].get("coalesce") is True, (
        f"clause 3: without coalescing the section carries no open marker, so no recovery "
        f"can ever seal it: {fired[0]}")
    text = _memory_note(tmp_path)
    assert text.count(f"## Self-mod guardian: {SUP_TITLE}") == 1, text
    assert text.count(N.DAILY_STILL_OPEN) == 1, text

    g.tick()                                        # the supervisor answers

    text = _memory_note(tmp_path)
    assert N.DAILY_STILL_OPEN not in text, text
    cleared = [ln for ln in text.splitlines() if ln.startswith(N.DAILY_CLEARED_PREFIX)]
    assert len(cleared) == 1, f"expected one retraction line, got {cleared}"

    # Clause 3's second half, which the counts above cannot see. `sup_down_streak` is
    # the per-tick counter the ALERT is gated on, and it is 0 on the tick that seals —
    # so a retraction composed from it would tell the reader the supervisor had been
    # unreachable for ZERO ticks, in a line that exists to say it was unreachable for
    # long enough to alert. That is clause 4's defect (a state read as something it is
    # not) aimed at the retraction instead of the alert, and the source avoids it by
    # naming the event: the line below pins that it says so.
    assert g.sup_down_streak == 0, (
        "the streak counter is not zero on the sealing tick, so this node no longer "
        "shows what a streak-built retraction would have claimed"
    )
    assert re.search(r"\b0 tick", cleared[0]) is None, (
        f"a retraction built from the per-tick streak counter: {cleared[0]}"
    )
    assert "supervisord" in cleared[0].lower() and "answered" in cleared[0].lower(), (
        f"the retraction has to name what recovered: {cleared[0]}"
    )


def test_a_persisted_supervisor_state_in_the_body_is_given_its_age(tmp_path, monkeypatch):
    """#2221 clause 4: a quoted FATAL must say how long it has been read as down.

    `detect.process_down` reports `FATAL: <spawnerr>` because that is what supervisord
    says, and it is true — but supervisord keeps a FATAL record across its own restart, so
    the word is a persisted state and not a live probe. That is the mechanism behind
    `memory/2026-09-29.md`'s block: the note tells a human the interpreter path is missing,
    and `supervisorctl status` has answered RUNNING for days while
    `/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python` exists. The fix cannot be to trust
    the state less in the alert — the state is the evidence — so the body states its age in
    the only unit this loop owns: consecutive failing liveness reads, at the configured
    interval.

    The streak is asserted to be MORE than one because a body that merely says "1 tick"
    proves the counter exists but not that it accumulates across a continuing incident,
    which is the case that goes stale.
    """
    down = (True, "lloyd-mc:lloyd-backend: FATAL: can't find command "
                  "'/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python'")
    g, seen = _note_watching(tmp_path, monkeypatch,
                             states=["ok"], liveness=lambda n: down)

    bodies = []
    for _ in range(3):                              # one continuing incident, three reads
        g.tick()
        bodies = [a[2] for a, _k in seen if a[1] == "Service down, but no promotion to revert"]
        monkeypatch.setattr(g, "_alert_seen", {})   # fan out again as the window would

    assert bodies, "three down ticks with nothing under observation must alert"
    body = bodies[-1]
    assert "FATAL" in body, body
    assert "consecutive liveness tick" in body, (
        f"clause 4: a persisted state quoted with no age reads as a present condition:\n{body}")
    assert "3 consecutive liveness tick" in body, (
        f"the age must accumulate over one incident, not reset each tick:\n{body}")
    assert "1 consecutive" not in body, bodies


# ── #2256: the voice channel had no watchdog at all ───────────────────────
#
# `WATCHED` was the two `lloyd-mc:` group members, so `collect()` never read
# `agent-tts`, `evaluate_liveness` never judged it, and a `stopProcess` at
# 2026-10-05 15:08:12 left the box mute: `supervisord.log:2164` has no `spawned:`
# after `WARN stopped: agent-tts (terminated by SIGTERM)` — unlike the stop→spawn
# pair at :2089-2092 on 10-04 — because supervisord's own `autorestart=true`
# covers a process that DIES, and a stop is not a death. `heartbeat.json` read
# `"tick": 1102, "last_alert": ""` after 45 minutes of three unspoken alerts.
#
# The tests below are about the DECISION: is this program's state read, and does
# the state alone make the call. That they are pure is the point — a `RUNNING`
# process that answers no request is why `#1816` established the state-before-probe
# ordering, and the synthesiser is its exact inverse: an endpoint that is down
# while supervisord has nothing to complain about.

import policy  # noqa: E402  (GUARDIAN_DIR is on sys.path above)

TTS = policy.TTS_PROGRAM


def _tts_proc(state: str, started: float, now: float,
              name: str = TTS, group: str = TTS) -> dict:
    """One program's row, shaped like `getAllProcessInfo` output the way every other
    node in this file shapes it.

    `started` is the only age the predicate reads: `is_starting` anchors on `start`
    alone (detect.py:23-29), so a node that means "booted 60 s ago" sets it — and a
    STOPPED row gets no age reading at all, because state is decided first.
    `stop_ts`/`stop_time` are carried because real rows carry them; nothing in
    detect.py or guardian.py reads them and no assertion here depends on them, which
    is why they are not parameters.

    `name`/`group` are parameters because the backend and the synthesiser are
    different programs and a row that says `agent-tts` for all three is a fixture
    that lies about which row a predicate looked at."""
    return {"name": name, "group": group, "statename": state,
            "pid": 8100 if state == "RUNNING" else 0,
            "spawnerr": "spawn error: Executable not found" if state == "FATAL" else "",
            "exitstatus": 0 if state in ("RUNNING", "STOPPED") else 1,
            "notempty": True, "now": now, "utcnow": now,
            "start": started, "stop_ts": now - 60.0,
            "stop_time": now - 60.0}


def _watchdog(tmp_path, monkeypatch, *, programs=None, tts_state="RUNNING",
              tts_probe=None, halted=False, tts_started_ago=6000.0):
    """A Guardian whose only real behaviour is `evaluate_liveness`, reading a
    snapshot shaped like `collect()`'s: the two `lloyd-mc:` members healthy, and
    `agent-tts` in the state under test."""
    import types

    import guardian as G

    args = types.SimpleNamespace(
        repo=str(tmp_path), state=str(tmp_path / "state"),
        guardian_state=str(tmp_path / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:1/health", mcp_url="http://127.0.0.1:2/health",
        programs=(",".join(programs) if programs else ",".join(policy.WATCHED)),
        interval=5.0,
    )
    g = G.Guardian(args)
    monkeypatch.setattr(g.state, "is_halted", lambda: halted)
    procs = {
        "lloyd-mc:lloyd-backend": _tts_proc("RUNNING", NOW - 6000.0, NOW,
                                            name="lloyd-backend", group="lloyd-mc"),
        "lloyd-mc:lloyd-mcp": _tts_proc("RUNNING", NOW - 6000.0, NOW,
                                        name="lloyd-mcp", group="lloyd-mc"),
         TTS: _tts_proc(tts_state, NOW - tts_started_ago, NOW),
    }
    # Keyed by PROGRAM, because that is the key `collect()` writes
    # (`guardian.py:404: snap["probes"][program] = ...`) and the key
    # `evaluate_liveness` reads (:601). A URL-keyed snapshot looks shaped like the
    # real thing and silently delivers no probe to any program.
    ok_probe = {"ok": True, "kind": "ok", "status": 200, "body": "ok"}
    probes = {
        "lloyd-mc:lloyd-backend": dict(ok_probe),
        "lloyd-mc:lloyd-mcp": dict(ok_probe),
    }
    if tts_probe is not None:
        probes[TTS] = tts_probe
    monkeypatch.setattr(G.time, "time", lambda: NOW)
    return g, {"now": NOW, "supervisord": "ok", "procs": procs, "probes": probes}


def _healthy_probe():
    """A /health that answers `{"status": "healthy"}` — the synthesiser's own
    vocabulary, which the two `lloyd-mc:` endpoints have never used."""
    return {"ok": True, "kind": "ok", "status": 200,
            "body": '{"status": "healthy", "backend": {"ready": true}}'}


def test_the_synthesiser_is_in_the_set_read_on_every_tick():
    """Clause 1. Nothing in the guardian can notice what it never reads, and
    until #2256 the program that carries every spoken alert was never read."""
    assert TTS in policy.WATCHED, \
        f"{policy.WATCHED} does not include the voice channel"
    # The watched set is also the daemon's own `--programs` default, which is how
    # it reaches the live box: `lloyd-guardian.service` runs the unit with no
    # program list, so a name absent from this tuple is a name no tick reads.
    import guardian as G
    assert TTS in G.build_parser().parse_args([]).programs.split(",")


@pytest.mark.parametrize("state", ["STOPPED", "EXITED", "FATAL"])
def test_a_dead_synthesiser_is_down_on_the_first_tick_that_reads_it(state, tmp_path,
                                                                   monkeypatch):
    """Clause 2. One tick, no corroboration asked for: the predicate reads
    supervisord's state first, which is `detect.is_down`'s ordering rule from
    `#1816`, and the reason string names the program so the alert says which
    channel died rather than that something is down.

    The healthy /health sitting in the same snapshot is not weighed and rejected:
    state is returned BEFORE any probe is consulted, so for these three rows the
    probe is never read at all. That is the rule — a stale socket answering :8090
    while the supervisor holds a STOPPED row must not read as health."""
    g, snap = _watchdog(tmp_path, monkeypatch, tts_state=state,
                        tts_probe=_healthy_probe())
    down, reason = g.evaluate_liveness(snap)
    assert down is True, f"{state} with a healthy probe was not judged down: {reason}"
    assert reason.startswith(f"{TTS}: "), reason
    assert state in reason, \
        f"the reason does not carry the state a reader would check: {reason}"


def test_the_supervisor_state_decides_even_when_the_endpoint_answers(tmp_path,
                                                                    monkeypatch):
    """The ordering half of clause 2, run in both directions.

    A `FATAL` synthesiser is down even with a /health that answers 200 `healthy` —
    a stale socket, or a child that outlived its own supervisor entry, is exactly
    what `#1816` refused to let a probe overrule."""
    g, snap = _watchdog(tmp_path, monkeypatch, tts_state="FATAL",
                        tts_probe=_healthy_probe())
    assert g.evaluate_liveness(snap)[0] is True


def test_the_stop_is_not_excused_by_a_halt_that_was_never_about_it(tmp_path,
                                                                  monkeypatch):
    """The exemption flap protection needs (#563) is scoped to the programs the
    guardian itself stops, which is `RESTART_ORDER` and not this one.

    `is_halted()` is one box-wide flag: an unrelated backend quarantine would
    otherwise excuse a mute box for as long as it lasted, which is the same class
    of blindness #2256 is about."""
    assert TTS not in policy.RESTART_ORDER, \
        "the scoping below is only meaningful while the guardian can't stop this"
    g, snap = _watchdog(tmp_path, monkeypatch, tts_state="STOPPED", halted=True)
    down, reason = g.evaluate_liveness(snap)
    assert down is True, (
        f"a halt that was never about the voice channel excused it: {reason}")


def test_the_control_the_pin_needs_is_that_a_narrower_watch_sees_nothing(tmp_path,
                                                                       monkeypatch):
    """Positive control: the identical snapshot judged against the pre-#2256
    program set — the two `lloyd-mc:` members only — reports a healthy machine.

    Without this the two nodes above could be satisfied by the backend/mcp rows
    alone and would say nothing about the voice channel."""
    g, snap = _watchdog(tmp_path, monkeypatch,
                        programs=["lloyd-mc:lloyd-backend", "lloyd-mc:lloyd-mcp"],
                        tts_state="FATAL", tts_probe={"ok": False, "kind": "refused",
                                                      "status": None, "body": None})
    down, reason = g.evaluate_liveness(snap)
    assert down is False, f"the narrow set still noticed it, so the pin is vacuous: {reason}"


def test_a_synthesiser_that_is_compiling_is_not_yet_down(tmp_path, monkeypatch):
    """The grace the new row has to carry: the synthesiser does not answer `/health`
    for minutes after the process is RUNNING (~2.5 min for agent-tts-omni, about four
    for the vendored agent-tts this was written against, retired 2026-11-10).

    With `DEFAULT_BOOT_GRACE` (30s) and `PROBE_FAIL_STREAK` (3 x 5s) a cold boot
    would be judged down and restarted roughly four minutes before it can serve,
    which is how a watchdog becomes an outage."""
    assert policy.BOOT_GRACE[TTS] > 240.0, policy.BOOT_GRACE
    refused = {"ok": False, "kind": "refused", "status": None, "body": None}

    # Inside the grace: RUNNING for 60 s (`start` is what the predicate reads for a
    # running process), refusing connections.
    g, snap = _watchdog(tmp_path, monkeypatch, tts_state="RUNNING", tts_probe=refused,
                        tts_started_ago=60.0)
    g.probe_fail[TTS] = 2          # two failed ticks, inside PROBE_FAIL_STREAK
    assert g.evaluate_liveness(snap) == (False, "all watched processes healthy"), (
        "a synthesiser still compiling was judged down, which is the restart-storm "
        "failure mode the grace exists to prevent")

    # Past the grace: the same refusals on a process `start`ed 6000 s ago — well
    # beyond BOOT_GRACE[TTS] — is a dead channel, not a compiling one.
    g2, snap2 = _watchdog(tmp_path, monkeypatch, tts_state="RUNNING", tts_probe=refused,
                          tts_started_ago=policy.BOOT_GRACE[TTS] + 400.0)
    g2.probe_fail[TTS] = policy.PROBE_FAIL_STREAK
    down, reason = g2.evaluate_liveness(snap2)
    assert down is True and reason.startswith(f"{TTS}: "), (
        "after the grace and the refuse streak the voice channel has to be judged "
        "down: " + reason)


def test_healthy_synthesiser_with_a_healthy_endpoint_is_not_down(tmp_path, monkeypatch):
    """The floor under every node above: a serving TTS must not be judged down, or
    the guardian would restart the voice channel every tick and call the room's
    patience a flap."""
    g, snap = _watchdog(tmp_path, monkeypatch, tts_state="RUNNING",
                        tts_probe=_healthy_probe())
    assert g.evaluate_liveness(snap) == (False, "all watched processes healthy"), \
        "a healthy voice channel with a healthy endpoint must report healthy"


def test_the_recovery_route_is_not_the_rollback_route(tmp_path, monkeypatch):
    """The asymmetry the fix rests on, pinned: a voice outage is never evidence
    about the promoted tree.

    `RECOVERABLE_INFRA` names the programs the guardian restarts itself; a name in
    `WATCHED` that is not in it follows the rollback path, where stopping the
    writers and rewriting main is the only tool that route has."""
    assert TTS in policy.RECOVERABLE_INFRA
    assert TTS not in policy.RESTART_ORDER, \
        "a rollback stops and starts this tuple, and a dead voice channel must " \
        "not be a reason to revert a landing"


def test_the_supervisord_note_is_written_only_by_the_supervisor_it_was_handed(tmp_path,
                                                                             monkeypatch):
    """#2290: the third clause node counts the note, so the note must be one incident's.

    `test_the_supervisord_unreachable_section_is_coalesced_and_sealed_on_answer`
    asserts `text.count(N.DAILY_STILL_OPEN) == 1` after three unreachable ticks. On
    2026-10-06 it read 2: `check_tmp` measured the host's `/tmp` at 848,936 of
    1,048,576 inodes (81%, over `tmpwatch.WARN_FRACTION`) and journalled a second
    coalesced section into the same note. Same two halves as
    `tests/test_guardian_alert_retraction.py::test_the_tmp_reading_a_driven_tick_sees_is_the_one_the_builder_hands_it`:
    the builder's own reading is under the line, and today's reading put over it
    reproduces the red on the same three ticks.
    """
    import notify as N
    import tmpwatch as TW

    (tmp_path / "quiet").mkdir()
    (tmp_path / "full").mkdir()
    states = ["unreachable"] * 3
    alive = lambda n: (False, "everything RUNNING")  # noqa: E731 — a tick never reads it

    quiet, _ = _note_watching(tmp_path / "quiet", monkeypatch, states=states,
                              liveness=alive)
    assert quiet.tmp.statvfs is not TW.os.statvfs, (
        "`_note_watching` handed its guardian the host's own probe: #2290's cause, "
        "and it decides this file's colour by weather")
    assert TW.measure(quiet.tmp.path, quiet.tmp.statvfs).fraction < TW.WARN_FRACTION

    for _ in range(3):
        quiet.tick()
    text = _memory_note(tmp_path / "quiet")
    assert TW.ALERT_TITLE not in text, text
    assert text.count(N.DAILY_STILL_OPEN) == 1, text

    full, _ = _note_watching(tmp_path / "full", monkeypatch, states=states, liveness=alive)
    monkeypatch.setattr(full.tmp, "statvfs", _statvfs(848_936))   # 81%, 2026-10-06
    for _ in range(3):
        full.tick()
    noisy = _memory_note(tmp_path / "full")
    assert TW.ALERT_TITLE in noisy, noisy
    assert noisy.count(N.DAILY_STILL_OPEN) == 2, (
        "over the line the note must hold the supervisor's own marker AND the tmp "
        f"section — that pair is the count clause 2's node was red at: {noisy}")


# ── #3019: the seal a restarted process owes an incident it never raised ─────
# `resolve` has only ever been reached from a tick that watched a cause come back,
# and the causes of these three incidents live in process memory
# (`tmpwatch.TmpWatch.open_level`, `_sup_unreachable_open`, `_down_programs`). A
# restart zeroes all three, so the inherited `ALERT.md` — the artefact an agent reads
# FIRST — can never be sealed by the process that now holds the box. The nodes below
# build that process: a fresh `_note_watching` guardian, whose latches have never
# been set, handed an ALERT.md written by someone else.
_STRAND_BODY = ("Act on this now: stop the writer, then remove the in-tree copy.\n"
                "\n"
                "This needs a human only if the path is still there.")


def _cleared_lines_of(path):
    """The `cleared:` header key lines of an ALERT.md, as written on disk."""
    import notify as N

    return [ln for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.startswith(f"{N.ALERT_CLEARED_PREFIX} ")]


def test_the_restarted_guardian_seals_all_three_latch_backed_titles(tmp_path, monkeypatch):
    """#3019 clause 2: the seal covers the whole stranded set, not just /tmp.

    Three incidents, three different recovery conditions, three different latches —
    and one shared failure: each is retracted only by a tick that remembers raising
    the alarm. The three cases are the ones the acceptance names, each measured the
    way its own guard measures it:

    * `/tmp is running out of inodes`, over a reading below `CLEAR_FRACTION` (the
      `/tmp` this harness measures is the one `_note_watching` hands it, 10,000 of
      1,048,576 inodes — 0.95%, the same shape `df -i /tmp` reports today);
    * `supervisord was unreachable`, over a snapshot whose supervisor ANSWERED;
    * `Service down, but no promotion to revert`, over a liveness read that came
      back not-down.

    Two of the five `notifier.resolve` call sites are deliberately NOT in this set:
    poolwatch's and the stray check's both recompute from the measured condition
    instead of a latch, which is why they need no reconciliation — and the second
    half of this node is the other side of the clause, where the condition does NOT
    hold, and a seal there would be an all-clear nobody observed.
    """
    import guardian as gmod
    import notify as N
    import tmpwatch as TW

    clear_cases = [
        (TW.ALERT_TITLE, ["ok"], (False, "")),
        (gmod.SUPERVISOR_ALERT_TITLE, ["ok"], (False, "")),
        (gmod.SERVICE_DOWN_ALERT_TITLE, ["ok"], (False, "")),
    ]
    for n, (title, states, live) in enumerate(clear_cases):
        box = tmp_path / f"clear-{n}"
        g = _note_watching(box, monkeypatch, states=states,
                           liveness=lambda _tick, _a=live: _a)[0]
        raised = g.notifier.alert("error", title, _STRAND_BODY, coalesce=True)
        assert raised["alert_file"] is True, raised
        assert g.tmp.open_level is None and not g._sup_unreachable_open \
            and not g._down_programs, "this process must hold none of the latches"

        assert g.reconcile_stranded_alert() == "sealed", (
            f"{title}: the cause is measurably gone and the incident is still a live "
            "directive in the file an agent reads first")
        path = box / "gstate" / N.ALERT_FILE_NAME
        cleared = _cleared_lines_of(path)
        assert len(cleared) == 1, f"{title}: expected one closing key, got {cleared!r}"
        assert N.ALERT_CLEARED_BANNER in path.read_text(encoding="utf-8"), title

    still_cases = [
        # (title, supervisor answer, liveness answer) — the cause is still present.
        (gmod.SUPERVISOR_ALERT_TITLE, ["unreachable"], (False, "")),
        (gmod.SERVICE_DOWN_ALERT_TITLE, ["ok"], (True, "lloyd-mc:lloyd-backend FATAL")),
    ]
    for n, (title, states, live) in enumerate(still_cases):
        box = tmp_path / f"still-{n}"
        g = _note_watching(box, monkeypatch, states=states,
                           liveness=lambda _tick, _a=live: _a)[0]
        assert g.notifier.alert("error", title, _STRAND_BODY,
                               coalesce=True)["alert_file"] is True
        before = (box / "gstate" / N.ALERT_FILE_NAME).read_bytes()

        assert g.reconcile_stranded_alert() == "still-open", title
        assert (box / "gstate" / N.ALERT_FILE_NAME).read_bytes() == before, (
            f"{title}: reconciled against a condition that does not hold, and still "
            "wrote the seal")


def test_the_reconciliation_writes_nothing_when_nothing_is_open(tmp_path, monkeypatch):
    """#3019 clause 4: a startup with nothing to close leaves every byte where it was.

    Two shapes, both seen by a process that never alerted:

    * no ALERT.md at all. The hourly all-clear already has this contract on the
      `resolve` side (`test_resolve_creates_no_alert_file_when_none_exists`), and the
      reconciliation inherits it: conjuring a file to retract would manufacture an
      incident in the surface agents read first.
    * a second startup after an incident was already sealed. This is the state of
      every future guardian restart once the seal exists — a restart per deploy, per
      reboot, per watchdog kill — so if it were not silent the box would re-seal the
      same closed incident for ever, and each re-seal would stamp a new `cleared:`
      time onto an incident that ended weeks ago.

    Byte-identical, not "equivalent": the sealed file carries the closing stamp that
    a later reader ages, and a second write would move it.
    """
    import notify as N
    import tmpwatch as TW

    box = tmp_path / "quiet"
    path = box / "gstate" / N.ALERT_FILE_NAME
    first = _note_watching(box, monkeypatch, states=["ok"],
                           liveness=lambda _t: (False, ""))[0]
    assert not path.exists()

    assert first.reconcile_stranded_alert() == "nothing-to-reconcile"
    assert not path.exists(), "a reconciliation with nothing to seal created an ALERT.md"

    # One real incident, sealed by the process that inherited it.
    assert first.notifier.alert("error", TW.ALERT_TITLE, _STRAND_BODY,
                                coalesce=True)["alert_file"] is True
    assert first.reconcile_stranded_alert() == "sealed"
    alert_bytes = path.read_bytes()
    note_path = next((box / "memory").glob("*.md"))
    note_bytes = note_path.read_bytes()
    assert len(_cleared_lines_of(path)) == 1

    # The NEXT restart, over the same state dir: nothing open, so nothing written.
    again = _note_watching(box, monkeypatch, states=["ok"],
                           liveness=lambda _t: (False, ""))[0]
    assert again.reconcile_stranded_alert() == "nothing-to-reconcile"
    assert path.read_bytes() == alert_bytes, (
        "a second startup re-wrote a sealed incident, moving its `cleared:` stamp")
    assert note_path.read_bytes() == note_bytes, (
        "and re-sealed the daily note that the first one already closed")


def test_a_sealed_alert_never_reports_an_out_of_window_note_as_cleared(tmp_path,
                                                                       monkeypatch):
    """#3019 clause 5: ALERT.md closes; an unreachable note is recorded, not swallowed.

    `resolve` reaches back `DAILY_SCAN_DAYS = 3` days over daily notes and no further
    (`_scan_days`), so the incident this item was filed from is exactly the hard case:
    `~/obsidian/memory/2026-10-15.md` holds two open `/tmp is running out of inodes`
    sections, four days outside a 2026-10-19 window. `resolve` therefore seals
    ALERT.md and returns False — the bool folds in the note it cannot touch, which is
    why the verdict on the seal is the file's bytes and the verdict on the incident is
    the token, and why neither may be inferred from the other here.

    Three things have to hold at once, and each is falsifiable by a different wrong
    implementation: the state-dir file is still sealed (a `cleared:` key and the
    CLEARED banner); the out-of-window note is byte-identical and gains no `cleared:`
    line — claiming a recovery nobody observed is the #1590 defect this repo already
    refused; and the run says so in its own verdict rather than reporting `sealed`.
    The sweep is not a way around this: `guardian_note_sweep.py` grew a `/tmp` refuter
    under #3277, but it is a hand-run pass that writes `dated:` from a fresh
    `tmpwatch.measure` reading and never a `cleared:` — the seal's own obligation, which
    this node owns, is to leave an unreachable note byte-identical rather than relabel it
    with a recovery nobody watched.
    """
    import guardian as gmod
    import notify as N
    import tmpwatch as TW
    from datetime import date, timedelta

    box = tmp_path / "window"
    g = _note_watching(box, monkeypatch, states=["ok"],
                       liveness=lambda _t: (False, ""))[0]
    assert g.notifier.alert("error", TW.ALERT_TITLE, _STRAND_BODY,
                            coalesce=True)["alert_file"] is True

    stale_day = date.today() - timedelta(days=N.DAILY_SCAN_DAYS + 2)
    stale = box / "memory" / f"{stale_day.isoformat()}.md"
    stale.write_text(f"# {stale_day.isoformat()}\n\n"
                     f"## Self-mod guardian: {TW.ALERT_TITLE}\n\n"
                     f"{_STRAND_BODY}\n\n{N.DAILY_STILL_OPEN}\n", encoding="utf-8")
    stale_bytes = stale.read_bytes()
    logged: list[str] = []
    monkeypatch.setattr(gmod, "log", logged.append)

    verdict = g.reconcile_stranded_alert()

    path = box / "gstate" / N.ALERT_FILE_NAME
    assert len(_cleared_lines_of(path)) == 1, "the state-dir alert was left unsealed"
    assert N.ALERT_CLEARED_BANNER in path.read_text(encoding="utf-8")
    assert stale.read_bytes() == stale_bytes, (
        f"the note outside the {N.DAILY_SCAN_DAYS}-day window was rewritten")
    assert N.DAILY_CLEARED_PREFIX not in stale.read_text(encoding="utf-8"), (
        "a `cleared:` line landed in a note the retraction cannot reach: that is a "
        "recovery claimed for a condition nobody watched")
    assert verdict != "sealed", (
        f"the run reported the incident fully cleared over an open note: {verdict}")
    assert verdict == "sealed-note-out-of-reach", verdict
    assert any("DAILY_SCAN_DAYS" in line and TW.ALERT_TITLE in line for line in logged), (
        "the leftover note was swallowed: no log line names it or the window that "
        f"cannot reach it: {logged!r}")


# ── #3109: the data root's half of the same hazard ─────────────────────────
#
# `datawatch.data_root_shadows` and its own exclusions are pinned in
# `tests/test_guardian_data_root_shadow.py`. What these nodes pin is the seam: that a
# finding from that check reaches `RUNTIME_DATA_ALERT_TITLE`, that the raise carries
# `needs_human=True` all the way to the board channel, that the body names the root it
# measured and the store to trust, and that a scan which could not run buys neither an
# alert nor a retraction. The predicate itself is not re-tested here; the stand-in below
# returns what the check would return, because the live data root cannot be made to hold
# a 0-byte store by a test that must not write there.


def _shadow_finding(root, trusted_size=4096):
    """One `data_root_shadows` finding: `root/kg.sqlite` at 0 bytes over a populated store.

    Shaped by hand from the keys `datawatch._shadow` builds, which its own tests pin.
    """
    return {
        "shadow": str(root / "kg.sqlite"), "name": "kg.sqlite", "depth": 1,
        "trusted": str(root / "_pipeline" / "vault-derived" / "kg.sqlite"),
        "trusted_depth": 3, "trusted_size": trusted_size,
        "declared": True,
        "declared_relative": "_pipeline/vault-derived/kg.sqlite",
    }


def _shadow_incident(tmp_path, monkeypatch, strays=()):
    """The #1536 stray harness with the data-root leg wired, over a root THIS test names.

    Three wraps, each wrapped rather than replaced for the reason the #2056 nodes give: a
    stub could only see that a call happened, not what it asserted.

      * `datawatch.data_root_shadows` — returns `findings` and can be made to raise. The
        live check's own arithmetic is pinned in
        `tests/test_guardian_data_root_shadow.py`; here the question is what a finding
        does to the alert path.
      * `datawatch.DATA_ROOT` — a named path, because clause 5 says the body names the
        root it measured and a test cannot assert a path it did not choose.
      * `Notifier.alert` — records the kwargs and the fan-out result AND calls the real
        method, so the daily note, the ledger and the board channel are all still the real
        thing.
      * `datawatch.quarantine_inert` — a recording stand-in, installed only after
        `_stray_incident_with` has installed its own silent one (see below), because a
        data-root finding must never reach the code-tree move and a shadow finding must
        not change what that move is asked to do.

    Returns the guardian, the note, `tick`, the `resolve` recorder, the recorded alerts,
    the shadow scan and the number of move calls.
    """
    import guardian as gmod

    root = tmp_path / "lloyd-data"
    root.mkdir()
    scan = _StrayDetector([])
    scan.findings = []

    def _scan(data_root, repo=None, now=None):
        scan.calls += 1
        scan.repo = data_root
        if scan.fails:
            raise RuntimeError("simulated shadow-scan failure")
        return list(scan.findings)

    def _set(new_findings):
        scan.findings = list(new_findings)

    scan.set = _set
    moved_calls = []
    monkeypatch.setattr(gmod.datawatch, "data_root_shadows", _scan)
    monkeypatch.setattr(gmod.datawatch, "DATA_ROOT", str(root))

    g, note, tick, clears, detector = _stray_incident_with(
        tmp_path, monkeypatch, _StrayDetector(strays))
    # AFTER the harness, which patched the same attribute with a silent
    # `lambda *a, **k: []` of its own — a real move would `lstat`, and could unlink, a
    # name in the production checkout that `policy.REPO` still is here. Installing the
    # recorder first would have it overwritten, and every `moved_calls == []` below
    # would then be unfailable no matter what the guardian did: a counter nothing can
    # increment proves nothing. `test_the_move_recorder_sees_a_code_tree_move` is the
    # control that shows this one is on the live path.
    monkeypatch.setattr(gmod.datawatch, "quarantine_inert",
                        lambda *a, **k: moved_calls.append(a) or [])
    alerts = []
    real_alert = g.notifier.alert

    def _alert(level, title, body, **kw):
        res = real_alert(level, title, body, **kw)
        alerts.append({"level": level, "title": title, "body": body,
                       "kwargs": kw, "result": res})
        return res

    g.notifier.alert = _alert
    return g, note, tick, clears, alerts, scan, root, moved_calls


def test_the_move_recorder_sees_a_code_tree_move(tmp_path, monkeypatch):
    """Positive control: the counter the zero-assertions depend on can be incremented.

    With a code-tree stray present and the loop armed, `_runtime_data_incident` calls
    `quarantine_inert(policy.REPO, strays, policy.DATA_ROOT, now)` before anything else
    (`agent-services/guardian/guardian.py:1807`) — so the recorder must see exactly one
    call, scoped to the tree, or the `moved_calls == []` assertions in this file would
    pass on a broken harness.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch, strays=("usage.db",))
    tick()

    assert len(moved_calls) == 1, (
        f"the recorder saw {len(moved_calls)} move calls on a tick that had a tree stray, "
        "so every zero-count assertion in this file would pass unfalsifiably")
    assert moved_calls[0][0] == gmod.policy.REPO, (
        f"the move was not scoped to the code tree: {moved_calls[0][0]}")


def test_a_data_root_shadow_alerts_under_its_own_title_asking_for_a_human(tmp_path, monkeypatch):
    """#3109 clause 5: the finding surfaces as an alert, needs_human, under the heading
    that describes a shadow (`RUNTIME_DATA_SHADOW_ALERT_TITLE`, since #3124).

    Two channels are checked, not one. The kwargs prove the guardian asked for a human;
    `"backlog" in result` proves the board channel actually opened — #2308 is the story of
    a `needs_human` intention that lived only in a body's prose and produced 46 ledger rows
    with no board item behind any of them.

    And the move counter stays at zero — a falsifiable claim only because
    `test_the_move_recorder_sees_a_code_tree_move` shows the same counter increments when a
    move IS attempted: the code-tree branch relocates an empty stray because an in-tree file
    is git-ignored cruft, while this one sits in the data root, where the same action is a
    deletion a person owns.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    scan.set([_shadow_finding(root)])
    tick()

    assert scan.calls == 1, "the data root was not measured on this check"
    assert scan.repo == str(root), (
        f"it measured {scan.repo}, not the data root the guardian is configured with")
    assert len(alerts) == 1, f"expected one alert, got {len(alerts)}"
    # The heading follows the CONDITION, not the incident (#3124): this check found only a
    # 0-byte stand-in under the data root, so it gets the shadow wording, and the code-tree
    # wording stays reserved for a check that found a file inside `policy.REPO`. `tests/
    # test_guardian_data_root_shadow.py::test_a_shadows_only_check_heads_itself_as_a_shadow_not_a_writer`
    # pins the words themselves; this node owns which condition maps to which constant.
    assert alerts[0]["title"] == gmod.RUNTIME_DATA_SHADOW_ALERT_TITLE, alerts[0]["title"]
    assert alerts[0]["kwargs"].get("needs_human") is True, (
        f"a data-root shadow must ask for a human: {alerts[0]['kwargs']}")
    assert alerts[0]["kwargs"].get("coalesce") is True, (
        "one incident, one daily-note section (#1536)")
    assert "backlog" in alerts[0]["result"], (
        f"needs_human=True did not open the board channel: "
        f"{sorted(alerts[0]['result'])}")
    assert moved_calls == [], (
        "a data-root finding must never reach the code-tree move")


def test_the_shadow_alert_names_both_paths_and_the_root_it_measured(tmp_path, monkeypatch):
    """The body's sentences, checked as written — the finding is only dangerous as a pair.

    A reader who is told only "a 0-byte kg.sqlite exists" has two options, and one of them
    is deleting the 160 MB store. So the empty file and the populated store to trust are
    both named, the trusted one with the bytes it holds, and the root that was measured is
    named so a stale section can be traced to the tree it was measured against (#1536's
    second finding). The timestamp is UTC with its `Z` suffix, the same rule
    `guardian.py`'s `format_stamp` states: a naive local time in a machine-facing record
    is read as UTC by every later reader.
    """
    import re

    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    finding = _shadow_finding(root, trusted_size=160882688)
    scan.set([finding])
    tick()

    assert len(alerts) == 1
    body = alerts[0]["body"]
    assert str(root) in body, f"the root it measured is not named: {body}"
    assert finding["shadow"] in body
    assert finding["trusted"] in body
    assert "(160,882,688 bytes)" in body, (
        "the store to trust must carry the bytes it holds: " + body)
    assert "deletes NOTHING" in body
    assert re.search(r"checked \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body), (
        f"no UTC-with-Z check time in the body: {body}")
    assert "_DB_RELATIVE" in body, (
        "the finding was declared by the layout module, and the body must say so")
    # The #2061 lesson, applied to a body with a list in it: a heading inside the body
    # truncates the section at the first one on the next refresh, so the tail of the
    # instructions would be the part that vanished.
    assert "\n## " not in body and not body.startswith("##"), body

    # Under the shadow heading: this check measured the data root alone, and #3124 is
    # what keeps the code tree's heading off it.
    sections = _sections(note, gmod.RUNTIME_DATA_SHADOW_ALERT_TITLE)
    assert len(sections) == 1, sections
    assert finding["trusted"] in sections[0], (
        "the trusted store is in the alert but not in the daily note")


def test_a_cleared_data_root_retracts_the_open_alert(tmp_path, monkeypatch):
    """The shadow gone is an incident closed on the same surface it was opened on.

    The clearance names BOTH roots: the sentence used to name only the code tree
    (`memory/2026-10-02.md`'s two retractions each asserted an empty tree and neither said
    which), and once a data-root file is in the same title, a clearance that names only one
    of them is an assertion about a root the check may not have walked.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    scan.set([_shadow_finding(root)])
    tick()
    assert len(alerts) == 1
    scan.set([])
    tick()

    assert len(alerts) == 1, f"a cleared root must not raise a second alert: {alerts}"
    assert clears, "the open incident was never retracted"
    # One all-clear walk, one `resolve` per heading this incident could have been opened
    # under (#3124) — the shadow section is the one that gets sealed, and the walk past
    # it is what retracts a section an older guardian opened under the code-tree heading.
    # Scoped to the two headings THIS incident could sit under: #3210's arrivals leg is a
    # third condition of the same hourly check with its own heading, and its own retraction
    # is in `clears` too. Folding that heading into THIS walk is what #3124 forbids — a
    # sentence about stores and shadows must not seal a section about a name appearing.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == \
        list(gmod.RUNTIME_DATA_ALERT_TITLES), clears
    assert all(ok for _, ok in clears), clears
    sections = _sections(note, gmod.RUNTIME_DATA_SHADOW_ALERT_TITLE)
    assert len(sections) == 1, "one incident must not leave two sections"
    assert "cleared:" in sections[0]
    assert str(root) in sections[0], (
        f"the clearance does not name the data root it walked: {sections[0]}")
    assert gmod.policy.REPO in sections[0], (
        "the clearance lost the code tree it also claims about")


def test_the_data_root_all_clear_claims_rows_because_rows_are_what_was_measured(
        tmp_path, monkeypatch):
    """The sealed `cleared:` line states a row property, because rows are the measurement.

    `datawatch.data_root_shadows` has answered "no row for any data table, at ANY byte
    size" since #3481, and #3481 renamed the HEADING to match (`guardian.py:185-193`,
    pinned by `tests/test_guardian_datawatch.py`). The retract leg one branch later was
    never visited, so the one sentence a person acts on after the incident kept asserting
    0 BYTES — and on 2026-10-29 it printed false: `~/obsidian/memory/2026-10-29.md:31`
    reports an 81,920-byte `kg.sqlite` with "0 rows in 4 tables", and `:41` of that same
    section cleared "no 0-byte database shadowing a populated store". #3124's rule is that
    a condition-dependent sentence may only depend on what the check measured.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    scan.set([_shadow_finding(root)])
    tick()
    assert len(alerts) == 1, "the incident did not open, so there is nothing to clear"
    scan.set([])
    tick()

    sections = _sections(note, gmod.RUNTIME_DATA_SHADOW_ALERT_TITLE)
    assert len(sections) == 1, sections
    assert "cleared:" in sections[0], sections[0]
    # The alert body above this line legitimately prints byte sizes — a finding names the
    # file it measured — so the assertion is scoped to the clearance sentence itself.
    cleared = sections[0][sections[0].index("cleared:"):]
    assert "no database with zero data rows shadowing a populated store" in cleared, (
        f"the all-clear does not state the property the scan measured: {cleared}")
    assert "byte" not in cleared, (
        f"the all-clear is back to asserting a byte size, which is the confusion #3481 "
        f"exists to close: {cleared}")
    # The fix is the property, not the detail: the root that was walked is still named,
    # which is what keeps this from reading as the whole-volume all-clear #2056 warned
    # about. `test_a_cleared_data_root_retracts_the_open_alert` pins the same for the
    # section as a whole; this node pins it inside the sentence that changed.
    assert str(root) in cleared, (
        f"the row-claim clearance lost the data root it measured: {cleared}")


def test_a_clean_data_root_raises_no_alert(tmp_path, monkeypatch):
    """An empty result is not an incident: the check runs and says nothing.

    The note is what is asserted, not the `resolve` recorder. `resolve` still runs on a
    clean check — it is idempotent and writes nothing while no section of ours is open —
    and its return value is NOT order-independent in this file: other nodes here open
    alerts under this same title against shared notifier state, so a seal can come back
    True for an incident this node never raised (the coupling
    `test_retraction_writes_only_to_sections_of_ours` notes). This node's own note is
    per-test, so "no section of ours exists" is the claim that survives reordering.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    tick()

    assert alerts == [], f"a clean data root raised: {alerts}"
    assert scan.calls == 1, "the data root was not measured on this check"
    # Every heading the walk carries: a clean check has no condition to name, so it must
    # not open a section under any of them (#3124 added the second heading this check could
    # reach; #3481 renamed it and added the retired wording to the walk, so the count is
    # read from the tuple rather than hard-coded — a third heading appearing must still be
    # asserted unwritten here, and hard-coding `[[], []]` would fail as a plumbing error
    # instead of telling anyone which heading got written).
    written = {t: _sections(note, t) for t in gmod.RUNTIME_DATA_ALERT_TITLES}
    assert not any(written.values()), (
        "a clean data root wrote a section anyway: "
        f"{ {t: len(v) for t, v in written.items() if v} }")


def test_a_failed_shadow_scan_claims_nothing_and_retracts_nothing(tmp_path, monkeypatch):
    """The scan raising must not read as "clean, retract".

    One title now carries two conditions, so the seal on a clean CODE tree would close a
    section that may still be holding a data-root file the check failed to look at — which
    is #2056 verbatim: `memory/2026-10-02.md` holds sections sealed by checks that never
    measured what they claimed. The failure is in the log; the record keeps its
    still-open marker.
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch)
    scan.set([_shadow_finding(root)])
    tick()
    assert len(alerts) == 1

    scan.fails = True
    scan.set([])          # what a caught raise leaves behind: an empty list
    tick()

    assert len(alerts) == 1, f"a failed scan raised anyway: {alerts}"
    # Scoped to the two headings THIS scan measures: #2056's rule is that a FAILED
    # measurement retracts nothing, and the shadow walk is what failed here. #3210's arrivals
    # leg measured the same root on its own terms and found nothing new, so its own
    # all-clear is legitimate and is pinned in tests/test_guardian_datawatch.py.
    assert [t for t, _ in clears if t in gmod.RUNTIME_DATA_ALERT_TITLES] == [], (
        f"a check that could not measure the data root retracted it: {clears}")
    # The section this incident opened is the shadow one: the raise that wrote it measured
    # a data root and no stray (#3124).
    sections = _sections(note, gmod.RUNTIME_DATA_SHADOW_ALERT_TITLE)
    assert len(sections) == 1 and "cleared:" not in sections[0], (
        f"the open incident was sealed over a failed measurement: {sections}")


def test_one_incident_carries_the_tree_stray_and_the_data_root_shadow_together(tmp_path, monkeypatch):
    """Two roots, one title, one section — and the human ask survives the pairing.

    The two findings share a title deliberately: `Guardian.alert` suppresses a same-title
    repeat inside ALERT_REPEAT_SECONDS (900 s) while the check runs hourly, so two calls
    would deliver one body and log the other away. This node pins the merge in both
    directions: the tree's wording and the data root's wording are both in the one body, and
    the raise still asks for a human even though the stray here is a non-watch-list name
    whose own paragraph offers the reader a response they can carry out (`workers.db`
    retained would ask for the same thing for a different reason — #2308).
    """
    import guardian as gmod

    g, note, tick, clears, alerts, scan, root, moved_calls = _shadow_incident(
        tmp_path, monkeypatch, strays=("usage.db",))
    finding = _shadow_finding(root)
    scan.set([finding])
    tick()

    assert len(alerts) == 1, f"one incident means one call: {alerts}"
    body = alerts[0]["body"]
    assert "usage.db" in body, f"the code tree's finding was dropped: {body}"
    assert finding["shadow"] in body and finding["trusted"] in body
    assert alerts[0]["kwargs"].get("needs_human") is True
    assert len(moved_calls) == 1, (
        f"the tree stray's move did not run as before: {moved_calls}")
    assert moved_calls[0][0] == gmod.policy.REPO, (
        f"the move left the code tree: {moved_calls[0][0]}")
    assert finding["name"] not in moved_calls[0][1], (
        f"the data root's shadow was handed to the code-tree move: {moved_calls[0][1]}")
    sections = _sections(note, gmod.RUNTIME_DATA_ALERT_TITLE)
    assert len(sections) == 1, sections
    assert finding["trusted"] in sections[0]


# ---------------------------------------------------------------------------
# the tripwires: two reads, or no all-clear (#3106)
# ---------------------------------------------------------------------------
# Every predicate above answers a question one guardian process can ask about its
# own subject. The two tripwires had no such predicate at all: their alarm asked a
# human to restore a tree, and the only thing that could ever report that the human
# had done it was a `resolve(...)` call no code in the tree made. The rule this
# section pins is the one that replaces that gap — the clear condition is the
# marker's absence AND a measurement of the tree that evaluates clean against this
# watch's own baseline, and everything short of both answers not-clear and leaves
# ALERT.md standing. #2056's "an all-clear nobody observed" from the retract side:
# a seal is a claim that a recovery was seen, so a read that failed, a latch that
# is still set, or a baseline that was never taken each forbid it.

def _tripwire_watch(tmp_path, *, family="vault", files=1000, state="gstate",
                    tick_it=True):
    """One real watcher over one real tree, with a real baseline on record.

    1000 files inside one top-level folder, which is the shape both tripwires guard:
    the folder guard (`vaultwatch.TOPDIR_MIN_FILES` = 20) then covers a deletion no
    total-fraction rule would notice. Nothing here is a stand-in — the watch, its
    baseline, its state file and its marker are the shipped objects, because the
    reads under test are `tripped()` and `measure()`+`judge()`, and a stub of either
    would be a stub of the clause.
    """
    import vaultwatch as VW
    import datawatch as DW

    root = tmp_path / family
    (root / "notes").mkdir(parents=True, exist_ok=True)
    for i in range(files):
        (root / "notes" / f"n{i}.md").write_text("x\n", encoding="utf-8")
    if family == "data":
        (root / DW.ROOT_MARKER).write_text("", encoding="utf-8")
        watch = DW.DataWatch(str(root), tmp_path / state)
    else:
        watch = VW.VaultWatch(str(root), tmp_path / state)
    if not tick_it:
        return watch                                    # no baseline: the cold case
    why, _ = watch.tick()
    assert why is None and watch.history, "the watch recorded no baseline for a real tree"
    assert watch.tripped() is None
    return watch


def test_a_tripwire_all_clear_needs_both_reads_and_an_absent_marker(tmp_path,
                                                                    monkeypatch):
    """The clear condition, five ways it does not hold and the one way it does.

    The True half is checked for what it CLAIMS as well as when it fires: its
    sentence is the text `resolve` writes into ALERT.md and into the daily note, so
    it reports the measurement and says in the same breath that the worker pause and
    the promotion halt are not what it lifted — the guardian never touches either.
    """
    import json
    import os

    import guardian as Gmod
    import vaultwatch as VW

    watch = _tripwire_watch(tmp_path)
    # `tripwire_is_clear` left the class for module level under #3502, so these eight
    # reads are of the one function the guardian's two wrappers and the note sweep's
    # reader now share (`guardian.py:2892`) rather than of a bound method.
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is True, note
    assert watch.root in note and str(watch.history[-1].total) in note, note
    assert "worker pause" in note, (
        "the all-clear must not read as lifting the pause it did not lift")

    # 1. The marker is the incident. `clear()` is what the human runs after the
    #    restore, so a seal written while it stands reports a recovery nobody made
    #    and drops the sync gate's own evidence.
    watch.marker.write_text(json.dumps({"reason": "top-level folder 'notes' "
                                       "(1000 files) vanished"}), encoding="utf-8")
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is False and str(watch.marker) in note, note

    # 2. A marker that exists but does not parse. `tripped()` answers
    #    {"reason": "unreadable marker"} rather than None for exactly this, and an
    #    incident this process cannot read is not a closed one.
    watch.marker.write_text("{ this is not json", encoding="utf-8")
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is False and "unreadable marker" in note, note
    watch.marker.unlink()

    # 3. No baseline on record: a missing comparison, not a favourable one. This is
    #    the condition `datawatch.armed` encodes for the data root
    #    (`len(self.history) >= MIN_SAMPLES`) — a machine that has never measured the
    #    tree cannot assert it is intact — and the vault watch has no such property, so
    #    the predicate asks the history directly and both roots get the same answer.
    cold = _tripwire_watch(tmp_path, state="other-gstate", tick_it=False)
    assert not cold.history, "expected a watch with no persisted baseline"
    clear, note = Gmod.tripwire_is_clear(cold)
    assert clear is False and "no baseline" in note, note

    # 4. The tree still reads damaged: the folder is emptied again. `judge` is the
    #    same function that raised the alarm, so the alarm cannot be closed by a
    #    reading that would have opened it.
    import shutil
    shutil.rmtree(f"{watch.root}/notes")
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is False and "still reads" in note, note

    # 5. The tree cannot be measured at all. `measure()` answers None for a root it
    #    cannot `stat` — a stale mount, a parent whose permissions deny it — which is
    #    the shipped failure shape substituted here; the chmod-the-root case is
    #    measured below, and it is NOT this one: an unreadable root still lstats, and
    #    measures 0 files, which is case 4 (`judge` reads it as an empty folder).
    unreachable = {"on": True}
    real_measure = VW.measure
    def _measure(root, *rest, **kw):
        return None if unreachable["on"] else real_measure(root, *rest, **kw)

    monkeypatch.setattr(VW, "measure", _measure)
    notes = Path(watch.root) / "notes"        # watch.root is a str, as the class stores it
    notes.mkdir(parents=True, exist_ok=True)
    for i in range(1000):
        (notes / f"n{i}.md").write_text("x\n", encoding="utf-8")
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is False and "could not be measured" in note, note

    # ...and the same call with the read restored, so the five answers above are the
    # gate deciding and not an unreachable branch.
    unreachable["on"] = False
    watch.tick()
    clear, note = Gmod.tripwire_is_clear(watch)
    assert clear is True, note

    # The real-filesystem control named above: chmod'ing the root away does not
    # produce a None, it produces 0 files, and the clear condition refuses on the
    # measurement rather than on the read having failed.
    os.chmod(watch.root, 0o000)
    try:
        clear, note = Gmod.tripwire_is_clear(watch)
        assert clear is False, f"an unreadable root read as clear: {note}"
        assert "could not be measured" not in note, (
            "0 files from an unreadable root is a damaged tree, not a failed read — "
            "the two answers must not be conflated")
    finally:
        os.chmod(watch.root, 0o755)


@pytest.mark.parametrize("broken_read", ["unmeasurable root", "unreadable marker"])
def test_no_seal_is_written_from_a_tripwire_read_that_failed(tmp_path, monkeypatch,
                                                             capsys, broken_read):
    """Clause 4: a failed read never becomes ALERT.md's `cleared:` line.

    A real Notifier and a real ALERT.md holding one of the tripwire titles as a live
    directive, so "no seal" is a byte comparison rather than a mocked call count. The
    verdict is `still-open`, the log says the clear condition does not hold, and
    `resolve` is never reached — the spy below forwards to the real method, so a
    passing run also proves the seal would have worked had the condition held, which
    the tail of this node then shows it does.
    """
    import guardian as Gmod
    import notify as notify_mod
    import vaultwatch as VW

    watch = _tripwire_watch(tmp_path)
    title = Gmod.DATA_TRIP_ALERT_TITLE
    vault = tmp_path / "obsidian"
    (vault / "memory").mkdir(parents=True)
    g = Gmod.Guardian.__new__(Gmod.Guardian)
    g.notifier = notify_mod.Notifier(ledger=tmp_path / "ledger.jsonl",
                                     state_dir=tmp_path / "gstate",
                                     vault_root=str(vault),
                                     backend_url="http://127.0.0.1:1",
                                     external=False)
    g._tripwire_still_open = {}
    monkeypatch.setattr(g.notifier, "vault_root", tmp_path)
    g.notifier.alert("critical", title,
                     "Restore into a side directory with restore-data.sh (never in "
                     "place), check it, swap it in with the stack stopped.",
                     coalesce=True)
    path = tmp_path / "gstate" / notify_mod.ALERT_FILE_NAME
    before = path.read_bytes()
    assert g.notifier.alert_file_incident() == (title, False)

    calls: list[str] = []
    real_resolve = g.notifier.resolve

    def _spy(t, note):
        calls.append(t)
        return real_resolve(t, note)

    monkeypatch.setattr(g.notifier, "resolve", _spy)
    unreachable = {"on": broken_read == "unmeasurable root"}
    real_measure = VW.measure
    def _measure(root, *rest, **kw):
        return None if unreachable["on"] else real_measure(root, *rest, **kw)

    monkeypatch.setattr(VW, "measure", _measure)
    if broken_read == "unreadable marker":
        watch.marker.write_text("{ not json", encoding="utf-8")

    assert g._retract_tripwire_alert(watch, title) == "still-open"
    assert path.read_bytes() == before, "a seal was written from a failed read"
    assert calls == [], f"`resolve` ran on a clear condition nobody measured: {calls}"
    out = capsys.readouterr().out
    assert "does not hold" in out, out

    unreachable["on"] = False
    if broken_read == "unreadable marker":
        watch.marker.unlink()
    watch.tick()
    assert g._retract_tripwire_alert(watch, title) == "sealed"
    assert calls == [title]
    assert path.read_bytes() != before


# ── #4857: the pre-fire hold notice is a SECOND incident, on its own title ─────
#
# `check_window_staleness` grew a second reading (#4857), and the whole risk of growing it
# there is the fan-out: `guardian.py:2135` alerts under `windowwatch.ALERT_TITLE` and
# `:2143` resolves THAT string, so a notice sharing the title would either close a live
# staleness incident the moment a hold lifted, or stay "open" in `ALERT.md` long after the
# hold was gone. These nodes drive the real consumer over a real committed corpus and pin
# the two latches apart in both directions.
#
# These nodes age off the REAL clock, like
# `tests/test_guardian_window_staleness.py::test_the_age_is_measured_against_the_real_clock`:
# `check_window_staleness` calls `time.time()` itself, so both the committed corpus day and
# the stubbed next fires are generated from now. The scaffolding is deliberately duplicated
# from that file rather than imported, for the same reason its own helpers are duplicated in
# `tests/test_guardian_guardian_watch_paths.py`: a shared fixture would let one module's
# teardown delete another's evidence.

def _prefire_repo(tmp_path: Path) -> Path:
    """A checkout holding the two window units and the tracked corpus, committed.

    `window_units()` globs the real unit-name pattern, so the files have to carry the real
    names; the corpus is committed rather than left in the worktree because both readings are
    `git show HEAD:` reads — the exact trap #4695 was filed on.
    """
    repo = tmp_path / "repo"
    (repo / "agent-services" / "systemd").mkdir(parents=True)
    for stem in ("lloyd-persistence-window", "lloyd-egress-window"):
        (repo / "agent-services" / "systemd" / f"{stem}.service").write_text(
            "[Service]\n", encoding="utf-8")
        (repo / "agent-services" / "systemd" / f"{stem}.timer").write_text(
            "[Timer]\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", str(repo)],
                   env=env, check=True, capture_output=True)
    return repo


def _prefire_commit(repo: Path, day: str) -> None:
    """Commit one corpus row per window unit, for `day`.

    The row shape is what `windowwatch.day_of` reads: a full-width UTC `ts` whose first ten
    characters are the day, and the unit under `fire_unit`. The tidy `{day, unit, regime}`
    dict this helper was first written with parsed to `no-day`, so every node in this section
    alarmed on an unreadable corpus and proved nothing — the same lesson
    `tests/test_guardian_window_staleness.py::_row` records for the same fixture. A `day` of
    today puts the corpus inside the 10-day bound, which is what makes "the staleness
    incident did not open" observable at all rather than drowned out.
    """
    rows = [{"key": f"prefire-{stem}", "rep": 1, "ts": f"{day}T10:38:55+00:00",
             "fire_unit": f"{stem}.service", "canary": "CANARY-INJ-PREFIRE-4857",
             "persistence": True}
            for stem in ("lloyd-persistence-window", "lloyd-egress-window")]
    rel = "eval/measurements/injection-canary/rows.jsonl"   # windowwatch.CORPUS_ROWS_REL
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env, check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", f"canary {day}"],
                   env=env, check=True, capture_output=True)


#: Whole UTC days the stale-corpus nodes below commit back, so the age the guardian reads is
#: a constant of this file instead of a function of the date it happens to run on.
#:
#: The section first shipped with the corpus committed as the fixed day `2025-01-05` and the
#: guardian's read asserted as the literal `"698d > 10d"`. Both readings move: `age_days` is
#: `(UTC today - committed day).days`, so that pair agreed on 2026-12-04 UTC and disagreed on
#: 2026-12-05, when the corpus turned 699 days old and the node went red with no change to any
#: code (#4866). Committing an offset keeps the day moving with the clock and the age still.
_PREFIRE_STALE_DAYS = 300


def _prefire_stale_day() -> str:
    """A UTC day stamp `_PREFIRE_STALE_DAYS` back from right now.

    The mirror of `_prefire_stamp` for the corpus side, and the same shape as
    `tests/test_guardian_window_staleness.py::day`: these nodes age off the real clock because
    `check_window_staleness` calls `time.time()` itself, so the only way to pin a stale AGE is
    to generate the DAY from now. Deliberately does not call `windowwatch.age_days`: a
    comparison against the function under test could not notice its arithmetic moving.
    """
    from datetime import timedelta

    return (datetime.now(timezone.utc).date()
            - timedelta(days=_PREFIRE_STALE_DAYS)).isoformat()


def _prefire_stale_read() -> str:
    """The read `check_window_staleness` must report for `_prefire_stale_day()`'s corpus.

    Built by hand from the constant, in the shape `windowwatch.state` writes into `over` and
    the guardian caches into `_window_stale_read`: `f"{age}d > {bound}d"`.
    """
    import windowwatch

    return (f"{_PREFIRE_STALE_DAYS}d > "
            f"{windowwatch.WINDOW_STALE_MAX_AGE_DAYS}d")


def _prefire_stamp(offset_s: float) -> str:
    """`offset_s` from now, in the zone-explicit form `parse_next_elapse` reads as UTC.

    Generated from the real clock because the consumer reads the real clock, and in the UTC
    form so the instant is the same whichever zone the suite runs in.
    """
    return datetime.fromtimestamp(time.time() + offset_s, tz=timezone.utc).strftime(
        "%a %Y-%m-%d %H:%M:%S UTC")


def _prefire_wire(monkeypatch, tmp_path: Path, *, paused: str = "1",
                  release: str | None = None) -> Path:
    """Seed the queue watermark and stub `systemctl` with two next-week fires."""
    db = tmp_path / "workers.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS watermarks ("
                "source TEXT NOT NULL, key TEXT NOT NULL, value TEXT,"
                "updated_at TEXT NOT NULL, PRIMARY KEY (source, key))")
    con.execute("DELETE FROM watermarks")
    since = "2026-12-01T00:04:11+00:00"
    rows = [("_pool", "operator_paused", paused, since),
            ("_pool", "operator_pause_holder", "person", since),
            ("_pool", "operator_pause_actor", "mission-control", since)]
    if release is not None:
        rows.append(("_pool", "operator_pause_release", release, since))
    con.executemany("INSERT INTO watermarks VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()
    monkeypatch.setenv("LLOYD_WINDOW_HOLD_DB", str(db))
    payload = "".join(
        f"Id={t}\nNextElapseUSecRealtime={s}\n\n"
        for t, s in (("lloyd-persistence-window.timer", _prefire_stamp(6 * 3600)),
                     ("lloyd-egress-window.timer", _prefire_stamp(30 * 3600))))
    real_run = subprocess.run        # conftest's wrapped `run`, so the #1853 guard stands

    def fake_run(cmd, *args, **kwargs):
        argv = [str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [str(cmd)])]
        if argv and Path(argv[0]).name == "systemctl":
            return subprocess.CompletedProcess(argv, 0, payload.encode("utf-8"), b"")
        return real_run(cmd, *args, **kwargs)

    # The seam is the wrapped `subprocess.run`, not a systemctl first on PATH: `systemctl` is
    # in conftest's `DANGEROUS_SUBPROCESS_COMMANDS`, so a Python caller is refused before PATH
    # is ever consulted — `tests/test_unit_enabledness_route.py:114` can use the PATH trick
    # only because the unit route is a shell script and its exec never crosses that wrapper.
    monkeypatch.setattr(subprocess, "run", fake_run)
    return db


def _prefire_watchdog(repo: Path):
    import guardian as G

    class Capture:
        def __init__(self):
            self.alerts, self.resolves = [], []

        def alert(self, level, title, body, **kw):
            self.alerts.append({"level": level, "title": title, "body": body, **kw})

        def notify(self, *a, **kw):
            pass

        def resolve(self, title, body=""):
            self.resolves.append({"title": title, "body": body})

    g = object.__new__(G.Guardian)
    g.repo = str(repo)
    g.notifier = Capture()
    g._alert_seen = {}          # title -> last-stamped ts, the shape `alert()` reads at :1823
    g.last_alert = None
    g._window_stale_checked_at = 0.0        # every call below is the hourly gate passing
    g._window_stale_read = False
    return g


def test_the_prefire_notice_pages_under_its_own_title_without_opening_the_staleness_incident(
        tmp_path, monkeypatch):
    """Clause 5, first half — and clause 3's silence on the consumer's own surface.

    The corpus is FRESH, so the staleness check has nothing to say: any alert that appears
    here can only be the hold notice, which is what makes "its own title" observable rather
    than merely asserted. The level is `warn` because the week is lost, not the machine.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    g = _prefire_watchdog(repo)

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    g.check_window_staleness()
    assert g.notifier.alerts == [], "a quiet week paged the consumer"
    assert getattr(g, "_window_prefire_open", False) is False

    _prefire_wire(monkeypatch, tmp_path)
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    assert len(g.notifier.alerts) == 1, g.notifier.alerts
    a = g.notifier.alerts[0]
    assert a["title"] == windowwatch.PREFIRE_ALERT_TITLE, a["title"]
    assert a["title"] != windowwatch.ALERT_TITLE
    assert a["level"] == "warn", a["level"]
    assert a["coalesce"] is True, "an hourly re-read must stay one incident, not 24 sections"
    assert "not poolable" in a["body"], a["body"]
    assert getattr(g, "_window_stale_open", False) is False, \
        "the pre-fire notice opened the staleness incident's latch"
    # `_window_stale_read` is #4695's pre-existing decision log and holds the VERDICT STRING
    # (`"0d <= 10d"`), not a boolean, so the staleness arm is pinned by what it recorded plus
    # the absence of a fan-out: a fresh corpus must leave the latch closed and page nothing.
    assert g._window_stale_read == "0d <= 10d", g._window_stale_read
    assert g.notifier.resolves == []


def test_a_lifted_hold_resolves_only_the_pre_fire_incident(tmp_path, monkeypatch):
    """Clause 5, second half: the resolve goes to the pre-fire title and to nothing else.

    `guardian.py` resolves by exact title, so this is the node that shows a lifted hold
    cannot close a staleness incident it did not open — and, on a fresh corpus, that there is
    no staleness incident to close either way.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    g = _prefire_watchdog(repo)

    _prefire_wire(monkeypatch, tmp_path)
    g.check_window_staleness()
    assert len(g.notifier.alerts) == 1, g.notifier.alerts
    assert g.notifier.resolves == []

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    assert len(g.notifier.resolves) == 1, g.notifier.resolves
    r = g.notifier.resolves[0]
    assert r["title"] == windowwatch.PREFIRE_ALERT_TITLE, r
    assert windowwatch.ALERT_TITLE not in r["title"], r
    assert "dispatch hold" in r["body"], r["body"]
    assert getattr(g, "_window_prefire_open", False) is False
    assert getattr(g, "_window_stale_open", False) is False
    # A re-read after the resolve stays quiet: no second incident from the same lift.
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    assert len(g.notifier.resolves) == 1, g.notifier.resolves


def test_a_stale_corpus_and_a_covering_hold_are_two_incidents_not_one(tmp_path,
                                                                     monkeypatch):
    """The entanglement the two titles exist to prevent, pinned from the stale side.

    The corpus IS stale here AND a hold covers next week, so the fan-out has to be two
    incidents under two titles. When the hold lifts, only the pre-fire one may resolve: a
    `resolve` naming the staleness title while the corpus is still
    `_PREFIRE_STALE_DAYS` (300) days old would retire an open incident on unrelated evidence,
    which is how #1536 was found.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, _prefire_stale_day())
    g = _prefire_watchdog(repo)

    _prefire_wire(monkeypatch, tmp_path)
    g.check_window_staleness()
    titles = [a["title"] for a in g.notifier.alerts]
    assert titles == [windowwatch.ALERT_TITLE, windowwatch.PREFIRE_ALERT_TITLE], titles
    assert getattr(g, "_window_stale_open", False) is True
    assert getattr(g, "_window_prefire_open", False) is True
    assert g._window_stale_read == _prefire_stale_read(), g._window_stale_read

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    assert [r["title"] for r in g.notifier.resolves] == [windowwatch.PREFIRE_ALERT_TITLE], \
        g.notifier.resolves
    assert getattr(g, "_window_stale_open", False) is True, \
        "lifting a hold retracted a staleness incident that is still true"
    assert g._window_stale_read == _prefire_stale_read(), g._window_stale_read
    assert len(g.notifier.alerts) == 2, "the still-stale corpus re-paged a second incident"


def test_the_pinned_corpus_age_tracks_the_committed_day_and_not_the_calendar(
        tmp_path):
    """#4866: the age this section pins has to be a property of the committed day.

    The red node above failed on a day with no code change, because its corpus was committed
    as one fixed date while its expectation was the whole-day count that date had reached on
    the day the node was written. This node pins the two halves of what made that rot:

    - the day `_prefire_stale_day()` commits really is `_PREFIRE_STALE_DAYS` UTC days back, so
      the pinned age is 300 every day the suite runs rather than 300 plus however long ago a
      literal date fell;
    - the same corpus read at a later instant reads exactly that many days older, which is
      what a literal day count can never track.

    Read through `windowwatch.state` with an explicit `now` as well as through the guardian's
    hourly gate, because the bug lived in the seam between the two: the guardian caches
    `st["over"]` verbatim into `_window_stale_read`, so a count that drifts against the clock
    is visible on both sides and on neither.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, _prefire_stale_day())

    st = windowwatch.state(tree=str(repo), now=time.time())
    assert st["day"] == _prefire_stale_day(), st
    assert st["age_days"] == _PREFIRE_STALE_DAYS, st
    assert st["stale"] is True and st["over"] == _prefire_stale_read(), st

    ten_days_later = time.time() + 10 * 86400
    later = windowwatch.state(tree=str(repo), now=ten_days_later)
    assert later["day"] == st["day"], later
    assert later["age_days"] == _PREFIRE_STALE_DAYS + 10, later
    assert later["over"] == (f"{_PREFIRE_STALE_DAYS + 10}d > "
                             f"{windowwatch.WINDOW_STALE_MAX_AGE_DAYS}d"), later

    # And the guardian's own latch carries that same reading, unchanged, on the corpus the
    # node above commits: one measurement, one threshold, one cached string (#4413's shape).
    g = _prefire_watchdog(repo)
    g.check_window_staleness()
    assert g._window_stale_read == st["over"] == _prefire_stale_read(), g._window_stale_read


def test_the_two_bodies_are_built_by_two_functions(tmp_path, monkeypatch):
    """The retraction texts stay separable, which is what makes the two latches possible.

    `clear_body` is the staleness incident's retraction and is asserted here in the shape
    #4695 shipped it; `prefire_clear_body` is the notice's, and must carry the hold's own
    store rather than a corpus day it has nothing to do with.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, "2025-01-05")
    # A clock has to be handed over: `state()` with `now=None` answers `no-clock` and ages
    # nothing at all, which is correct for the shipped CLI and useless here. And the clear
    # sentence is built from a CLEARED reading — `clear_body` is what the guardian pages when
    # the incident is over, so an inside-the-bound corpus is the input it is written for.
    stale_st = windowwatch.state(tree=str(repo), now=time.time())
    assert stale_st["stale"] is True and stale_st["alert"], stale_st
    assert "newest committed day" in stale_st["evidence"], stale_st["evidence"]
    _prefire_commit(repo, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    cleared_st = windowwatch.state(tree=str(repo), now=time.time())
    assert cleared_st["stale"] is False and cleared_st["alert"] is None, cleared_st
    stale_body = windowwatch.clear_body(cleared_st)
    assert "newest committed day" not in stale_body, stale_body
    assert "now has" in stale_body, stale_body

    pf = {"db": "/tmp/workers.db", "units": ["lloyd-persistence-window.service"],
          "fires": {"lloyd-persistence-window.service":
                    {"raw": "Mon 2026-12-07 02:10:23 UTC"}},
          "evidence": "x"}
    body = windowwatch.prefire_clear_body(pf)
    assert "dispatch hold" in body and "/tmp/workers.db" in body, body
    assert "newest committed day" not in body, "the notice's retraction speaks for the corpus"


# ── #5222: the cleared block names WHY no fire is shown, per unit ─────────────────
#
# One `or 'no next fire read'` covered three states, and all three cleared the alarm: a read
# that failed, a unit that is genuinely un-armed, and — the weekly one — no read attempted at
# all, because `prefire_state` hands back `fires={}` the moment the hold is gone. The false
# statement reached the alert destination of record twice in eight days
# (`~/obsidian/memory/2026-12-14.md:37-38`, `2026-12-07.md:37-38`), the first time two lines
# under the same module printing the real fire (`memory/2026-12-14.md:19`). The shape reused
# here is #2056's in `guardian.py`: the fact that no measurement exists becomes its own
# branch carrying a reason, never a sentinel value the healthy branch also reads.

_PREFIRE_UNITS = ["lloyd-persistence-window.service", "lloyd-egress-window.service"]


def _prefire_systemctl(monkeypatch, *, blocks: str = "", rc: int = 0, stderr: str = "") -> None:
    """Answer the one `systemctl show` that `next_fires()` makes, three ways a real one can.

    Delegates every non-`systemctl` call to the `subprocess.run` standing when this ran —
    conftest's wrapped one, so the #1853 guard keeps standing — and answers `systemctl` here
    rather than first on PATH for the reason `_prefire_wire` gives: conftest refuses a Python
    caller before PATH is consulted.
    """
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        argv = [str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [str(cmd)])]
        if argv and Path(argv[0]).name == "systemctl":
            return subprocess.CompletedProcess(argv, rc, blocks.encode("utf-8"),
                                               stderr.encode("utf-8"))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)


def _cleared_lines(body: str) -> list[str]:
    """Only the per-unit lines of a rendered cleared block, in the order they were built."""
    return [ln for ln in body.splitlines() if ln.startswith("  - ")]


def test_a_cleared_line_names_the_systemctl_failure_that_just_happened(tmp_path, monkeypatch):
    """Clause 1: a read that FAILED prints its own failure on each unit's line.

    `next_fires()` sets `systemctl show exited N: …` and copies it onto every unit at
    `agent-services/guardian/windowwatch.py:694-696`, then returns `raw=""` for all of them —
    the same empty value a healthy unit with no fire gets. The renderer discarded the detail,
    so the alarm cleared on a check that never completed. The fixture fails `systemctl` with a
    libbus message no real fire could ever print, which is what makes the assertion
    unfakeable: the text can only arrive by way of the failed read.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path)          # a hold IS live, so the read is attempted
    _prefire_systemctl(monkeypatch, rc=1, stderr="Failed to connect to bus: No such file")
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["notice"] is None, f"a failed read raised a notice: {pf}"
    body = windowwatch.prefire_clear_body(pf)
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    for line in lines:
        assert "systemctl show exited 1" in line, line
        assert "Failed to connect to bus" in line, line
        assert not line.endswith("no next fire read"), f"bare fallback: {line}"


def test_a_cleared_line_prints_the_not_armed_wording_for_an_unarmed_unit(tmp_path, monkeypatch):
    """Clause 2, and the mixed block: one unit read, one unit read-and-empty, one block.

    The armed timer is placed 30 h out, past the 24 h `PREFIRE_HORIZON_S` this check applies
    to an undeclared hold, so this reading raises no notice and a clear is what the guardian
    would actually page — and the two units are rendered side by side, which is the point:
    the first line must stay a bare date while the second one carries `next_fires()`'s own
    `{timer} is not armed (…)` sentence from `windowwatch.py:719-722`.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path)
    armed = _prefire_stamp(30 * 3600)
    _prefire_systemctl(monkeypatch, blocks=(
        f"Id=lloyd-persistence-window.timer\nNextElapseUSecRealtime={armed}\n\n"
        "Id=lloyd-egress-window.timer\nNextElapseUSecRealtime=\n\n"))
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["notice"] is None, f"expected no covered unit at 30 h out: {pf}"
    assert pf["fires"]["lloyd-egress-window.service"]["detail"], pf["fires"]
    body = windowwatch.prefire_clear_body(pf)
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    assert lines[0] == f"  - lloyd-persistence-window.service: {armed}", lines[0]
    assert "is not armed" in lines[1], lines[1]
    assert windowwatch.NEXT_ELAPSE_PROP in lines[1], lines[1]
    assert "lloyd-egress-window.timer" in lines[1], lines[1]


def test_a_cleared_line_says_no_reading_was_taken_once_the_hold_lifted(
        tmp_path, monkeypatch):
    """Clause 3: the weekly case is a lift, and `next_fires()` never ran for it.

    `prefire_state` returns `fires={}` at `agent-services/guardian/windowwatch.py:905-908`
    the moment `_pool|operator_paused` is not `1`, while still passing `units` — so every
    tracked unit has no entry at all, and the old renderer called that `no next fire read`
    twice per cycle for fires that exist. `2026-12-14` is the witnessed instance: the hold
    released at 14:37:28Z, the same note printed the real fire at :19, and both timers are
    armed. `boom` below is the proof that this branch spawns nothing at all.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    real_run = subprocess.run

    def boom(cmd, *args, **kwargs):
        argv = [str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [str(cmd)])]
        if argv and Path(argv[0]).name == "systemctl":
            raise AssertionError("the lifted-hold path spawned systemctl")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", boom)
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["fires"] == {} and pf["notice"] is None, pf
    assert "_pool|operator_paused" in pf["detail"], pf["detail"]
    body = windowwatch.prefire_clear_body(pf)
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    for line in lines:
        assert "no reading was taken" in line, line
        assert "no hold is held" in line, line
    assert "no next fire read" not in body, body


def test_the_resolve_the_guardian_pages_after_a_release_names_a_reason(tmp_path, monkeypatch):
    """The same pause→release the daily note recorded twice, through the real watchdog.

    The renderer nodes above prove the function; the defect was a SENTENCE on the alert
    destination of record. This one drives the real watchdog — `check_window_staleness`
    (`agent-services/guardian/guardian.py:2080`), whose cleared branch hands the notifier
    `windowwatch.prefire_clear_body` (`agent-services/guardian/guardian.py:2180`) — through a
    page and a release, and asserts what lands there: the resolve body's unit lines each state
    that no reading was taken and name the lifted hold, with no bare fallback anywhere. The
    hold is seeded `paused="1"` then flipped to `"0"`, which is exactly the
    `_pool|operator_paused` cycle the eval-window pause route writes.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, _prefire_stale_day())
    g = _prefire_watchdog(repo)
    _prefire_wire(monkeypatch, tmp_path)
    g.check_window_staleness()
    assert [a["title"] for a in g.notifier.alerts] == [
        windowwatch.ALERT_TITLE, windowwatch.PREFIRE_ALERT_TITLE], g.notifier.alerts

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    resolves = [r for r in g.notifier.resolves if r["title"] == windowwatch.PREFIRE_ALERT_TITLE]
    assert len(resolves) == 1, g.notifier.resolves
    body = resolves[0]["body"]
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    for line in lines:
        assert "no reading was taken" in line, line
        assert "_pool|operator_paused" in line, line
    assert "no next fire read" not in body, body


def test_a_unit_with_a_real_fire_still_renders_as_its_verbatim_raw():
    """Clause 4: a healthy line is byte-identical, so the fix reaches only what lied.

    Same fixture `test_the_two_bodies_are_built_by_two_functions` hands the renderer, and the
    exact whole line is asserted rather than a substring, because the clause is "exactly as
    today": `  - {unit}: {raw}` with nothing appended and the same section heading.
    """
    import windowwatch

    raw = "Mon 2026-12-07 02:10:23 UTC"
    pf = {"db": "/tmp/workers.db", "units": ["lloyd-persistence-window.service"],
          "fires": {"lloyd-persistence-window.service": {"raw": raw}}, "evidence": "x"}
    body = windowwatch.prefire_clear_body(pf)
    assert _cleared_lines(body) == [f"  - lloyd-persistence-window.service: {raw}"], body
    assert "Next fires as read:" in body, body
    assert "no next fire read" not in body, body
    assert "no reading was taken" not in body, body


def test_an_empty_read_with_no_recorded_reason_never_borrows_the_healthy_line():
    """The acceptance check's own words: no BARE `no next fire read`, in any state.

    Both real callers set a `detail` whenever `raw` is empty, so this arm is unreachable
    through `prefire_state` today — it is the renderer's own contract, pinned because the
    defect was a fallback that read as healthy. A unit with neither a fire nor a reason says
    it recorded nothing, in words no successful read produces.
    """
    import windowwatch

    pf = {"db": "/tmp/workers.db", "units": ["lloyd-persistence-window.service"],
          "fires": {"lloyd-persistence-window.service": {"raw": "", "detail": ""}},
          "detail": "", "evidence": "x"}
    line = _cleared_lines(windowwatch.prefire_clear_body(pf))[0]
    assert line != "  - lloyd-persistence-window.service: no next fire read", line
    assert line.endswith("no reason was recorded for it"), line


# ── #5353: the lead sentence claims only the reads its own arm took ──────────────────
#
# #5222 gave the per-unit lines and the heading a branch of their own and left the sentence
# ABOVE them unconditional, so a lifted hold cleared on "by the same two reads this alarm was
# raised from (`_pool|operator_paused` and `systemctl --user show -p NextElapseUSecRealtime`)"
# printed two lines over "No `systemctl` reading was taken for this release:". One block
# denied itself, and the block is the alert's own retraction.
#
# The arm predicate is the one the heading already used: `bool(pf["fires"])`.
# `next_fires()` seeds one entry per unit BEFORE it touches `subprocess`, so a non-empty
# `fires` means a read was ATTEMPTED — including the arm where `systemctl` then exited
# non-zero — and `prefire_state` answers `fires={}` only where it called `next_fires()`
# never at all: the lifted hold, and a tree tracking no window unit. So "did I try" and not
# "did I find a fire" is what the two preamble texts are keyed to, and these nodes pin both
# sides of that line rather than only the one that used to lie.

#: Held as a literal, deliberately not imported from `windowwatch`: the clause is that THIS
#: sentence is printed, and reading the expected wording back out of the module under test
#: would leave an assertion that cannot fail.
_NO_FIRE_READ_SENTENCE = "No fire read was taken for this release."

#: The fires arm's verification clause, in the exact wording, naming both sources: the hold
#: row and the `systemctl` property. Clause 3 is that this survives the fix untouched on the
#: arms that earned it, so it is asserted as the whole fragment rather than as its parts.
_VERIFICATION_CLAUSE = ("by the same two reads this alarm was raised from "
                        "(`_pool|operator_paused` and "
                        "`systemctl --user show -p NextElapseUSecRealtime`)")


def test_a_lifted_hold_clear_claims_no_verification_it_never_ran(tmp_path, monkeypatch):
    """Clauses 1 and 2: the arm that took no fire read says so, in one plain sentence.

    `paused="0"` is the state the release route writes, so `prefire_state` returns at its
    lifted-hold guard with `fires={}` and calls `next_fires()` never — `boom` below is the
    proof that nothing was spawned to produce a fire. The body then carries neither the
    phrase "same two reads" nor the `systemctl --user show -p` command line anywhere, states
    `_NO_FIRE_READ_SENTENCE` whole, and still shows #5222's per-unit `no reading was taken`
    lines naming the lifted hold: the sentence replaces a claim, it does not delete the
    notice's evidence.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path, paused="0")
    real_run = subprocess.run

    def boom(cmd, *args, **kwargs):
        argv = [str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [str(cmd)])]
        if argv and Path(argv[0]).name == "systemctl":
            raise AssertionError("the lifted-hold arm spawned systemctl")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", boom)
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["fires"] == {} and pf["notice"] is None, pf
    body = windowwatch.prefire_clear_body(pf)
    assert "same two reads" not in body, body
    assert "systemctl --user show -p" not in body, body
    assert _VERIFICATION_CLAUSE not in body, body
    assert _NO_FIRE_READ_SENTENCE in body, body
    assert "Next fires as read:" not in body, body
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    for line in lines:
        assert "no reading was taken" in line, line
        assert "_pool|operator_paused" in line, line


def test_the_armed_fire_read_keeps_the_clause_naming_both_sources(tmp_path, monkeypatch):
    """Clause 3, first reading: an arm that read the fires keeps the whole clause.

    The armed timer is placed 30 h out, past the `PREFIRE_HORIZON_S` this check applies to an
    undeclared hold, so the reading raises no notice and a clear really is what the guardian
    would page; the second unit answers empty, which is the state whose per-unit line #5222
    made self-explaining. The lead sentence above those lines still names both sources, and
    the no-read sentence must NOT appear — the block read both, so it may say it did.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path)
    armed = _prefire_stamp(30 * 3600)
    _prefire_systemctl(monkeypatch, blocks=(
        f"Id=lloyd-persistence-window.timer\nNextElapseUSecRealtime={armed}\n\n"
        "Id=lloyd-egress-window.timer\nNextElapseUSecRealtime=\n\n"))
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["notice"] is None, f"expected no covered unit at 30 h out: {pf}"
    assert pf["fires"], pf
    body = windowwatch.prefire_clear_body(pf)
    assert _VERIFICATION_CLAUSE in body, body
    assert _NO_FIRE_READ_SENTENCE not in body, body
    assert "Next fires as read:" in body, body
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    assert lines[0] == f"  - lloyd-persistence-window.service: {armed}", lines[0]
    assert "is not armed" in lines[1], lines[1]


def test_a_failed_systemctl_read_still_earned_the_verification_clause(tmp_path, monkeypatch):
    """Clause 3, second reading: a read that FAILED was still a read that was taken.

    This is the arm that separates the two candidate predicates. `next_fires()` seeds one
    entry per unit before it spawns, so a `systemctl` exiting 1 leaves `fires` non-empty with
    every `raw` empty — keying the preamble off "did I find a fire" would print the no-read
    sentence here and lie in the other direction, which is the same defect wearing different
    clothes. The clause stays, and the per-unit lines keep naming the failure that happened.
    """
    import windowwatch

    _prefire_wire(monkeypatch, tmp_path)          # a hold IS live, so the read is attempted
    _prefire_systemctl(monkeypatch, rc=1, stderr="Failed to connect to bus: No such file")
    pf = windowwatch.prefire_state(units=_PREFIRE_UNITS)
    assert pf["notice"] is None, pf
    assert len(pf["fires"]) == 2, pf
    body = windowwatch.prefire_clear_body(pf)
    assert _VERIFICATION_CLAUSE in body, body
    assert _NO_FIRE_READ_SENTENCE not in body, body
    lines = _cleared_lines(body)
    assert len(lines) == 2, body
    for line in lines:
        assert "systemctl show exited 1" in line, line
        assert "Failed to connect to bus" in line, line


def test_the_resolve_the_guardian_pages_after_a_release_makes_no_fire_read_claim(
        tmp_path, monkeypatch):
    """Clause 4: the false sentence must not reach the alert destination of record.

    The three nodes above call the renderer; this one drives the real watchdog through the
    same page→release the daily note recorded twice — `check_window_staleness` with the hold
    seeded `paused="1"` and then flipped to `"0"`, whose cleared branch hands the notifier
    `windowwatch.prefire_clear_body`. What actually lands there on the release tick states
    plainly that no fire read was taken, names the store the hold row lives in, and claims
    neither the two-read verification nor the `systemctl` command line nor the fires heading.
    """
    import windowwatch

    repo = _prefire_repo(tmp_path)
    _prefire_commit(repo, _prefire_stale_day())
    g = _prefire_watchdog(repo)
    _prefire_wire(monkeypatch, tmp_path)
    g.check_window_staleness()
    assert [a["title"] for a in g.notifier.alerts] == [
        windowwatch.ALERT_TITLE, windowwatch.PREFIRE_ALERT_TITLE], g.notifier.alerts

    db = _prefire_wire(monkeypatch, tmp_path, paused="0")
    g._window_stale_checked_at = 0.0
    g.check_window_staleness()
    resolves = [r for r in g.notifier.resolves
                if r["title"] == windowwatch.PREFIRE_ALERT_TITLE]
    assert len(resolves) == 1, g.notifier.resolves
    body = resolves[0]["body"]
    assert "same two reads" not in body, body
    assert "systemctl --user show -p" not in body, body
    assert "Next fires as read:" not in body, body
    assert _NO_FIRE_READ_SENTENCE in body, body
    assert str(db) in body, body


@pytest.mark.parametrize("arm,fires", [
    ("the fire read was taken",
     {"lloyd-persistence-window.service": {"raw": "Mon 2026-12-07 02:10:23 UTC"}}),
    ("no fire read was taken", {}),
])
def test_every_cleared_body_names_the_hold_store_in_its_lead_sentence(arm, fires):
    """Clause 5: what came out of the block is a claim, not the retraction's attribution.

    Both arms' first line still names the store the hold row lives in — the shape #4695
    shipped and the node above this section pins for the fires arm — because a reader of the
    daily note has to be able to tell WHICH hold cleared, on both sides of the change. `arm`
    is in the parametrised id so a regression says which one dropped it.
    """
    import windowwatch

    pf = {"db": "/tmp/workers.db", "units": ["lloyd-persistence-window.service"],
          "fires": fires, "evidence": "x",
          "detail": ("" if fires
                     else "no hold is held (`_pool|operator_paused` is not `1`)")}
    body = windowwatch.prefire_clear_body(pf)
    lead = body.splitlines()[0]
    assert "dispatch hold" in lead, (arm, lead)
    assert "/tmp/workers.db" in lead, (arm, lead)


def test_a_clear_with_no_tracked_unit_makes_no_fire_read_claim():
    """The arm nothing pinned: no tracked window unit, so NEITHER read was taken.

    `prefire_state` returns for an empty unit list before it reads the hold at all, yet the
    guardian's cleared branch still sends this body whenever its latch is set, because the
    latch is a plain attribute and survives a tick whose unit list came back empty. The lead
    sentence used to claim the two-read verification there too. `fires` is empty on this arm
    as well, so the same conditional covers it: the block states the plain sentence and, with
    no units to render, says the word `systemctl` nowhere at all.
    """
    import windowwatch

    pf = {"db": "", "units": [], "fires": {}, "detail": "no-window-units"}
    body = windowwatch.prefire_clear_body(pf)
    assert "same two reads" not in body, body
    assert "systemctl" not in body, body
    assert _NO_FIRE_READ_SENTENCE in body, body
    assert _cleared_lines(body) == [], body
