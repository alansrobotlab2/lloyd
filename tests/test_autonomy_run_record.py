"""A run record is a claim about a file, so the writer has to read the file back.

#1567 is the read side of a gap the 2026-09-22 data-root cutover made visible:
`autonomy-runs/77/` is gone, yet `~/obsidian/autonomy/77-weekly-backlog-hygiene.md`
cites `autonomy-runs/77/run_77_20260922_150638.md`, and `~/lloyd-data/workers.db`
has no `runs` row for `task_id='77'` — a job invisible to both stores the health
route reads. Triage proved the cause was the cutover and that no program prunes
`autonomy-runs/<id>/` whole, and that every one of the 83 citations dated after
the cutover resolves: this is not an active leak. What is live is that the write
is 100% trusted and 0% verified. `_write_run_record` returned a `Path`, all three
call sites discarded it, and `workers/sources/scheduled_task.py` built
`artifact_path` as a relative string from `run_id` without touching disk. So the
next root move, mount failure or permissions change strands a run's record and
the Activity Log still prints a path a reader cannot open.

These tests pin the writer's side: `_write_run_record` answers `None` — never a
path — when `AUTONOMY_RUNS_DIR/<task_id>/<run_id>.md` is not a readable non-empty
file after the call, and its answer is a measurement of the bytes on disk rather
than the absence of an exception. The read side (what a run does with a `None`) is
`tests/test_autonomy_activity_log.py`; the queue-row side is in
`tests/test_workers_sources.py`.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import autonomy  # noqa: E402


@pytest.fixture
def aut(tmp_path, monkeypatch):
    """Runs directory pointed at scratch. The real one is production evidence."""
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    return tmp_path


def _write(task_id: int = 77, run_id: str = "run_77_20260101_000000", **over):
    kwargs = dict(status="success", started_at="2026-01-01T00:00:00Z",
                  completed_at="2026-01-01T00:00:05Z", duration_seconds=5.0,
                  summary="done", body="## Response\n\nworked\n")
    kwargs.update(over)
    return autonomy._write_run_record(task_id=task_id, run_id=run_id, **kwargs)


# ── the clean case: an answer that matches disk ───────────────────────────────

def test_a_record_that_lands_on_disk_returns_its_path_and_it_is_readable(aut):
    """The positive control for the whole file. A verifier that only ever fires
    cannot tell a real write from a `None`, and neither can the reader."""
    path = _write()

    assert path is not None, "an ordinary write must not be reported as lost"
    assert path == aut / "runs" / "77" / "run_77_20260101_000000.md"
    assert path.is_file(), path
    assert path.stat().st_size > 0, path
    assert "worked" in path.read_text(encoding="utf-8")


# The four fault-injection nodes below injected through `Path.write_text`, which
# was the writer until #5237: the run-record write is now
# `app.atomic_io.atomic_write_text` (imported into this module as
# `autonomy.atomic_write_text`), so a bare write there left a truncated record
# observable by `autonomy_get_task` and the retention sweep while the run was
# still being written. Their ASSERTIONS ARE UNCHANGED — what moved is the seam the
# fault is injected at, because a fault injected into a primitive the code no
# longer calls tests nothing. The mechanism each node pins is still "the verdict is
# measured from disk, not from the write call".
def _patch_record_writer(monkeypatch, replacement):
    monkeypatch.setattr(autonomy, "atomic_write_text", replacement)


def test_the_verdict_is_measured_from_disk_not_from_the_write_call(aut, monkeypatch):
    """The write must not be trusted because it did not raise. Here it succeeds
    and then a reader is shown the bytes: the returned path is checked as a
    reader would check it, and agrees with the file."""
    written: list[Path] = []
    real = autonomy.atomic_write_text

    def spy(path, content, *a, **kw):
        out = real(path, content, *a, **kw)
        written.append(path)
        return out

    _patch_record_writer(monkeypatch, spy)
    path = _write(task_id=700, run_id="run_700_20260101_000000")

    assert written == [path], written
    assert path is not None
    on_disk = path.read_text(encoding="utf-8")
    assert on_disk.startswith("---") and "worked" in on_disk


# ── the failure half: a write that leaves nothing to read ─────────────────────

def test_a_write_that_leaves_no_file_answers_none_and_logs_it(aut, monkeypatch, caplog):
    """The bug in one line: `path.write_text` raised, the exception was caught
    upstream, and the returned `Path` was still printed as the run's record. The
    answer must be `None` — a path is what a reader is told to open."""
    def boom(path, content, *a, **kw):
        raise OSError(28, "No space left on device")

    _patch_record_writer(monkeypatch, boom)
    with caplog.at_level("ERROR"):
        path = _write(task_id=77, run_id="run_77_20260101_000001")

    assert path is None, path
    assert "run_77_20260101_000001" in caplog.text
    assert not (aut / "runs" / "77" / "run_77_20260101_000001.md").exists()


def test_a_directory_that_cannot_be_created_answers_none(aut, monkeypatch):
    """`mkdir` sat outside the try/except that caught the write, so a read-only
    or quota-blocked runs root escaped the verification entirely."""
    def boom(self, *a, **kw):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(Path, "mkdir", boom)
    assert _write(task_id=78, run_id="run_78_20260101_000000") is None


def test_a_file_written_zero_bytes_is_not_a_record(aut, monkeypatch):
    """A truncated write — the classic symptom of a full mount — leaves a 0-byte
    file that `exists()` answers true for. It is the failure this item is about,
    so the check has to be about size, not existence."""
    # The fault is a write that lands ZERO bytes: the replacement creates the file
    # and never puts content in it, which is what a full mount leaves behind.
    def truncate_only(path, content, *a, **kw):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    _patch_record_writer(monkeypatch, truncate_only)
    assert _write(task_id=79, run_id="run_79_20260101_000000") is None


def test_a_file_that_cannot_be_read_back_is_not_a_record(aut, monkeypatch):
    """`mode=000` covers a wrong umask or an ACL on a mounted root: the bytes are
    there and still nobody can open the record, which is the claim being made."""
    real = autonomy.atomic_write_text

    def unreadable(path, content, *a, **kw):
        out = real(path, content, *a, **kw)
        if os.geteuid() != 0:      # root reads mode 000 anyway; skip on a root test run
            os.chmod(path, 0)
        return out

    _patch_record_writer(monkeypatch, unreadable)
    if os.geteuid() == 0:
        pytest.skip("running as root: mode 000 is still readable")
    assert _write(task_id=80, run_id="run_80_20260101_000000") is None


def test_readable_distinguishes_the_three_kinds_of_absence(aut):
    """Three ways a reader is wrong, one of which is `exists()` answering false
    about a path that was never meant to be opened (a directory) and one of which
    is `exists()` answering TRUE about nothing (0 bytes). The positive control at
    the end is what makes the 0s above a measurement and not a broken probe."""
    base = aut / "runs" / "81"
    missing = base / "run_81_absent.md"
    empty = base / "run_81_empty.md"
    a_directory = base
    good = base / "run_81_good.md"
    base.mkdir(parents=True)
    empty.write_text("", encoding="utf-8")
    good.write_text("---\nstatus: success\n---\n\nbody\n", encoding="utf-8")

    assert autonomy._run_record_readable(missing) is False
    assert autonomy._run_record_readable(empty) is False
    assert autonomy._run_record_readable(a_directory) is False
    assert autonomy._run_record_readable(good) is True, "positive control"


# ── the reader half: queue-health-check Step 2 (#1567 clause 4) ───────────────
#
# The watchdog's Step 2 used to be one pipeline — `ls -t … | head -1 | xargs sed`
# — which fails twice on this box. For task #77, whose `autonomy-runs/77/` does not
# exist, it errors with `No such file or directory` and the report says nothing; for
# a task whose directory exists but holds only newer records, it silently quotes a
# DIFFERENT run than the one under investigation and presents it as the diagnosis.
# These read the live vault, deliberately unmarked: the gate runner hardcodes
# `-m "not live_vault"`, so a marked check pins nothing (same trade
# `tests/test_brief_triage_clock_skill.py` documents). A missing vault fails.

SKILL = Path.home() / "obsidian" / "skills" / "queue-health-check" / "SKILL.md"


def _step2() -> str:
    if not SKILL.exists():
        pytest.fail(f"the live vault is not at {SKILL.parent.parent.parent}")
    text = SKILL.read_text(encoding="utf-8")
    start = text.index("## Step 2")
    end = text.index("## Step 3")
    return text[start:end]


def test_step2_no_longer_reads_whichever_record_happens_to_be_newest():
    """`ls -t | head -1` is the defect: it answers a question about one run with a
    record from another. The step must name the run under investigation and take
    the path from the queue's own row."""
    step = _step2()

    assert "ls -t" not in step, step
    assert "run_id" in step and "artifact_path" in step, step


def test_step2_reports_something_when_the_task_has_no_runs_directory():
    """The clause: a missing `autonomy-runs/<id>/` must produce a finding, not a
    shell error. Requires the fallback to name what it will report AND where, so a
    reader gets a location rather than a stack of `No such file or directory`s."""
    step = _step2()

    assert "No such file or directory" in step, \
        "the step has to acknowledge the error it used to emit"
    assert "no run record on disk" in step, step
    assert "fall back" in step.lower(), step
    for fallback in ("meta_json", "summary", "attempts"):
        assert fallback in step, f"fallback source missing: {fallback}"


def test_step2_says_the_record_path_is_relative_to_the_data_root():
    """`artifact_path` is DATA_ROOT-relative. A check of it against the process cwd
    reports nearly every real record missing — triage measured 96 of 97 — which is
    a false alarm bad enough to get this step switched off. The step now states the
    prefix."""
    step = _step2()

    assert "~/lloyd-data/" in step, step
    assert "DATA_ROOT-relative" in step, step


# ── #2619: a monitoring script's alarm must reach the run row ────────────────
#
# The knowledge-health report exits 2 when an alarm rail fires
# (`EXIT_ALARM = 2`). On this box that happened on the nights of 2026-10-10,
# 2026-10-11 and 2026-10-12 — and `workers.db` recorded `status: success` beside
# every one of them, because the runner's `status` is the verdict on the AGENT
# TURN and the script's exit code dies inside one of that turn's Bash calls. So
# the fleet tally (`failed = status != "success" or …`) saw nothing, and the only
# surviving signal was line 291 of a markdown file nothing reads on schedule.
#
# The fix is a sentinel the script prints and the runner reads out of the TOOL
# RESULT, recorded on the run as `script_alarm`. These nodes drive the real
# `run_task` over a stubbed event stream, then the real adapter and the real
# `normalize_result`, because the marker has to survive every hop to be worth
# anything: script stdout → tool result → turn loop → result dict → queue row.

#: What an alarm night's Bash tool result actually ends with, transcribed from
#: this box's 2026-10-12 run: the report's own hygiene row
#: (`~/lloyd-data/_pipeline/reflection/knowledge-health-2026-10-12.md:291`), the
#: stderr `ALARM:` block `_alarms()` builds for the untagged rail (its
#: `u.get("over_floor")` branch), then the sentinel. No line number: this very
#: diff inserts lines above that function, and a citation that moves with the
#: diff is the #2605 trap.
ALARMED_TAIL = (
    "| Untagged fact records (`entity:` blank or absent) | 3,206 records in 544 "
    "dirs / 830 files (2.13% of 150,868 records parsed by this walk; "
    "floor 0.5% — ABOVE FLOOR) |\n"
    "\nALARM:\n"
    "  - 3,206 fact records carry no entity tag — 2.13% of 150,868 records "
    "parsed, in 544 dirs, above the 0.5% floor: the contamination rail cannot "
    "see them and neither can a merge audit\n"
    "LLOYD_SCRIPT_EXIT: knowledge-health-report.py exit=2\n"
)

#: The same invocation on a clean night.
CLEAN_TAIL = (
    "Report written to knowledge-health-2026-10-13.md\n"
    "LLOYD_SCRIPT_EXIT: knowledge-health-report.py exit=0\n"
)


def _task(id: int = 60, **over) -> dict:
    task = {
        "id": id, "name": "Knowledge health report", "status": "up_next",
        "description": "Run the knowledge-health report.",
        "frequency": "daily", "model": "primary", "scheduled_at": None,
        "skill_name": "knowledge-health-report", "skill_path": None,
        "timeout_seconds": 600,
        "agent": "primary", "output_section": None, "notify_on_complete": True,
        "auto_advance": False, "preemptible": False, "last_run": None,
        "next_run": None, "output_format": None, "scheduled_by": None,
        "depends_on": None, "pipeline": None, "watching": None,
        "priority": "low", "activity": [],
    }
    task.update(over)
    return task


def _stream(tool_content: str, final_text: str) -> list[dict]:
    """One Bash call whose RESULT is `tool_content`, then one closing block.

    The final text is deliberately separate from the tool content: what the
    marker must NOT depend on is the agent's account of the run, so every node
    here chooses the two independently.
    """
    return [
        {"type": "tool_call", "call_id": "c1", "name": "Bash",
         "args_json": "{}", "summary": "Running the knowledge-health report"},
        {"type": "tool_result", "call_id": "c1", "name": "Bash",
         "content": tool_content, "is_error": False},
        {"type": "text_delta", "text": final_text},
        {"type": "assistant_message", "text": final_text, "tool_calls": [],
         "iteration": 1, "finish_reason": "stop"},
        {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}},
    ]


@pytest.fixture
def real_run(monkeypatch, tmp_path):
    """Drive the REAL `run_task` over a scripted stream, record written for real.

    Everything AROUND the turn is stubbed — the turn loop itself is the code
    under test, and the run record is written by the real writer because the
    claim is about what lands on disk and, one hop later, in `runs.meta_json`.
    """
    def _stub(task: dict, events: list[dict]):
        monkeypatch.setattr(autonomy, "_find_task_file", lambda tid: tmp_path / "t.md")
        monkeypatch.setattr(autonomy, "_parse_task_file", lambda p: task)
        monkeypatch.setattr(autonomy, "_load_skill_content", lambda s: "SKILL BODY")
        monkeypatch.setattr(autonomy, "_update_task_field", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_append_activity_log", lambda *a, **k: None)
        monkeypatch.setattr(autonomy, "_get_model_env", lambda m: {})
        monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: False)
        monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False)

        async def _run_query(messages, options):
            for evt in events:
                yield evt

        class Opts:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        import app.harness as harness_mod
        import app.harness.mcp_pool as mcp_pool
        monkeypatch.setattr(harness_mod, "run_query", _run_query)
        monkeypatch.setattr(harness_mod, "RunOptions", Opts)
        monkeypatch.setattr(mcp_pool, "DEFAULT_LLOYD_MCP_SERVERS", {}, raising=False)
        monkeypatch.setattr("app.prompt_builder.build_system_prompt", lambda **_kw: "SYS")
        monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")

    return _stub


def _record_text(aut, task_id: int = 60) -> str:
    """The run record the real writer just produced, read back off disk."""
    files = sorted((aut / "runs" / str(task_id)).glob("*.md"))
    assert files, f"no run record under {aut / 'runs'} — the writer did not run"
    return files[-1].read_text(encoding="utf-8")


def test_an_alarm_exit_marks_the_run_record_without_touching_status(
        real_run, aut):
    """clause 1: the alarm becomes a field on the run, beside `status`.

    Asserted on the record FILE, not a captured kwarg, because the thing a
    downstream reader can see is the file: `status: success` must still be there
    (the turn really did work), and the alarm must be legible from the same
    front matter WITHOUT opening the report or reading the agent's prose.
    """
    import asyncio
    real_run(_task(), _stream(ALARMED_TAIL, "Report written for 2026-10-12.\n"))
    result = asyncio.run(autonomy.run_task(60))

    assert result["status"] == "success", "the turn's verdict must not be rewritten"
    assert result["meta"]["script_alarm"] == {"knowledge-health-report.py": 2}

    text = _record_text(aut)
    assert "script_alarm" in text, (
        f"the record front matter carries no alarm marker:\n{text[:400]}")
    front = text.split("---", 2)[1]
    assert "knowledge-health-report.py" in front, (
        f"the front-matter marker does not name the script:\n{front}")
    assert "exit" not in front or ": 2" in front, (
        f"the front-matter marker does not carry the exit code:\n{front}")
    assert result["script_alarm"] == {"knowledge-health-report.py": 2}, (
        "the result dict must carry the marker TOP LEVEL too: the adapter "
        "`workers/sources/scheduled_task.py` is a hand-written whitelist that "
        "lifts named keys from the result, and `claims` was severed exactly "
        "that way (#945)")


def test_a_clean_run_carries_no_marker_anywhere(real_run, aut):
    """clause 1's other half: no alarm, no marker — including a clean EXIT=0.

    The zero exit is the interesting input: `emit_exit_sentinel` prints on EVERY
    run, alarm or not. Recording it would make `script_alarm` mean "a script
    ran", which is not a signal; the marker means only "a script is red".
    """
    import asyncio
    real_run(_task(), _stream(CLEAN_TAIL, "Report written, all rails clear.\n"))
    result = asyncio.run(autonomy.run_task(60))

    assert result["script_alarm"] == {}, (
        "the handoff key is always present so the adapter's `in result` test "
        "sees a producer that honours the marker; its EMPTY value is the claim")
    text = _record_text(aut)
    assert "script_alarm" not in text, (
        "a clean run grew a marker, so absence can no longer be read as \"no "
        f"alarm was seen\":\n{text[:400]}")


def test_the_marker_comes_from_the_scripts_own_line_and_not_from_the_prose(real_run):
    """clause 2: prose that MENTIONS the alarm records nothing; silence records it.

    Both directions in one node because they are one claim — the marker is the
    script's, not the model's account:

    * an agent that writes "exit code 2" and "ALARM" in its closing block while
      the tool result holds no sentinel records NO `script_alarm`. (Its
      `silent_failure_indicators` DOES fire, which is the point: that prose
      channel exists, and it is not this one — it missed all three real alarm
      nights because the model did not quote the exit code.)
    * the alarm night's real shape — sentinel in the result, closing block that
      never mentions it — DOES record the marker.
    """
    import asyncio

    real_run(_task(), _stream(
        "report done\n", "ALARM fired, script exited with exit code 2.\n"))
    prose_only = asyncio.run(autonomy.run_task(60))
    assert prose_only["script_alarm"] == {}, (
        "the marker was set from the agent's PROSE, which is exactly the "
        "channel that reported 0 on all three alarm nights")
    assert prose_only["meta"]["silent_failure_indicators"] >= 1, (
        "the prose channel is the one this node refuses to trust; if it no "
        "longer fires at all, the pair below proves nothing")

    real_run(_task(), _stream(ALARMED_TAIL, "Report written for 2026-10-12.\n"))
    alarm = asyncio.run(autonomy.run_task(60))
    assert alarm["script_alarm"] == {"knowledge-health-report.py": 2}


def test_the_marker_survives_the_adapter_into_the_runs_row(real_run, tmp_path,
                                                           monkeypatch):
    """The chain, not the pieces: `run_task`'s real result → the real adapter → meta_json.

    `workers/sources/scheduled_task.py`'s `execute` ends in a hand-written
    whitelist of the keys it copies out of `run_task`'s result. `claims` was
    severed one hop upstream of the verifier that way (#945), so a marker that
    only ever lived in `run_task`'s own dict would die here — and this is the
    seam the graph is blind across (runner → pool → queue). `normalize_result`
    is the real pool function, and `meta` is the only field it writes to
    `runs.meta_json`, which is the half the health endpoint parses.
    """
    import asyncio
    from types import SimpleNamespace

    from workers.pool import normalize_result
    from workers.sources import scheduled_task

    real_run(_task(), _stream(ALARMED_TAIL, "Report written for 2026-10-12.\n"))
    run_task_result = asyncio.run(autonomy.run_task(60))
    assert run_task_result["script_alarm"], (
        "the marker was not produced at all — this node would otherwise pass "
        "on an empty meta and prove nothing")

    async def _run_task(task_id, max_duration=None):
        return run_task_result

    monkeypatch.setattr(autonomy, "run_task", _run_task)
    monkeypatch.setattr(scheduled_task, "_vllm_healthy",
                        lambda *_a, **_k: True, raising=False)
    monkeypatch.setattr(scheduled_task, "run_trigger",
                        lambda _s: SimpleNamespace(__enter__=lambda _s: None,
                                                   __exit__=lambda *a: False),
                        raising=False)
    async def _notify(*_a, **_k):
        return None
    monkeypatch.setattr(scheduled_task, "_discord_notify_task_complete", _notify,
                        raising=False)
    monkeypatch.setattr(scheduled_task, "_find_task_file",
                        lambda _tid: tmp_path / "60-knowledge-health.md", raising=False)
    monkeypatch.setattr(scheduled_task, "_parse_task_file",
                        lambda _p: {"id": "60", "name": "Knowledge health report",
                                    "status": "up_next", "frequency": "daily",
                                    "notify_on_complete": False}, raising=False)
    from workers import sources
    monkeypatch.setattr(sources, "get_sources_config", lambda: {})

    item = SimpleNamespace(
        id=7001, source="scheduled-task",
        payload={"task_id": "60", "attempt": 1, "max_attempts": 2},
        run_id="run_scheduled-task_20261012_110011_a391f9")
    out = asyncio.run(scheduled_task.execute(item))
    norm = normalize_result(item, out)

    assert norm["status"] == "success"
    assert norm["meta"].get("script_alarm") == {"knowledge-health-report.py": 2}, (
        f"the marker did not survive the adapter into what becomes "
        f"`runs.meta_json`; meta was {norm['meta']}")


def test_the_producer_s_real_key_list_is_the_one_the_adapter_test_pins(real_run, aut,
                                                                       monkeypatch):
    """#3515 clause 4: the list `scheduled_task`'s contract test checks against is
    checked back against the producer that emits it, in both directions.

    The whitelist rotted three times (#945, #623, #2619) because nothing asked
    `run_task` what it actually returns. So this drives the REAL success path and
    the REAL `_record_failure`, and the two results' keys together must equal
    `WS.PRODUCER_KEYS` exactly — a key the producer adds fails with "not on the
    list", and a name the list keeps after the producer stopped sending it fails
    too, because a stale exclusion entry is a hole waiting for the next rename.

    `_evidence_pilot` and `_acceptance_grade` are forced because both keys are
    conditional on the success path (pilot task ids; a grade that exists), and the
    check below is exact — leaving them out would put two names on the list that no
    real run ever produced.
    """
    import asyncio
    import datetime

    import test_workers_sources as WS  # tests/ is on sys.path, as in board_presence

    monkeypatch.setattr(autonomy, "_evidence_pilot", lambda _tid: True, raising=False)
    monkeypatch.setattr(autonomy, "_acceptance_grade",
                        lambda *_a, **_k: {"grade": "pass", "checked": ["record"]},
                        raising=False)
    real_run(_task(), _stream(CLEAN_TAIL, "Report written, nothing above the floor.\n"))
    ok = asyncio.run(autonomy.run_task(60))
    assert ok["success"] is True, f"the scripted run did not succeed: {ok.get('error')}"

    failed = asyncio.run(autonomy._record_failure(
        _task(), 60, "run_60_20261030_000000", "",
        datetime.datetime.now(datetime.timezone.utc),
        summary="probe failure", body="", kind="task", extra=None, alert=False))

    emitted = set(ok) | set(failed)
    assert emitted - WS.PRODUCER_KEYS == set(), (
        f"run_task now returns {sorted(emitted - WS.PRODUCER_KEYS)}, which is on "
        f"neither the carried list nor the exclusion list in "
        f"tests/test_workers_sources.py — the adapter drops an unnamed key silently, "
        f"which is exactly how #945, #623 and #2619 each happened")
    assert WS.PRODUCER_KEYS - emitted == set(), (
        f"the named list still carries {sorted(WS.PRODUCER_KEYS - emitted)} that "
        f"neither producer exit emits: a name nothing sends is how an exclusion "
        f"list hides a rename")
    assert set(WS.PRODUCER_KEYS) - set(ok) == {"error", "failure_kind", "disabled"}, (
        f"the keys a SUCCESS run does not send changed from the three the "
        f"`_record_failure` dict adds ({sorted(set(WS.PRODUCER_KEYS) - set(ok))}); "
        f"the failure exit is the only thing guarding them")

    # The three keys this whole seam has been about are on the PRODUCER side too,
    # and on the side of the list that says they must cross.
    for name in ("claims", "acceptance_grade", "script_alarm"):
        assert name in ok, f"the producer stopped sending {name!r} at all"
        assert name in WS.PRODUCER_KEYS_CARRIED, (
            f"{name!r} moved to the exclusion list — that is a severance signed off "
            f"by the test instead of caught by it")
    assert set(ok) | set(failed) == WS.PRODUCER_KEYS


# ── #2619: the script side of the seam ───────────────────────────────────────
#
# Everything above fixes the shape of the string; none of it fails if
# `knowledge-health-report.py` stops printing it. The emitter and the scanner are
# one contract across a process boundary — a separate script, its own interpreter
# — which is exactly the seam the code graph is blind across, so it gets a test
# that runs BOTH sides: the real `emit_exit_sentinel` writing real bytes, and the
# real `EXIT_SENTINEL_RE` reading them back.

#: The emitter's module, loaded the way `tests/test_knowledge_health_stale_facts.py`
#: loads it (the filename has hyphens, so it is not importable by path).
def _khr():
    import importlib.util
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "khr_2619", root / "scripts" / "memory" / "knowledge-health-report.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["khr_2619"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_emitter_s_bytes_are_the_scanner_s_input(capsys):
    """One contract, two processes: what the script prints is what the runner parses.

    Both streams, because the invocation that hid the exit code
    (`... 2>&1 | tail -80`) merges them, and a marker on one stream only is a
    marker that depends on how the script happened to be called. And the alarm
    code is the only one the scanner answers for: `emit_exit_sentinel(…, 0)` runs
    on every clean night and must scan to nothing, or the marker would mean "a
    script ran".
    """
    khr = _khr()

    khr.emit_exit_sentinel("knowledge-health-report.py", 2)
    cap = capsys.readouterr()
    line = "LLOYD_SCRIPT_EXIT: knowledge-health-report.py exit=2"
    assert line in cap.out, f"not on stdout: {cap.out[-200:]!r}"
    assert line in cap.err, f"not on stderr: {cap.err[-200:]!r}"
    assert autonomy._scan_exit_sentinels(cap.out + cap.err) == \
        {"knowledge-health-report.py": 2}, (
        "the runner's regex no longer reads the emitter's line — the two ends "
        "of this contract drift independently and only a test like this one "
        "catches it")

    khr.emit_exit_sentinel("knowledge-health-report.py", 0)
    cap = capsys.readouterr()
    assert "exit=0" in cap.out, "the emitter stopped marking clean nights"
    assert autonomy._scan_exit_sentinels(cap.out + cap.err) == {}, (
        "a zero exit marked the run, so the field would mean 'a script ran'")


def test_the_report_still_exits_two_and_still_prints_the_marker():
    """#2619 changes how the alarm is READ, never whether it is RAISED.

    `tests/test_knowledge_health_stale_facts.py` already pins
    `(EXIT_OK, EXIT_ALARM) == (0, 2)`, so the pair asserted here is the other
    half of that: `main` must not gain a second `return EXIT_ALARM` that leaves
    the process without emitting — that is the exact shape of the bug, an alarm
    that raises but cannot be seen. The sentinel call is the last thing on the
    alarm path, and every exit goes through `rc`.
    """
    import inspect

    khr = _khr()
    src = inspect.getsource(khr.main)
    assert "emit_exit_sentinel(" in src, (
        "`main` no longer emits the marker, so the run row goes blind again "
        "while the report itself still looks right")
    assert "return EXIT_ALARM" not in src, (
        "an early `return EXIT_ALARM` bypasses the emitter — the alarm raises "
        "and nothing downstream can see it")
    assert src.index("alarms = _alarms(") < src.index("emit_exit_sentinel("), (
        "the marker is emitted before the alarms are computed, so it can only "
        "ever report a code the rails did not set")


# ── the front matter of a run whose tool surface was dead (#4920) ────────────

async def _dispatch_over(aut, tmp_path, monkeypatch, events):
    """Run the real `run_task` over one canned event stream; hand back its record.

    Both nodes below drive the producer rather than calling `_write_run_record` with
    a hand-built `meta`: that writer is a pure pass-through, so a hand-built dict
    would be green at `a018562d8`, where `tool_surface_unavailable` meant nothing to
    anyone. The stream is the only argument because the difference between the two
    readings is one event's `is_error` flag.
    """
    from app import sessions_io
    import app.harness as harness_mod
    import app.prompt_builder as prompt_builder
    import app.run_recorder as run_recorder

    task_file = tmp_path / "autonomy" / "94-referential-integrity-ledger.md"
    task_file.parent.mkdir(parents=True, exist_ok=True)
    task_file.write_text(
        "---\nname: referential integrity ledger\nfrequency: daily\n"
        "skill_name: referential-integrity-ledger\n---\n\nRun the resolver.\n")
    monkeypatch.setattr(autonomy, "_find_task_file", lambda task_id: task_file)
    monkeypatch.setattr(autonomy, "_load_skill_content", lambda s: "SKILL BODY")
    monkeypatch.setattr(autonomy, "_update_task_field", lambda *a, **k: None)
    monkeypatch.setattr(autonomy, "_append_activity_log", lambda *a, **k: None)
    monkeypatch.setattr(autonomy, "_get_model_env", lambda m: {})
    monkeypatch.setattr(prompt_builder, "build_system_prompt", lambda **kw: "SYS")
    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(run_recorder, "recording_enabled", lambda: False)

    async def _stream(messages, options):
        for evt in events:
            yield evt

    monkeypatch.setattr(harness_mod, "run_query", _stream)
    result = await autonomy.run_task(94)
    assert result["status"] == "success", (
        f"the shape under test is a booked success, not a failure: {result.get('error')}")
    record_path = autonomy.AUTONOMY_RUNS_DIR / "94" / f"{result['run_id']}.md"
    assert record_path.is_file(), (
        "the run must leave the record this feature is read off; on disk: "
        f"{sorted(p.name for p in record_path.parent.glob('*'))}")
    return result, record_path


def _refusal(name: str, call_id: str):
    return {"type": "tool_result", "name": name, "is_error": True,
            "content": "server 'lloyd' not open", "tool_call_id": call_id,
            "iteration": 1}


_OPENED = {"type": "text_delta", "text": "I will run the resolver now."}
_ANSWER = {"type": "assistant_message", "text": "Task #94 did not run.",
           "tool_calls": [], "iteration": 2, "finish_reason": "stop"}
_RESULT = {"type": "result", "stop_reason": "stop", "num_turns": 2, "usage": {}}


@pytest.mark.asyncio
async def test_a_dead_surface_run_writes_its_marker_into_front_matter_beside_status(aut, tmp_path,
                                                                                   monkeypatch):
    """Clause 1's markdown half: `tool_surface_unavailable` lands in the YAML block.

    The sibling file `tests/test_autonomy_tool_surface_unavailable.py` owns this
    feature's arithmetic. This node belongs HERE because the boundary it crosses is
    `run_task` → `_write_run_record` → the bytes on disk, which is this file's
    subject. What is asserted is the SHAPE, not only the key: the marker has to sit
    in the same front matter as the literal `status: success`. The reader this serves
    is #76's human follow-up, which opens the markdown record rather than the queue
    row, and whose complaint was that the record said "success" about a run that
    reached nothing.
    """
    _result, record_path = await _dispatch_over(aut, tmp_path, monkeypatch, [
        _OPENED,
        _refusal("mcp__lloyd__autonomy_get_task", "c1"),
        _refusal("mcp__lloyd__vault_read", "c2"),
        _ANSWER, _RESULT,
    ])

    doc = _front_matter(record_path)
    assert doc["status"] == "success"
    assert doc["tool_surface_unavailable"] is True, (
        "the marker must be machine-readable in the front matter a person opens, "
        f"beside the literal status; front matter was: {doc}")
    assert doc["tool_errors"] == 2, (
        "the count that made the verdict possible is in the same block, so a reader "
        "can check the predicate rather than trust it")
    assert "Unusable tool surface" in record_path.read_text().split("---", 2)[2], (
        "the body says it too, in words: front matter is for the reader that parses, "
        "the heading is for the one who only skims")


@pytest.mark.asyncio
async def test_one_clean_tool_result_keeps_the_marker_out_of_the_record_entirely(aut, tmp_path,
                                                                                monkeypatch):
    """Clause 2 on the same surface: one answered call and the key is not written.

    The same two refused calls, plus one `Bash` result that came back clean, so the
    task still failed its acceptance and is still booked `success` — the only
    difference is that the surface was usable. `False` rather than an absent key is
    what the writer emits (a key present-and-False tells a later reader the check ran
    on a run that attempted something, where absence means nothing was attempted),
    and what clause 2 forbids is the record CLAIMING an outage: hence `is not True`
    on the front matter AND on the `meta` dict that becomes `runs.meta_json`, and no
    `Unusable tool surface` heading in the body a skimming reader could act on.
    """
    result, record_path = await _dispatch_over(aut, tmp_path, monkeypatch, [
        _OPENED,
        _refusal("mcp__lloyd__autonomy_get_task", "c1"),
        {"type": "tool_result", "name": "Bash", "is_error": False,
         "content": "referential integrity: run 12 | 4 cites, 0 dangling",
         "tool_call_id": "c2", "iteration": 1},
        _ANSWER, _RESULT,
    ])

    doc = _front_matter(record_path)
    assert doc["status"] == "success" and doc["tool_errors"] == 1, (
        "a run that reached one tool and still failed is the ordinary case, and this "
        "node must not quietly change how it is booked")
    assert doc.get("tool_surface_unavailable") is not True, (
        f"a run with one clean tool result must never claim an outage; front matter "
        f"was: {doc}")
    assert result["meta"].get("tool_surface_unavailable") is not True, (
        "the same answer on the object that becomes `runs.meta_json`, or the record "
        "and the row would disagree about the same night")
    assert "Unusable tool surface" not in record_path.read_text().split("---", 2)[2]


# ── how old the queue row was, on the record the run leaves (#4035) ────────────
#
# `trigger` and `in_window` say WHO dispatched a run and WHETHER the local hour sat
# in the task's preferred hours. Neither says how long the queue row waited, and
# those are three different questions about one dispatch. During the `person` hold
# of 2026-11-10T03:59:26Z → 2026-11-11T06:23:09Z every `scheduled-task` row
# enqueued during the hold stayed `queued` and was claimed hours after its cycle had
# passed — task #38's row was claimed 24 h 22 m 17 s (87,737 s) after it was
# enqueued, task #42's 12 h 12 m 17 s (43,937 s) after — so the 2026-11-10 nightly
# cycle executed on 2026-11-11 while its own report bounded `data_range` by
# today's clock. Read that record today and it looks like a normal nightly run.
#
# These nodes go through `_records_trigger`, the decorator `run_task` carries,
# because the value's whole journey is that decorator into the front matter: the
# pool binds the claimed item's age to `RUN_QUEUE_AGE`, the decorator seeds it into
# `_ACTIVE_RUN`, and `_write_run_record` merges what it finds there.
#
# "Beside" is about the same front matter, not about line order: the block is
# rendered by `yaml.dump`, which sorts keys, so `in_window`, `queue_age_seconds` and
# `trigger` land alphabetically however they are seeded.

def _front_matter(path) -> dict:
    import yaml
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---")[1])


def _record_written_under_a_dispatch(aut, monkeypatch, *, trigger: str,
                                     queue_age, task_id: int = 38,
                                     run_id: str = "run_38_20261111_062311"):
    """Write one record through the dispatch path, with no engine and no task file.

    `_records_trigger` seeds the dict `_write_run_record` merges, and `run_task`
    adds `in_window` to that same dict once the task file is parsed; the mutation
    below is that line, and only that line, reproduced here so the three dispatch
    keys can be weighed in one front matter without stubbing a whole run.
    """
    monkeypatch.setattr(autonomy, "AUTONOMY_RUNS_DIR", aut / "runs")
    trigger_token = autonomy.RUN_TRIGGER.set(trigger)
    age_token = autonomy.RUN_QUEUE_AGE.set(queue_age)

    async def go():
        active = autonomy._ACTIVE_RUN.get()
        active["in_window"] = False
        return autonomy._write_run_record(
            task_id=task_id, run_id=run_id, status="success",
            started_at="2026-11-11T06:23:11Z", completed_at="2026-11-11T06:35:11Z",
            duration_seconds=720.0, summary="nightly cycle", body="## Response\n\nok\n")

    import asyncio
    try:
        return _front_matter(asyncio.run(autonomy._records_trigger(go)()))
    finally:
        autonomy.RUN_QUEUE_AGE.reset(age_token)
        autonomy.RUN_TRIGGER.reset(trigger_token)


def test_a_dispatch_from_a_queue_row_publishes_how_old_that_row_was(aut, monkeypatch):
    """The record of a replayed cycle has to be able to say it was a replay.

    87,737 s is #38's claim on 2026-11-11T06:23:11Z against a row enqueued
    2026-11-10T06:00:54Z — longer than that task's own `frequency: daily` period,
    which is the fact the record could not previously carry. `trigger: scheduler`
    and `in_window: false` were both on it and neither distinguishes it from a
    same-cycle run: `in_window` is a preferred-hours test on the hour the run
    STARTED, so a fresh row outside the window reads the same way and a stale row
    inside it reads clean.
    """
    fm = _record_written_under_a_dispatch(aut, monkeypatch, trigger="scheduler",
                                          queue_age=87737)

    assert fm["queue_age_seconds"] == 87737, (
        f"the record does not say how long its queue row waited: "
        f"{fm.get('queue_age_seconds')!r}")
    assert fm["trigger"] == "scheduler" and fm["in_window"] is False, (
        "the age did not land in the same front matter as the two dispatch keys it "
        f"belongs beside: {sorted(fm)!r}")
    assert "queue_age_seconds" in fm and fm["queue_age_seconds"] != fm.get(
        "duration_seconds"), "the age is its own measurement, not the run's length"


def test_a_run_with_no_queue_row_omits_the_age_instead_of_claiming_zero(
        aut, monkeypatch):
    """Absence and zero are two different answers, and only one of them is true.

    `0` would say "claimed the instant it was enqueued" about a run that came from
    `trigger: manual`, or from a row whose `enqueued_at` this module cannot parse.
    `_write_run_record` already holds that line for `extra` keys and for the whole
    of `_ACTIVE_RUN` — a key whose value is `None` is not written at all — and this
    is the same rule with a second key on it, so a reader cannot tell a healthy
    same-cycle claim from a run that was never in the queue.
    """
    fm = _record_written_under_a_dispatch(aut, monkeypatch, trigger="manual",
                                          queue_age=None, task_id=39,
                                          run_id="run_39_20261111_064429")

    assert "queue_age_seconds" not in fm, (
        f"a run with nothing to publish wrote a value: {fm['queue_age_seconds']!r}")
    assert fm["trigger"] == "manual", (
        "the omission must be the age alone — the dispatch keys the record always "
        "carried are still owed")


def test_zero_tool_block_signal_is_a_no_work_failure(real_run, aut):
    """A terminal L0 block signal is not a successful task completion (#5416)."""
    import asyncio
    import yaml

    block = '{"status":"blocked","reason":"safety interrupt"}'
    real_run(_task(), [
        {"type": "text_delta", "text": block},
        {"type": "assistant_message", "text": block, "tool_calls": [],
         "iteration": 1, "finish_reason": "stop"},
        {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}},
    ])
    result = asyncio.run(autonomy.run_task(60))

    assert result["success"] is False
    assert result["status"] == "failed"
    assert result["failure_kind"] == "infra"
    assert result["meta"]["no_work"] is True
    assert result["meta"]["block_signal"] is True
    fm = yaml.safe_load(_record_text(aut).split("---", 2)[1])
    assert fm["status"] == "failed"
    assert fm["no_work"] is True
    assert fm["block_signal"] is True
