"""#5001 — the aggregator's `[schedule-rail]` line reaches a sink that persists.

The premise, measured on 2026-12-08: `app/harness/policy.py:61` defines
`logger = logging.getLogger("lloyd-harness-policy")` and two INFO rails call it — the
`#3464 first arm` line and the `#4692 engine completion re-arm` line. Neither had ever
reached a file. `grep -c 'schedule-rail'` printed 0 across `mcp.log` and its rotations,
`server.log`, `server.err` and `mcp.err`, and `grep -cE '\\[(INFO|WARNING|ERROR)\\] '`
printed 0 over `mcp.err` too: not one application record of any level came out of this
process, because `agent_mcp/` configured no logging at all, so the root had no handler,
`logging.lastResort` at WARNING dropped every INFO record, and the question "which route
armed task N" had no store that could answer it.

The other harness rails are persisted by exactly one line — `server.py`'s
`logging.basicConfig(level=INFO, format=…)` — whose records land in `logs/server.err`,
where `[INFO] lloyd-harness-loop:` lines were counted at 1,553 that same morning. So the
fix is that same configuration in this process, and the sink is the stderr supervisor
already redirects to `logs/mcp.err` at 10 MB. This file pins the four properties of that
one line that a later edit could quietly lose: it binds stderr at INFO (clause 1), it
copies the format instead of inventing one, it adds no file of its own, and it keeps the
HTTP loggers below the noise line (clause 4) — because the backend's root-at-INFO
`server.err` is dominated by third-party HTTP records (`grep -c '[INFO] httpx2:'` printed
48,114 and `grep -c '[INFO] httpx:'` 24,039 on 2026-12-08), and an unqualified
root-at-INFO here would rotate the rail line out of `mcp.err` behind an access log.

The last node crosses the process boundary for real: it launches a child interpreter,
redirects its stderr to a file the way supervisor does, and reads the rail line back out
of that file. Every other node here is in-process and so inherits the pytest logging
plugin's own root handler; that is why `configure_logging` is written out rather than
delegated to `basicConfig`, which would answer "already configured" and install nothing.
"""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import agent_mcp.main as M

#: The rail's own logger, named by string rather than imported from `app.harness.policy`
#: because this file is about where the process sends that logger's records, not about
#: what the predicate decides. `tests/test_policy_first_arm_allowed.py` owns the decision.
RAIL = "lloyd-harness-policy"

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root_restored():
    """Hand root back the way we found it.

    `configure_logging` adds a root handler and sets the root level to INFO. Root is one
    object shared by the whole test session, so a node that leaves INFO behind leaks it
    into every later node's log level, and a node that leaves its handler behind leaks
    records into that node's captured stream. Both failures read as someone else's bug.
    """
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_quiet = {name: logging.getLogger(name).level for name in M.QUIET_LOGGERS}
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            if handler not in saved_handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(saved_level)
        for name, level in saved_quiet.items():
            logging.getLogger(name).setLevel(level)


def _resolved_handlers(logger: logging.Logger) -> list[logging.Handler]:
    """The handlers `logging` would actually hand this logger's records to.

    Clause 1 says "its own or root's", which is propagation, and propagation is the one
    thing a test must not assume: a logger with `propagate = False` resolves its own
    handlers ONLY, so a node that looked at `root.handlers` and stopped there would pass
    on a process whose rail records go nowhere. This walks the same chain `Logger.handle`
    walks, and the test asserts on the result.
    """
    found = list(logger.handlers)
    while logger.propagate and logger.parent is not None:
        logger = logger.parent
        found.extend(logger.handlers)
    return found


# ───────────── clause 1: the setup binds an INFO sink on the process stderr ─────────────

def test_the_setup_binds_an_info_sink_writing_the_process_stderr(root_restored):
    """Clause 1: after the setup, the rail logger is INFO and resolves a stderr handler.

    Both halves are needed and they fail separately. Level alone is not a sink: a logger
    at INFO with no handler reaches `lastResort`, which is WARNING and drops the record.
    A handler alone is not a sink either: with the root still at WARNING the INFO call is
    never even built. And the handler has to be the *process* stderr, because that is the
    stream supervisor captures as `logs/mcp.err` — a handler on anything else is the new
    sink file this item forbids.
    """
    sink = M.configure_logging()
    rail = logging.getLogger(RAIL)

    assert rail.getEffectiveLevel() == logging.INFO, rail.getEffectiveLevel()
    assert rail.isEnabledFor(logging.INFO), "INFO is not enabled, so the record is never built"

    resolved = _resolved_handlers(rail)
    assert resolved, "the rail logger resolves no handler at all"
    assert sink in resolved, "the installed sink is not reachable from the rail logger"
    assert isinstance(sink, logging.StreamHandler) and not hasattr(sink.stream, "baseFilename"), \
        "the sink is not a stream handler"
    assert sink.stream is sys.stderr, \
        f"the sink writes to {sink.stream!r}, not to the process stderr supervisor captures"


def test_the_boot_path_installs_the_sink_before_it_starts_serving(root_restored, monkeypatch):
    """The seam this item lives at: the process supervisor launches must configure itself.

    `main()` is what `python -m agent_mcp.main` runs, and the rail line is worth nothing
    if the sink is installed after the server starts or not at all. The recorder inspects
    the process from inside the `uvicorn.run` call, so the ORDER is what is pinned: at the
    instant this aggregator begins serving, the sink is already on root at INFO.
    """
    seen: dict[str, object] = {}

    def _fake_run(app, *args, **kwargs):
        rail = logging.getLogger(RAIL)
        seen["app"] = app
        seen["level"] = rail.getEffectiveLevel()
        seen["sinks"] = [h for h in logging.getLogger().handlers
                         if getattr(h, "name", "") == M.SINK_HANDLER_NAME]

    monkeypatch.setattr(M.uvicorn, "run", _fake_run)
    M.main()

    assert seen.get("app") is M.starlette_app, "main() no longer serves the app it built"
    assert seen.get("level") == logging.INFO, seen
    assert len(seen.get("sinks") or []) == 1, \
        f"expected exactly one sink at serve time, saw {seen.get('sinks')!r}"


def test_a_second_call_replaces_its_own_sink_rather_than_stacking(root_restored):
    """Idempotence, pinned by the count of lines a record produces.

    Two handlers on root means every rail line is written twice. That is not a cosmetic
    defect at this sink: `#5001`'s owed check is `grep -c 'schedule-rail'`, whose whole
    point is one line per arm, and a doubled line reads as two arms.
    """
    first = M.configure_logging(stream=io.StringIO())
    second = M.configure_logging()
    root = logging.getLogger()
    installed = [h for h in root.handlers if getattr(h, "name", "") == M.SINK_HANDLER_NAME]
    assert installed == [second], f"the first sink survived: {installed!r}"

    logging.getLogger(RAIL).info("ONCE-ONLY")
    assert second.stream is sys.stderr, "the replacement is not bound to the process stderr"
    assert first not in root.handlers


def test_uvicorn_s_own_logging_config_does_not_undo_the_sink(root_restored):
    """The one external writer that could erase this fix, tested instead of asserted.

    `main()`'s docstring claims uvicorn's `dictConfig` leaves root alone. `dictConfig` is
    exactly the kind of call that *would* erase it — it can disable existing loggers and
    it rewrites handler lists — so the claim is checked here in the order production uses:
    install the sink, let uvicorn configure logging, then ask the rail logger to write. If
    a future uvicorn names the root logger in its config, this node fails and the fix has
    to move after the boot, which is worth finding out here rather than in `mcp.err`.
    """
    import uvicorn.config as UC

    buf = io.StringIO()
    sink = M.configure_logging(stream=buf)
    UC.Config(app=M.starlette_app, log_level=None).configure_logging()

    logging.getLogger(RAIL).info("PROBE-RAIL-LINE")
    assert "PROBE-RAIL-LINE" in buf.getvalue(), \
        f"uvicorn's dictConfig took the sink away; records written after boot go nowhere ({sink})"


# ───────────── the sink is the shared one, not a new one ─────────────

def test_the_format_string_is_the_one_the_backend_already_writes(root_restored):
    """No new sink format: this process and the backend render records identically.

    Read from `server.py`'s source rather than restated as a literal pair, because two
    literals that happen to agree prove nothing about which one is the convention. The
    owed check is a plain `grep 'schedule-rail'` over a file shared with uvicorn's own
    lines, so the record has to look like every other bracketed record in the fleet.
    """
    server_src = (REPO_ROOT / "server.py").read_text(encoding="utf-8")
    backend = re.search(r"logging\.basicConfig\(\s*level=logging\.INFO,\s*format=\"([^\"]+)\"",
                        server_src)
    assert backend, "server.py no longer configures logging in the shape this file reads"
    assert M.LOG_FORMAT == backend.group(1), (M.LOG_FORMAT, backend.group(1))

    written = io.StringIO()
    M.configure_logging(stream=written)
    logging.getLogger(RAIL).info("SHAPE-CHECK")
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \[INFO\] lloyd-harness-policy: "
                    r"SHAPE-CHECK$", written.getvalue().rstrip("\n")), written.getvalue()


def test_no_file_handler_and_no_new_path_is_installed_on_the_root(root_restored):
    """`logs/mcp.err` is supervisor's file; this function may not open one of its own.

    The clause is "no new sink file", and a `FileHandler` is how an implementer would
    break it while still satisfying every other node here: `logging.FileHandler` passes
    `isinstance(h, logging.StreamHandler)`, so the stream check alone would not see it.

    Measured as a delta, not as an absolute, and that distinction is the node's real
    content. This process already has a `FileHandler` on root before anything here runs —
    `_pytest/logging.py:882`'s `_FileHandler`, pytest's own `--log-file` sink, which
    answers `/dev/null` — so "no FileHandler is attached to root" is a claim about the
    test runner and is false on the day it is written. What the clause binds is what THIS
    function attaches, so the node snapshots root first and inspects only the handlers
    that appeared. A node written as the absolute version would have failed for the wrong
    reason and been "fixed" by deleting the check.
    """
    root = logging.getLogger()
    before = list(root.handlers)
    sink = M.configure_logging()
    added = [h for h in root.handlers if h not in before]

    assert added == [sink], f"configure_logging attached more than one handler: {added!r}"
    assert not [h for h in added if isinstance(h, logging.FileHandler)], added
    assert not isinstance(sink, logging.FileHandler)
    assert not hasattr(sink.stream, "baseFilename"), \
        "the sink opened a file of its own instead of writing the process's stderr"


# ───────────── clause 4: the noise bound that keeps mcp.err readable ─────────────

@pytest.mark.parametrize("name", ["httpx", "httpcore", "urllib3"])
def test_the_http_loggers_stay_at_warning_while_the_rail_is_info(root_restored, name):
    """Clause 4, by name. `mcp.err` must not become an HTTP access log.

    Every one of the three sits at effective INFO the moment root goes to INFO — probed
    before this file existed, all three answered 20 — so without the pin each backend
    call this process makes would add a line here, on a 10 MB rotation, against a rail
    line that fires a few times a day. Two assertions per name: the level, and the
    behavioural consequence (an INFO call on `httpx` builds no record at all, while the
    rail's does). The third assertion pins the names against the tuple the config reads,
    so dropping one from `QUIET_LOGGERS` fails here instead of quietly returning the
    access log.
    """
    assert name in M.QUIET_LOGGERS, f"{name} left the tuple the setup reads"
    M.configure_logging()

    noisy = logging.getLogger(name)
    assert noisy.getEffectiveLevel() == logging.WARNING, (name, noisy.getEffectiveLevel())
    assert not noisy.isEnabledFor(logging.INFO), f"{name} would write INFO records to mcp.err"
    assert logging.getLogger(RAIL).isEnabledFor(logging.INFO), \
        "the bound was applied to the rail too, which is the bug this whole change fixes"


# ───────────── across the process boundary, into a file ─────────────

_CHILD = """
import logging
import agent_mcp.main as M
M.configure_logging()
from app.harness.policy import first_arm_allowed
draft = {"status": "draft", "skill_name": "eval-instrument-index-daily",
         "frequency": "daily", "preferred_hours": "06:30-08:00"}
armed = {**draft, "status": "up_next"}
assert first_arm_allowed("autonomy/100-eval-instrument-index-daily.md", draft, armed) is True
logging.getLogger("httpx").info("HTTP Request: POST http://127.0.0.1:8500/mcp 200 OK")
"""


def test_the_rail_line_is_written_to_a_redirect_of_stderr_and_the_http_line_is_not(tmp_path):
    """The acceptance check itself, one process over: a child's stderr becomes a file.

    Supervisor gives this service no file to write to — it redirects fd 2 and rotates it.
    So the honest end-to-end proof is a child interpreter whose stderr is a file, asking
    the real `first_arm_allowed` for a real first arm and then reading the bytes back.
    That crosses the boundary `mcp.err` sits behind, which no in-process node can reach:
    a handler bound to pytest's captured stream proves the handler works, not that the
    record survives into a file.

    `LLOYD_DATA` points at an empty directory so task 100 is genuinely never-run here;
    pointed at the real data root the predicate would correctly refuse (100 has run) and
    the child would write no line. The httpx INFO call on the last line is the control for
    clause 4 in the same file: it is emitted and must not appear.
    """
    data_root = tmp_path / "empty-data"
    data_root.mkdir()
    err_file = tmp_path / "captured-stderr.log"
    child_env = dict(os.environ, LLOYD_DATA=str(data_root), PYTHONDONTWRITEBYTECODE="1")
    with open(err_file, "wb") as sink:
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD], cwd=str(REPO_ROOT), stdout=subprocess.DEVNULL,
            stderr=sink, timeout=180, env=child_env)
    assert proc.returncode == 0, f"the child died: {err_file.read_text(encoding='utf-8')[-2000:]}"

    written = err_file.read_text(encoding="utf-8")
    rail_lines = [line for line in written.splitlines() if "schedule-rail" in line]
    assert len(rail_lines) == 1, f"expected exactly one rail line in {written!r}"
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \[INFO\] lloyd-harness-policy: "
                    r"\[schedule-rail\] #3464 first arm", rail_lines[0]), rail_lines[0]
    assert "100" in rail_lines[0] and "autonomy/100-eval-instrument-index-daily.md" in rail_lines[0]
    assert "HTTP Request: POST" not in written, \
        "an httpx INFO record reached stderr, which is the access-log failure clause 4 bars"
