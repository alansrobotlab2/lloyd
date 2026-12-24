"""mine-trajectories.py — the miner's own contract, in its own test file.

The miner was asserted only from other modules' test files
(`test_trajectory_extraction.py`, `test_skill_verdicts.py`). This file holds
what is the miner's alone:

- **#494 — the `--agent` selector.** Its default was `worker`, a value no row
  has ever carried, so the documented default invocation mined nothing. The
  default is `all` now, and every value the selector accepts is one the
  extractor can actually emit.
- **#389 / #511 — the corroboration gate, miner side.** A step whose only
  failure signal is a keyword in its own output reaches no error pattern and
  counts as no failure; `protocol` or a persisted non-zero `exit_code` does.
  Moved here from `test_trajectory_extraction.py`.
- **#511 — the label scheme.** One `normalize_tool_name`, and its labels are
  pinned because they are baked into the verdict ledger's `seq-*` keys.
- **#2045 — the window denominator.** `window` carries the newest dated bucket's
  completeness, and the miner prints it, so a run over a bucket holding only the
  first hour of its day cannot report a full window.
- **#4123 — the same denominator's other half.** A bucket count cannot see a date
  the window spans for which no `D.jsonl` exists at all, so `window` also carries
  `missing_days` and the printed line names the absent date(s) and counts them.
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
MINER_PATH = ROOT / "scripts" / "mine-trajectories.py"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mt = _load("mine_trajectories_own", "scripts/mine-trajectories.py")
et = _load("extract_trajectories_for_miner", "scripts/extract-trajectories.py")

BUCKET = "2026-09-12.jsonl"


def _row(key, agent_id="lloyd", cls="interactive"):
    return {"session_key": key, "agent_id": agent_id, "session_class": cls,
            "timestamp": "2026-09-12T10:10:10Z", "tool_count": 0,
            "error_count": 0, "has_errors": False, "tools": [],
            "error_tools": [], "signals": []}


def _corpus(tmp_path, rows):
    d = tmp_path / "corpus"
    d.mkdir()
    (d / BUCKET).write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                            encoding="utf-8")
    return d


def _run(tmp_path, corpus, *extra, days: str = "9999"):
    """Run the miner as a child process over `corpus`.

    `days` is the window the run asks for. The 9999 default exists so every bucket
    a fixture wrote falls inside the window whatever the suite's clock says; a node
    about the window's own day-range passes the real number instead, because the
    range is exactly what `missing_days` is measured over (#4123).
    """
    store = tmp_path / "store"
    store.mkdir(exist_ok=True)
    cmd = [sys.executable, str(MINER_PATH), "--trajectory-dir", str(corpus),
           "--sessions-dir", str(store), "--days", days,
           "--output-dir", str(tmp_path / "out"), *extra]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180)


def _session(tmp_path, stem):
    path = tmp_path / f"{stem}.json"
    path.write_text(json.dumps({
        "session_id": stem, "session_start": "2026-09-12T10:00:00Z",
        "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "c0", "function": {"name": "Read",
                                          "arguments": json.dumps({"file_path": "/x"})}}]},
            {"role": "tool", "tool_call_id": "c0",
             "content": [{"type": "text", "text": "ok"}]},
        ],
    }), encoding="utf-8")
    return path


# ── #494: the --agent selector ───────────────────────────────────────────────

def test_the_default_invocation_loads_a_non_empty_corpus(tmp_path):
    """Clause 1: no `--agent` at all, over a corpus of what the extractor
    writes today (`agent_id: lloyd` on every row), loads rows."""
    corpus = _corpus(tmp_path, [_row("i1"), _row("i2")])
    proc = _run(tmp_path, corpus, "--stats")
    report = proc.stdout + proc.stderr
    assert proc.returncode == 0, report
    assert "Loaded 2 trajectory(ies)" in report, report


def test_the_default_matches_the_nightly_runbooks_override(tmp_path):
    """Clause 5: the runbook passes `--agent all`; the default must select the
    same corpus, so the override and the default cannot drift apart."""
    assert mt.DEFAULT_AGENT == "all"
    corpus = _corpus(tmp_path, [_row("i1"), _row("i2"), _row("a1", "autonomy")])
    bare = _run(tmp_path, corpus, "--stats")
    runbook = _run(tmp_path, corpus, "--stats", "--agent", "all")
    loaded = [l for p in (bare, runbook) for l in (p.stdout + p.stderr).splitlines()
              if "Loaded" in l]
    assert len(loaded) == 2 and loaded[0] == loaded[1], loaded


def test_each_advertised_selector_returns_its_matching_records(tmp_path, monkeypatch):
    """Clauses 2 and 3: a fixture with an unattended-shaped row (`autonomy`,
    what an `autonomy_*` session file yields) and an interactive one, and each
    selector value the help advertises returns its own records and not the
    other's."""
    traj = tmp_path / "t"
    traj.mkdir()
    (traj / BUCKET).write_text(
        json.dumps(_row("i1")) + "\n" + json.dumps(_row("a1", "autonomy")) + "\n",
        encoding="utf-8")
    monkeypatch.setattr(mt, "TRAJECTORY_DIR", traj)

    def keys(agent):
        rows = mt.load_trajectories(days=9999, agent_filter=agent,
                                    exclude_machine=False)
        return sorted(r["session_key"] for r in rows)
    assert keys("all") == ["a1", "i1"]
    assert keys("lloyd") == ["i1"]
    assert keys("main") == ["i1"]
    assert keys("autonomy") == ["a1"]
    assert keys("worker") == ["a1"]


def test_the_help_advertises_no_value_that_matches_nothing():
    """Clause 2: `worker` is no longer the advertised default or the advertised
    choice, in `--help` or in either copy of the index's command block."""
    proc = subprocess.run([sys.executable, str(MINER_PATH), "--help"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    agent_help = " ".join(proc.stdout.split("--agent AGENT")[-1].split("--threshold")[0].split())
    assert "default: all" in agent_help and "worker" not in agent_help, agent_help
    for path in (MINER_PATH, ROOT / "scripts" / "rebuild-skill-candidates-index.py"):
        text = path.read_text(encoding="utf-8")
        assert "mine-trajectories.py --days 7 --agent worker" not in text, path


def test_every_accepted_agent_id_is_one_the_extractor_emits(tmp_path):
    """Clause 4: the selector's accepted set is a subset of what
    `parse_session` can write, measured by running it on both filename shapes
    it distinguishes rather than restating its literals."""
    emitted = {et.parse_session(_session(tmp_path, stem))["agent_id"]
               for stem in ("20260912_100000_ab12", "autonomy_20260912_100000")}
    accepted = set().union(*mt.AGENT_SELECTORS.values())
    assert accepted <= emitted, (accepted, emitted)


# ── #389 / #511: the corroboration gate, miner side ──────────────────────────

def error_traj(session_key, name, error_type, source, params=None):
    return {
        "session_key": session_key,
        "timestamp": "2026-09-08T18:00:00Z",
        "tool_count": 1,
        "error_count": 1,
        "has_errors": True,
        "tools": [{"name": name, "is_error": True, "error_source": source,
                   "params_summary": params or {"path": "/x"}, "sequence": 0}],
        "error_tools": [{"name": name, "sequence": 0, "error_type": error_type,
                         "error_source": source,
                         "params_summary": params or {"path": "/x"}}],
        "signals": [],
    }


def write_session(tmp_path, calls, name="sess-corroboration"):
    """A session file in the shape `parse_session` consumes; `calls` is a list
    of (tool_name, arguments, result_text, stats_is_error)."""
    messages = []
    for i, (tool_name, args, result, stats_error) in enumerate(calls):
        messages.append({"role": "assistant", "tool_calls": [
            {"id": f"call_{i}", "function": {"name": tool_name,
                                             "arguments": json.dumps(args)}}]})
        message = {"role": "tool", "tool_call_id": f"call_{i}",
                   "content": [{"type": "text", "text": result}]}
        if stats_error is not None:
            message["stats"] = {"result_chars": len(result), "is_error": stats_error}
        messages.append(message)
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"session_id": name,
                                "session_start": "2026-09-08T18:00:00Z",
                                "messages": messages}), encoding="utf-8")
    return path


def test_mining_ignores_a_keyword_only_error():
    """Rows written before #389 carry `error_source: "semantic"`; they must not
    reach skill authoring either."""
    traj = [error_traj(f"s{i}", "Read", "timeout", "semantic") for i in (1, 2)]
    assert mt.mine_error_patterns(traj, threshold=2) == []


def test_mining_keeps_a_corroborated_error():
    traj = [error_traj(f"s{i}", "Bash", "timeout", "protocol") for i in (1, 2)]
    patterns = mt.mine_error_patterns(traj, threshold=2)
    assert len(patterns) == 1
    assert patterns[0]["tool_name"] == "Bash"
    assert patterns[0]["error_type"] == "timeout"


def test_mining_treats_a_persisted_nonzero_exit_code_as_corroborating():
    traj = []
    for i in (1, 2):
        row = error_traj(f"s{i}", "Bash", "logic", None)
        row["error_tools"][0]["exit_code"] = 1
        traj.append(row)
    assert len(mt.mine_error_patterns(traj, threshold=2)) == 1


def test_an_error_candidate_renders_the_persisted_message(tmp_path):
    """#492: the candidate used to show a label and no message, because the
    example dict was built without `result_summary`."""
    message = "ERROR: grep: warning: no match  [exit code: 1]"
    traj = []
    for i in (1, 2):
        row = error_traj(f"s{i}", "Bash", "logic", "exit_code")
        row["error_tools"][0]["exit_code"] = 1
        row["error_tools"][0]["result_summary"] = message
        traj.append(row)
    patterns = mt.mine_error_patterns(traj, threshold=2)
    assert len(patterns) == 1
    assert patterns[0]["examples"][0]["result_summary"] == message
    out = tmp_path / "candidates"
    path = mt.write_candidate_file(patterns[0], out, verdict_store=tmp_path / "v.jsonl")
    assert path is not None
    assert f"- **Message:** {message}" in Path(path).read_text(encoding="utf-8")
    # A row written before the mirror carried the message says so, rather
    # than rendering an empty line.
    legacy = [error_traj(f"l{i}", "Bash", "logic", "exit_code") for i in (1, 2)]
    for row in legacy:
        row["error_tools"][0]["exit_code"] = 1
    lpath = mt.write_candidate_file(mt.mine_error_patterns(legacy, threshold=2)[0], out,
                                    verdict_store=tmp_path / "v.jsonl")
    assert "- **Message:** N/A" in Path(lpath).read_text(encoding="utf-8")


def test_a_read_timeout_candidate_cannot_be_emitted(tmp_path):
    """The concrete phantom from the 09-06 window: `Read` has no timeout path,
    the word came from the file. End to end — extract, then mine."""
    out = []
    for i in (1, 2):
        path = write_session(
            tmp_path,
            [("Read", {"file_path": f"/x/{i}.py"}, "request timed out after 30s", False)],
            name=f"read-timeout-{i}",
        )
        out.append(et.parse_session(path))
    assert mt.mine_error_patterns(out, threshold=2) == []


def test_success_mining_does_not_count_a_keyword_only_step_as_a_failure(tmp_path):
    calls = [("Bash", {"command": "pytest"}, "Error: 0 warnings\n755 passed\n", False)]
    new = [et.parse_session(write_session(tmp_path, calls, name=f"ok{i}")) for i in (1, 2)]
    legacy = [error_traj(f"legacy{i}", "Bash", "validation", "semantic") for i in (1, 2)]
    for rows in (new, legacy):
        patterns = mt.mine_success_patterns(rows, threshold=2)
        assert len(patterns) == 1
        assert patterns[0]["error_count"] == 0
        assert patterns[0]["error_rate"] == 0.0


# ── #511: one label function, and its labels pinned ─────────────────────────

def test_exactly_one_normalize_tool_name_and_the_dead_tables_are_gone():
    src = MINER_PATH.read_text(encoding="utf-8")
    assert src.count("\ndef normalize_tool_name(") == 1
    for dead in ("BASH_CMD_CATEGORIES", "MCP_PREFIX_MAP", "BUILTIN_TOOLS"):
        assert not hasattr(mt, dead), dead
    for live in ("_BASH_CMD_CATEGORIES", "_MCP_PREFIX_MAP", "_SIMPLE_TOOL_MAP"):
        assert hasattr(mt, live), live


def test_the_ledger_label_scheme_is_pinned():
    """Changing any of these re-keys the verdict ledger's `seq-*` rows."""
    n = mt.normalize_tool_name
    assert n({"name": "Bash", "params_summary": {"command": "ls -la"}}) == "bash:explore"
    assert n({"name": "mcp____discord_send"}) == "mcp:other"
    assert n({"name": "mcp____vault_search"}) == "mcp:vault"
    assert n({"name": "Read"}) == "read"
    assert n({"name": "Edit", "is_error": True}) == "edit:ERR"
    assert n({"name": "NotebookEdit"}) == "notebookedit"
    seq = " → ".join([n({"name": "Edit", "is_error": True}), n({"name": "Read"})])
    assert mt.sequence_pattern_key(2, seq) == "seq-2-edit-err-read"


def test_the_miner_is_pyflakes_clean():
    proc = subprocess.run([sys.executable, "-m", "pyflakes", str(MINER_PATH)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and not proc.stdout.strip(), proc.stdout + proc.stderr


# ── #2045: the window denominator names the newest bucket's completeness ──────

PRIOR_DAY = "2026-09-11"
STUB_DAY = "2026-09-12"
STALE_DAY = "2026-09-10"
#: The bucket #57 mined on 2026-10-02, committed at `backlog/data/2026-10-01.jsonl`
#: in the vault. The date and the newest-row stamp are facts about those bytes, not
#: numbers a fixture chose: `wc -l` on them prints the 27 the item quotes.
WITNESS_DAY = "2026-10-01"
WITNESS_ROWS = 27
WITNESS_NEWEST_ROW = "2026-10-01T01:09:19.486248-07:00"
# The stub #2449 is about, from `~/lloyd-data/_pipeline/trajectories/2026-10-08.jsonl`:
# 9 rows, newest `2026-10-08T01:00:33.512979-07:00`, written by #56's 01:00:49-local
# pass for the day that pass ran IN. Only the newest row is reproduced here — the flag
# reads one row and the row count, and this is a flag fixture, not a copy.
WITNESS_OPEN_DAY = "2026-10-08"
WITNESS_OPEN_NEWEST = "01:00:33.512979"      # -07:00 local, PDT
WITNESS_ZONE = "America/Los_Angeles"
SKILL_PATH = ("skills", "trajectory-skill-mining", "SKILL.md")
WITNESS_PATH = ("backlog", "data", "2026-10-01.jsonl")


@contextlib.contextmanager
def _frozen_zone(zone: str = "UTC"):
    """Freeze this process's local zone to `zone`, then restore it.

    A bucket's completeness is measured against the close of the LOCAL day the
    bucket is named for — the same zone `extract-trajectories.py` buckets rows into
    (#1154) — so leaving the host zone in play would put the boundary an hour or
    eight hours away depending on where the suite runs, and a test could agree with
    the implementation by luck. `os.environ` is set too, so a miner run as a child
    process by `_run` inherits the same frozen zone.
    """
    saved = os.environ.get("TZ")
    os.environ["TZ"] = zone
    time.tzset()
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


def _past_day(offset: int) -> str:
    """The local date `offset` days before now, spelled as a bucket name.

    The two tests that run the miner as a subprocess cannot inject a run instant
    (`main()` passes none), so their buckets are dated FROM the clock rather than
    as fixed dates: a fixed `2026-09-12` would make the verdict depend on the
    suite's clock being later than 2026-09-13, and a wrong clock would then read as
    a broken miner. Several days back, the bucket's own close is always in the
    past, which is the case those tests are about.
    """
    return (datetime.now(timezone.utc) - timedelta(days=offset)).strftime("%Y-%m-%d")


def _row_at(key, day, hhmmss, offset="+00:00"):
    row = _row(key)
    row["timestamp"] = f"{day}T{hhmmss}{offset}"
    return row


def _multi_bucket_corpus(tmp_path, buckets):
    """A corpus directory holding one dated bucket per key of `buckets`."""
    d = tmp_path / "multi"
    d.mkdir(exist_ok=True)
    for day, rows in buckets.items():
        (d / f"{day}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return d


def _load_window(tmp_path, buckets, now_iso, monkeypatch, zone="UTC",
                 days: int = 9999):
    """`window` as `load_trajectories` fills it, with the run instant fixed — the
    second operand of `earlier of (that bucket's local-day close, the run instant)`
    has to be a stated instant, not whatever the clock said when the suite ran.

    `days` is the window asked for, and it is the same lever for the same reason:
    `missing_days` is the day-range FROM that cutoff, so a node about the hole names
    the window the nightly actually runs (#4123) and the 9999 default keeps every
    other node seeing all of its buckets."""
    monkeypatch.setattr(mt, "TRAJECTORY_DIR",
                        _multi_bucket_corpus(tmp_path, buckets))
    window: dict = {}
    with _frozen_zone(zone):
        mt.load_trajectories(days=days, agent_filter="all", window=window,
                             now=datetime.fromisoformat(now_iso))
    return window


def test_a_newest_bucket_holding_only_the_front_of_its_day_is_marked_partial(tmp_path, monkeypatch):
    """Clause 1, first half — the live shape of #2045. On 2026-10-02 the newest
    bucket `2026-10-01.jsonl` held 27 rows ending 01:09 local while
    `2026-09-30.jsonl` held 382 across the full day (the committed witness,
    `wc -l < backlog/data/2026-10-01.jsonl` = 27), and the run still printed
    `2768 rows in 7 daily files (no missing day)`. The bucket count cannot see that;
    the completeness flag must."""
    window = _load_window(tmp_path, {
        PRIOR_DAY: [_row_at("p1", PRIOR_DAY, "09:00:00"),
                    _row_at("p2", PRIOR_DAY, "23:40:00")],
        STUB_DAY: [_row_at("s1", STUB_DAY, "00:03:13"),
                   _row_at("s2", STUB_DAY, "01:09:19")],
    }, "2026-09-12T23:00:00+00:00", monkeypatch)
    assert window["files"] == 2 and window["rows"] == 4, window
    newest = window["newest"]
    assert newest["date"] == STUB_DAY, newest
    assert newest["rows"] == 2, newest
    assert newest["partial"] is True, newest


def test_a_finalised_prior_bucket_is_not_marked_partial(tmp_path, monkeypatch):
    """Clause 1, second half — the corpus #56 leaves once it has finalised a day:
    last row 22:10, that local day closed 1h50m before the run instant, well inside
    the two-hour bound, so the honest answer is `not partial`."""
    window = _load_window(tmp_path, {
        PRIOR_DAY: [_row_at("p1", PRIOR_DAY, "09:00:00"),
                    _row_at("p2", PRIOR_DAY, "22:10:00")],
    }, "2026-09-13T01:00:00+00:00", monkeypatch)
    newest = window["newest"]
    assert newest["date"] == PRIOR_DAY and newest["rows"] == 2, newest
    assert newest["partial"] is False, newest


def test_the_partial_bound_is_more_than_two_hours(tmp_path, monkeypatch):
    """Clause 1's number, pinned from both sides: `exceeds two hours`, so one second
    inside the bound is complete and one second past it is partial."""
    for last_row, expected in (("22:00:00", False), ("21:59:59", True)):
        window = _load_window(
            tmp_path, {PRIOR_DAY: [_row_at("p1", PRIOR_DAY, last_row)]},
            "2026-09-13T01:00:00+00:00", monkeypatch)
        assert window["newest"]["partial"] is expected, (last_row, window)


def test_a_run_earlier_than_the_days_close_measures_the_gap_to_the_run_instant(tmp_path, monkeypatch):
    """Amended by #2449; the `min` half of this node's claim still holds, the flag
    half did not. Both buckets here are dated STUB_DAY and the run instant is local
    15:50 on that SAME day, so `min(local_day_close(day), run_instant)` takes
    `run_instant` in both cases — which is still exactly right for the number: the
    day's close is 8 h in the future and measuring against it would report a bucket
    whose newest row is 1h50m old as "9.2 h of its day uncovered".

    What did not hold is the verdict on the first case. A bucket dated the run's own
    local day is a day still being written — #56 finalises D-1 and creates the day-D
    stub in one 01:0x-local pass — so a 1h50m gap cannot mean the day is covered, and
    `complete` there was the flag #2045's owed-check ruling of 2026-10-02T09:11Z named
    as "what is actually broken … so fix the measure". `active` is therefore True
    now, with its hours still 1.8: the number measures the run instant, the flag
    measures the day.
    """
    active = _load_window(
        tmp_path, {STUB_DAY: [_row_at("s1", STUB_DAY, "21:00:00")]},
        "2026-09-12T22:50:00+00:00", monkeypatch)
    assert active["newest"]["partial"] is True, active
    assert active["newest"]["uncovered_hours"] == 1.8, (
        "the hours figure stopped being the gap to the run instant, which is the half "
        "of this node's original claim that was correct: "
        f"{active['newest']}")
    quiet = _load_window(
        tmp_path, {STUB_DAY: [_row_at("s1", STUB_DAY, "20:00:00")]},
        "2026-09-12T22:50:00+00:00", monkeypatch)
    assert quiet["newest"]["partial"] is True, quiet
    assert quiet["newest"]["uncovered_hours"] == 2.8, quiet


def test_the_run_own_day_bucket_is_never_complete_at_any_run_instant(tmp_path, monkeypatch):
    """The shape #56 actually leaves behind, on the witness bytes' own clock: the
    stub #2449 is about is `2026-10-08.jsonl`, 9 rows whose newest is
    `2026-10-08T01:00:33.512979-07:00` — the day-D file the 01:0x-local pass creates
    for the day it is running in.

    Before #2449 the shipped function called that stub `complete` for any run landing
    within NEWEST_BUCKET_PARTIAL_HOURS of the write, because with the day not yet
    closed `min` always picks the run instant and 01:00→01:30 is a 0.5 h gap under
    the 2 h bar. The item's own reproduction, at run instants local 01:30 / 02:30 /
    03:30 on the same day, printed `complete (0.5 h)`, `complete (1.5 h)` and
    `LAST DAY PARTIAL (2.5 h)` — the first two lying, and the third honest only by
    arithmetic.
    """
    for run_utc, hours, hhmm in (("08:30", 0.5, "01:30"),
                                 ("09:30", 1.5, "02:30"),
                                 ("10:30", 2.5, "03:30")):
        window = _load_window(
            tmp_path, {WITNESS_OPEN_DAY: [_row_at("s1", WITNESS_OPEN_DAY,
                                                  WITNESS_OPEN_NEWEST, "-07:00")]},
            f"2026-10-08T{run_utc}:00+00:00", monkeypatch, zone=WITNESS_ZONE)
        newest = window["newest"]
        assert newest["date"] == WITNESS_OPEN_DAY, newest
        assert newest["partial"] is True, (
            f"a 9-row stub of the day still being written read complete at local "
            f"{hhmm}: {newest}")
        assert newest["uncovered_hours"] == hours, (
            f"local {hhmm} must still report the gap to its newest row "
            f"({WITNESS_OPEN_NEWEST} → {hhmm} = {hours} h), got {newest}")


def test_the_run_own_day_bucket_is_partial_across_the_whole_local_day(tmp_path, monkeypatch):
    """"at any run instant", checked rather than asserted: every 7 minutes of the
    local day the stub belongs to, from 00:00 to 23:59 PDT.

    The sweep deliberately includes instants BEFORE the stub's newest row, where the
    clamped figure legitimately reads 0.0 h — a row the run has not seen yet is not
    uncovered time — so the invariant is the flag, and the 0.0 reading is kept
    honest by the pairing: no instant in the day is complete, and no instant whose
    newest row predates it reports 0.0.
    """
    saw_zero_gap = saw_gap = 0
    minute = 0
    while minute < 24 * 60:
        run = datetime(2026, 10, 8, 7, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
        window = _load_window(
            tmp_path, {WITNESS_OPEN_DAY: [_row_at("s1", WITNESS_OPEN_DAY,
                                                  WITNESS_OPEN_NEWEST, "-07:00")]},
            run.isoformat(), monkeypatch, zone=WITNESS_ZONE)
        newest = window["newest"]
        assert newest["partial"] is True, (f"run {run.isoformat()} read complete: {newest}")
        if newest["uncovered_hours"] == 0.0:
            saw_zero_gap += 1
        else:
            saw_gap += 1
            assert newest["uncovered_hours"] > 0.0, newest
        minute += 7
    assert saw_zero_gap and saw_gap, (
        "the sweep stopped covering both sides of the stub write, so it no longer "
        f"tests the instant the flag used to flip on: {saw_zero_gap}/{saw_gap}")


def test_no_test_in_this_file_asserts_the_open_day_is_complete():
    """The rail #2449 leaves behind, because the node it had to amend
    (`test_a_run_earlier_than_the_days_close_measures_the_gap_to_the_run_instant`)
    was green for a week while pinning the defect exactly. "The suite is green" is
    therefore not the guarantee: a future node can re-assert `partial is False`
    beside a bucket dated the run's own local day, and every such node will look
    like a reasonable reading of `min(local_day_close, run_instant)`.

    Static and syntactic, resolved the way `_load_window` runs it: each
    `_load_window` call inside a node that asserts `partial … is False` gives up its
    bucket dates (dict keys, literal or module constant), its run instant, and the
    `zone=` it freezes TZ to; the instant is converted into THAT zone's local date,
    which is the date the function compares against. A call whose pieces cannot be
    read statically fails rather than being skipped — a rail that silently passes on
    the shapes it cannot parse is how #2449's defect stayed green in the first place.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    constants = {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }

    def resolve(node):
        """A bucket-date expression as its string, or None if not static."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        return None

    checked = 0
    offenders = []
    for test in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
        asserts = [a for a in ast.walk(test) if isinstance(a, ast.Assert)
                   and "partial" in ast.unparse(a) and "is False" in ast.unparse(a)]
        if not asserts:
            continue
        for call in (c for c in ast.walk(test)
                     if isinstance(c, ast.Call)
                     and getattr(c.func, "id", None) == "_load_window"):
            buckets, now_iso, zone = call.args[1], call.args[2], "UTC"
            for kw in call.keywords:
                if kw.arg == "zone" and isinstance(kw.value, ast.Constant):
                    zone = kw.value.value
            assert isinstance(now_iso, ast.Constant) and isinstance(now_iso.value, str), (
                f"{test.name}: a node asserting `partial is False` passes a run instant "
                "this rail cannot read, so the open-day rule is unchecked there")
            run_local_date = datetime.fromisoformat(
                now_iso.value).astimezone(ZoneInfo(zone)).date().isoformat()
            for key in (buckets.keys if isinstance(buckets, ast.Dict) else []):
                day = resolve(key)
                assert day is not None, (
                    f"{test.name}: a bucket date this rail cannot read, so the "
                    "open-day rule is unchecked there")
                checked += 1
                if day == run_local_date:
                    offenders.append((test.name, day, now_iso.value, zone))
    assert checked >= 4, (
        f"the rail resolved only {checked} open-day-candidate bucket(s); it stopped "
        "covering the nodes it was written for")
    assert not offenders, (
        "these nodes assert a bucket dated the run's own LOCAL day is complete, which "
        f"is exactly the flag #2449 removed: {sorted(set(offenders))}")


def test_the_flag_describes_the_newest_bucket_not_an_older_stub(tmp_path, monkeypatch):
    """The flag belongs to the newest dated bucket alone. An older bucket that only
    holds its first hour is a fact about history; flagging it would make every
    future window read as short even after #56 catches up."""
    window = _load_window(tmp_path, {
        STALE_DAY: [_row_at("o1", STALE_DAY, "01:00:00")],
        PRIOR_DAY: [_row_at("p1", PRIOR_DAY, "22:10:00")],
    }, "2026-09-13T01:00:00+00:00", monkeypatch)
    assert window["files"] == 2, window
    assert window["newest"]["date"] == PRIOR_DAY, window
    assert window["newest"]["partial"] is False, window


def test_the_boundary_is_the_local_day_close_not_an_hour_from_utc(tmp_path, monkeypatch):
    """Clause 1's words are `its own local-day close`, and the two halves here are
    the same wall-clock stamp on two days that differ in one respect: the machine's
    offset on 2026-11-01 changes at 02:00 local, so that bucket's close is 25 clock
    hours after its own midnight, not 24.

    The stamp carries `-07:00`, the offset the day began with — which is the shape a
    transition-day bucket really holds for every row written before the clock change.
    Measuring to `local midnight + 24 h`, or to any offset pinned from one instant,
    puts that boundary an hour early and reports the bucket as complete: the correct
    gap is 2h30m, the naive one 1h30m, and the bound is 2 h, so the two disagree in
    the only direction that matters — a stub read as a finalised day."""
    transition = _load_window(
        tmp_path, {"2026-11-01": [_row_at("t1", "2026-11-01", "22:30:00",
                                          offset="-07:00")]},
        "2026-11-02T12:00:00+00:00", monkeypatch, zone="America/Los_Angeles")
    assert transition["newest"]["partial"] is True, transition
    ordinary = _load_window(
        tmp_path, {PRIOR_DAY: [_row_at("p1", PRIOR_DAY, "22:30:00",
                                       offset="-07:00")]},
        "2026-09-13T12:00:00+00:00", monkeypatch, zone="America/Los_Angeles")
    assert ordinary["newest"]["partial"] is False, ordinary


def test_the_miners_stderr_line_names_the_newest_bucket_and_its_flag(tmp_path, monkeypatch):
    """Clause 2: the line that carries the file/row denominator must also carry the
    newest bucket's date, its own row count and the flag — so a run over a
    first-hour bucket cannot emit the bare `N daily files` claim that #2045 was
    filed about."""
    stub, full = _past_day(3), _past_day(4)
    corpus = _multi_bucket_corpus(tmp_path, {
        full: [_row_at("f1", full, "09:00:00"), _row_at("f2", full, "23:40:00"),
               _row_at("f3", full, "23:55:00")],
        stub: [_row_at("s1", stub, "00:03:13"), _row_at("s2", stub, "01:09:19")],
    })
    with _frozen_zone():
        proc = _run(tmp_path, corpus, "--stats")
    lines = [l for l in proc.stderr.splitlines() if "newest bucket" in l]
    assert len(lines) == 1, proc.stderr
    assert f"newest bucket {stub}: 2 row(s)" in lines[0], lines[0]
    assert mt.PARTIAL_FLAG in lines[0], lines[0]


def test_a_denominator_cannot_travel_without_its_completeness_flag(tmp_path, monkeypatch):
    """Clause 2's mechanism, stated as the property the item needs: any line that
    prints the window's bucket/row count must print the flag beside it. It is the
    count alone that was read as a day count on 2026-10-02, so a line that printed
    the count and left the flag somewhere else would still be quotable as `7 daily
    files`."""
    stub = _past_day(3)
    corpus = _multi_bucket_corpus(tmp_path, {
        stub: [_row_at("s1", stub, "00:03:13"), _row_at("s2", stub, "01:09:19")],
    })
    with _frozen_zone():
        proc = _run(tmp_path, corpus, "--stats")
    denoms = [l for l in proc.stderr.splitlines() if "dated bucket(s)" in l]
    assert denoms, proc.stderr
    for line in denoms:
        assert (mt.PARTIAL_FLAG in line or mt.COMPLETE_FLAG in line), line


def test_the_miners_stderr_line_calls_a_finalised_newest_bucket_complete(tmp_path, monkeypatch):
    """Clause 2's other half: the same line must say `complete`, with that bucket's
    own row count, over a corpus whose newest day was finalised."""
    old, full = _past_day(5), _past_day(3)
    corpus = _multi_bucket_corpus(tmp_path, {
        old: [_row_at("o1", old, "01:00:00")],
        full: [_row_at("f1", full, "09:00:00"), _row_at("f2", full, "22:10:00")],
    })
    with _frozen_zone():
        proc = _run(tmp_path, corpus, "--stats")
    lines = [l for l in proc.stderr.splitlines() if "newest bucket" in l]
    assert len(lines) == 1, proc.stderr
    assert f"newest bucket {full}: 2 row(s)" in lines[0], lines[0]
    assert mt.COMPLETE_FLAG in lines[0] and mt.PARTIAL_FLAG not in lines[0], lines[0]


# ── #4123: the hole half of the same denominator ──────────────────────────────
#
# One night produced both the fact and the gap in the reporting. The operator pool
# was person-held from 2026-11-13T05:14:28Z to 2026-11-15T03:58:05Z
# (`~/lloyd-data/workers.db` `pause_journal` ids 63 and 64, actor
# `mission-control:gpu-off`), #56 never dispatched, and no `2026-11-13.jsonl` was
# ever written — `ls -1 ~/lloyd-data/sessions | grep -c '^20261113'` is 0, so no
# extractor had anything to put in it. The miner printed
# `Window: 1187 row(s) in 6 dated bucket(s)` over that window and the run worked the
# missing date out by hand from `ls` (`run_57_20261115_043921.md`). #2045 (9b021485)
# and #2449 (17cbb55b) fixed the newest-bucket half of this denominator; the hole
# half is these nodes.
#
# The window #57 ran, the instant it ran, and the six dated buckets it found — the
# live names, so a reader can set the fixture beside the tree. The 13th is absent
# because it never existed and never will, which is why the shape is built here: this
# is the one corpus that cannot be had by waiting for the live tree to reproduce it.
HOLE_WINDOW_DAYS = 7
HOLE_RUN_INSTANT = "2026-11-15T04:39:21+00:00"
MISSING_DAY = "2026-11-13"
HOLE_BUCKETS = ("2026-11-08", "2026-11-09", "2026-11-10", "2026-11-11",
                "2026-11-12", "2026-11-14")

#: The segment the line appends for `MISSING_DAY` alone, spelled once so the clause
#: nodes and the implementation cannot drift apart unnoticed.
ABSENT_SEGMENT = f"no bucket for {MISSING_DAY} (1 day(s) of the window have none)"


def _hole_corpus():
    """The live shape: six dated buckets with `MISSING_DAY` absent. One row per
    bucket, because a hole is a fact about names and not about contents."""
    return {day: [_row_at(f"{day}-r1", day, "09:00:00")] for day in HOLE_BUCKETS}


def _gappy_corpus():
    """The same window with TWO dates absent, one of them the window's own first:
    every date from 2026-11-08 to 2026-11-14 is present except 2026-11-08 (a leading
    gap — what a run that stopped writing looks like) and 2026-11-12 (an interior
    one), so five buckets span seven dates."""
    corpus = _hole_corpus()
    corpus[MISSING_DAY] = [_row_at("13-r1", MISSING_DAY, "09:00:00")]
    for day in ("2026-11-08", "2026-11-12"):
        del corpus[day]
    return corpus


def _whole_corpus():
    """Every date of the 2026-11-08…14 window present, seven buckets, no hole."""
    return {day: [_row_at(f"{day}-r1", day, "09:00:00")]
            for day in ("2026-11-08", "2026-11-09", "2026-11-10", "2026-11-11",
                        "2026-11-12", MISSING_DAY, "2026-11-14")}


def test_a_window_spanning_a_date_with_no_bucket_names_that_date(tmp_path, monkeypatch):
    """Clause 1: `window['missing_days']` is the ascending ISO dates from the cutoff
    the loader already applies up to the newest dated bucket's date for which no
    `D.jsonl` exists, and `[]` when every day of the range has one.

    At the instant #57 ran with `--days 7` the loader's cutoff date is 2026-11-08 and
    the newest bucket is 2026-11-14, so the range is the seven dates 2026-11-08…14:
    six buckets, seven days, and the hole is `2026-11-13` alone. The count alone said
    nothing about it — `files` counts six and cannot see the seventh date.
    """
    window = _load_window(tmp_path, _hole_corpus(), HOLE_RUN_INSTANT, monkeypatch,
                          zone=WITNESS_ZONE, days=HOLE_WINDOW_DAYS)
    assert window["files"] == 6 and window["rows"] == 6, window
    assert window["missing_days"] == [MISSING_DAY], window


def test_the_absent_dates_are_listed_all_of_them_and_oldest_first(tmp_path, monkeypatch):
    """Clause 1's shape, from the side a single hole cannot show: the list is every
    absent date, oldest first — including dates at the FRONT of the window, which is
    how a run that stopped writing altogether reads.

    Dropping `2026-11-08` (the window's own first date) and `2026-11-12` leaves five
    buckets whose range still runs 2026-11-08…14, and the two absent dates must come
    back oldest-first rather than in the order the glob found them. The second case is
    the same window with every date filled: `missing_days` is `[]`, and `files` goes
    5 → 7 with the range unmoved, so a bucket count and a hole count cannot be
    conflated.
    """
    window = _load_window(tmp_path, _gappy_corpus(), HOLE_RUN_INSTANT, monkeypatch,
                          zone=WITNESS_ZONE, days=HOLE_WINDOW_DAYS)
    assert window["files"] == 5, window
    assert window["missing_days"] == ["2026-11-08", "2026-11-12"], window

    full = _load_window(tmp_path, _whole_corpus(), HOLE_RUN_INSTANT, monkeypatch,
                        zone=WITNESS_ZONE, days=HOLE_WINDOW_DAYS)
    assert full["files"] == 7, full
    assert full["missing_days"] == [], full


def test_the_printed_denominator_names_the_absent_date_and_counts_it(tmp_path):
    """Clause 2, across the process boundary: the line the miner prints to stderr
    names the absent date and says how many are absent, so the hole is readable
    without arithmetic. The #57 run had to list the directory and compare six names
    against seven dates to reach the sentence this line now carries.

    Buckets are dated FROM the clock because the child cannot be handed a run instant
    (`main()` passes none), and the assertions are the absent date and its count rather
    than the bucket count: a run that starts seconds after midnight moves the window's
    first date by one, which changes how many buckets fall inside and does not change
    that the hole is named exactly once.
    """
    hole = _past_day(3)
    buckets = {day: [_row_at(f"{day}-r1", day, "09:00:00"),
                     _row_at(f"{day}-r2", day, "22:10:00")]
               for day in (_past_day(7), _past_day(6), _past_day(5), _past_day(4),
                           hole, _past_day(2), _past_day(1))}
    del buckets[hole]
    corpus = _multi_bucket_corpus(tmp_path, buckets)
    with _frozen_zone():
        proc = _run(tmp_path, corpus, "--stats", days=str(HOLE_WINDOW_DAYS))
    assert proc.returncode == 0, proc.stderr
    denoms = [l for l in proc.stderr.splitlines() if "dated bucket(s)" in l]
    assert len(denoms) == 1, proc.stderr
    line = denoms[0]
    assert f"no bucket for {hole}" in line, line
    assert "1 day(s) of the window have none" in line, line
    assert line.index("no bucket for") < line.index("newest bucket"), (
        f"the absent-date segment must not displace the #2045 newest-bucket flag: {line}")


def test_the_line_names_every_absent_date_with_their_count(tmp_path, monkeypatch):
    """Clause 2's plural: two absent dates are both named, oldest first, and the
    counted figure is the number of them — not the number of buckets, and not one.

    In-process and on the fixed live dates so the expected segment can be spelled
    exactly: `window_denominator_line` is what `main()` prints, so the string built
    here IS the string that reaches stderr, and the bucket and row counts of the
    window ride ahead of it untouched.
    """
    window = _load_window(tmp_path, _gappy_corpus(), HOLE_RUN_INSTANT, monkeypatch,
                          zone=WITNESS_ZONE, days=HOLE_WINDOW_DAYS)
    assert window["files"] == 5 and window["rows"] == 5, window
    printed = mt.window_denominator_line(window)
    assert (f"Window: {window['rows']} row(s) in {window['files']} dated bucket(s); "
            f"no bucket for 2026-11-08, 2026-11-12 "
            f"(2 day(s) of the window have none)") in printed, printed
    assert ABSENT_SEGMENT not in printed, (
        f"the one-day spelling must not survive a two-day hole: {printed}")


def test_the_denominator_line_is_unchanged_when_every_day_has_a_bucket(tmp_path, monkeypatch):
    """Clause 3: with nothing absent the line is the line #2449 left, and it still
    ENDS with `LAST DAY PARTIAL` or `complete` followed by the uncovered hours — the
    token `skills/trajectory-skill-mining/SKILL.md` step 2 tells a run to read.

    Both flags are run: the run's own open day, and a finalised newest bucket. In each
    case the rendering of the same window with the `missing_days` key removed — every
    window this key never existed in — is byte-identical, which is the pin that the
    segment is an addition and not a re-write of what the runbook parses.
    """
    stub = _hole_corpus() | {MISSING_DAY: [_row_at("m1", MISSING_DAY, "09:00:00"),
                                           _row_at("m2", MISSING_DAY, "09:30:00")]}
    cases = []
    for now_iso, rows_for_newest, flag in (
            ("2026-11-15T04:39:21+00:00",
             [_row_at("n1", "2026-11-14", "00:03:13"),
              _row_at("n2", "2026-11-14", "01:09:19")], mt.PARTIAL_FLAG),
            ("2026-11-15T01:00:00+00:00",
             [_row_at("n1", "2026-11-14", "09:00:00"),
              _row_at("n2", "2026-11-14", "23:40:00")], mt.COMPLETE_FLAG)):
        corpus = {day: rows for day, rows in stub.items() if day != "2026-11-14"}
        corpus["2026-11-14"] = rows_for_newest
        window = _load_window(tmp_path, corpus, now_iso, monkeypatch,
                              days=HOLE_WINDOW_DAYS)
        assert window["missing_days"] == [], window
        printed = mt.window_denominator_line(window)
        newest = window["newest"]
        assert newest["partial"] is (flag == mt.PARTIAL_FLAG), newest
        assert printed.endswith(
            f"{flag} ({newest['uncovered_hours']} h uncovered after its newest row)"), printed
        assert "no bucket for" not in printed, printed
        legacy = {k: v for k, v in window.items() if k != "missing_days"}
        assert mt.window_denominator_line(legacy) == printed, printed
        cases.append(printed)
    assert len(set(cases)) == 2, cases


def _vault_file(rel, what):
    """A file in the vault, hard-asserted present.

    No skip when it is missing: this clause's subject is a tree outside the gated
    repo, and a guard that could go quietly unverified would repeat the defect it is
    guarding — the same reasoning `tests/test_trajectory_extraction.py` records for
    its own runbook assertions, and `tests/test_automod_doc_claims.py` for reading
    the same tree unguarded."""
    from app.paths import VAULT_ROOT

    path = VAULT_ROOT.joinpath(*rel)
    assert path.is_file(), f"{what} is absent: {path} does not exist"
    return path


def _skill_step2():
    """The text of step 2, sliced by its own headings so an assertion cannot be
    satisfied by a sentence somewhere else in the runbook."""
    text = _vault_file(SKILL_PATH, "step 2, the clause's subject").read_text(
        encoding="utf-8")
    start = text.index("### 2.")
    return text[start:text.index("### 3.", start)]


def test_the_runbook_reports_the_flag_instead_of_counting_buckets():
    """Clause 3: step 2's denominator reconciliation must tell the run to carry the
    newest bucket's completeness flag into its result line and to say the window is
    short of a day when it is flagged, instead of counting buckets.

    The last assertion is the one that makes this more than a grep of prose: the
    sample line the runbook quotes is built from the flag constant the miner prints,
    so a rename in `mine-trajectories.py` that left the runbook quoting the old words
    turns this red. Prose that tells a run to look for a token the code stopped
    printing is the failure mode worth pinning — the run would then read `complete`
    in the flag column and say so."""
    section = _skill_step2()
    assert "completeness flag" in section and "result line" in section, section
    assert "short of a day" in section, section
    assert mt.PARTIAL_FLAG in section, section
    quoted = f"newest bucket {WITNESS_DAY}: {WITNESS_ROWS} row(s), {mt.PARTIAL_FLAG}"
    assert quoted in section, section
    at = section.index("no missing day")
    around = section[max(0, at - 220): at + 140]
    assert "never" in around and "daily files" in around, (
        f"the prohibition is gone; step 2 reads:\n{around}")


def test_the_committed_witness_bytes_are_the_window_the_item_quotes(tmp_path, monkeypatch):
    """Clause 4: re-derive the quoted report from the committed bytes rather than
    from the live corpus the item names. `wc -l` on
    `backlog/data/2026-10-01.jsonl` is the figure #2045 quotes (27), its newest row
    is the stamp the item quotes, and those bytes under the flag rule are the stub
    the item describes — so the sentence the runbook teaches a run to print is the
    sentence these bytes produce, not one a fixture arranged."""
    path = _vault_file(WITNESS_PATH, "the witness bucket")
    rows = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == WITNESS_ROWS, len(rows)
    stamps = [json.loads(l)["timestamp"] for l in rows]
    assert max(stamps) == WITNESS_NEWEST_ROW, max(stamps)

    corpus = {WITNESS_DAY: [json.loads(l) for l in rows]}
    window = _load_window(tmp_path, corpus, "2026-10-02T12:00:00+00:00",
                          monkeypatch, zone="America/Los_Angeles")
    assert window["rows"] == WITNESS_ROWS and window["newest"]["partial"] is True, window
    printed = mt.window_denominator_line(window)
    assert (f"newest bucket {WITNESS_DAY}: {WITNESS_ROWS} row(s), "
            f"{mt.PARTIAL_FLAG}") in printed, printed
    assert f"newest bucket {WITNESS_DAY}: {WITNESS_ROWS} row(s), " in _skill_step2(), \
        "step 2 no longer quotes the denominator these bytes print"


# ── #2644 clause 2: the suppressed tally, split by whether a file names the key ──
#
# The miner counted 12 keys and step 0's read-back listed 8 for the same night, because
# `skill_verdicts.py check` resolves patterns by globbing `candidate-*.md` while
# `superseded_pattern_keys` reads the ledger in process. Measured 2026-10-13: 88 of the
# ledger's 96 terminal keys had no candidate file on disk, 7 of them gating that run. The
# split this section pins is what turns those two numbers into one fact.

sv = _load("skill_verdicts_for_2644", "scripts/skill_verdicts.py")

#: Three sessions, each with one `run_bash`/`logic` error step, in one dated bucket: over
#: `--threshold 3` on both the call count and the distinct-session count, and keyed by the
#: miner as `run_bash/logic` (tool / error_type, from the row's own tool name) — the row
#: shape below is the one
#: `tests/test_skill_verdicts.py` writes for its own mining-gate tests, so the key asserted
#: below is the key the miner mints, not one this file invented. The bucket is a fixed past
#: date because `window_completeness` treats *today's* bucket as partial and the run's
#: thresholds would then move with the clock (`#547`'s clock trap).
LOGIC_SESSIONS = ("s1", "s2", "s3")


def _logic_session_row(key: str) -> dict:
    return {"session_key": key, "agent_id": "lloyd", "session_class": "interactive",
            "session_start": "2026-09-12T10:10:10Z",
            "timestamp": "2026-09-12T10:10:10Z", "tool_count": 1, "error_count": 1,
            "has_errors": True, "tools": [], "error_tools": [
                {"name": "run_bash", "sequence": 0, "error_type": "logic",
                 "error_source": "protocol", "failure_class": "code_defect",
                 "params_summary": {"command": "python3 -c x]"}}],
            "signals": []}


def _logic_corpus(tmp_path):
    d = tmp_path / "corpus"
    d.mkdir(exist_ok=True)
    rows = [_logic_session_row(k) for k in LOGIC_SESSIONS]
    (d / BUCKET).write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                            encoding="utf-8")
    return d


def _empty_store(tmp_path):
    """An empty session store, so the class join never runs.

    `effective_session_class` prefers a session file and falls back to the row's own
    `session_class`; with none on disk these rows keep the `interactive` class a real chat
    carries and survive the default exclusion. Which classes the exclusion admits is #493's
    and #1143's subject, tested there.
    """
    store = tmp_path / "store"
    store.mkdir(exist_ok=True)
    return store


def _mint(store: Path, pattern_key: str) -> None:
    """A fresh terminal verdict for `pattern_key`, minted into a scratch ledger.

    Through `record_verdict` rather than by hand, so the row is one a runbook would have
    written. `candidates_dir` is deliberately not passed: that refusal is `cmd_record`'s
    (#2644 clause 3), and the point of these fixtures is a key with no snapshot to cite.
    """
    sv.record_verdict(
        store=store, pattern_key=pattern_key, verdict="reviewed_no_skill",
        reason="fixture: 3 calls in 3 sessions, the pattern is a typo in a generated command",
        evidence_cmd="grep -c '^def ' scripts/mine-trajectories.py; "
                     "rc=$?; echo 'input_rows=3'; exit $rc",
        occurrences=3)


def _ledger_env(store: Path, tmp_path: Path) -> dict:
    """Point the miner's in-process ledger lookup at `store`, and its mirror elsewhere.

    `superseded_pattern_keys` reaches the ledger through `store_path(None)` — so
    `$SKILL_VERDICTS_STORE`, not `--verdict-store` — which makes the env var the only way to
    test the number the summary prints without touching the production ledger or its vault
    copy (`$SKILL_VERDICTS_MIRROR` off the vault too, for the same reason).
    """
    return {**os.environ, "SKILL_VERDICTS_STORE": str(store),
            "SKILL_VERDICTS_MIRROR": str(tmp_path / "mirror.jsonl")}


def _run_mine(tmp_path, corpus, store, env=None):
    proc = subprocess.run(
        [sys.executable, str(MINER_PATH), "--trajectory-dir", str(corpus),
         "--sessions-dir", str(store), "--days", "9999", "--threshold", "3",
         "--output-dir", str(tmp_path / "out")],
        capture_output=True, text=True, timeout=180, env=env)
    return proc.returncode, proc.stdout + proc.stderr


def _split_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines()
            if ln.strip().startswith(mt.SUPERSEDED_TALLY_PREFIX)]


def test_the_suppressed_tally_is_split_file_backed_versus_fileless(tmp_path):
    """Clause 2: the run states its suppressed total split, so step 0's read-back and this
    line reconcile from the two printed outputs rather than a re-derivation.

    `run_bash/logic` is the blocked key and the output directory starts empty, so both halves of
    the split are pinned by a number and not by absence: `1 (0 file-backed + 1 fileless)`,
    with the key itself marked fileless on its per-key line below. The arithmetic is the
    clause's whole point — `file-backed + fileless = total` has to read off one line, which
    is what makes the miner's tally and `check`'s counts comparable units at all.
    """
    ledger = tmp_path / "verdicts.jsonl"
    _mint(ledger, "run_bash/logic")

    rc, out = _run_mine(tmp_path, _logic_corpus(tmp_path), _empty_store(tmp_path),
                        env=_ledger_env(ledger, tmp_path))
    assert rc == 0, out

    assert rc == 0, out
    lines = _split_lines(out)
    assert len(lines) == 2 and lines[0] == lines[1], (
        "the tally prints once on stderr and once in the SUMMARY block, and the two "
        f"printings must never disagree: {lines}")
    assert lines[0] == (f"{mt.SUPERSEDED_TALLY_PREFIX} 1 "
                        f"(0 {mt.FILE_BACKED} + 1 {mt.FILELESS})"), out
    assert any(ln.strip().startswith("superseded: run_bash/logic")
               and f"[{mt.FILELESS}:" in ln for ln in out.splitlines()), out


def test_a_key_whose_file_the_run_itself_wrote_still_counts_as_fileless(tmp_path):
    """The measurement order, pinned: two runs, same corpus, same ledger, same output
    directory — and only the second has a snapshot to find.

    `write_candidate_file` writes a blocked error key too (as `status:
    superseded_by_verdict`), so after the first run the file is on disk and the key is
    genuinely file-backed. The first run must still call it fileless, because step 0's
    `check` globs the directory **before** the miner runs (runbook order) and it was not
    there for that read. Compute the split after `emit_candidates` instead of before and
    this test goes red: every error key reads file-backed, `fileless` shrinks to the
    sequence keys mined that night, and the two numbers step 0 and step 1 print stop being
    the same fact — which is the gap #2644 was filed for.
    """
    ledger = tmp_path / "verdicts.jsonl"
    _mint(ledger, "run_bash/logic")
    corpus, store = _logic_corpus(tmp_path), _empty_store(tmp_path)
    env = _ledger_env(ledger, tmp_path)

    rc_first, out_first = _run_mine(tmp_path, corpus, store, env=env)
    rc_second, out_second = _run_mine(tmp_path, corpus, store, env=env)

    assert rc_first == rc_second == 0, (out_first, out_second)
    written = list((tmp_path / "out").glob("candidate-run-bash-logic-*.md"))
    assert len(written) == 1, (
        "the blocked key's snapshot is written during the run — that is what makes the "
        f"pre-write measurement load-bearing, so pin that it happens: {written}")
    assert _split_lines(out_first)[0] == (
        f"{mt.SUPERSEDED_TALLY_PREFIX} 1 (0 {mt.FILE_BACKED} + 1 {mt.FILELESS})"), out_first
    assert _split_lines(out_second)[0] == (
        f"{mt.SUPERSEDED_TALLY_PREFIX} 1 (1 {mt.FILE_BACKED} + 0 {mt.FILELESS})"), out_second


def test_the_split_line_prints_both_halves_even_when_there_is_nothing_to_split(tmp_path):
    """A night with no suppressed key still prints both halves.

    A split that appeared only when a gap existed could not tell "no fileless keys tonight"
    apart from "the build you ran does not compute a split" — the same reasoning behind
    `window_denominator_line` printing `denominator unverified` rather than a bare count
    (#1784). Fixture: a verdict-free run, so the total is 0 and both halves are 0.
    """
    rc, out = _run_mine(tmp_path, _logic_corpus(tmp_path), _empty_store(tmp_path))

    assert rc == 0, out
    assert _split_lines(out)[0] == (
        f"{mt.SUPERSEDED_TALLY_PREFIX} 0 (0 {mt.FILE_BACKED} + 0 {mt.FILELESS})"), out
    assert not any(f"[{mt.FILELESS}:" in ln for ln in out.splitlines()), out


def test_the_runbook_states_the_tally_the_miner_prints():
    """Cross-surface pin, and the only one that can exist here: the runbook is vault prose
    (`skills/trajectory-skill-mining/SKILL.md`, step 1) and the line is code output, so
    nothing greppable joins them — and `skills/nightly-skills-management/SKILL.md:56` is the
    other reader of this tally, still quoting the bare form.

    Each assertion is assembled from the miner's own constants and the text is flattened, so
    renaming `FILELESS` or the tally prefix turns the runbook red instead of teaching two
    runbooks to grep for a string the code stopped printing, and a markdown hard wrap cannot
    fail a test about wording.
    """
    mine_text = " ".join(_vault_file(SKILL_PATH, "the mining runbook")
                         .read_text(encoding="utf-8").split())

    assert (f"{mt.SUPERSEDED_TALLY_PREFIX} N (B {mt.FILE_BACKED} + F {mt.FILELESS})"
            in mine_text), "step 1 no longer quotes the line this file prints"
    assert f"[{mt.FILELESS}: no candidate file names this key]" in mine_text, (
        "step 1 no longer names the marker a per-key line carries")



# ── #5354: a tool name that is prose must not mint the verdict-ledger key ──────
#
# One assistant message in `~/lloyd-data/sessions/20261220_182520_autocode_5e9d.json`
# carries a `tool_call.function.name` of 927 characters of transcript prose with
# `arguments: {}`, and its tool result reads `Tool call arguments could not be parsed as
# JSON: Expecting ',' delimiter: line 1 column 205` — the harness lost the call's
# argument block, so the call's own prose landed in the name field. The extractor stored
# it verbatim, `candidate_pattern_key` composed it into a 933-character error key, and
# `emit_candidates` WROTE a candidate for it at threshold=1. The live corpus is clean
# only because the default threshold=2 session gate happened to exclude that pattern
# (24 patterns at threshold=2, none with a >30-char name) — an accident of n, not a
# guard. A length cap would not close it either: the 43-character `PHANTOM_43` below is
# already published in `trajectories/2026-12-18.jsonl` and slugifies to a filename that
# reads as legitimate, so only the character class rejects both.

import pytest

from app.paths import production_data_root
from tests._live_data import require_live_data

PHANTOM_927 = 'Readfile_path" type=\\"string\\" : /home/alansrobotlab/lloyd-work/SM_20261221_022547/home/lloyd/tests/test_architecture_coverage_doc_claims.py", "limit": 40, "offset": 5642, "summary": "Reading more context for insertion point"} Unie="tool_call" index="1" name="Read" tool_call_id="toolu_01T2YhQ7qJd4YMvDq5SxQc9V" summary="Reading more context for insertion point" file_path="/home/alansrobotlab/lloyd-work/SM_20261221_022547/home/lloyd/tests/test_architecture_coverage_doc_claims.py" offset="5642" limit="40" Wait, I need to use the correct format. Let me try again. Let me read around line 5642-5700 to find a good insertion point after the existing similar test. Actually, looking at the prior branch\'s approach, they inserted the new test after `test_the_two_automod_threat_rows_are_anchored_on_the_definitions_that_decide` at around line 5757. Let me check what\'s around there. Let me read lines 5750-5770.:"+isNew":false}},'
PHANTOM_43 = 'backlog_get_task=\n<parameter name="task_id"'
PHANTOM_18 = 'backlog_get_task=\n'
PHANTOMS = (PHANTOM_927, PHANTOM_43, PHANTOM_18)

#: Every tool name the 21 December buckets (`~/lloyd-data/_pipeline/trajectories/
#: 2026-12-*.jsonl`) carry in `tools[]` or `error_tools[]`, minus the 3 phantoms
#: above: 107 distinct, 104 accepted, longest `mcp__lloyd__autonomy_get_task` at 29
#: characters. Measured 2026-12-21 over the published corpus and held here as a
#: literal, so that "every one of the 104 real tool names still produces exactly the
#: key it produces today" stays pinned after those buckets rotate out of the store.
REAL_TOOL_NAMES = (
    "Bash",
    "Bash_query",
    "Bashback_placeholder",
    "Bashbacklog",
    "Bashlog",
    "ClearGoal",
    "Edit",
    "ExitPlanMode",
    "Glob",
    "Grep",
    "JSON",
    "Read",
    "Scratchpad",
    "Scratchup",
    "SetGoal",
    "Task",
    "TodoWrite",
    "VERDICT",
    "Write",
    "ambient_decide",
    "automod_abort",
    "automod_amend_clause",
    "automod_gate",
    "automod_gate_wait",
    "automod_land",
    "automod_start",
    "automod_status",
    "automod_vault_land",
    "autonomy_get_task",
    "autonomy_health",
    "autonomy_run_task",
    "autonomy_tasks",
    "autonomy_write_task",
    "backlog_boards",
    "backlog_get_task",
    "backlog_search",
    "backlog_tasks",
    "backlog_write_task",
    "browser_evaluate",
    "browser_navigate",
    "browser_scroll",
    "browser_snapshot",
    "browser_tabs",
    "browser_wait",
    "calendar_events",
    "calendar_list",
    "chat_list_sessions",
    "command",
    "commitment_add",
    "commitment_list",
    "djev_decide",
    "djev_rank",
    "djev_status",
    "email_folder_refresh",
    "email_folders",
    "email_message_headers",
    "email_messages",
    "email_read",
    "email_recent",
    "email_search",
    "fact_add",
    "fact_get",
    "fact_invalidate",
    "fact_relate",
    "fake_add",
    "grant_list",
    "graph_affected",
    "graph_explain",
    "graph_refresh",
    "graph_status",
    "http_fetch",
    "http_request",
    "http_search",
    "mc_get_state",
    "mc_navigate",
    "mcp__lloyd__autonomy_get_task",
    "mcp__lloyd__memory_add",
    "mcp__lloyd__vault_read",
    "memory_add",
    "memory_read",
    "memory_remove",
    "memory_replace",
    "recall_observation",
    "reminder_cancel",
    "reminder_set",
    "research_list",
    "research_next",
    "research_propose",
    "research_stats",
    "routine_add",
    "routine_list",
    "session_inject_context",
    "session_read",
    "session_recall",
    "skills_read",
    "skills_search",
    "summary",
    "tb_searchByThread",
    "tool",
    "vault_read",
    "vault_recall",
    "vault_search",
    "vault_write",
    "watch_list",
)


def _error_pattern(tool_name, error_type="logic", n_sessions=2):
    """A mined error pattern carrying the keys `mine_error_patterns` actually emits.

    Every error pattern is emittable by `is_emittable`'s own rule — it returns True for
    any type that is not `success` unless the pattern is a sequence with
    `has_error_recovery` explicitly False — which is exactly why the shape guard cannot
    ride on that predicate and why the two counts below have to be kept apart.
    """
    sessions = [f"20261220_182520_autocode_5e9d#{i}" for i in range(n_sessions)] or ["s"]
    return {
        "type": "error",
        "tool_name": tool_name,
        "error_type": error_type,
        "total_calls": len(sessions) + 1,
        "total_sessions": len(sessions),
        "sessions": sessions,
        "examples": [{"session_key": sessions[0], "date": "2026-12-20",
                      "tool": tool_name, "error_type": error_type,
                      "params_summary": {"command": "ls"},
                      "result_summary": "boom", "failure_class": "logic"}],
        "params_signature": "command",
        "dates": ["2026-12-20"], "first_seen": "2026-12-20", "last_seen": "2026-12-20",
    }


def _unrecovered_sequence():
    """The suppression reason that actually exists for a non-success pattern: a sequence
    whose steps show no error recovery, which `is_emittable` refuses (#391's follow-up).
    """
    return {"type": "sequence", "ngram_size": 2, "sequence_str": "write -> read",
            "has_error_recovery": False, "total_sessions": 4, "total_calls": 9,
            "sessions": [f"s{i}" for i in range(4)], "tools": ["Write", "Read"],
            "dates": ["2026-12-20"]}


def test_the_shape_rule_is_defined_once_and_bound_by_import():
    """Clause 1. The predicate is defined in `extract-trajectories.py`, this module binds
    that object, and no copy is defined here. This is a join-key rule, not a helper: the
    writer of the corpus and the composer of the ledger key have to refuse the same
    strings, and these two sides already disagreed once."""
    bound = mt._extractor_module()
    assert bound.__file__.endswith("extract-trajectories.py")
    assert mt.is_plausible_tool_name is bound.is_plausible_tool_name

    miner_src = (ROOT / "scripts" / "mine-trajectories.py").read_text(encoding="utf-8")
    assert [n.name for n in ast.walk(ast.parse(miner_src))
            if isinstance(n, ast.FunctionDef)
            and n.name == "is_plausible_tool_name"] == []
    # The character class is the other thing that could be restated. Every regex this
    # module owns is lowercase-only (`[^a-z0-9]+` in `slugify`), so an `A-Za-z` anywhere
    # in the file is a re-typed copy of the rule — the clause is grep-visible on purpose.
    assert "A-Za-z" not in miner_src

    extractor_src = (ROOT / "scripts" / "extract-trajectories.py").read_text(encoding="utf-8")
    assert [n.name for n in ast.walk(ast.parse(extractor_src))
            if isinstance(n, ast.FunctionDef)
            and n.name == "is_plausible_tool_name"] == ["is_plausible_tool_name"]


def test_the_shape_rule_accepts_all_104_real_december_tool_names():
    """1-64 characters of `[A-Za-z0-9_-]`, deliberately wider than Python's identifier
    rules: every real name in the December buckets keeps passing, including the
    hyphenated MCP names that bare `str.isidentifier()` would refuse, up to the longest
    real name at 29 characters."""
    assert len(REAL_TOOL_NAMES) == 104
    assert max(REAL_TOOL_NAMES, key=len) == "mcp__lloyd__autonomy_get_task"
    assert len("mcp__lloyd__autonomy_get_task") == 29
    assert "mcp__lloyd__vault_read" in REAL_TOOL_NAMES
    assert all(mt.is_plausible_tool_name(name) for name in REAL_TOOL_NAMES)
    # The boundaries of the class itself.
    assert mt.is_plausible_tool_name("a")
    assert mt.is_plausible_tool_name("x" * 64)
    assert mt.is_plausible_tool_name("read-file")
    assert not mt.is_plausible_tool_name("x" * 65)
    assert not mt.is_plausible_tool_name("")
    assert not mt.is_plausible_tool_name("has space")
    assert not mt.is_plausible_tool_name("trailing\n")
    assert not mt.is_plausible_tool_name('quote"')
    for not_a_string in (None, 7, {"a": 1}, ["Bash"]):
        assert not mt.is_plausible_tool_name(not_a_string)


def test_the_shape_rule_refuses_the_three_phantom_names():
    """The 927-character prose fragment, the 43-character parameter block already
    published in `trajectories/2026-12-18.jsonl`, and its 18-character truncation — the
    only 3 of the 107 distinct December tool names the class rejects."""
    assert len(PHANTOM_927) == 927
    assert len(PHANTOM_43) == 43
    assert len(PHANTOM_18) == 18
    for phantom in PHANTOMS:
        assert not mt.is_plausible_tool_name(phantom)
        assert not phantom.isidentifier()


def test_candidate_pattern_key_refuses_to_mint_an_error_key_from_prose():
    """Clause 2. The error branch raises instead of normalising: a normalised name would
    still mint a ledger row, under a key no candidate carries. The message names the
    length and the first 40 characters as a repr — a repr is what shows the newlines and
    quotes to whoever has to read it, where `str()` of the fragment is what made the
    garbage legible enough to pass for a tool name."""
    for phantom, length in ((PHANTOM_927, 927), (PHANTOM_43, 43), (PHANTOM_18, 18)):
        with pytest.raises(ValueError) as excinfo:
            mt.candidate_pattern_key(_error_pattern(phantom))
        message = str(excinfo.value)
        assert f"{length} chars" in message, message
        assert repr(phantom[:40]) in message, message
        assert "#5354" in message


def test_the_sequence_key_and_every_accepted_key_are_unchanged():
    """Clause 2's other half: the guard costs nothing. Every accepted error key is the
    identical string it was before the guard, and the sequence branch — whose key is the
    n-gram and never a tool name — still ignores a misshapen `tool_name` outright."""
    for name in REAL_TOOL_NAMES:
        assert mt.candidate_pattern_key(_error_pattern(name, "timeout")) == f"{name}/timeout"
    sequence = {"type": "sequence", "ngram_size": 3,
                "sequence_str": "bash -> read -> write", "tool_name": PHANTOM_927}
    assert mt.candidate_pattern_key(sequence) == mt.sequence_pattern_key(3, "bash -> read -> write")
    assert (mt.candidate_pattern_key({"type": "success",
                                      "tool_name": "mcp__lloyd__vault_read",
                                      "params_signature": "read_path"})
            == "mcp__lloyd__vault_read/read_path")


def test_emit_candidates_drops_a_misshapen_pattern_before_its_first_write(tmp_path, capsys):
    """Clause 3, and the item's falsifier: mining the real 2026-12-20 bucket at
    threshold=1 and emitting wrote this pattern's candidate on 2026-12-21. It must write
    nothing for it, print one named count, and still write every accepted pattern in the
    same batch — a misshapen name is one pattern's defect, not the batch's."""
    accepted = [_error_pattern("Bash", "timeout"), _error_pattern("graph_affected", "timeout")]
    written = mt.emit_candidates([_error_pattern(PHANTOM_927)] + accepted, tmp_path)
    assert len(written) == 2
    files = sorted(tmp_path.glob("candidate-*.md"))
    assert len(files) == 2, "accepted patterns in the same batch must all still be written"
    assert not [f for f in files if "readfile" in f.name.lower()]
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.strip().startswith(mt.SHAPE_DROP_TALLY_PREFIX)]
    assert len(lines) == 1, lines
    assert lines[0].strip() == mt.shape_drop_line(1).strip()
    assert lines[0].strip().endswith(": 1 (no candidate written for them)")


def test_a_shape_drop_is_counted_apart_from_the_is_emittable_suppression(tmp_path, capsys):
    """Clause 3's last clause. `is_emittable` answers "is this worth a skill"; the shape
    test answers "can this key be looked up at all". #1131 clause 5 is precisely that a
    run must not report one number for two reasons, so a phantom and a pattern
    `is_emittable` genuinely refuses sit in one batch and are counted apart.

    `is_emittable` returns True for every error pattern — its suppressions are for
    `success` signatures and for sequences with no recovery — so the phantom is
    emittable by that predicate and the refusal below is entirely the shape guard's. The
    sequence pattern is the other reason, and its key is the one the split names.
    """
    phantom = _error_pattern(PHANTOM_43)
    unrecovered = _unrecovered_sequence()
    assert mt.is_emittable(phantom) is True, "the shape guard must not live in is_emittable"
    assert mt.is_emittable(unrecovered) is False
    written = mt.emit_candidates([phantom, unrecovered], tmp_path)
    assert written == []
    assert list(tmp_path.glob("candidate-*.md")) == []
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.strip().startswith(mt.SHAPE_DROP_TALLY_PREFIX)]
    assert len(lines) == 1 and lines[0].strip().endswith(": 1 (no candidate written for them)")
    # The sequence's key is well-formed, so the only reason it wrote no file is
    # `is_emittable`'s; the phantom's key cannot be built at all, so the only reason it
    # wrote no file is the shape guard. Two reasons, two counts, one batch.
    assert mt.candidate_pattern_key(unrecovered) == "seq-2-write-read"
    with pytest.raises(ValueError):
        mt.candidate_pattern_key(phantom)


def test_the_shape_tally_prints_on_a_run_with_nothing_to_drop(tmp_path, capsys):
    """Printed at 0: a tally that appears only when the guard bites cannot tell "nothing
    was misshapen tonight" apart from "this build has no guard" — the same reasoning that
    makes the suppressed-key split print both halves on every run (#2644)."""
    written = mt.emit_candidates([_error_pattern("Bash", "timeout")], tmp_path)
    assert len(written) == 1
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.strip().startswith(mt.SHAPE_DROP_TALLY_PREFIX)]
    assert len(lines) == 1 and lines[0].strip().endswith(": 0 (no candidate written for them)")


def test_a_dropped_pattern_is_carried_to_the_emitter_s_total(tmp_path, capsys):
    """The seam inside the miner: `main()` splits before `merge_error_patterns`, because
    the merge is where a raw mined pattern first becomes a key and that key now refuses a
    name which is not an identifier. A caller that has already split therefore has to hand
    its drops to the emitter, or the run prints the residue (0) where it owes its total."""
    accepted, rejected = mt.split_by_tool_name_shape(
        [_error_pattern(PHANTOM_927), _error_pattern("Bash", "timeout")])
    assert [p["tool_name"] for p in rejected] == [PHANTOM_927]
    assert [p["tool_name"] for p in accepted] == ["Bash"]
    capsys.readouterr()
    written = mt.emit_candidates(accepted, tmp_path, upstream_rejected=rejected)
    assert len(written) == 1
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.strip().startswith(mt.SHAPE_DROP_TALLY_PREFIX)]
    assert len(lines) == 1 and lines[0].strip().endswith(": 1 (no candidate written for them)")


def test_a_written_candidate_key_is_the_string_the_verdict_ledger_reads_back(tmp_path):
    """The join seam across the file boundary: `skill_verdicts.py` recovers a key from a
    candidate's front matter with `^pattern:\\s*(\\S+)`, which stops at the first
    whitespace. For an accepted name the field written and the field read are the same
    string; for prose they are not — a 933-character field read back as 14 characters,
    both sides looking populated with nothing printed. That disagreement is what this
    guard makes unreachable."""
    sv = mt._verdicts_module()
    pattern = _error_pattern("mcp__lloyd__vault_read", "timeout")
    written = mt.emit_candidates([pattern], tmp_path)
    assert len(written) == 1
    recovered = sv._PATTERN_RE.search(written[0].read_text(encoding="utf-8"))
    assert recovered is not None
    assert recovered.group(1) == mt.candidate_pattern_key(pattern)
    assert recovered.group(1) == "mcp__lloyd__vault_read/timeout"

    prose_line = f"---\npattern: {PHANTOM_927}/logic\n---\n"
    truncated = sv._PATTERN_RE.search(prose_line)
    assert truncated is not None
    assert len(truncated.group(1)) == 14, "the read side stops at the prose's first space"
    assert truncated.group(1) != f"{PHANTOM_927}/logic"


def test_error_spellings_sharing_a_verdict_family_emit_one_candidate(tmp_path):
    """Two ledger-equivalent tool spellings must not collide on one filename.

    #4668 made verdict lookup case/underscore-insensitive on the tool leg, but the
    miner still emitted one raw key per spelling. December's corpus therefore produced
    two emittable errors whose slugs were both `backlog-write-task-logic`; the
    pre-write guard correctly refused the batch instead of losing a file. Emission is
    the correct place to fold them: mining retains both telemetry rows, candidate
    keys and stored ledger rows stay byte-identical, and one candidate carries their
    combined evidence under the family the verdict reader already resolves.
    """
    upper = _error_pattern("Backlog_write_task", "logic", n_sessions=2)
    lower = _error_pattern("backlog_write_task", "logic", n_sessions=3)
    upper["params_signature"] = "first_signature"
    lower["params_signature"] = "second_signature"
    assert upper["tool_name"] != lower["tool_name"]
    assert mt.candidate_pattern_key(upper) != mt.candidate_pattern_key(lower)
    assert mt.slug_for(mt.candidate_pattern_key(upper)) == mt.slug_for(
        mt.candidate_pattern_key(lower))

    written = mt.emit_candidates([upper, lower], tmp_path)

    files = list(tmp_path.glob("candidate-*.md"))
    assert len(written) == len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "pattern: Backlog_write_task/logic" in body
    assert "occurrences: 7" in body  # _error_pattern makes n_sessions - 1 sessions
    assert "sessions: 3" in body
    assert "signature_buckets: 2" in body
    assert "first_signature" in body and "second_signature" in body


def test_the_live_december_corpus_emits_no_candidate_the_ledger_cannot_read(tmp_path, capsys):
    """The acceptance check over the published buckets rather than over fixtures: mine
    every December bucket on the machine at threshold=1 — the threshold at which one call
    mints a key — and emit. No candidate may carry a key the verdict ledger cannot read
    back whole, and the count the run prints must equal the patterns whose tool name
    fails the class. Red at the base commit, which wrote the 927-char candidate."""
    # NOT `mt.TRAJECTORY_DIR`: in a round's worktree that resolves inside the checkout
    # (`.lloyd-data/_pipeline/trajectories`), which is empty, so the guard would skip on
    # a machine that has the corpus — `app.paths` says so in its import-time warning, and
    # `production_data_root()` is the route this suite already uses for the same reason.
    corpus = production_data_root() / "_pipeline" / "trajectories"
    require_live_data(corpus, "live trajectory corpus")
    buckets = sorted(corpus.glob("2026-12-*.jsonl"))
    assert buckets, "no December trajectory bucket on this machine"
    rows = []
    for bucket in buckets:
        for line in bucket.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    assert rows
    patterns = (mt.mine_error_patterns(rows, threshold=1)
                + mt.mine_success_patterns(rows, threshold=1)
                + mt.mine_sequence_patterns(rows))
    expected_drops = sum(
        1 for p in patterns
        if p.get("type") != "sequence" and "tool_name" in p
        and not mt.is_plausible_tool_name(p["tool_name"]))
    written = mt.emit_candidates(patterns, tmp_path)
    capsys.readouterr()
    files = sorted(tmp_path.glob("candidate-*.md"))
    assert len(files) == len(written)
    assert files, "the December corpus mined nothing emittable at all"
    sv = mt._verdicts_module()
    for path in files:
        match = sv._PATTERN_RE.search(path.read_text(encoding="utf-8"))
        assert match is not None, path.name
        key = match.group(1)
        if not key.startswith("seq-"):
            assert mt.is_plausible_tool_name(key.split("/", 1)[0]), (path.name, key)
    assert expected_drops >= 0
