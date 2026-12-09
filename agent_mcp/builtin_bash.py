#!/usr/bin/env python3
"""Lloyd MCP Server: Bash built-in.

Recreates Claude Code's Bash tool. Merged stdout/stderr, configurable
timeout (default 120s, hard cap 600s), 30000-char output truncation —
matching the SDK's behavior so SOUL.md prompts and persisted sessions
keep working unchanged.

IMPORTANT: this module does not gate commands itself. The live Bash gate
is `app/harness/safety.py` (`check_bash_command`), which runs UPSTREAM in
two places: the harness's PreToolUse hook that
`install_default_safety_hook` registers, and `agent_mcp/main.call_tool`
at dispatch. If you invoke this module standalone — importing `_bash` or
`call_tool` directly, outside the harness and outside the aggregator's
dispatch — there is no gate at all. The one thing enforced here rather than
upstream is the substrate below, and it is here precisely because a string gate
can be out-spelled: it holds for a command that reached this file by import too.

Both non-bench spawn paths (foreground, and `run_in_background`) run the
command under the protected-path bubblewrap profile in
`agent_mcp/_path_sandbox.py`, so a write into a protected entry fails in the
kernel rather than depending on a parser recognising the shape. A bench or eval
session instead gets the read-only profile (`_tool_sandbox.bwrap_argv`). Both
wrappers fail open — no bwrap means the bare spawn, with a WARNING and `/state`
reading `protected_path_sandbox.fallback` — and neither one changes the shell,
the cwd, the environment, the process-group semantics or the output contract.

Every spawn path also runs the command inside a transient systemd scope carrying a
memory, memory-swap and task ceiling (`agent_mcp/_resource_ceiling.py`, #2578) — the
other half of the substrate this module exists to provide, and the half a string guard
cannot be: a command that forks or allocates is not destructive-shaped. The scope is
created in `lloyd.slice`, never `app.slice`, and the ceiling reports armed/unavailable on
`/state` as `bash_resource_ceiling` rather than failing open silently, in the same
vocabulary as the two sandbox keys below. When a limit stops a command, the tool result
names the limit and its value.

Every spawn path also runs that argv inside a transient systemd scope carrying a
memory, memory-swap and task ceiling (`agent_mcp/_resource_ceiling.py`, #2578) — the
other half of the substrate below, and the half a string guard can never be, because a
command that forks or allocates is not destructive-shaped. The scope is created in
`lloyd.slice` and never `app.slice`; the ceiling reports armed/unavailable as
`bash_resource_ceiling` on `/state`, in the same `enforcing`/`fallback` vocabulary as the
two sandbox keys above, and when a limit stops a command the result names the limit and
its value rather than leaving `[exit code: 137]` to be interpreted.

A foreground command that rewrites a `.py` inside a git work tree gets the
same pyflakes delta block `Edit` does (`_bash_edit_diagnostics`, #695).

A background session's foreground command that leaves a git-ignored path in the
live checkout is told so on the same result (`_bash_tree_strays`).

A failing command whose output carries `no such column: <name>` against a store
under the data root gets that table's real columns on one more line, read off the
store at that instant (`_bash_schema_hint`, #2703). It adds nothing when the table
or store cannot be recovered, and it opens every store read-only.

A foreground command whose pipeline reported success while its FIRST component
failed gets one loud line after the output (`app/harness/bash_pipeline.py`,
#4049). bash reports a pipeline's LAST component's status, so `pytest -q | tail`
on a red suite is a green tool result today; the wrapper that recovers the
component status re-exits with the status the command already had, so the reported
`rc`, the `[exit code: N]` suffix and `is_error` are unchanged by it, and the note
is strictly additive. Its reach is narrow by construction and the line says so:
the FIRST component of the LAST pipeline only — a mid-stage failure, an earlier
pipeline in the same command, a producer killed by SIGPIPE (141), and any command
the shape check declines to wrap (no top-level `|`, a heredoc, an unbalanced
quote) are not detected.

Background mode (``run_in_background=true``) spawns the command with
stdout/stderr redirected to a file under ``~/lloyd-data/_pipeline/tasks/``,
returns the task id and output path immediately, and lets the harness
loop drain a completion notification on a later turn. See
``agent_mcp/_task_registry.py`` for the registry and the harness drain
hook in ``app/harness/loop.py``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import signal
import time
from typing import Any

from mcp.types import Tool

from agent_mcp import (_bash_change_ledger, _bash_edit_diagnostics, _bash_egress_proxy,
                       _bash_schema_hint, _bash_tree_strays, _path_sandbox,
                       _resource_ceiling, _rpc, _task_registry, _tool_sandbox)
from agent_mcp._shared import get_bound_session, text_result
# #3846: the child's environment is credential-filtered at every spawn site.
# `app.harness` is imported from `agent_mcp` elsewhere too (`capabilities` at
# `_resource_ceiling.py`), so this is not a new layering edge.
from app.harness import bash_pipeline, credential_store

logger = logging.getLogger("lloyd-builtin-bash")

# Set by _bash when the command exits non-zero or times out, read by
# call_tool to mark the CallToolResult as an error. A contextvar rather
# than a return-type change: _bash has six return points and the string
# return is what the harness's spill/truncation path expects.
_bash_failed: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_bash_failed", default=False
)

DEFAULT_TIMEOUT_MS = 120_000
MAX_TIMEOUT_MS = 600_000
OUTPUT_TRUNCATE_CHARS = 30_000

# Anything below this is read as SECONDS, not milliseconds. See _bash().
_SECONDS_CEILING_MS = 5_000


def _kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
    """Send SIGTERM (then SIGKILL after a short grace period) to the
    process group of `proc`. Requires the proc to have been spawned with
    start_new_session=True so it's the leader of its own pgid.
    """
    if proc.returncode is not None:
        return
    pid = proc.pid
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            proc.terminate()
        except ProcessLookupError:
            return

    async def _coup_de_grace() -> None:
        await asyncio.sleep(2.0)
        if proc.returncode is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    try:
        asyncio.get_running_loop().create_task(_coup_de_grace())
    except RuntimeError:
        pass


def _resolve_cwd(raw: Any) -> tuple[str | None, str | None]:
    """Validate an optional `cwd` argument. Returns (cwd, error_json).

    Without this the command always ran from the aggregator's own working
    directory (~/lloyd, set by supervisord), and the model compensated
    with a leading `cd` in compound commands.
    """
    if not raw:
        return None, None
    if not isinstance(raw, str):
        return None, json.dumps({"error": "cwd must be a string"})
    path = os.path.expanduser(os.path.expandvars(raw))
    if not os.path.isabs(path):
        return None, json.dumps({"error": f"cwd must be absolute, got {raw!r}"})
    if not os.path.isdir(path):
        return None, json.dumps({"error": f"cwd is not a directory: {path}"})
    return path, None


def _start_cwd() -> str | None:
    """The directory this call should start in when none was given.

    Delegates the whole decision — which key, which file, whether the directory is
    still usable, whether it sits inside the live checkout — to `app.session_cwd`, the
    module the three writers stamp through. That is the seam this file must not own: a
    policy copied here is a policy that drifts from the mint, and the drift reappears
    as a worker writing into the production tree.

    The session record IS the session: a round turn's Bash calls run under the
    implement turn's id, a grader's under the record `review.write_session` mints, an
    autonomy task's under the id `new_worker_session` mints. So a turn's start
    directory travels with the thing this tool already resolves, and nothing has to be
    threaded through a spawn to get it there.

    None is today's exact behaviour (the server's own directory) and is returned for a
    call with no session, a session that recorded nothing, and a record this process
    cannot read. Only the import is guarded: a backend older than this module must not
    lose its Bash tool over a missing file, which is not a failure the resolver itself
    can produce.
    """
    sid = get_bound_session()
    if not sid:
        return None
    try:
        from app import session_cwd
    except ImportError:
        return None
    return session_cwd.resolved_for(sid)


def _effective_cwd(cwd: str | None) -> str | None:
    """The precedence the whole tool obeys: argument, then session, then inherit.

    One function because the value it returns is handed to three different spawn
    paths from one place — background, the bwrap child, the foreground shell — and a
    precedence with three copies is a precedence with three chances to drift.
    """
    return cwd if cwd is not None else _start_cwd()


async def _bash(args: dict[str, Any]) -> str:
    """Run one shell command and return the text the model reads.

    Three things happen to the command string here, in this order: the safety
    gate has already run upstream (`app/harness/safety.py`, twice, and not in
    this module), the masked-pipeline capture may be appended to it
    (`app/harness/bash_pipeline.py`, #4049), and the result may gain one of the
    appended notes described in this file's docstring.

    **The masked-pipeline note is additive, and its reach is narrow.** A
    foreground command with a top-level `|` is run with three extra lines
    appended — one assignment command capturing `$PIPESTATUS` and `$?`, one
    marker line, and `exit $__lloyd_rc` — and when the overall status is 0 while
    the FIRST component of the LAST pipeline exited non-zero and not 141, one
    line is appended after the output. Nothing else: the reported `rc`, the
    `[exit code: N]` suffix, the `is_error` flag and every byte of the command's
    own output are what they were before the wrapper existed. Not detected, and
    the emitted line says so itself: a failure in a middle stage of `a | b | c`,
    an earlier pipeline in a multi-command script, a producer killed by SIGPIPE
    (141), a command with no top-level `|`, a command containing a here-document,
    and a background spawn — all of which are reported exactly as today, which is
    to say silently. Widening coverage past element 0 of the last pipeline needs
    a braced array spelling that survives the env-substitution pass, and there is
    none: `${PIPESTATUS[@]}` and `${PIPESTATUS[*]}` both arrive empty (#2953,
    measured again on this box 2026-11-11).
    """
    command = args.get("command", "")
    if not command or not isinstance(command, str):
        return json.dumps({"error": "command (string) is required"})

    # `timeout` is milliseconds, documented as such ("Max ms before kill,
    # default 120000"), and models routinely pass SECONDS anyway. That is not
    # model stupidity: Anthropic's own bash toolset takes seconds — see
    # `bash command timed out after {timeout}s` in
    # anthropic/lib/tools/agent_toolset.py:532 — so seconds is the trained
    # prior every checkpoint arrives with.
    #
    # The mismatch failed silently and expensively. On 2026-09-06 task #75
    # (AI Engineer monitor), running on the 35B secondary, passed
    # `timeout: 600` meaning ten minutes. The tool took it literally as
    # 0.6 seconds, SIGKILLed `ai-engineer-monitor.py --process-one` before
    # the RSS fetch finished, the model read the failure as "nothing to do",
    # and the run was recorded `status: success` with `[SILENT]` — so the
    # channel went unmonitored while the scheduler reported green.
    #
    # Sub-5-second kills are never what a caller wants from a shell command,
    # so interpret anything under the ceiling as seconds and scale it. Values
    # at or above the ceiling are taken as milliseconds, then clamped.
    timeout = int(args.get("timeout", DEFAULT_TIMEOUT_MS) or DEFAULT_TIMEOUT_MS)
    if 0 < timeout < _SECONDS_CEILING_MS:
        timeout *= 1_000
    timeout_ms = timeout if timeout > 0 else DEFAULT_TIMEOUT_MS
    timeout_ms = min(timeout_ms, MAX_TIMEOUT_MS)
    timeout_s = timeout_ms / 1000.0

    cwd, err = _resolve_cwd(args.get("cwd"))
    if err:
        return err
    # #1906: the ONE place the start directory is applied, before the argument
    # forks into its three spawn paths (background :160, the bwrap child via
    # `bwrap_argv(command, cwd)` :187, the foreground shell :205 — all of which take
    # `cwd` from here). With no argument, `_resolve_cwd` returned None and all three
    # inherited this process's cwd, which for every worker is the LIVE CHECKOUT;
    # that is how a grader's `.t/<hash>/r<item>/` fixture and a probe's
    # `eval/uptake/classifier-report.json` came to sit on production `main`, with an
    # hourly datawatch alert as the only notice, hours later and never attributed.
    # Applying it here rather than in each path is what keeps foreground, background
    # and sandbox from drifting apart — three copies of a precedence are three
    # chances to get one wrong, and the wrong one shows up as a stray write again.
    cwd = _effective_cwd(cwd)

    sandboxed = _tool_sandbox.current_sandboxed.get()
    snap = lsnap = None
    if args.get("run_in_background"):
        if sandboxed:  # `main.call_tool` refuses this first; never rely on it
            _bash_failed.set(True)
            return json.dumps({"error": "background Bash is not available in a read-only session"})
        # P9: a background child may use lloyd_rpc too, bounded by the
        # foreground ceiling; its parent is retired by its deadline, and it
        # gets no trailer — its result is returned before it has run.
        env, _parent = _rpc.bash_env(sandboxed=False, timeout_s=0.0, background=True)
        # #3768, the same one key as the foreground branch below: a detached child
        # that carries no session id cannot say who ran it, and the linker's `--apply`
        # gate reads exactly that. Background Bash is refused for a sandboxed session
        # above, so this call is never a bench or eval one.
        env = _merge_session_id(env, sandboxed=False)
        # #3846: a detached child outlives the turn that spawned it and its output
        # lands in a file the model reads back, so it is the least auditable of the
        # three spawn sites and the last one that should still hold a real token.
        env = _vault_for_child(env)
        return await _spawn_background(command, _background_label(args), cwd, env=env)

    # P9: `lloyd_rpc` env for the shell, only when the loop stamped this call
    # (`harness.rpc.enabled` for the turn) and never for a sandboxed session (which inherits the environment exactly as
    # before and has the credential unset inside bwrap besides). The parent is
    # handed to `call_tool` for the trailer and retired there.
    rpc_env, rpc_parent = _rpc.bash_env(sandboxed=sandboxed, timeout_s=timeout_s,
                                        background=False)
    _rpc.current_parent.set(rpc_parent)

    # #4049: the masked-pipeline capture, composed only on the cheap shape check
    # (`app/harness/bash_pipeline.py`) and only for a foreground spawn — a
    # background command returns above, before this line, and its result is a file
    # the model reads back rather than a result this function can annotate.
    #
    # `exec_command` is what reaches the shell; `command` stays the caller's text
    # for every other reader in this function — the `.py` edit snapshot, the schema
    # hint, the stray-path note and the timeout payload all describe what was
    # asked for, not what was appended to it. The wrapper re-exits with the status
    # the command already had, so `proc.returncode` is still the only status this
    # tool reports on.
    wrapped = bash_pipeline.capture_wrapper(command)
    exec_command = command if wrapped is None else wrapped

    try:
        # start_new_session=True puts the shell (and everything it
        # spawns — pipes, valgrind, child binaries) into its own process
        # group. That lets us SIGTERM/SIGKILL the whole tree on cancel
        # or timeout via os.killpg. Without this, killing only the shell
        # leaves grandchildren (e.g. valgrind under `timeout`) running.
        if sandboxed:
            # A bench or eval session: the command runs in a read-only
            # bubblewrap sandbox (see `_tool_sandbox`). Checked again here,
            # not only in `call_tool`, so the one path that executes a
            # command cannot run a sandboxed session's command bare.
            ok, sb_err = await asyncio.to_thread(_tool_sandbox.sandbox_available)
            if not ok:
                _bash_failed.set(True)
                return json.dumps({"error": f"read-only sandbox unavailable ({sb_err}); "
                                            "not running unsandboxed"})
            # #2578: the ceiling wraps the argv `_tool_sandbox` built, never around it.
            # A bench or eval arm is not exempt — it is the path where a command runs on
            # the box's own resources while a grader waits, and the item scopes the
            # ceiling to "bench/eval arms included".
            # #4807: the deadline is read here, where `timeout_s` is in scope, because
            # `apply`/`scope_argv` have no idea what budget the caller decided on — and this
            # arm is awaited by the same `wait_for(…, timeout_s)` below, so the same number is
            # the right cap. A detached descendant therefore cannot outlive a budget the tool
            # has already spent.
            sb_argv, ceiling_report = _resource_ceiling.apply(
                _tool_sandbox.bwrap_argv(exec_command, cwd),
                time.monotonic() + timeout_s)
            proc = await asyncio.create_subprocess_exec(
                *sb_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                # #3846: bwrap read-binds the tree and unsets the RPC names, but it
                # inherits bwrap's own environment, and `launcher_env(None)` starts
                # from `os.environ` — so the read-only bubble was never a credential
                # boundary. A bench or eval arm must not measure what a real token
                # makes possible, and a graded run's stdout goes to an artifact.
                env=_vault_for_child(_resource_ceiling.launcher_env(None)),
                start_new_session=True,
            )
        else:
            # Pre-images for the post-edit rail, taken before the shell can
            # touch them. A sandboxed session cannot write, so it has none.
            try:
                snap = await asyncio.to_thread(
                    _bash_edit_diagnostics.snapshot, command, cwd)
            except Exception:
                logger.warning("bash edit snapshot failed", exc_info=True)
                snap = None
            lsnap = await _ledger_snapshot(command, cwd)  # #5035: undo for Bash writes
            # Every session that is allowed to change this machine still may
            # not change these paths, and the guarantee is the kernel's, not
            # the parser's: `_path_sandbox` hands the same command to bwrap
            # with one read-only bind per protected entry (`/bin/sh -c`, the
            # shell `create_subprocess_shell` was already running). Fail-open:
            # `wrap` returns a bare spawn plus False when bwrap cannot build,
            # and says so on the log and on `/state`.
            sb_argv, sb_enforced = await asyncio.to_thread(_path_sandbox.wrap,
                                                           exec_command, cwd)
            # #2578: outside the path sandbox's argv, so the command keeps bwrap's
            # read-only binds AND gets a bound on what its subtree may consume. The
            # ceiling is the other half of what this module's docstring says it is for:
            # a runaway command is not destructive-shaped, so no string guard sees it.
            # #4807: and the deadline that makes the scope's lifetime finite. Until this line
            # the ceiling bounded memory and tasks but never time, so a `nohup setsid sleep 600
            # &` planted in one call stayed in that call's cgroup after the call returned and
            # kept its unit `active/running` forever — the leak, and the source of the 1205
            # failed ceiling units measured on 2026-12-03. `timeout_s` is this call's own
            # wall-clock budget (:265), the same value the `wait_for` below counts down, and
            # `RUNTIME_GRACE_SEC` is the module's single named grace on top of it.
            sb_argv, ceiling_report = await asyncio.to_thread(
                _resource_ceiling.apply, sb_argv, time.monotonic() + timeout_s)
            proc = await asyncio.create_subprocess_exec(
                *sb_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd,
                # #3213: the marker is this module's to set, not the invoker's to
                # hand down. On the fail-open argv nothing bound anything read-only,
                # so leaving an inherited `LLOYD_PATH_SANDBOX=enforced` in the child's
                # environment has it reporting a substrate it is not running under.
                env=_vault_for_child(
                    _path_sandbox.child_env(
                        # #3768: the session id merges in before the two env builders,
                        # so it rides on the inherited environment rather than replacing
                        # it. Unstamped (`rpc_env` None, which is every turn while
                        # `harness.rpc.enabled` is false) the child still learns whose
                        # Bash it is; sandboxed, `_merge_session_id` adds nothing and
                        # bwrap unsets the name besides.
                        _resource_ceiling.launcher_env(
                            _merge_session_id(rpc_env, sandboxed=sandboxed)),
                        sb_enforced),
                    # #3846 applied OUTSIDE the two builders rather than inside them:
                    # both are shared with other callers (`launcher_env` with the
                    # autonomy launcher, `child_env` with the RPC layer), and a
                    # credential rule belongs at the place a child is actually spawned,
                    # not in a helper that several spawns do not happen in.
                ),
                start_new_session=True,
            )
    except Exception as exc:
        return json.dumps({"error": f"failed to spawn shell: {exc}"})

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        _kill_proc_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        await _ledger_record(lsnap)
        _bash_failed.set(True)
        return json.dumps({
            "error": f"command timed out after {timeout_ms}ms",
            "command": command,
        })
    except asyncio.CancelledError:
        # Harness cancelled this dispatch (Stop button → cancel_event →
        # call_tool task cancelled). Kill the whole process group so
        # long-running children (valgrind, etc.) don't outlive the turn.
        _kill_proc_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        if lsnap is not None:  # a cancelled task cannot await; hand it to a thread
            asyncio.get_running_loop().run_in_executor(None, _bash_change_ledger.record, lsnap)
        raise

    await _ledger_record(lsnap)
    output = stdout.decode("utf-8", errors="replace") if stdout else ""

    # #4049: peel the capture's marker off the tail BEFORE the truncation check, so
    # the bytes that decide truncation, the bytes the model reads and the `(no
    # output)` substitution are the ones the command wrote — the three appended
    # lines contribute nothing to any of them. `captured_status` is the FIRST
    # component's status; a marker that reports an overall status other than the
    # one the spawn actually returned is discarded rather than trusted, because a
    # wrapper that cannot reproduce the real status has no business commenting on
    # it, and this tool's every verdict is `proc.returncode`.
    captured_status: int | None = None
    if wrapped is not None:
        output, captured_status, captured_rc = bash_pipeline.split_marker(output)
        if captured_rc != (proc.returncode if proc.returncode is not None else -1):
            captured_status = None

    truncated = False
    if len(output) > OUTPUT_TRUNCATE_CHARS:
        output = output[:OUTPUT_TRUNCATE_CHARS] + "\n[... output truncated ...]"
        truncated = True

    rc = proc.returncode if proc.returncode is not None else -1

    # #2578: the ceiling's own verdict, read off the counters the child's scope dumped
    # at exit. This is the whole reason the reporter exists: an OOM kill reaches this
    # function as rc=-9 (137 through a shell) with no message anywhere, and a fan-out
    # that could not fork reaches it as whatever its shell felt like. Read from the
    # kernel's high-water marks rather than from the exit status, and appended whether or
    # not the command claims it succeeded — the pids cap can leave a shell that thrashed,
    # retried and eventually exited 0, and a bound that only reports when the command
    # agrees it failed is a bound nobody sees tripped.
    #
    # Nothing is appended when no limit tripped, so a benign command's output is
    # byte-identical to what it was before the ceiling existed.
    # `rc` rides in beside the counters (#2924): the durable sample row is a peak AND an
    # exit status, and a 4 GiB command that exited 0 is not the same measurement as a 4 GiB
    # command the ceiling killed with 137. This is the same value the `[exit code: N]`
    # suffix below carries, computed one line up.
    ceiling_note = (_resource_ceiling.finish(ceiling_report, rc)
                    if ceiling_report is not None else None)

    if rc != 0:
        # Surface non-zero exit + output. Don't wrap in JSON — the SDK
        # Bash returned the raw mixed stream so the model can read
        # error messages directly. Flagged as an error result explicitly:
        # the payload is raw output, so the JSON sniffer in `text_result`
        # has nothing to go on.
        suffix = f"\n[exit code: {rc}]"
        if truncated:
            suffix = f"\n[truncated]" + suffix
        _bash_failed.set(True)
        text = (output or "(no output)") + suffix + (f"\n{ceiling_note}"
                                                    if ceiling_note else "")
        # #2703: a `no such column` against a runtime store answers with that
        # table's real columns, read off the store at this instant, so the guesser
        # cannot re-guess. Applied before the diagnostics so the line sits with the
        # error it explains; adds nothing when the schema cannot be proven.
        text = await _with_schema_hint(text, command, cwd)
        return await _with_edit_diagnostics(text, snap)

    if not truncated:  # otherwise the marker is already inside `output`
        output = output if output else "(no output)"
    if ceiling_note:
        output = f"{output}\n{ceiling_note}"
    # #4049: the one loud line, and only where a success was reported. A command
    # that exited non-zero already carries `[exit code: N]` and `is_error`, and this
    # note deliberately never joins it — that is what keeps the whole instrument
    # additive and every non-zero result byte-identical to the one it would have
    # returned yesterday. `_bash_failed` is NOT set here: an error flag flipped by a
    # note would be the semantics change this round's goal rules out, and the rate
    # in `app/tool_quality.py` is what decides whether it ever should be (#4049
    # step 5). The line names its own reach, so a clean reading cannot be mistaken
    # for a covered command.
    masked_note = bash_pipeline.masked_note_for(captured_status, rc)
    if masked_note:
        output = f"{output}\n{masked_note}"
    return await _with_edit_diagnostics(output, snap)


async def _append_ceiling_note(log_path, report) -> None:
    """Wait for a finished background task's ceiling dump and append its line to its log.

    Off the loop on purpose: `finish` waits for the in-scope reporter to write, and a
    detached task's log is append-only, so a slow dump delays nothing the model is
    waiting on. No line is written when no limit tripped, which is the common case and
    leaves the log exactly what the command wrote into it.
    """
    try:
        note = await asyncio.to_thread(_resource_ceiling.finish, report)
        if note:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n{note}\n")
    except Exception:
        logger.warning("background ceiling note failed", exc_info=True)


async def _with_edit_diagnostics(text: str, snap) -> str:
    """`text` plus the `.py` blocks, off the loop; the plain text on any failure."""
    if snap is None:
        return text
    try:
        return await asyncio.to_thread(_bash_edit_diagnostics.append, text, snap)
    except Exception:
        logger.warning("bash edit diagnostics failed", exc_info=True)
        return text


async def _with_schema_hint(text: str, command: str, cwd: str | None) -> str:
    """`text` plus one column line for a wrong-column sqlite error, off the loop.

    Threaded because it opens a database, and the pool holds write locks on
    `workers.db`: a synchronous open on the event loop would stall every other
    dispatch in this process on a lock the tool has no business waiting for. The
    plain text comes back on any failure, including this wrapper's own.
    """
    try:
        return await asyncio.to_thread(_bash_schema_hint.append, text, command, cwd)
    except Exception:
        logger.warning("bash schema hint failed", exc_info=True)
        return text


def _background_label(args: dict) -> str:
    """The human label for a background task row.

    Prefers the caption the model already wrote for this call, which
    arrives in the request's ``_meta`` (see ``main.META_SUMMARY``). Bash
    used to ask for this separately, as a `description` argument described
    as "Short human-readable description (informational only)" — which is
    the same question the injected `summary` display parameter asks, one
    key earlier in the same object. A model answers that question once.
    When it answered into `description`, the call still validated (a real
    Bash argument) and the transcript caption was silently empty: 49
    consecutive Bash calls across two sessions on 2026-09-07, none of
    which had a summary and every one of which had a `description`. The
    argument is no longer advertised; it is still read so a session that
    learned the old shape keeps labelling its tasks while it drains.
    """
    legacy = args.get("description")
    if isinstance(legacy, str) and legacy.strip():
        return legacy.strip()
    return (_task_registry.current_call_summary.get() or "").strip()


def _merge_session_id(env: dict[str, str] | None, *, sandboxed: bool
                      ) -> dict[str, str] | None:
    """Add the caller's session id to a spawn env, keeping `None` meaning inherit.

    #3768. Both spawn branches build the child environment through
    `_resource_ceiling.launcher_env` and `_path_sandbox.child_env`, and both of those
    read a `None` as "start from `os.environ`". So the merge has two shapes it must
    not take: returning a bare `{LLOYD_SESSION_ID: sid}` would be handed to
    `create_subprocess_exec` as a complete environment and strip `PATH` from every
    Bash child on the machine (`launcher_env` would then copy that one-key dict, not
    the process env), and returning `{}` where the caller passed `None` would do the
    same thing one step later. Hence: `None` in, `None` out when there is nothing to
    add; a copy with the one key merged in otherwise.

    A sandboxed call is not given the id. `_rpc.session_id_env` already answers `{}`
    for one, and bwrap unsets the name besides (`_tool_sandbox.bwrap_argv`,
    `rpc_policy.ENV_NAMES`), so a bench or eval child keeps today's environment.
    """
    extra = _rpc.session_id_env(sandboxed=sandboxed)
    if not extra:
        return env
    # The same rule the two builders below apply, and for the same reason: `None` is
    # the caller's way of saying "from the process environment", so merging into a
    # `None` has to materialise that environment first. Measured at this round's first
    # attempt, which did not: `{**(env or {}), **extra}` handed the spawn a one-key
    # environment, and the child's `env` came back as `LLOYD_SESSION_ID` plus whatever
    # bwrap, the scope launcher and bash set for themselves — no `PATH` from the
    # aggregator, and no caller-set variable. (The launcher is named without its
    # command here because one static node counts every occurrence of that command's
    # name in this file, and its zero is what pins the argv living in one module.)
    # No rebuild-freeze check here, deliberately. The freeze is a property of the
    # store, so it is enforced at the write site: `link_stranded_entities.main` asks
    # its own `writes_disabled_by_rebuild()` before it opens a transaction, and that
    # order is what makes the refusal readable. Suppressing the id for a frozen turn
    # instead would make the script answer a store question with "no session is
    # established", sending the next reader looking for a missing export. The id is
    # identity; the freeze is privilege, and only one of them belongs in this function.
    base = os.environ if env is None else env
    return {**base, **extra}


def _child_grant_scope() -> str:
    """The grant scope of the turn whose command is about to be spawned, or "".

    Read through `agent_mcp.egress.scope_context`, the same derivation the pool and
    the destination gate use, so a credential grant and an egress grant are keyed
    to one string and cannot mean different things. Empty means no scope, which
    `credential_store` reads as no grant — the child gets placeholders.
    """
    try:
        from agent_mcp import egress
        return str(egress.scope_context().get("scope") or "")
    except Exception as exc:  # noqa: BLE001 - no scope must mean placeholders
        logger.debug("credential scope unavailable (%s); spawning with placeholders",
                     exc)
        return ""


def _vault_for_child(env: dict[str, str] | None) -> dict[str, str]:
    """The environment a Bash child is handed, with the two rules that must never be
    per-site: #3846's credential placeholders and #4044's egress recorder.

    Called at all three spawn sites — sandboxed foreground, plain foreground, and
    background — because a guard that lives on one of two write surfaces is not a
    guard: the value the child can read stops being a secret only if there is no
    branch where it still is. A `None` arrives meaning "inherit `os.environ`" and
    leaves as a complete materialised environment, never a narrowed dict, which is
    #3768's trap (`_merge_session_id`'s docstring carries the failure it produced).

    A scope holding a live `credential:<NAME>` grant gets the real value; everything
    else in the environment is passed through untouched, including `PATH` and
    `XDG_RUNTIME_DIR`, which the scope launcher named in `_resource_ceiling` and
    ordinary commands need. (The launcher is deliberately not named by its command
    here: a static node counts every occurrence of that command in this file, and
    its zero is what pins the argv living in one module — the same reason
    `_merge_session_id`'s comment spells it out.)

    The recorder rides here for the same reason the vault pass does, and it is applied
    after it so a proxy variable can never be mistaken for a vaulted name. Both rules
    are per-turn, and the recorder's own answer is `{}` whenever the flag is off (the
    shipped default) or the session is a sandboxed bench or eval arm — in which case
    what the child receives is byte-identical to what it received before this existed.
    The name still says "vault" because #3846's structural node counts THIS name at
    three call sites; renaming it would move that invariant without moving the check, and
    the recorder's rule is applied INSIDE it rather than as a wrapper at the three
    spawns for the same reason — `tests/test_bash_egress_proxy.py` re-runs that node's
    count and then proves the body composes `_egress_proxy_for_child`, which is what
    makes "all three spawn sites" one countable fact instead of three places a future
    edit can get wrong.
    """
    return _egress_proxy_for_child(
        credential_store.vaulted_env(env, scope=_child_grant_scope()))


def _egress_proxy_for_child(env: "dict[str, str] | None") -> dict[str, str]:
    """Add the #4044 recording proxy's variables, or change nothing at all.

    No key is added unless `_bash_egress_proxy.proxy_env_for_turn()` answered with
    variables, and it answers `{}` whenever `harness.egress_policy.bash_record` is off
    (the shipped default) or the turn is a sandboxed bench or eval arm. That shape —
    return the argument when there is nothing to add — is the whole flag-off guarantee,
    and it is asserted as a key-by-key comparison on a real child in
    `tests/test_bash_egress_proxy.py` rather than as a claim about a config default. The
    fleet's `curl` health checks are the reason #2269's Bash narrowing got reverted, so
    "off means the child's environment is yesterday's" has to be a measured property of
    the spawn, not a reading of a YAML file.
    """
    # Materialise first, add second. A `None` arrives meaning "inherit `os.environ`" and
    # must never leave as `None` — #3768's trap, which `_vault_for_child`'s docstring
    # carries (`credential_store.vaulted_env`, the other builder on this path, has the same
    # `dict | None` signature for the same reason). The flag-off branch therefore returns a
    # copy rather than its argument: one dict, and a signature that cannot hand `None` to
    # `create_subprocess_exec` from either branch.
    base = dict(os.environ) if env is None else dict(env)
    extra = _bash_egress_proxy.proxy_env_for_turn()
    if extra:
        base.update(extra)
    return base


async def _spawn_background(command: str, description: str, cwd: str | None = None,
                            env: dict[str, str] | None = None) -> str:
    """Spawn the command detached, log to disk, return task descriptor.

    The subprocess inherits its own stdout/stderr (the open file fd we
    pass via ``create_subprocess_exec``), so output flushes to disk in
    real time without the harness in the loop. A waiter task watches
    `proc.wait()` and pushes a completion record onto the registry; the
    harness drains it on the next turn boundary.
    """
    session_id = get_bound_session()
    record, log_fd = await _task_registry.register(
        session_id=session_id, command=command, description=description,
    )
    try:
        # Same substrate as a foreground command, minus `--die-with-parent`:
        # this child is meant to outlive the call that returned its id, and it
        # keeps `bash -c` because that is what this path already execs.
        sb_argv, sb_enforced = await asyncio.to_thread(_path_sandbox.wrap, command,
                                                       cwd or os.getcwd(),
                                                       background=True)
        # #2578: a long task is the one the ceiling matters most for, because a runaway
        # in a detached task has no 120 s timeout waiting for it — the deadline reaps
        # the *record*, not the process tree, and nothing else bounded its consumption.
        # The scope is the same one a foreground call gets; `apply` does not add
        # `--die-with-parent`, which the path sandbox already withheld here.
        #
        # #4807 adds the deadline to the two FOREGROUND arms and pointedly not here: no number
        # is available to pass (this path has no `timeout_s`, and the comment above is the
        # reason — nothing is waiting for this task), and a fixed cap would kill exactly the
        # work this arm exists for, including an engine boot or a monitor loop started with
        # `run_in_background=true`. `apply`'s second argument is therefore `None` by omission,
        # which is what makes `scope_argv` emit no `RuntimeMaxSec=` at all — and the same
        # absence is what keeps `finish`'s reap off this scope, since a background task is
        # still running when `finish` is called for it. A detached background task is bounded by
        # MemoryMax/TasksMax, as before, and by nothing in time, as before.
        sb_argv, _ceiling_report = await asyncio.to_thread(
            _resource_ceiling.apply, sb_argv)
        proc = await asyncio.create_subprocess_exec(
            *sb_argv,
            stdout=log_fd,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd or os.getcwd(),
            # #3213, the same reason as the foreground call above. A detached task is
            # the worse half of it: its only record is the file it writes, so a
            # background command that inherited the marker testifies to a substrate
            # it never had, in a log nothing else can re-check.
            env=_path_sandbox.child_env(_resource_ceiling.launcher_env(env),
                                        sb_enforced),
            close_fds=True,
        )
    except Exception as exc:
        try:
            os.close(log_fd)
        except OSError:
            pass
        return json.dumps({"error": f"failed to spawn shell: {exc}"})

    _task_registry.attach_process(record, proc)
    _task_registry.start_waiter(record)

    if _ceiling_report is not None:
        # #2578: a detached task's ceiling verdict has no tool result to ride on — this
        # call returned its id before the command ran — so it goes into the task's own
        # log, which is the file the harness tells the model to Read. The completion
        # notification carries the exit code and this carries the reason for it, a moment
        # later: reading the dump needs the child to be gone.
        asyncio.create_task(_append_ceiling_note(record.output_path, _ceiling_report))

    return json.dumps({
        "task_id": record.task_id,
        "output_file": str(record.output_path),
        "started_at": record.started_at,
        "session_id": session_id,
        "note": (
            f"Command running in background. Read {record.output_path} "
            "to inspect progress. A <task_notification> will appear on a "
            "later turn when it completes."
        ),
    })


async def _bg_task_drain(args: dict[str, Any]) -> str:
    """Internal harness helper: pop pending background-task completions
    for the calling session and return them as JSON.

    Hidden from the LLM (filtered by the leading-underscore rule in
    ``app.harness.tool_schema.build_tool_list``); only the harness's
    between-turn drain hook calls this.
    """
    session_id = get_bound_session()
    records = await _task_registry.drain_completed_for_session(session_id)
    notifications = []
    for r in records:
        # The queue carries two kinds now. A DiagnosticsRecord has no
        # subprocess, no exit code and no output file for the model to Read,
        # so it cannot be squeezed into the background-task shape.
        if isinstance(r, _task_registry.DiagnosticsRecord):
            notifications.append({
                "kind": "diagnostics",
                "diagnostics_kind": r.kind,
                "status": r.status,
                "files": list(r.files),
                # Named separately of `files` because they are not the same
                # claim: `files` is what this session edited, these are the
                # files its edit broke that it never opened (#694). The router
                # logs both, so a transcript can tell the two apart without
                # parsing the XML.
                "elsewhere_files": list(r.elsewhere_files),
                "xml": _task_registry.format_diagnostics_notification(r),
            })
            continue
        notifications.append({
            "kind": "bg_task",
            "task_id": r.task_id,
            "status": r.status,
            "exit_code": r.exit_code,
            "output_file": str(r.output_path),
            "xml": _task_registry.format_notification(r),
        })
    return json.dumps({"notifications": notifications})


async def list_tools():
    return [
        Tool(
            name="Bash",
            description=(
                "Use only for shell work — builds, git, tests; to read or search files use Read, Grep or Glob instead.\n\n"
                "Execute a bash command. Merged stdout/stderr, default "
                "timeout 120000ms (max 600000ms), output truncated at 30000 "
                "characters. Inner voice safety rules apply upstream."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run"},
                    "timeout": {
                        "type": "integer",
                        "description": "Max ms before kill (default 120000, max 600000)",
                    },
                    "cwd": {
                        "type": "string",
                        "description": (
                            "Absolute working directory for the command. "
                            "Defaults to the MCP server's own directory "
                            "(~/lloyd). Use this instead of a leading `cd`."
                        ),
                    },
                    "run_in_background": {
                        "type": "boolean",
                        "description": (
                            "If true, spawn the command detached and return "
                            "immediately with a task_id and output_file path. "
                            "Read the output_file to inspect progress; a "
                            "<task_notification> message will appear on a later "
                            "turn when the command exits."
                        ),
                    },
                },
                "required": ["command"],
            },
        ),
        Tool(
            name="_BackgroundTaskDrain",
            description=(
                "Internal: pop pending background-task completion records "
                "for the current session. Hidden from the model; called by "
                "the harness drain hook between turns."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


async def call_tool(name: str, arguments: dict):
    if name == "Bash":
        token = _bash_failed.set(False)
        ptok = _rpc.current_parent.set(None)
        try:
            # A background session's call is bracketed by a read of the live
            # checkout's ignored paths; one that appeared is named on this result
            # (`_bash_tree_strays`). None for every other session, and a no-op then.
            sid = get_bound_session()
            sandboxed = _tool_sandbox.current_sandboxed.get()
            stray_snap = (None if sandboxed
                          else await _bash_tree_strays.before(sid, arguments))
            text = await _bash(arguments)
            text = await _bash_tree_strays.after(
                text, stray_snap, sid, (arguments or {}).get("command"))
            # P9: one line saying how many tool calls this shell made through
            # lloyd_rpc, after the output (so a JSON error payload is sniffed
            # before it, below, via the explicit flag). Nothing when none.
            trailer = _rpc.finish(_rpc.current_parent.get())
            _rpc.current_parent.set(None)
            if trailer:
                text = f"{text}\n{trailer}"
            # `None` lets text_result sniff the payload — that catches the
            # early-return JSON errors (bad cwd, missing command, spawn
            # failure). The flag only has to cover what sniffing can't see:
            # a non-zero exit, whose payload is raw command output.
            return text_result(text, is_error=True if _bash_failed.get() else None)
        finally:
            # A cancelled Bash still retires its parent, so a script the
            # process-group kill missed cannot keep calling in.
            _rpc.finish(_rpc.current_parent.get())
            _rpc.current_parent.reset(ptok)
            _bash_failed.reset(token)
    elif name == "_BackgroundTaskDrain":
        text = await _bg_task_drain(arguments)
    else:
        text = json.dumps({"error": f"Unknown tool: {name}"})
    return text_result(text)


async def _ledger_snapshot(command: str, cwd: str | None):
    """#5035: pre-images of this foreground command's write targets for the change
    ledger (`agent_mcp/_bash_change_ledger.py`), off the loop; None on any failure."""
    try:
        return await asyncio.to_thread(
            _bash_change_ledger.snapshot, command, cwd, get_bound_session() or "",
            turn_id=_task_registry.current_turn_id.get(),
            call_id=_task_registry.current_call_id.get())
    except Exception:  # noqa: BLE001 — undo bookkeeping never fails the command
        logger.warning("bash change-ledger snapshot failed", exc_info=True)
        return None


async def _ledger_record(lsnap) -> None:
    """#5035: record what the command changed, off the loop; never raises."""
    if lsnap is None:
        return
    try:
        await asyncio.to_thread(_bash_change_ledger.record, lsnap)
    except Exception:  # noqa: BLE001
        logger.warning("bash change-ledger record failed", exc_info=True)
