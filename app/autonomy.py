"""Lloyd autonomy helpers — task-file I/O and single-task execution.

Scheduling, KG pipeline dispatch, and worker orchestration now all live in
the unified work queue (see workers/ and architecture/workers.md).
This module provides the task-file CRUD + `run_task()` that the
`scheduled-task` source and the `/api/autonomy/run` endpoint both call.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import functools
import json
import re
import subprocess
import time
import logging
import os
import threading
import traceback
from pathlib import Path
from typing import Optional


# High-precision phrases that suggest a tool/subprocess failed even though the
# agent's turn completed successfully. Used by _detect_silent_failures() to flag
# runs whose summary should not be trusted as a clean success.
from app.data_root import vault_root
_SILENT_FAILURE_PATTERNS = [
    re.compile(r"\bfailed because\b", re.IGNORECASE),
    re.compile(r"\bTraceback \(most recent call last\)"),
    re.compile(r"\bexit code\s+[1-9]\d*\b"),
    re.compile(r"\b(?:FileNotFoundError|PermissionError|ModuleNotFoundError|"
               r"ImportError|KeyError|AttributeError|TypeError|ValueError)\b\s*:"),
]


def _detect_silent_failures(text: str, expected: Optional[list] = None) -> list[str]:
    """Return the failure-indicator snippets found in text, or [].

    `expected` (task frontmatter `expected_error_patterns`) suppresses matches a
    task deliberately provokes — #48's dry-run is REQUIRED to raise
    FileNotFoundError while the graph is missing, which produced 33 false
    positives in a week and taught everyone to ignore the indicator.
    """
    if not text:
        return []
    patterns = []
    for pat in (expected or []):
        try:
            patterns.append(re.compile(str(pat), re.IGNORECASE))
        except re.error:
            patterns.append(None)  # fall back to substring below
    hits = []
    for pat in _SILENT_FAILURE_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        start = max(0, m.start() - 30)
        end = min(len(text), m.end() + 80)
        snippet = text[start:end].strip().replace("\n", " ")
        suppressed = False
        for exp, compiled in zip(expected or [], patterns):
            if compiled is not None:
                if compiled.search(snippet):
                    suppressed = True; break
            elif str(exp).lower() in snippet.lower():
                suppressed = True; break
        if not suppressed:
            hits.append(snippet)
    return hits

import yaml

from agent_mcp._shared import AUTONOMY_TASK_FIELDS, parse_frontmatter_text

logger = logging.getLogger("lloyd-autonomy")

AUTONOMY_DIR = vault_root() / "autonomy"
# Every task-file / run-record / daily-note write here goes through
# `atomic_write_text` (see `_update_task_field`), so the watchdog's executor-thread
# scan of this same fleet can never read one of them mid-write.
from app.atomic_io import atomic_write_text, scratch_dir_for
from app.paths import AUTONOMY_RUNS_DIR  # anchored to DATA_ROOT
from app.run_acceptance import (
    GRADE_KEY as _ACCEPTANCE_GRADE_KEY,
    DispatchTrace, acceptance_text, block_call_names,
    grade_run,
    parse_acceptance,
)
from app.silent_sentinel import SILENT_SENTINEL, is_silent_response, run_is_silent
from app.tool_surface import TOOL_SURFACE_KEY, unusable_tool_surface
from app.paths import LLOYD_HOME  # the checkout root, not this file's directory

def recover_stuck_tasks() -> list:
    """Reset tasks stuck in_progress past their timeout, and rearms retired ones.

    Two recovery paths share this scan because they are the same shape — a task
    in a resting state with nothing that ever leaves it — and because the pool's
    tick and the startup hook already call exactly this one function
    (`workers/sources/scheduled_task.py`, `app/routers/autonomy.py`). A second
    scan would be a second place for the same predicate to drift.

    Returns the ids recovered by EITHER path.
    """
    recovered = []
    if not AUTONOMY_DIR.exists():
        return recovered
    now = datetime.datetime.now(datetime.timezone.utc)
    for path in AUTONOMY_DIR.glob("*.md"):
        if not re.match(r"\d+-", path.name):
            continue  # only NN-name.md task files; skip _config.md, reports, notes
        task = _parse_task_file(path)
        if not task:
            continue
        status = str(task.get("status", "")).strip()
        if status == "failed":
            # A task retired at max_retries has no other way back (#1086).
            if _rearm_after_one_period(task, now):
                recovered.append(task.get("id"))
            continue
        if status != "in_progress":
            continue
        timeout = int(task.get("timeout_seconds") or 1800)
        updated = _parse_iso(task.get("updated") or task.get("last_run"))
        stuck_seconds = (now - updated).total_seconds() if updated else timeout + 1
        if stuck_seconds >= timeout:
            task_id = task.get("id")
            _update_task_field(task_id, status="up_next", updated=now.isoformat())
            _append_activity_log(task_id, f"Recovered from in_progress after {stuck_seconds:.0f}s (timeout={timeout}s)")
            logger.warning("Recovered stuck task #%s (%s) after %.0fs", task_id, task.get("name"), stuck_seconds)
            recovered.append(task_id)
    return recovered


# ── Task file I/O ─────────────────────────────────────────────────────────────

def _parse_task_file(path: Path) -> Optional[dict]:
    """Parse a task file with graduated recovery (shared parser in
    agent_mcp._shared): plain YAML → orphaned-tags repair → regex field
    extraction. A task can come back degraded (`_yaml_broken: True`) but it
    can never silently vanish from the scheduler — that failure mode
    dormant-killed 34/40 tasks on 2026-05-28 (see
    project_autonomy_silent_task_drop memory). The next yaml.dump write
    (e.g. _update_task_field) normalizes a repaired file on disk.

    The field list is `AUTONOMY_TASK_FIELDS`, imported, not a local tuple: the
    MCP tool reader and the Mission Control board read the SAME files, and this
    tuple is what each of them recovers from a degraded one. When it was a
    private 25-field tuple here and a private 13-field tuple there, a broken
    file read by the MCP reader came back window-less/chain-less/model-less and
    — because that reader writes from its own read — got rewritten that way,
    while the scheduler kept dispatching the task on values only it could still
    see (#1014)."""
    try:
        content = path.read_text(encoding="utf-8")
        parts = content.split("---\n", 2)
        if len(parts) < 3:
            return None
        fm = parse_frontmatter_text(
            parts[1],
            fallback_fields=AUTONOMY_TASK_FIELDS,
            log_label=f"scheduler:{path.name}",
        )
        fm["body"] = parts[2] if len(parts) > 2 else ""
        fm["_path"] = str(path)
        return _id_from_filename(fm, path)   # #3625: fill a missing `id:`, and say so
    except Exception as e:
        logger.error("Failed to parse %s: %s", path, e)
        return None


def _find_task_file(task_id) -> Optional[Path]:
    task_id = str(task_id)
    for path in AUTONOMY_DIR.glob("*.md"):
        if not re.match(r"\d+-", path.name):
            continue  # only NN-name.md task files; skip _config.md, reports, notes
        if path.name.startswith(f"{task_id}-"):
            return path
    return None


def _update_task_field(task_id, **fields) -> None:
    path = _find_task_file(task_id)
    if not path:
        return
    content = path.read_text(encoding="utf-8")
    parts = content.split("---\n", 2)
    if len(parts) < 3:
        return
    # Use the graduated-recovery parser, not plain yaml.safe_load: a file whose
    # frontmatter is degraded (orphaned tags, etc.) would otherwise be
    # unwritable, and this function is called from the FAILURE handler — the
    # exact moment a task most needs its status and failure_count recorded.
    fm = parse_frontmatter_text(parts[1], log_label=f"update:{path.name}")
    if not isinstance(fm, dict):
        return
    fm = {k: v for k, v in fm.items() if not str(k).startswith("_")}
    fm.update(fields)
    # An explicit None clears the key rather than writing `key: null`.
    fm = {k: v for k, v in fm.items() if v is not None}
    new_content = f"---\n{yaml.dump(fm, default_flow_style=False, allow_unicode=True)}---\n{parts[2]}"
    # Atomic, because this is the dispatch path and the reader is in this same
    # process: `workers.fleet_watchdog._unparseable_task_files` parses every task
    # file on an executor thread hung off the pool's scheduler loop — the loop
    # that dispatches — and it runs `run_in_executor` while this coroutine is
    # writing the file of the task it just dispatched. A plain
    # `path.write_text` is `open(w)` → truncate to 0 → write, so a read starting
    # inside that window returns a short file, `len(parts) < 3` above returns
    # `None` BEFORE the graduated YAML recovery can run, and `None` is what the
    # scan counts as unparseable: the fleet watchdog then alerts that a task is
    # "unparseable and INVISIBLE to the scheduler" about the task it is
    # dispatching successfully (`memory/2026-12-15.md` 22:06 PST named
    # `42-nightly-reflection-knowledge-analysis.md` in the same second as this
    # function's own `updated:` stamp, and retracted it 31 minutes later). The
    # temp + `os.replace` in `atomic_write_text` means a reader sees the old file
    # or the new one, never the gap. `scratch_dir_for` keeps the temp out of the
    # vault when the target is inside it, so a writer killed mid-write leaves no
    # stray in `~/obsidian/autonomy`; a crashed writer's temp ends `.tmp`, and
    # both this module's `glob("*.md")` and the watchdog's skip it.
    # This removes the torn READ only. Two writers of one task file still race
    # (the read of `content` above and this write are not inside a `commit_lock`),
    # and `atomic_io` leaves that to the caller by design — the dispatch path is
    # the only writer of a task's `status`/`updated` in practice, and a lost
    # update between two of them is a separate defect from the one here.
    atomic_write_text(path, new_content, tmp_dir=scratch_dir_for(path))


# ── Activity Log entry shape ────────────────────────────────────────────────
# One note is one physical line, and a note repeated back-to-back is one counted
# entry. Both rules exist because the retention sweep bounds an Activity Log by
# counting *entry bullets* — lines beginning `- ` at column 0 — so a line that is
# not a bullet is content the cap never counts. It used to be content the sweep
# never removed either, which is how `autonomy/24-data-pipeline.md` came to carry
# 359 bare lines through every weekly sweep of that exact file while its own
# marker counted 6,841 entries pruned (#845). The sweep removes such lines now;
# these two rules are why it should never have to. The bare lines got here because
# a run summary is markdown prose and the failure note truncates it by characters
# (`f"Run … FAILED …: {summary[:280]}"`), so one failed run could write thirty.
ACTIVITY_LOG_HEADING = "## Activity Log"
#: Fold for a note's continuation lines. Visible in the log, greppable, and it
#: cannot re-introduce a line break the way the raw newline it replaces would.
ACTIVITY_NOTE_FOLD = " | "
#: What a collapsed entry ends with: `… ×3`. Read back on the next occurrence
#: so the counter increments instead of a second line appearing.
ACTIVITY_REPEAT_RE = re.compile(r"\s*×(\d+)\s*$")
#: The stamp of a note's own run id (`run_<task>_<YYYYMMDD>_<HHMMSS>`, built in
#: `run_task`), which a failure note embeds twice — once as the run, once
#: inside `[full: autonomy-runs/<task>/<run>.md]`.
_RUN_STAMP_RE = re.compile(r"\d{8}_\d{6}")
#: Any human-readable instant: the per-entry UTC stamp, an ISO timestamp in a
#: summary, or a bare date.
_ENTRY_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?"
                             r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?")
#: Only a failed run earns the counter. Two successes are two facts about the
#: schedule, not one fact twice: collapsing a pair would delete the earlier
#: run's timestamp from the only per-task history anyone reads, and a loop of
#: identical successes is the silent-failure signal the log exists to show.
_REPEAT_COLLAPSE_MARK = "FAILED"


def fold_activity_note(note) -> str:
    """The note's text, on exactly one line.

    Every newline inside the note becomes `ACTIVITY_NOTE_FOLD` and empty
    segments are dropped, so a multi-line summary contributes continuation text
    to its own entry instead of bare lines the entry cap cannot count.
    """
    text = str(note or "").replace("\r\n", "\n").replace("\r", "\n")
    return ACTIVITY_NOTE_FOLD.join(seg.strip() for seg in text.split("\n") if seg.strip())


def _activity_entry_key(line: str) -> str:
    """What identifies an entry, minus everything that varies from run to run.

    Byte-equality is unusable here: every entry begins with a per-call stamp and
    every failure note carries a unique run id, so two notes from one failure
    loop are never byte-equal and a guard keyed on the raw line could never fire.
    Stripping the `×N` a previous collapse wrote is what lets the N+1-th
    occurrence match the first one.
    """
    text = ACTIVITY_REPEAT_RE.sub("", line.strip())
    if text.startswith("- "):
        text = text[2:]
    text = _RUN_STAMP_RE.sub("<stamp>", text)
    text = _ENTRY_STAMP_RE.sub("<ts>", text)
    return re.sub(r"\s+", " ", text).strip()


def _activity_repeat_count(line: str) -> int:
    """How many occurrences the entry already stands for (1 if never collapsed)."""
    m = ACTIVITY_REPEAT_RE.search(line.strip())
    return int(m.group(1)) if m else 1


def _last_activity_entry(lines: list[str], start: int) -> int:
    """Index of the last entry bullet in the log region from `start`; -1 if none.

    An entry is `- ` at column 0 and the prune marker is `- …` — the same two
    spellings `scripts/groundskeeper/retention-sweep.py` counts with, deliberately:
    the cap and the writer have to agree on what an entry is, or the writer adds
    lines to a window the cap is not counting. An indented bullet is therefore not
    an entry here either — it is leaked continuation text, and the sweep removes
    it, so counting a run onto it would be counting onto a line about to vanish.

    The region stops at the next heading so a file that ever grows a section
    below its log cannot have that section's bullets read as entries.
    """
    last = -1
    for i in range(start, len(lines)):
        if lines[i].lstrip().startswith("#"):
            break
        if lines[i].startswith("- ") and not lines[i].startswith("- …"):
            last = i
    return last


def append_activity_line(body: str, note: str, now_str: str) -> str:
    """Record one note as one entry under a body's `## Activity Log` heading.

    One physical line, always: a note carrying newlines has its continuation
    text folded into that entry (`fold_activity_note`), because a bare line is
    content the retention cap does not count and therefore never removes.

    A back-to-back repeat of the entry already last in the log does not get a
    second line. A task failing in a loop used to fill the entire retained
    window with one error string, so the log — the only per-task history a human
    or a later run reads — carried no information at all. The existing entry is
    re-stamped with this occurrence and gains a `×N` count instead, and the
    match ignores the two things that always differ between two runs: the stamp
    and the run id. Only a note reporting `FAILED` collapses; a note whose text
    differs once those are normalised still appends, so a real change of state
    is never swallowed by the counter.

    This is the one implementation of the shape. `_append_activity_log` hands it
    the whole file for the scheduler; the MCP tool and the HTTP route call it
    directly with a body they hold in memory, so both non-scheduler writers
    serialise the file themselves and still write exactly once. Creates the
    heading when the body has none.
    """
    folded = fold_activity_note(note)
    new_line = f"- {now_str}: {folded}"
    lines = (body or "").split("\n")
    start = next((i for i, ln in enumerate(lines)
                  if ln.strip().lower() == ACTIVITY_LOG_HEADING.lower()), None)
    if start is None:
        return (body or "").rstrip() + f"\n\n{ACTIVITY_LOG_HEADING}\n\n{new_line}\n"
    idx = _last_activity_entry(lines, start + 1)
    if (idx >= 0 and _REPEAT_COLLAPSE_MARK in folded
            and _activity_entry_key(lines[idx]) == _activity_entry_key(new_line)):
        lines[idx] = f"{new_line} ×{_activity_repeat_count(lines[idx]) + 1}"
        return "\n".join(lines)
    return (body or "").rstrip() + f"\n{new_line}\n"


def _append_activity_log(task_id, note: str) -> None:
    """Append one note to the task file's Activity Log.

    Reads the file, applies `append_activity_line` — one line per note, a
    repeated failure counted on the line it already occupies — writes once, and
    that one write is atomic for the same reason as `_update_task_field`'s: this
    runs at the same instant on the same file — a recovered-stuck task, a run that
    just finished — while the watchdog's scan is parsing the fleet on an executor
    thread beside it.
    """
    path = _find_task_file(task_id)
    if not path:
        return
    content = path.read_text(encoding="utf-8")
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    atomic_write_text(path, append_activity_line(content, note, now_str),
                      tmp_dir=scratch_dir_for(path))


# ── Status changes that stop a task dispatching ───────────────────────────────
# Dispatch reads exactly two things off a task's `status`: `_all_runnable_tasks`
# drops anything outside `RUNNABLE_STATUSES`, and the
# queue's own source (`workers/sources/scheduled_task.py`) skips anything
# that is not `up_next`. So every other value — `draft` and `paused` above all —
# is a dispatch kill switch that leaves the task looking configured: live
# `next_run`, normal-looking board row, no log line saying it was parked. #68
# (`frequency: every-15min`, the fleet's highest-volume task) sat in `draft` for
# ~30 h — ~120 missed cycles — after a vault pre-flight commit flipped it there,
# and no record named the change or its author. Hence: report it before the
# commit (`scripts/util/autonomy_status_findings.py`) and record it when written
# (`status_change_note`, used by every writer that is not the scheduler).
DISPATCH_STOPPING_STATUSES = ("draft", "paused")


def status_change_note(old_status, new_status) -> Optional[str]:
    """An activity-log note for a task status transition, or None if there is none.

    Returns None when the new status is missing or equals the old, so a writer
    that only touched other front matter adds no line. A transition into a
    dispatch-stopping status is labelled, because that is the one a reader cannot
    infer from the file: the task still looks scheduled.
    """
    old = str(old_status or "").strip()
    new = str(new_status or "").strip()
    if not new or old == new:
        return None
    note = f"status changed: {old or '(no status recorded)'} -> {new}"
    if new in DISPATCH_STOPPING_STATUSES:
        note += " (dispatch-stopping)"
    return note


# `append_activity_line` moved up beside `_append_activity_log` (above, in this
# file): the scheduler's writer and the two body-in-memory callers —
# `agent_mcp/autonomy.py` and `app/routers/autonomy.py` — are one shape, and two
# copies of it is how a multi-line note could fold on one surface and spill bare
# lines on the other.


# ── Failure backoff ───────────────────────────────────────────────────────────
# A failed run used to leave `last_run` untouched, and `_is_task_due` gates only
# on `last_run` — so a task that timed out was due again on the very next 60s
# tick, forever. That produced 12 consecutive 600s timeouts on #36 in one night
# and ~130 on #69 over two days (~21 GPU-hours on a task whose script was gone).
# `failure_count` and `max_retries` were parsed, stored and displayed, but no
# scheduling decision read either.
_FAILURE_BACKOFF_BASE = 600          # 10 min floor for one retry step
_FAILURE_BACKOFF_CAP_SECONDS = 21600  # 6h ceiling for one retry step
# One retry step is this fraction of the task's OWN declared period, doubling
# per consecutive failure and bounded by the period and by the 6h ceiling.
_FAILURE_BACKOFF_PERIOD_FRACTION = 4.0
# How long a task stays retired before the scheduler brings it back on its own.
_FAILURE_REARM_PERIODS = 1.0
_DEFAULT_MAX_RETRIES = 5
# An empty response this fast, with no tool call, is the model server hiccuping
# (a thinking-only turn or a 200 with no content), not the task failing.
_INFRA_EMPTY_MAX_SECONDS = 15
# Keep the task-level timeout strictly under the pool's, so run_task's own
# handler wins the race and the run is always recorded.
_POOL_TIMEOUT_MARGIN = 30
_INFRA_EXC_NAMES = frozenset({
    "ConnectError", "ConnectTimeout", "ReadError", "ReadTimeout", "PoolTimeout",
    "RemoteProtocolError", "ConnectionRefusedError", "ConnectionResetError",
    # The aggregator did not answer `tools/list`, so the turn never started —
    # the same outage class as the eight names above, arriving one layer up.
    # Every raise site of this one class is a server-side condition:
    # `MCPPool.open()` after its own bounded retries (harness/mcp_pool.py:543),
    # the loop's refusal to run a toolless turn (harness/loop.py:419), and a
    # tool-name collision between two servers (harness/tool_schema.py:191).
    # None of them is a task's own exception, which is why the name can sit in
    # this set at all: charged as `task` it consumed `failure_count` and could
    # retire a nightly task at `max_retries` for a restart it did not cause —
    # `run_53_20260929_031704` died at 13.0s with `tool_errors: 0`,
    # `changes_files: 0`, `failure_kind: task`, and left #53 one more landing
    # window from retirement. Nothing here adds a second infra route: the
    # classification lands on the path #1085 already built (`_INFRA_CEILING`,
    # the flat `_FAILURE_BACKOFF_BASE` cooldown, `infra_failure_count`), and it
    # changes no dependency reading — `_record_failure` writes `last_run` for
    # neither kind, which `_is_dependency_met` is the only reader of.
    "ToolDiscoveryError",
    # A stream that went quiet mid-generation, escaping the loop's own retry —
    # the same argument one layer down. Its one production raise site is
    # `harness/client.py:232`, which fires only after the engine has emitted at
    # least one line and then produced nothing for
    # `harness.stream_chunk_timeout_seconds`: a wedged engine, not a task whose
    # code is wrong. The loop absorbs a stall while nothing has been dispatched
    # (`_BROKEN_STREAM_ERRORS`, `harness/loop.py:161`, reason `stream_stalled`),
    # so the stall that reaches a failure handler here is the one that retry
    # could not take — and charged as `task` it spent `failure_count` and earned
    # the capped backoff: `run_38_20261008_050013.md` closed at
    # `2026-10-08T05:04:09Z` with `failure_kind: task` and `failure_count: 1`,
    # and the retry did not start until `11:04:45Z`. Six hours of a nightly
    # slot, and a fifth of that task's retry budget, for a stall that consumed
    # nothing but wall clock (#2414).
    "StreamStalledError",
})


def _failure_kind_of(exc: BaseException) -> str:
    """Which side of the retry budget an exception belongs to: `infra` or `task`.

    A function rather than the inline expression it replaces, for one reason: the
    only other way to reach this decision in a test was to duplicate the
    expression there, which proves nothing about the set. `run_task`'s exception
    handler and `tests/test_autonomy_discovery_infra_kind.py` now read the same
    set through the same door, so a name added to or dropped from
    `_INFRA_EXC_NAMES` is decided once (#1807).
    """
    return "infra" if type(exc).__name__ in _INFRA_EXC_NAMES else "task"
# Consecutive infra-classified failures one task may collect inside one declared
# period before it rests until the start of its next one (#1085). `1d1bbb6`
# established that an infra failure must not spend the retry budget "so an
# outage can't disable the whole fleet", and shipped only that half: with no
# ceiling the same classification re-dispatched one task every
# `_FAILURE_BACKOFF_BASE` seconds forever, with no `status: failed` resting
# state and no alert (the disable alert is gated on `disabled and alert`). This
# bounds the per-task loop WITHOUT reclassifying infra as task — the ceiling
# counts dispatches, the budget still counts only task failures, so an outage
# rests a task for one period instead of retiring 30 schedules.
_INFRA_CEILING = 5
# The hold string. `hold_reason` is what the board's `blocked` field, the
# dispatch loop's "Holding #" line and the next-run stall alert all print, so
# this must be distinguishable from "failure cooldown", which reads as
# "retrying shortly" and is precisely the false reassurance #1085 is about.
_INFRA_CEILING_HOLD = "infra ceiling"


def _failure_cooldown_seconds(task: dict) -> float:
    """One retry step: a fraction of the task's OWN period, doubling per
    consecutive failure, bounded by the period itself and by a 6h ceiling.

    Before #1086 the step was `10m * 2**(n-1)` with the cap taken as the
    LARGER of the task's interval and 6h, which made the interval a term that
    could not bind until failure_count 11 (640 min is the first step that
    reaches the 6h floor; a weekly 604800 s needs 17 doublings). With 30 of 31
    task files declaring `max_retries: 3`, the largest step any task ever
    computed was 20 minutes — so `frequency` contributed nothing to retry
    spacing, and a weekly job's entire retry budget was spent inside half an
    hour (measured on the old code: 600.0 s at failure_count 1 for weekly,
    daily and hourly alike).

    The bounds, so both failure modes are pinned: never below the 10-minute
    floor, never above the task's own period (a retry may not outlive the
    schedule it is retrying), and the FIRST step never above 6h — a later step
    may double past 6h, since applying the ceiling to every step would clamp
    every period of a day or more to a flat 6h and stop the doubling this is
    here to restore. Weekly therefore runs 6h/12h/24h where it used to run
    10m/20m, hourly runs 15m/30m/60m. A frequency the parser cannot read gets
    the OLD ladder, because inventing a period for it would be a guess with a
    long tail: `6x-daily` (task #24) and the spaced `every 15 min` both yield
    no period, and treating either as daily would space their retries 6h apart,
    well past their own cadence. An unknown period is not the same fact as a
    daily one, so it must not be coerced into it.
    """
    n = max(1, int(task.get("failure_count") or 0))
    interval = _frequency_interval_seconds(task)
    if interval is None:
        # No period, so no period may be a term: this is the pre-#1086 ladder
        # (10m doubling, 6h ceiling), kept deliberately. Falling back to a daily
        # period would hand a 15-minute or 6x-daily task a 6h first retry —
        # longer than the schedule it is retrying — because the parser cannot
        # read its spelling. Unknown must not be allowed to imply daily.
        return float(min(_FAILURE_BACKOFF_BASE * (2 ** (n - 1)),
                         _FAILURE_BACKOFF_CAP_SECONDS))
    first = interval / _FAILURE_BACKOFF_PERIOD_FRACTION
    first = min(max(first, _FAILURE_BACKOFF_BASE),
                _FAILURE_BACKOFF_CAP_SECONDS, interval)
    return float(min(first * (2 ** (n - 1)), interval))


_REARM_ALERT_TITLE = "✅ Autonomy task re-armed"


def _rearm_alert_id(stem: str) -> str:
    """The id that names one task file's rearm, in the log line and the alert.

    The disable and the rearm travel to the same channel with different titles,
    so this id is what lets a reader pair the two messages — and its absence
    from a rearm alert is what distinguishes "the rearm fired and the post
    failed" from "nothing was ever retired"."""
    return f"AUTOREARM {stem}"


def _notify_alert_channel(title: str, message: str):
    """Send one `discord_alert` from a synchronous caller. Returns the Thread.

    `app.discord_notify.discord_alert` is async and the recovery scan that
    rearms a task is sync, running inside the worker pool's own event loop via
    `run_in_executor` — so `asyncio.run` cannot be called on this stack and the
    post goes to a detached daemon loop. The Thread is returned so a caller that
    cares (a test) can join it; the scheduler does not, because a rearm that
    cannot post is still a rearm and the task's Activity Log carries the same
    line whatever the transport does.
    """
    try:
        from app.discord_notify import discord_alert

        def _run():
            try:
                asyncio.run(discord_alert(message, title=title))
            except Exception as exc:   # pragma: no cover - transport, not fatal
                logger.debug("rearm alert post failed: %s", exc)

        thread = threading.Thread(target=_run, daemon=True, name="alert-notify")
        thread.start()
        return thread
    except Exception as exc:  # pragma: no cover - import failure is not fatal
        logger.debug("rearm alert skipped (%s): %s", title, exc)
        return None


def _rearm_after_one_period(task: dict, now: datetime.datetime) -> Optional[str]:
    """Bring one retired task back on its own; return its rearm note, or None.

    A task disabled at `max_retries` used to have exactly one way out: a human
    editing its file. `_is_task_due` refuses `failed`, `_hold_reason` reports
    it, and both stall alarms skip it twice over — once on the status, once on
    the `next_run: None` the disable deliberately writes — so a transient
    half-hour of trouble retired a `weekly` schedule permanently with no alert
    saying so. #78 lost a run and its slot on 2026-09-09 and was revived by a
    manual run that made the schedule look like it had healed itself; #85 lost
    ~21 h on 2026-09-16 and was revived by another job editing the file.

    The clock this measures is `last_attempt`: the disable is itself a failure
    record, so `last_attempt` is the instant of the retirement for every task
    this path can select (the success write moves both stamps together). One
    declared period of silence is the evidence the outage has passed, and it
    costs the fleet at most one extra cycle per retirement.

    The rearm does four things at once, and the third is the one a fix that
    "just resets the status" would silently skip: `next_run` is rewritten,
    because a disabled task with no `next_run` is invisible to both stall
    alarms, so rearming without it re-creates the blind spot. `failure_count`
    resets, so a re-armed task has to spend a whole retry budget before it is
    retired again — and the disable alert therefore fires once per retirement
    rather than every period.

    `failed` is the ONLY status this touches, and that is the boundary with
    human intent: a person who means a task to stop uses `paused` or `draft`,
    the dispatch-stopping statuses named in `DISPATCH_STOPPING_STATUSES`, and
    those are left exactly as they were found. `failed` has no human-meaning
    writer — it is set in one place, `_record_failure`'s escalation — so
    rearming it cannot undo an instruction.
    """
    task_id = task.get("id")
    interval = _frequency_interval_seconds(task)
    if not task_id or not interval:
        return None
    last_attempt = _parse_iso(task.get("last_attempt"))
    if not last_attempt:
        return None
    idle = (now - last_attempt).total_seconds()
    if idle < interval * _FAILURE_REARM_PERIODS:
        return None

    path = _find_task_file(task_id)
    stem = path.stem if path else str(task_id)
    next_run = (now + datetime.timedelta(seconds=interval)).isoformat()
    _update_task_field(task_id, status="up_next", failure_count=0,
                       next_run=next_run, updated=now.isoformat())
    alert_id = _rearm_alert_id(stem)
    hours = idle / 3600.0
    period_hours = interval / 3600.0
    note = (f"AUTO-REARMED after {hours:.1f}h at status failed (>= its own "
            f"{period_hours:.1f}h period): status back to up_next, "
            f"failure_count reset, next_run set. Retire-by-failure is not "
            f"permanent; alert id {alert_id}.")
    _append_activity_log(task_id, note)
    logger.warning("Auto-rearmed retired task #%s (%s) after %.1fh idle",
                   task_id, task.get("name"), hours)
    _notify_alert_channel(
        _REARM_ALERT_TITLE,
        f"task #{task_id} ({task.get('name')}) auto-rearmed to up_next after "
        f"{hours:.1f}h retired — {period_hours:.1f}h period elapsed since it "
        f"hit max_retries. It alerts once per retirement, not per period. "
        f"[{alert_id}]")
    return note


def _in_failure_cooldown(task: dict, now: datetime.datetime) -> bool:
    """True while a failed task is serving its cooldown.

    The last attempt failed iff `last_attempt` is newer than `last_run`.
    `last_run` deliberately keeps meaning "last SUCCESSFUL completion" — it
    feeds the dependency freshness gate, so bumping it on failure would let a
    broken upstream satisfy its downstream tasks.
    """
    last_attempt = _parse_iso(task.get("last_attempt"))
    if not last_attempt:
        return False
    last_run = _parse_iso(task.get("last_run"))
    if last_run and last_attempt <= last_run:
        return False  # most recent attempt succeeded
    return (now - last_attempt).total_seconds() < _failure_cooldown_seconds(task)


# ── The infra ceiling (#1085) ────────────────────────────────────────────────
# Two persisted fields carry this state, both in the task file's front matter:
#
#   `infra_failure_count` — consecutive infra failures, cleared on a success, on
#       crossing the ceiling, and whenever failures arrive a whole period apart.
#   `infra_rest_until`    — the instant the ceiling's rest ends. Its presence in
#       the future IS the hold; there is no third flag.
#
# The counter is deliberately separate from `failure_count`. Ingesting infra into
# that budget would give an outage the fleet-wide disable `1d1bbb6` exists to
# prevent — and `tests/test_autonomy_scheduler.py` pins both of those
# properties (`test_fast_empty_response_is_infra_and_does_not_escalate`,
# `test_connection_error_is_infra`), so the separation is not merely stylistic.


def _infra_failure_count(task: dict) -> int:
    """Consecutive infra-classified failures recorded on this task file."""
    try:
        return max(0, int(task.get("infra_failure_count") or 0))
    except (TypeError, ValueError):
        return 0


def _infra_ceil_window_seconds(task: dict) -> float:
    """One declared period, for both counting the ceiling and resting on it.

    The task's own `frequency`/`runs_per_day` period, falling back to the 6 h
    retry ceiling for a frequency this module cannot parse (`6x-daily`, a cron
    expression): such a task is never due anyway — `_is_task_due` stops at "no
    frequency" — so the fallback only ever applies to a run someone invoked by
    hand, and it must still be a bound rather than nothing.
    """
    return _frequency_interval_seconds(task) or float(_FAILURE_BACKOFF_CAP_SECONDS)


def _next_infra_failure_count(task: dict, now: datetime.datetime) -> int:
    """This infra failure, counted: the running total, or 1 to start a new window.

    "N consecutive infra failures INSIDE ONE DECLARED PERIOD" is two conditions,
    and the success path only gives the first one. Failures a whole period apart
    do not accumulate: a server that hiccups once a week for five weeks is five
    separate hiccups, not a ceiling crossing, and resting a weekly task for a
    week on that evidence would be the outage-shaped punishment #1085 is careful
    not to inflict.
    """
    prev = _parse_iso(task.get("last_attempt"))
    if prev is None:
        return 1
    return (_infra_failure_count(task) + 1
            if (now - prev).total_seconds() <= _infra_ceil_window_seconds(task)
            else 1)


def _in_infra_rest(task: dict, now: datetime.datetime) -> bool:
    """True while a task is resting on the infra ceiling (#1085)."""
    until = _parse_iso(task.get("infra_rest_until"))
    return until is not None and now < until


def _infra_rest_reason(task: dict) -> str:
    """The board's sentence for a ceilinged task, with its resume time."""
    until = _parse_iso(task.get("infra_rest_until"))
    return (f"{_INFRA_CEILING_HOLD} ({_INFRA_CEILING} consecutive infra "
            f"failures), resting until {until.isoformat() if until else 'unknown'}")


def _infra_rest_seconds(task: dict, now: datetime.datetime) -> float:
    """How long a ceilinged task rests: until its next declared period starts.

    Two shapes, because a period is declared two ways. A task with
    `preferred_hours` (or an hour in `scheduled_at`, which
    `_effective_preferred_hours` also reads) rests the LATER of its raw period and
    the wait to the next hour IN that window — the window can only lengthen a rest
    onto an allowed hour, never shorten the period below itself. Where the window
    is the longer of the two the resume lands inside it, which is the case that
    matters: resting a windowed job until an hour outside its window leaves the
    board showing `outside hours` for a task the ceiling is holding, and the hour
    the window reopens is a fact of `preferred_hours` and the crossing hour, not of
    the minute the clock happens to read. Where the raw period is longer — a daily
    job whose window reopens in two hours — the resume is outside the window and
    `_is_preferred_hour` holds it the extra minutes, so the hold's NAME changes
    mid-rest. That is the shape the auto-rearm already has; the alternative is two
    timestamps, one for the due gate and one for `next_run`, which is what puts the
    board and the stall alarms telling different stories about one task. A
    windowless task rests its raw period, which is the number that matters: the
    flat 600 s cooldown already covered the sub-hour case, and a `weekly` task
    resting 604800 s instead of 600 s is the whole of this fix's worth.

    The wait is `ahead` WALL-CLOCK hours, so it is converted and not multiplied:
    a wall hour is not 3600 SI seconds where the zone steps. Resting 3 x 3600 s
    from 00:17 PDT on the 2026-11-01 fall-back woke the task at 02:17 PST, an hour
    before the window it had just been computed from, and the same three hours on a
    spring-forward land an hour PAST it — which on a one-hour window is a hold
    through the next 23 h (#3660). `_to_local`/`_from_local`, the pair #1437 left
    for exactly this, give the real seconds that reach the target hour; on a day
    with no transition the two expressions are the same number, so nothing changes
    off the steps. `now` is a required argument because it is the instant the caller
    adds the rest to: read the clock a second time and the two can straddle the very
    step this conversion exists to survive.
    """
    period = _infra_ceil_window_seconds(task)
    hours = _effective_preferred_hours(task)
    if hours:
        window = set(hours)
        now_hour = _local_hour()
        ahead = next((k for k in range(1, 25) if (now_hour + k) % 24 in window), 24)
        target = _to_local(now) + datetime.timedelta(hours=ahead)
        return max(period, (_from_local(target) - now).total_seconds())
    return period


# ── The run-summary seam (#642) ───────────────────────────────────────────────
# Both ledger summaries — `runs.summary` in `workers.db` and the front-matter
# `summary:` of `autonomy-runs/<task_id>/<run_id>.md` — used to be the LEADING
# edge of the model's final message, at two lengths (200 and 300) that disagreed
# with each other and with the 500-char caps downstream. The consequence is a
# ledger of opening narration: over the 92 `scheduled-task` rows completed since
# 2026-09-18, 82 sit at the cap and the join to their own artifacts puts 10/10 of
# them at the head of the response and 0/10 at its closing — rows ending
# `…Per job (gap = primary − seco` and `…scored (`primary` = Qwen3.8-Flash-Next-nvfp4 `.
# The full text is already persisted in the run record, so the closing is free.
#
# One cap, then, and one named slice per kind. The direction differs by kind on
# purpose, and the difference is the thing a caller cannot infer:
#
#   success  → the CLOSING. A report's outcome is its last line, and a run whose
#              response ends in a markdown table kept only the header row before
#              this existed (`| Check | Result |\n|---|---|\n| Bro`), so the
#              verdict a person comes to the ledger for was the part cut away.
#   failure  → the OPENING. The identity of a failure is its first token —
#              `TimeoutError: exceeded max_duration_seconds=...` — and both the
#              activity-log note and `compute_health`'s fallback for pre-`meta_json`
#              rows read exactly that prefix. Tail-slicing an error would delete
#              the only signal those rows carry.
RUN_SUMMARY_CAP = 300


def _outcome_summary(final_response: str) -> str:
    """The ledger summary of a completed run: the CLOSING of its response.

    Suffix, not prefix — see the seam note on `RUN_SUMMARY_CAP`. A run that
    signs off with a table keeps the row that answered the question instead of
    the header that opened it. This is the ONLY slice of `final_response` in the
    module; both summary call sites go through here.
    """
    final_response = final_response or ""
    return final_response[-RUN_SUMMARY_CAP:]


def _failure_summary(summary: str) -> str:
    """The ledger summary of a failed run: the OPENING of its error.

    Head-sliced deliberately, the one place the direction is reversed. The
    exception name is at the front, and it is what the activity log and the
    health classifier key on.
    """
    summary = summary or ""
    return summary[:RUN_SUMMARY_CAP]


def _run_record_readable(path: Path) -> bool:
    """True iff `path` is a file, has bytes in it, and this process can read it.

    Three separate ways a run record fails to exist for a reader, and every one
    of them looked like a success until #1567: the write raised, the file landed
    empty, and the file exists but cannot be opened. All three left the writer
    returning a `Path` that every caller threw away, so the Activity Log cited
    `autonomy-runs/<task>/<run>.md` as an openable file behind a record that was
    never there — 3,217 such citations across 32 of 33 task files measured
    2026-09-26, of which 1,178 are too young to be retention (30 days,
    `scripts/groundskeeper/retention-sweep.py:164`).

    The check reads the bytes back rather than trusting `stat()`: a
    write-then-stat that reports success on a zero-length file is exactly the
    shape of the bug being fixed here.
    """
    try:
        if not path.is_file():
            return False
        return len(path.read_bytes()) > 0
    except OSError:
        return False


def _record_phrase(task_id: int, run_id: str, record_ok: bool, *,
                   style: str = "see") -> str:
    """The Activity Log's reference to this run's record, worded for what is on disk.

    `style` reproduces the two forms the shipped lines use so a readable record
    reads byte-identically to today: `"see"` → `see autonomy-runs/77/run_77_x.md`,
    `"full"` → `[full: autonomy-runs/77/run_77_x.md]`.

    When the record is not readable the line says so in words and names no path as
    something to open — only where the record was expected, which is what lets a
    reader tell "never written" from "stranded by a data-root move" (#1567's actual
    cause, the 2026-09-22 cutover). A citation that reads like an openable file is
    the defect: the watchdog's `sed` errors on it while the line still says "see".
    """
    rel = f"autonomy-runs/{task_id}/{run_id}.md"
    if record_ok:
        return f"[full: {rel}]" if style == "full" else f"see {rel}"
    return (f"RUN RECORD COULD NOT BE READ — {run_id} left no readable non-empty "
            f"file; expected at {rel} (#1567)")


# How much of a completed tool result a killed run's record carries, and how many
# results it carries. Long enough for the recorder's own verdict line and the
# mirror's row count, which are what the 2026-10-13/14 iv-metrics timeouts were
# killed on, and short enough that `cat`ing the record stays one screen.
LAST_TOOL_RESULT_TAIL_CHARS = 700
LAST_TOOL_RESULTS_KEPT = 2


def _tail_of_result(content: str) -> str:
    """The last `LAST_TOOL_RESULT_TAIL_CHARS` of a result, with the cut named."""
    content = (content or "").strip()
    if not content:
        return ""
    if len(content) <= LAST_TOOL_RESULT_TAIL_CHARS:
        return content
    tail = content[-LAST_TOOL_RESULT_TAIL_CHARS:]
    return f"[…{len(content) - len(tail)} chars earlier]\n{tail}"


def _last_tool_result_section(last_tool_results: list) -> str:
    """The record body's `## Last completed tool result` block, or "" if there is none.

    #2704. A wall-clock kill used to carry only what the run SAID — `tool_errors`,
    filled from error results alone — so a run whose artefact had landed seconds
    earlier was indistinguishable from one that had done nothing: task #86 appended
    its iv-metrics row 4-12 s into each of the four runs this item names, then hung
    ~285 s waiting for a first token, and every one of those records read
    `stop_reason/usage/num_turns: null` with `changes_files: 0`.

    The TAIL is the part that matters: a recorder prints its verdict last, so the end
    of the result is the line that says `BREACH iv-metrics: since=… llm_calls=741
    rate=0.0688`, and the end of the mirror's is `iv-metrics-mirror: copied
    source=32 mirror_was=31 rows`. The acceptance judge grades `regex`/`contains`
    against `trace["final_text"]` (`scripts/autoresearch/judge.py:444-451`), which is
    empty on this death, so grading the timeout path as it stands answers
    `graded_fail` for the wrong reason; this section is the one surface where that
    evidence reaches a reader who cannot open the session JSON.

    Every entry the caller passes carries non-blank text by construction — a clean
    result is recorded only when its content has bytes in it — so the newest entry is
    the newest result that could SAY something, not merely the most recent one. The
    distinction matters because a two-deep list of RAW results would let two silent
    steps after the recorder push the only proof of a landed row out of the section,
    which is the failure this block exists to prevent. The `if not body` guard below
    is a belt on that brace, not the mechanism.
    """
    if not last_tool_results:
        return ""
    newest_name, newest = last_tool_results[-1]
    body = _tail_of_result(newest)
    if not body:
        return ""
    parts = ["\n\n## Last completed tool result before the kill\n\n"
             f"Tool: `{newest_name or 'unnamed'}` — the run had reached this and was "
             "waiting on something else when its wall clock expired.\n\n"
             f"```\n{body}\n```"]
    if len(last_tool_results) > 1:
        prior_name, prior = last_tool_results[-2]
        prior_body = _tail_of_result(prior)
        if prior_body:
            parts.append("\n\nOne step earlier, tool "
                         f"`{prior_name or 'unnamed'}` — kept because a run's "
                         "artefact is often written by the step before the one that "
                         f"last spoke:\n\n```\n{prior_body}\n```")
    return "".join(parts)


def _write_run_record(task_id: int, run_id: str, status: str,
                      started_at: str, completed_at: str,
                      duration_seconds: float, summary: str, body: str,
                      extra: Optional[dict] = None) -> Optional[Path]:
    """Write one run record, and return it only if a reader can actually open it.

    `None` means the record is not on disk in readable, non-empty form: the write
    raised, or it left nothing behind. Callers must not cite the path in that
    case — `_record_phrase` is how they say so instead.

    A missing record does NOT turn a successful run into a failed one. The run's
    status reports what the engine did; a record that did not land is a bug in the
    recording, and flipping the status would charge a healthy task a `failure_count`
    and a cooldown for it, up to and including an auto-disable (#1085's counter).
    Loud log line + an honest Activity Log entry + the queue row marked absent is
    the whole remedy.
    """
    runs_dir = AUTONOMY_RUNS_DIR / str(task_id)
    try:
        runs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Run record for task #%s (%s): %s could not be created: %s",
                     task_id, run_id, runs_dir, exc)
        return None
    fm = {
        "run_id": run_id, "task_id": task_id, "status": status,
        "started_at": started_at, "completed_at": completed_at,
        "duration_seconds": round(duration_seconds, 1), "summary": summary,
    }
    # stop_reason / usage / num_turns were never recorded, so a run cut off at
    # max_turns looked identical to one that finished its work.
    for k, v in (extra or {}).items():
        if v is not None:
            fm[k] = v
    # Inside `run_task` only: a record written for a run nobody dispatched here
    # (a recovery sweep) names no trigger rather than a wrong one.
    for k, v in (_ACTIVE_RUN.get() or {}).items():
        if v is not None:
            fm.setdefault(k, v)
    content = f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n{body}"
    path = runs_dir / f"{run_id}.md"
    # The write is not the contract; a reader opening the file is. Verified before
    # returning so no caller has to remember to check something it cannot see.
    # Atomic for the same reason as the task-file writes: the reader that opens a
    # run record is not this function — `autonomy_get_task`, the retention sweep
    # and the health census all open these while a run is still being written —
    # and `atomic_write_text`'s `os.replace` is what makes "half a record"
    # unobservable to them. It still raises `OSError` the way `write_text` did, so
    # the handler below keeps its meaning; the temp is a sibling here because
    # `AUTONOMY_RUNS_DIR` is under DATA_ROOT, not inside the vault. `fsync` stays off
    # on purpose: the defect is the torn READ, not a power cut, and this is the
    # dispatch path, where a record's bytes are re-derivable from its runs-DB row.
    try:
        atomic_write_text(path, content, tmp_dir=scratch_dir_for(path))
    except OSError as exc:
        logger.error("Run record for task #%s (%s) could not be written at %s: %s",
                     task_id, run_id, path, exc)
        return None
    if not _run_record_readable(path):
        logger.error("Run record for task #%s (%s) is not readable after the write "
                     "at %s — the run's Activity Log line will say the record is "
                     "missing instead of naming this path",
                     task_id, run_id, path)
        return None
    return path


# ── The change-ledger line, and the undo it points at (#963) ──────────────────
# Pre-images have existed for every scheduled run since `ef294bf` (2026-09-10),
# which armed the ledger by putting `turn_id=run_id` on the RunOptions below.
# Only the capture half got built. The single restore caller in the tree is the
# aggregator's `POST /changes/revert`, so "restore on failure" was in practice
# "restore on request, from someone who already knows the session id, the turn
# id and that a 7-day retention window is running" — three facts the one document
# somebody reads at 03:00 (the run record) named none of. Across 359 turn indexes
# and 1,051 entries measured at triage, `reverted_at` was set on zero: the undo
# was unreachable, not merely unused.
#
# The line below is what makes it reachable from the record alone. It reports,
# it does not restore: a nightly that wrote 6 of its 9 notes before dying has 6
# notes of real progress, and an automatic revert would destroy the progress to
# save the invariant. Whether to put a run's writes back is a decision, and a
# decision needs a reader — so the record names the scope and the count, and
# `revert_run_writes` below is the caller that acts on it.

CHANGE_LEDGER_HEADING = "## Change ledger"


def _change_ledger_note(session_id: str, run_id: str) -> tuple[dict, str]:
    """Front-matter fields and a body block naming this run's pre-images.

    Returns ``({}, "")`` only when there is no session id to name — a
    ``_record_failure`` call from outside ``run_task`` has no turn of its own,
    and inventing a directory for it would be worse than saying nothing.

    The count comes from ``_change_ledger.list_changes``, and never from anything
    the run asserted. That distinction is the whole reason the line is worth
    writing: the run that died mid-write is the worst possible witness about its
    own writes, and the tool calls were executed — and the pre-images flushed to
    ``sessions/<session_id>.changes/<run_id>/index.json`` — over in the
    aggregator, so the index is the account of record and this process holds no
    cache of its own to mistake for it. Zero entries reads as zero, not as an
    omission, because "this run touched no files" is a fact worth having on the
    record next to "this run touched seven".

    Never raises. A run record that cannot be written because the ledger was
    unreadable would be the second bug, and the more damaging one.
    """
    if not session_id or not run_id:
        return {}, ""
    try:
        from agent_mcp import _change_ledger
        entries = _change_ledger.list_changes(session_id, run_id)
        scope = _change_ledger.scope_label(session_id, run_id)
    except Exception as exc:  # noqa: BLE001 — the record must still be written
        logger.warning("Task run %s: change ledger unreadable (%s); "
                       "recording the failure without it", run_id, exc)
        return {}, ""

    count = len(entries)
    extra = {"changes": f"{scope} ({count} files)", "changes_files": count}
    lines = [f"{scope} ({count} files) — pre-images recorded by the aggregator.",
             ""]
    if count:
        lines += [
            "Nothing restored them automatically: a dead run's partial writes are",
            "often the progress worth keeping, so restoring is a decision made from",
            "this record, not a side effect of dying. To put them all back:",
            "",
            "```",
            f"autonomy.revert_run_writes({session_id!r}, {run_id!r})",
            "```",
            "",
            f"Files ({count}):"]
        lines += [_ledger_entry_line(e) for e in entries]
    else:
        lines.append("This run recorded no file writes, so there is nothing to "
                     "put back.")
    return extra, f"{CHANGE_LEDGER_HEADING}\n\n" + "\n".join(lines)


def _ledger_entry_line(entry: dict) -> str:
    """One bullet per recorded file, saying what a revert would do to it.

    The qualifier is the actionable half. An entry whose pre-image was never
    kept (`too_large`, or a snapshot that failed to write) is one revert will
    REFUSE, and a bullet that just names the file promises an undo that will not
    arrive. `create` is exempt: it reverts by unlinking, so it needs no
    pre-image at all.
    """
    path = str(entry.get("path") or entry.get("real") or "(unknown path)")
    if entry.get("reverted_at") is not None:
        return f"- `{path}` — already put back"
    if entry.get("op") != "create" and entry.get("snapshot") != "ok":
        return (f"- `{path}` — no pre-image ({entry.get('snapshot')}), "
                f"a revert will refuse this one")
    return f"- `{path}`"


def revert_run_writes(session_id: str, run_id: str,
                      paths: Optional[list[str]] = None) -> dict:
    """Put back one autonomy run's writes, by the two ids its record names.

    ``run_task`` passes ``turn_id=run_id``, so the run id IS the ledger's turn
    id: the ``session_id`` and ``run_id`` printed in a run record's front matter
    are the complete address, and this is the in-process call that takes them —
    instead of a hand-composed ``POST /changes/revert {session, turn}`` body,
    which is the only form that existed and is why nothing was ever restored.

    Answers per path, never with a bare success, because per-path is the only
    granularity that can be honest: a file another writer has changed since the
    snapshot comes back ``refused`` with its name and reason, and is left
    exactly as that later writer left it. Restoring over it would destroy the
    later write, which is the damage the ledger exists to prevent; skipping it
    silently would make the undo untrustworthy. Refused, by name, is the answer
    that can be acted on.

    No failure path calls this. Nothing in this module reverts anything
    unattended.

    Returns ``{scope, dir, recorded, counts, results}`` — ``results`` being the
    per-path list from ``_change_ledger.revert``, and ``recorded`` the entry
    count of that turn's index, so a caller can see at a glance when the number
    of files it was promised and the number it got do not match.
    """
    from agent_mcp import _change_ledger
    entries = _change_ledger.list_changes(session_id, run_id)
    scope = _change_ledger.scope_label(session_id, run_id)
    results = _change_ledger.revert(session_id, run_id, paths)
    counts: dict[str, int] = {}
    for row in results:
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return {"scope": scope, "dir": str(_change_ledger.turn_dir(session_id, run_id)),
            "recorded": len(entries), "counts": counts, "results": results}


# ── Scheduling logic (used by scheduled-task source) ──────────────────────────

# The statuses dispatch may run a task in, in ONE place. `_all_runnable_tasks`
# filters on it for the dispatch candidate; `_is_dependency_met` filters on it for
# the upstream (#558). Those were two ad-hoc literals in two functions, and "may
# this task run?" and "may this task certify its dependent's input?" are the same
# question with the same answer — a dependent consuming an artifact its upstream
# is not allowed to produce is fail-open with a log line attached. When the lists
# diverged on 2026-09-08 the scheduler could not see a `paused` upstream,
# `if not dep_task: return True` fired, and #39/#40 dispatched at 06:00-06:03Z
# against a vacuously-satisfied gate while #42's handoff landed at 06:10Z.
# `tests/test_autonomy_dependency_fail_closed.py::test_the_rung_that_decides_a_
# dependent_is_the_rung_that_decides_a_run` asserts the two agree status by
# status, so this tuple cannot drift from the filter silently again.
#
# `failed` is IN this set on Alan's ruling when #558 was reopened (2026-09-13):
# exhausting a retry budget stops a task running AGAIN, it does not unmake the
# artifact its last run produced. Whether that artifact is still usable is the
# freshness rule's job, not the status word's. `failed` is nonetheless excluded
# from DISPATCH — by `_is_task_due`'s own status gate, not by this tuple — and
# that asymmetry is asserted, not implied.
RUNNABLE_STATUSES = ("up_next", "in_progress", "failed")


def _all_board_tasks(directory=None) -> list[dict]:
    """Every parseable task file, whatever its status or grants block.

    This is the BOARD — the set `depends_on` gets resolved against (#870). An
    upstream that exists on disk is a fact about the schedule whether it is
    `paused`, `draft` or mid-flight; whether it may itself dispatch is a
    separate question that `_all_runnable_tasks` answers for the dispatch
    candidate only.
    """
    # `directory` exists because one caller — `app/routers/dashboard.py`, the
    # Mission Control landing strip — reads a vault-derived autonomy dir rather
    # than `AUTONOMY_DIR`. Without a parameter it had no way to ask for the
    # shared set, which is why it still had its own.
    root = AUTONOMY_DIR if directory is None else Path(directory)
    if not root.exists():
        return []
    tasks = []
    for path in sorted(root.glob("*.md")):
        if not re.match(r"\d+-", path.name):
            continue  # only NN-name.md task files; skip _config.md, reports, notes
        task = _parse_task_file(path)
        if not task:
            continue
        tasks.append(task)
    return tasks


def dependency_resolution_set(directory=None) -> list[dict]:
    """THE input `depends_on` is resolved against — scheduler and board alike.

    Both surfaces used to hand `_is_dependency_met` their own list: dispatch
    passed `_all_runnable_tasks()` (status-filtered), the Mission Control board
    passed every parsed task. With an upstream in `paused` the scheduler could
    not see it, `if not dep_task: return True` fired, and the dependent
    dispatched while the board printed `waiting on #N` for the same task in the
    same second. One resolution set, one answer, so the two surfaces cannot
    disagree — and no test can be written against one and pass while the other
    is broken.

    Deliberately NOT a decision about what an *absent* upstream means: an id
    with no file resolves to nothing here, and `_is_dependency_met` is what
    decides that a resolution which cannot name its upstream does not certify the
    run (#558, on Alan's ruling that a `depends_on` pointing at no task file
    holds its dependent). That verdict is why the whole-board membership below
    matters as much as the shared parse: `paused` and `draft` upstreams are in
    this set, so they are found and then judged by their status, rather than
    silently resolving to nothing.

    `directory` is for the one caller whose board lives somewhere else (see
    `_all_board_tasks`); it is still the same function, the same membership rule,
    and the same parse.
    """
    return _all_board_tasks(directory)


def _dispatch_blockers(task: dict) -> list[str]:
    """Why this task is not something dispatch may run. Empty list means it may.

    ONE predicate behind two questions: "may this task run?"
    (`_all_runnable_tasks`) and "may this task certify the artifact its
    dependent is about to consume?" (`_is_dependency_met`, #558). They are the
    same question — an upstream that is not permitted to execute cannot have
    produced the input downstream is reading — so they must not be two ad-hoc
    lists that can drift. The drift is what burned the 2026-09-08 nightly chain:
    dispatch could not see the `paused` upstream, `if not dep_task: return True`
    fired, and #39/#40 consumed an analysis that had not been written yet.

    The messages are the warning text clause 4 asks for, so they name what was
    found (the status, or the grant errors) rather than just "unavailable".
    """
    blockers: list[str] = []
    status = str(task.get("status", "") or "").strip()
    if status not in RUNNABLE_STATUSES:
        blockers.append(f"status {status or '(blank)'!r}, which dispatch does not run")
    errors = _grant_block_errors(task, Path(str(task.get("_path") or "")))
    if errors:
        blockers.append("unreadable grants: block — " + "; ".join(errors[:2]))
    return blockers


_fail_closed_found: dict = {}


def _warn_fail_closed(task: dict, dep_id: str, finding: str) -> None:
    """Warn once per (dependent, upstream, finding) that a chain is held shut.

    The hold has to be legible: a dependent that silently never runs is the #68
    failure mode one layer up, and the 2026-09-08 inversion was undiagnosable for
    exactly that reason — nothing said "#39 ran while #42 was paused".

    Deduplicated on the FINDING rather than on the pair, so this repeats at most
    once per episode instead of every 60 s dispatch tick, while a change in what
    was found (paused → draft, or parked → deleted) still prints. `_no_skill_warned`
    set the precedent for deduplicating a dispatch-tick warning; that one dedupes
    forever, which is right for a missing skill and wrong here — a recurrence of
    the parked-upstream shape is the news this warning exists to report, so the
    entry is dropped the moment the upstream resolves and runnable again.
    """
    key = (str(task.get("id", "")), dep_id)
    finding = f"upstream #{dep_id}: {finding}"
    if _fail_closed_found.get(key) == finding:
        return
    _fail_closed_found[key] = finding
    logger.warning("Task #%s is held: its depends_on %s — dispatching it would "
                   "consume an artifact that will not be produced. Set "
                   "stale_bypass_hours on the dependent to forward on stale "
                   "input instead of waiting forever.",
                   task.get("id"), finding)


def _clear_fail_closed(task: dict, dep_id: str) -> None:
    """Forget a resolved fail-closed warning so its recurrence can warn again."""
    _fail_closed_found.pop((str(task.get("id", "")), dep_id), None)


def _all_runnable_tasks(board: Optional[list[dict]] = None) -> list[dict]:
    """Dispatch CANDIDATES: board tasks a status filter and #534's gate let run.

    Not the dependency resolution set — see `dependency_resolution_set`. The
    two roles were one list until #870, which is exactly how the scheduler came
    to be blind to a paused upstream. Pass `board` to filter a snapshot already
    in hand, so one caller does not read the directory twice and get two
    different boards out of it.

    The filter itself is `_dispatch_blockers`, shared with the dependency gate so
    the two cannot answer "is this task able to run?" differently (#558).
    """
    tasks = []
    for task in (board if board is not None else _all_board_tasks()):
        # `failed` is in `RUNNABLE_STATUSES` so a disabled upstream stays
        # FINDABLE by _is_task_due's own status gate — it is excluded from
        # dispatch there, not dropped here, so a broken upstream still reads as
        # an upstream, and its last SUCCESS still counts (#558 clause 6, amended).
        if _dispatch_blockers(task):
            continue
        # #534: a `grants:` block the loader cannot read is not the same thing
        # as a task with no grants. The block IS the human's authorization, so
        # parsing it badly and running anyway is fail-open with a log line
        # attached — the task runs durable-external actions under an authority
        # nobody actually wrote. Drop it from the runnable set: it is not due,
        # it is not enqueued, it does not drain. The fix is legible in the
        # error and the file is one edit away.
        tasks.append(task)
    return tasks


def _grant_block_errors(task: dict, path: Path) -> list[str]:
    """Validate a task's declared `grants:` block; empty list means runnable."""
    if "grants" not in task:
        return []
    from app.harness.policy import validate_task_grants

    _, errors = validate_task_grants(task.get("grants"))
    if errors:
        logger.error(
            "Task #%s (%s) declares an unreadable grants: block and is NOT "
            "runnable — fix the block, the task stays stopped until then: %s",
            task.get("id"), path.name, "; ".join(errors))
    return errors


def _parse_iso(s) -> Optional[datetime.datetime]:
    if not s or str(s).strip().lower() in ("null", "none", ""):
        return None
    try:
        s = str(s).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


#: The `frequency:` vocabulary the scheduler reads, in seconds. ONE definition
#: (#815): `_frequency_interval_seconds` answers from it, `_is_task_due` warns
#: from it, and `scripts/autonomy/validate_tasks.py` imports it to lint a
#: task file — so a consumer enumerates the recognised intervals instead of
#: inventing one. Anything outside it resolves to no interval, which is *not
#: due, ever*; `runs_per_day` is consulted first and is why #24's
#: `frequency: 6x-daily` dispatches at all.
FREQUENCY_INTERVALS: dict[str, float] = {
    "hourly": 3600.0, "every-15min": 900.0, "daily": 86400.0, "weekly": 604800.0,
}


def _frequency_interval_seconds(task: dict) -> Optional[float]:
    freq = str(task.get("frequency", "")).strip().lower()
    rpd = task.get("runs_per_day")
    if rpd:
        try:
            rpd_f = float(rpd)
            if rpd_f > 0:
                return 86400.0 / rpd_f
        except (TypeError, ValueError):
            pass
    return FREQUENCY_INTERVALS.get(freq)


def next_run_gap(task: dict,
                 now: Optional[datetime.datetime] = None) -> dict:
    """How far this task is behind its OWN declared frequency, as two numbers.

    ONE predicate, shared by the two surfaces that had to agree (#1121): the
    scheduler's next_run stall scan and `compute_health`. Before this they were
    one private copy of the arithmetic each, which is exactly how the aggregate
    view came to score #68 `fail_rate 0.0` while the alert beside it — had it
    seen the task at all — would have named it. A board cannot be healthy in one
    surface and stalled in the other when both read this function.

    The two numbers, and why both are needed:

    * `hours_since_last_run` — elapsed against `last_run`, window-independent.
      A run-count window cannot see a task that stopped running: #68 scored
      `runs 30 / successes 30` over a 1-day window while dark for half of it,
      because the 30 runs that did happen were all successes.
    * `gap_ratio` — that elapsed divided by the declared period, so the number
      scales with the task's own cadence instead of a threshold somebody
      guesses: #68 at `every-15min` is past 50 periods by lunchtime.

    `past_next_run` is the stall predicate, and it stays keyed on `next_run` for
    the reason #421 shipped it that way. `last_run`-based staleness crosses 1.0
    at the moment a task becomes due, so a `gap_ratio > 1` alarm fires on every
    on-cadence nightly job — measured on the live board 2026-09-18, healthy
    task #51 reads 1.01 on that reference while #68 reads 169.4. `next_run` is
    written at completion, so being a whole period past it means a full extra
    period went by. The bound is strict and unchanged: > one interval.

    A task that has never run has no `last_run`. Then `gap_ratio` is measured
    against `next_run` and floored at 0.0, so "weekly, not yet due" reads 0.0
    and "daily, never ran, three periods past" reads 3.0 — and `never_run` says
    which shape the reader is looking at, because `run_count: 0` on its own
    cannot tell an overdue job from one that has simply never been due.

    A task with neither stamp yields None in every elapsed field: no verdict,
    not a healthy verdict. Nothing here reports a rate it cannot compute."""
    if now is None:
        now = _utcnow()
    interval = _frequency_interval_seconds(task)
    last = _parse_iso(task.get("last_run"))
    nxt = _parse_iso(task.get("next_run"))
    hours_since_last = (now - last).total_seconds() / 3600.0 if last else None
    hours_past_next = (now - nxt).total_seconds() / 3600.0 if nxt else None
    reference = hours_since_last
    if reference is None and hours_past_next is not None:
        reference = max(0.0, hours_past_next)
    gap_ratio = (round(reference * 3600.0 / interval, 2)
                 if interval and reference is not None else None)
    return {
        "expected_interval_seconds": interval,
        "hours_since_last_run": (round(hours_since_last, 2)
                                 if hours_since_last is not None else None),
        "hours_past_next_run": (round(hours_past_next, 2)
                                if hours_past_next is not None else None),
        "gap_ratio": gap_ratio,
        "never_run": last is None,
        # Strictly more than one period, exactly the bound the alert has used
        # since #421. Widening WHICH statuses are scanned is #1121's change;
        # widening this would make the alarm the noisy one all over again.
        "past_next_run": bool(interval and hours_past_next is not None
                              and hours_past_next * 3600.0 > interval),
    }


_no_skill_warned: set[str] = set()
# Same once-per-process shape, for the interval gate below: a `frequency:`
# outside FREQUENCY_INTERVALS with no `runs_per_day` used to return False in
# silence (#815) — the no-skill path warned, this one did not, and dropping
# #24's `runs_per_day: 6` would have parked a nightly pipeline unannounced.
_no_frequency_warned: set[str] = set()


#: The `status:` `_write_run_record` gives a run that finished its work. Written
#: into `AUTONOMY_RUNS_DIR/<id>/run_<id>_<stamp>.md`. That tree is gitignored
#: (`/autonomy-runs/`, `.gitignore:24`), which is exactly why it is the account
#: of what happened that a vault sweep cannot undo — see #1296.
RUN_STATUS_SUCCESS = "success"


def _due_slack_seconds(task: dict) -> float:
    """How early a task may come due relative to its own interval.

    `last_run` is a COMPLETION time, so a due-gate measured from it drifts later
    by the run's own duration every cycle; for a task pinned to a one-hour window
    that drift eventually steps past the window and skips a day. One function
    because the two places that need this — the elapsed gate in `_is_task_due`
    and the period the run-record guard measures a success against — must agree
    to the second, or the guard holds a task longer than the healthy path ever
    would and pushes it out of its own window.
    """
    interval = _frequency_interval_seconds(task) or 0.0
    return min(3600.0, interval * 0.25) if _effective_preferred_hours(task) else 0.0


def _run_period_start(task: dict, *, now: datetime.datetime) -> Optional[datetime.datetime]:
    """Start of the period a success at `now` would still be held for.

    For a window-anchored task (#1437) this is only the outer bound: the
    elapsed gate may release it earlier, from the window opening its run
    belonged to, so `_already_ran_this_period` also asks each success
    `_elapsed_due_at` — the gate's own question.

    `now - (interval - slack)`, which is deliberately the exact window the
    elapsed gate would have granted had the completion stamp survived: a
    successful run at S refuses the next dispatch while `now <= S + interval -
    slack`, and the healthy path refuses while `now - S < interval - slack`. Same
    inequality, so the guard can never delay a task that the intact file would
    have dispatched — it substitutes for the lost stamp and nothing more.

    Trailing `now`, therefore: never anchored on `last_run` (the field this guard
    exists to survive — a verdict computed from it inherits its corruption) and
    never on `next_run`, which lives in the same vault front matter and is
    reverted by the same sweep. A hold anchored on a stale `last_run` would keep
    every tick inside one period and silence the job outright, which is a worse
    failure than the duplicate it prevents.
    """
    interval = _frequency_interval_seconds(task)
    if interval is None:
        return None
    return now - datetime.timedelta(seconds=max(1.0, interval - _due_slack_seconds(task)))


def _newest_run_record(task_id, *, want_status: Optional[str] = None,
                       not_before=None, accept=None) -> tuple:
    """(status, instant, run_id) of this task's newest run record — ONE walk.

    THE module's reader of what the run records say (#2342), so the questions
    asked of them are not answered twice and diverge. `newest_successful_run`
    passes `want_status` and asks "did it succeed"; `newest_run_record` passes
    nothing and asks "what is the last thing it reported, whatever that was". They
    are one loop over one set of files because a second private walk is a second
    set of rules about what counts as a readable record, and the day those two
    disagree the dispatch veto and the stall alarm disagree with them.

    `want_status` is compared stripped and lower-cased, the way
    `_write_run_record` spells it. A record whose `status` is missing or is not a
    string is skipped in BOTH directions, and that is deliberate: with
    `want_status` it cannot match, and without it there is no status to report, so
    an unreadable record answers "nothing" instead of becoming a verdict. A
    filename's stamp names a run's START while every comparison here is against a
    completion-derived instant, so `started_at` is only the fallback for a missing
    `completed_at`. `yaml.YAMLError` descends from Exception, NOT ValueError:
    catching it is why a truncated record no longer raises out of here.
    """
    task_dir = AUTONOMY_RUNS_DIR / str(task_id)
    if not task_dir.is_dir():
        return "", None, ""
    try:
        paths = sorted(task_dir.glob("run_*.md"))
    except OSError:
        return "", None, ""
    newest = None
    for path in paths:
        # One parse per record per (mtime_ns, size), through libyaml — the read
        # rule and the skipped errors are unchanged, inside `_run_record_fm` at
        # the end of this module. 2026-11-12: ~1,000 records re-parsed with the
        # pure-Python loader on every pass cost the dashboard ~2 s per 10 s.
        fm = _run_record_fm(path)
        if fm is None:
            continue
        if not isinstance(fm, dict) or not isinstance(fm.get("status"), str):
            continue
        status = fm.get("status").strip().lower()
        if want_status is not None and status != want_status:
            continue
        when = _parse_iso(fm.get("completed_at")) or _parse_iso(fm.get("started_at"))
        if when is None or (not_before is not None and when < not_before):
            continue
        if accept is not None and not accept(when):
            continue
        # Index 1, not 0: the tuple this walk returns leads with the STATUS word,
        # and comparing an instant against it is a TypeError, not a comparison.
        if newest is None or when > newest[1]:
            newest = (status, when, str(fm.get("run_id") or path.stem))
    return newest if newest is not None else ("", None, "")


def newest_successful_run(task_id, *, not_before=None,
                          accept=None) -> tuple:
    """(instant, run_id) of this task's newest `success` record; (None, "") else.

    The `success` projection of `_newest_run_record` (#2342), and the two
    questions it answers with it: the veto below passes `not_before` and `accept`
    and asks "did it run THIS period", the stall alarm passes neither and asks
    "did it ever". The shapes that answer nothing — no directory, unparseable
    front matter, no success — all return the same (None, ""), because a caller
    that cannot read its input must fall back, not invent. For the question "what
    did it last report, if not success" this function is structurally blind: it
    filters to `success` before it sorts, so a task whose newest record is a
    FAILURE and a task with no records at all are one answer. That is what
    `newest_run_record` exists for (#2417).
    """
    _status, when, run_id = _newest_run_record(
        task_id, want_status=RUN_STATUS_SUCCESS,
        not_before=not_before, accept=accept)
    return (when, run_id) if when is not None else (None, "")


def newest_run_record(task_id) -> tuple:
    """(status, instant, run_id) of the newest run record, whatever it reports.

    #2417: the stall alarm has to name an upstream that DIED, and
    `newest_successful_run` cannot name it — it drops every non-`success` record
    before it picks the newest, so the failure that is the whole news arrives as
    `(None, "")`, indistinguishable from "no records". Same walk, filter lifted:
    `("", None, "")` when nothing readable exists, otherwise the record's own
    status word, its completion instant and its run id. Read-only, and its only
    caller is `workers/fleet_watchdog._upstream_block`, which asks it about an
    upstream once per shortlisted row per tick, not once per task.
    """
    return _newest_run_record(task_id)


def _successful_run_this_period(
    task_id, *, period_start: datetime.datetime, holds=None,
) -> tuple[bool, str]:
    """Did a run record report success inside this task's own period? (#1296)

    `newest_successful_run` with the veto's two bounds. The veto exists because
    `last_run`, the only thing `_is_task_due` measured, is a file in a tree other
    writers sweep: on 2026-09-20 an arch-review turn reverted #82's file to HEAD 48
    s after its 13:07:04Z success, so elapsed read 24 h again 27 s later and the task
    re-dispatched — 259 s and 2,254,592 tokens to reach "duplicate dispatch".
    """
    when, run_id = newest_successful_run(
        task_id, not_before=period_start, accept=holds)
    return when is not None, run_id


#: The hold reason the board shows when the run record vetoes a dispatch. One
#: constant because `hold_reason` and `_is_task_due` are answering two questions
#: about one fact, and every previous pair of those two disagreed by
#: construction (#870, #558).
RUN_SUCCESS_HOLD = "already ran this period"


def _already_ran_this_period(task: dict, *, now: datetime.datetime) -> str:
    """Run id of a successful run inside this task's own period, else ''.

    The single source for both gates. Returns '' for a task with no declared
    period — `frequency` absent and no `runs_per_day` — because there is then no
    defensible window and a stale success must not silence a job forever.
    """
    task_id = task.get("id")
    if task_id is None:
        return ""
    period_start = _run_period_start(task, now=now)
    if period_start is None:
        return ""
    # A window-anchored task can come due before `period_start` has passed its
    # last success (`_elapsed_due_at` counts from the window opening), so each
    # success is also asked the elapsed gate's own question — does it still
    # hold at `now`? `period_start` stays as the cheap outer bound: it admits
    # every record that test keeps, and more.
    def _still_holds(when):
        return now < _elapsed_due_at(task, when)
    holds = _still_holds if _window_anchored(task) is not None else None
    ok, run_id = _successful_run_this_period(
        task_id, period_start=period_start, holds=holds)
    return run_id if ok else ""


def _utcnow() -> datetime.datetime:
    """Current UTC instant. Indirection exists so tests can pin it.

    Same reason `_local_hour` below is a one-line function. The dependency gate
    read `datetime.datetime.now` twice inside its own body, so nothing could ask
    "would this task have been due at instant T?" and a case near the
    `interval / 2` freshness bound flipped depending on when the probe ran
    (#813). Pin this, and the whole due-decision path is reproducible.
    """
    return datetime.datetime.now(datetime.timezone.utc)


_never_ran_bypass_warned: dict = {}


def _warn_never_ran_bypass(dependent: dict, dep_task: dict,
                           bypass_hours: float) -> None:
    """Warn once per (dependent, upstream) that a bypass forwards on nothing.

    The verdict on this branch is deliberately unchanged by #814 — fail-forward
    is what the field exists to do — so the only way anyone learns that a
    dependent is consuming an artifact nobody has ever produced is this line.
    `hold_reason` cannot carry it: it is binary held/not-held, a bypassed
    dependent IS due, and `test_board_and_scheduler_agree_for_every_upstream_status`
    pins that board and scheduler agree on exactly that.

    Deduplicated on the (dependent, upstream) pair for the same reason
    `_warn_fail_closed` dedupes: dispatch re-answers this every 60 s tick, and a
    warning that prints 1,440 times a day is read by nobody. Unlike that one, the
    ledger here is dropped as soon as the upstream has ANY `last_run`, so a chain
    that recovers and then loses its upstream again warns again — the recurrence
    is the news.
    """
    key = (str(dependent.get("id", "")), str(dep_task.get("id", "")))
    if _never_ran_bypass_warned.get(key):
        return
    _never_ran_bypass_warned[key] = True
    logger.warning(
        "Task #%s bypasses its depends_on upstream #%s, which has NEVER RUN: "
        "stale_bypass_hours=%s on the dependent forwards on an artifact that "
        "has never been produced. This branch has no elapsed-time condition — "
        "there is no upstream last_run to measure the window against — so any "
        "window at all lets the dependent dispatch.",
        dependent.get("id"), dep_task.get("id"), bypass_hours)


_missing_artifact_bypass_warned: dict = {}

_no_input_bypass_warned: dict = {}

# How far PAST its declared bound a dependent tolerates an ABSENT upstream
# artifact before the bound is taken literally (#1551, 2026-09-26).
#
# TWO RULES THAT DISAGREE BY CONSTRUCTION. `stale_bypass_hours` is the owner's
# decision to forward on the previous cycle's input; #1437 added that a bypass
# also needs that input on disk, because a run that consumes nothing spends a
# primary-model cycle to produce nothing. Inside the bound the two agree. Past it
# they do not: the bound says "stale input is acceptable", the artifact check says
# "none is not", and a file that never comes back makes the bound unreachable
# forever. That is what happened to #39 — `knowledge-handoff-{date}.md` went
# missing with the 2026-09-22 data-home move, #42's `last_run` has not moved since
# 2026-09-22T05:16:36Z, and the `HELD past its stale_bypass_hours` warning has
# printed on every scheduler pass since, 33 of them in the current log tail.
#
# So the hold needs a horizon of its own, and 24 h is what makes it a horizon
# rather than a second bound: it is one full daily cycle past the dependent's own
# window, which is the honest amount of time to give a chain to produce the file
# before concluding it is not coming. Past it, an absent file cannot hold a task
# that declared a fail-forward bound: the dependent forwards on nothing, loudly
# (`_warn_no_input_bypass`), which is the state the bound was written to authorise.
MISSING_ARTIFACT_GRACE_HOURS = 24.0


def _upstream_artifact_on_disk(dep_task: dict,
                               dep_last_run: Optional[datetime.datetime],
                               now: datetime.datetime) -> Optional[str]:
    """The upstream's declared `output_artifact` as it stands on disk, for a bypass.

    Returns None when the upstream declares no artifact (there is nothing to
    require, and the bypass stays a pure elapsed-time rule), the path found when
    one candidate exists at `_ARTIFACT_MIN_BYTES` or more, and "" when the
    upstream declares an artifact and none of its candidates is there.

    Candidates are the `{date}` spellings `_artifact_candidates` resolves, taken
    at the upstream's last completion AND at that minus its `timeout_seconds`,
    because the template is dated by the run's START and `last_run` is its END —
    a run that crosses local midnight names yesterday. There is no mtime test,
    unlike `_declared_artifact_evidence`: a bypass forwards on stale input by
    design, so the question here is only whether the input exists at all. An
    upstream that never ran is resolved at `now`.
    """
    declared = str(dep_task.get("output_artifact") or "").strip()
    if not declared:
        return None
    if dep_last_run is None:
        anchors = [now]
    else:
        try:
            span = float(dep_task.get("timeout_seconds") or 1800)
        except (TypeError, ValueError):
            span = 1800.0
        anchors = [dep_last_run, dep_last_run - datetime.timedelta(seconds=span)]
    seen: set = set()
    for anchor in anchors:
        for path in _artifact_candidates(declared, anchor):
            if path in seen:
                continue
            seen.add(path)
            try:
                if path.stat().st_size >= _ARTIFACT_MIN_BYTES:
                    return str(path)
            except OSError:
                continue
    return ""


def _warn_missing_artifact_bypass(dependent: dict, dep_task: dict) -> None:
    """Once per (dependent, upstream) episode: a bypass refused for want of input."""
    key = (str(dependent.get("id", "")), str(dep_task.get("id", "")))
    if _missing_artifact_bypass_warned.get(key):
        return
    _missing_artifact_bypass_warned[key] = True
    logger.warning(
        "Task #%s is HELD past its stale_bypass_hours: upstream #%s declares "
        "output_artifact %r and no candidate for its last run (%s) is on disk. "
        "Fail-forward means running on stale input, not on none (#1437).",
        dependent.get("id"), dep_task.get("id"), dep_task.get("output_artifact"),
        dep_task.get("last_run") or "never")


def _warn_no_input_bypass(dependent: dict, dep_task: dict,
                          bypass_hours: float, age_hours: float) -> None:
    """Once per (dependent, upstream) episode: released, and forwarding on NOTHING.

    #1551. Past `stale_bypass_hours` + `MISSING_ARTIFACT_GRACE_HOURS` the missing
    artifact stops holding the dependent, and this line is the only record that
    what just dispatched is consuming no input at all. It is deliberately NOT the
    #1437 hold sentence it grew out of: that one means WILL NOT dispatch and this
    one means IS dispatching, and on 2026-09-26 33 copies of the single hold
    string were the only surface describing two opposite states. Both name the
    artifact, because the file is what is missing either way.

    Deduplicated and ledger-cleared exactly like `_warn_missing_artifact_bypass`,
    for the same reason: the scheduler re-answers this every 60 s tick. The ledger
    is dropped the moment the state is no longer a past-the-horizon release — the
    upstream produced its file, or ran again and pulled the dependent back inside
    the horizon — so a chain that recovers and then loses its input again warns
    again.
    """
    key = (str(dependent.get("id", "")), str(dep_task.get("id", "")))
    if _no_input_bypass_warned.get(key):
        return
    _no_input_bypass_warned[key] = True
    logger.warning(
        "Task #%s is FORWARDING past its stale_bypass_hours with NO input on "
        "disk: upstream #%s declares output_artifact %r and no candidate for its "
        "last run (%s) is on disk. Its last run is %.1f h old, %s h past the "
        "declared %s h bound and past the %s h artifact grace, so the absent file "
        "no longer holds this dependent (#1437 holds it up to bound + %s h): this "
        "run consumes NOTHING (#1551).",
        dependent.get("id"), dep_task.get("id"), dep_task.get("output_artifact"),
        dep_task.get("last_run") or "never", age_hours,
        _fmt_hours(round(age_hours - bypass_hours, 1)), _fmt_hours(bypass_hours),
        _fmt_hours(MISSING_ARTIFACT_GRACE_HOURS),
        _fmt_hours(MISSING_ARTIFACT_GRACE_HOURS))


def _stale_bypass_hours(dependent: dict) -> Optional[float]:
    """The DEPENDENT's declared `stale_bypass_hours`, or None when it declares none.

    One parse for the rule (`_dependency_bypassed`) and for the sentence printed
    about it (`_bypass_hold_detail`), so the refusal cannot describe a bound
    different from the one that was applied. Absent, blank, zero or unparseable
    all mean the same thing: no bound declared, and therefore no fail-forward
    path at all, however long the dependent waits."""
    try:
        hours = float(dependent.get("stale_bypass_hours") or 0)
    except (TypeError, ValueError):
        return None
    return hours if hours > 0 else None


#: Episode ledger for the unreadable-hold-history warning, deduplicated exactly
#: like `_missing_artifact_bypass_warned`: the scheduler re-answers this check
#: every 60 s tick, so a store that stays unreadable must print ONE line and not
#: one per tick. The first successful read clears it, so a history that recovers
#: and then breaks again warns again.
_hold_clock_warned: dict = {}


def _fleet_hold_seconds(after: datetime.datetime,
                        now: datetime.datetime) -> float:
    """Seconds of the window `[after, now]` in which the worker pool was HELD.

    #4254. `pause_journal` ids 69/70 held the fleet for 21 h 49 m from
    2026-11-18T02:30:06Z to 2026-11-19T00:19:04Z while the nightly chain sat
    due, and the raw wall-clock subtraction spent that time as though the
    upstream had simply been late: #39's 36 h bound ran out at 18:18:46Z, so
    queue row 24044 was enqueued at 18:19:48Z with `not_before: NULL` and on
    unpause raced #42 — which could not have a row of its own until #38
    finished, 27 s after it completed at 00:28:32Z — and won. A deliberate
    pause is not an upstream that never comes back, which is the only thing the
    fail-forward exists for.

    The spans come from `WorkQueue.pause_journal_holds`, the store's own pairing
    of a take row with the lift that closes it via `hold_id`. There is no second
    reader of `pause_journal` here, because a second reader is a second answer.
    EVERY hold counts whatever its `holder_kind`: a machine hold (an eval window,
    a guardian tripwire) suppresses claims exactly as an operator's does, and
    filtering on `person` would leave this bug standing for every pause a person
    did not take — #4135's own incident was a 46 h operator hold.

    Each interval is clipped to the window at both ends, so a hold that opened
    before `after` contributes only the part inside it and a hold entirely
    outside contributes nothing (which is why an unrelated pause in the journal
    cannot perturb a chain measured against a pinned `now`). An OPEN hold — a
    take with no lift, so `ended_at` is None — runs to `now`: the honest answer
    for a fleet being held as the question is asked, and the case that must keep
    a dependent waiting rather than release it. A row whose instants cannot be
    parsed is skipped, and a history that cannot be read at all is answered as
    "no holds" by `_unpaused_age_s`: every failure direction here is toward
    dispatching, never toward stopping it.
    """
    from workers.queue import WorkQueue, configured_db_path
    try:
        holds = WorkQueue(configured_db_path()).pause_journal_holds()
    except Exception as exc:
        # Fail OPEN. An unreadable hold history must restore the wall-clock
        # measure this function did not have before #4254, and say so once; a
        # store being down is no reason for the nightly chain to stop dispatch.
        if not _hold_clock_warned.get("unreadable"):
            _hold_clock_warned["unreadable"] = True
            logger.warning(
                "Could not read the fleet hold history, so stale_bypass_hours "
                "is aging on wall-clock time again and a fleet pause can spend a "
                "dependent's fail-forward budget (#4254): %s", exc)
        return 0.0
    _hold_clock_warned.pop("unreadable", None)
    total = 0.0
    for hold in holds:
        start = _parse_iso(hold.get("started_at"))
        if start is None:
            continue
        if hold.get("ended_at") in (None, ""):
            end = now                       # still held: the span runs to `now`
        else:
            end = _parse_iso(hold.get("ended_at"))
            if end is None:
                continue                    # unparseable end: never hold on it
        lo, hi = max(start, after), min(end, now)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


def _unpaused_age_s(dep_last_run: Optional[datetime.datetime],
                    now: datetime.datetime) -> Optional[float]:
    """Seconds the upstream has gone without a success, EXCLUDING held time.

    `None` for an upstream that never ran, exactly as the bare subtraction this
    replaced answered: the never-ran branch of `_dependency_bypassed` measures
    nothing and therefore gains no pause term. Otherwise the wall-clock gap less
    every fleet hold clipped into the window (`_fleet_hold_seconds`), floored at
    zero — a hold covering the whole window means the upstream demonstrably could
    not run in it, so it owes no unpaused time rather than a negative age.

    ONE MEASURE, TWO READERS (#870). Both the release decision
    (`_dependency_bypassed`) and the sentence printed about it
    (`_bypass_hold_detail`) ask this one function. Deducting in the gate alone
    would have the board print hours the gate never used — the
    two-functions-one-fact failure #870 names in this module, and the difference
    between a fixed clock and a `#42 ran 42.0 h ago` sitting beside a verdict of
    NOT released.
    """
    if dep_last_run is None:
        return None
    return max(0.0, (now - dep_last_run).total_seconds()
               - _fleet_hold_seconds(dep_last_run, now))


def _dependency_bypassed(dependent: dict, dep_task: dict,
                         dep_last_run: Optional[datetime.datetime],
                         now: datetime.datetime) -> bool:
    """Implement `stale_bypass_hours` — the documented "fail forward" rule.

    WHOSE FIELD THIS IS: `stale_bypass_hours` is read from the DEPENDENT — the
    task whose `depends_on` is being gated — never from the upstream. The
    parameter used to be called `task` while this docstring talked about #38 and
    #40, which are UPSTREAMS; `stale_bypass_hours: 36` written on #38, a root
    whose own `depends_on` is null, is read by nothing, which is why the
    #38→#42 edge had no fail-forward path at all and a completed 12,700-byte
    report stalled the nightly chain ~10 h on 2026-09-10/11.

    WHICH CLOCK IT ANSWERS (#1538): "has the UPSTREAM gone N hours without a
    success", measured from `dep_last_run` and from nothing else about the
    DEPENDENT — the one thing it does subtract is the fleet's own held time,
    which is not staleness at all (#4254, below). It is NOT a cap on how long
    the DEPENDENT has been waiting. #42's own `next_run` was
    75.5 h in the past when its 36 h bound was reached, and the stall alert
    quoted `hours_past_next_run` beside `stale_bypass_hours` as if they were one
    clock, which is how four days of correct alarms came to describe a fault in
    this elapsed check when the fault was in the ORDER of the gate that calls it
    (`_dependency_refusal`). A dependent that declares no bound has no
    fail-forward path at all, however many cycles it misses.

    THE PAUSE IS NOT STALENESS (#4254): the elapsed measure is `_unpaused_age_s`
    — the gap from `dep_last_run` less every interval the worker pool spent
    HELD inside that window, read from the pool's own `pause_journal` history.
    The field's rationale is fail-forward for an upstream that never comes back,
    and while the fleet is held the upstream is not failing, it is knowingly
    stopped: the pool claims nothing, so no upstream can run however long the
    pause lasts. Measured on the wall clock a long enough hold therefore turns a
    deliberately held chain into a spuriously eligible dependent, and because
    the dependent's row is enqueued during the hold while the upstream's cannot
    exist until ITS upstream completes, the dependent wins the race on every
    release. Measured on 2026-11-18/19: 36.02 h wall against #39's 36 h bound,
    20.2 h of it unpaused, enqueued 62 s past the boundary with
    `not_before: NULL` and run 4 min before #42 even had a queue row. What this
    does NOT change is the bound itself, and not the `in_progress` arm below
    either — a merely LATE upstream is still waited for.

    TWO BRANCHES THAT ARE DELIBERATELY DIFFERENT. An upstream that HAS RUN is
    bypassed only once `now` sits further past its `last_run` than the
    dependent's window: there the field is a real elapsed-time condition. An
    upstream that has NEVER RUN (`last_run` empty — brand new, renamed, or never
    succeeded; or no task file answering the id at all) bypasses IMMEDIATELY,
    with no elapsed-time condition of any kind, because there is no timestamp to
    compare and any window at all forwards. #814 considered the alternative —
    treat never-ran as infinitely stale and hold the first cycle — and rejected
    it: the field exists to stop exactly the stall described above, a fresh or
    renamed chain is at its most fragile on its first cycle, and #870 already
    pinned the fail-forward verdict
    (`test_both_gate_branches_under_one_pinned_instant`, `assert met[6] is True`),
    so flipping it means editing a done item's assertion, not this function. What
    #814 does change is that this branch is no longer silent: it logs one WARNING
    naming the upstream and saying it has never run.

    The upstream being `in_progress` holds the dependent from BOTH branches, and
    the check sits above them on purpose: an upstream running its first-ever run
    is an artifact in progress, not a missing one.

    AND THE INPUT MUST EXIST (#1437). A window measures a timestamp; what the
    dependent consumes is a file. On 2026-09-24 #39 was released 50.7 h past
    #42's last run onto a `knowledge-handoff-{date}.md` that was on disk under
    no spelling, so it could only take its no-artifact path and spend the cycle.
    When the upstream declares `output_artifact`, a bypass now also needs one of
    its candidates on disk (`_upstream_artifact_on_disk`); without it the
    dependent is held and a warning names the missing file. An upstream that
    declares nothing keeps the elapsed-time rule alone, which is every case #814
    and #870 pinned.

    AND THE HOLD HAS TO END (#1551). That requirement is bounded by
    `MISSING_ARTIFACT_GRACE_HOURS`: past the dependent's own bound plus that grace,
    an absent artifact releases anyway, with `_warn_no_input_bypass` saying so in
    words no one can mistake for a stale forward. Without the horizon the two
    rules disagree by construction and the artifact always wins — a file that
    never comes back makes a declared `stale_bypass_hours` unreachable for the
    rest of the chain's life, which is exactly how #39 came to sit 4 days past its
    36 h bound while the board reported `failure_count: 0`. Two states are NOT
    released by it, because neither is an absent file: an upstream that is
    `in_progress` (an artifact being written is not a missing one), and a dependent
    that declared no bound at all — no bound means no fail-forward, so there is
    nothing to bound, and the grace horizon never opens a door nobody opened.
    """
    bypass_hours = _stale_bypass_hours(dependent)
    if bypass_hours is None:
        return False
    if str(dep_task.get("status", "")).strip() == "in_progress":
        return False
    key = (str(dependent.get("id", "")), str(dep_task.get("id", "")))
    # The DEPENDENT's bound against the UNPAUSED age of the upstream (#4254):
    # held time is not the upstream going quiet. None still means never ran.
    age_s = _unpaused_age_s(dep_last_run, now)
    if age_s is not None:
        _never_ran_bypass_warned.pop(key, None)
        if age_s <= bypass_hours * 3600:
            return False
    if _upstream_artifact_on_disk(dep_task, dep_last_run, now) == "":
        if age_s is not None and age_s > (
                bypass_hours + MISSING_ARTIFACT_GRACE_HOURS) * 3600:
            # Past the horizon the owner's bound outranks the missing file: hold
            # any longer and a declared fail-forward becomes a permanent block
            # (#1551). The two ledgers swap here — the hold episode is over, the
            # no-input episode has begun.
            _missing_artifact_bypass_warned.pop(key, None)
            _warn_no_input_bypass(dependent, dep_task, bypass_hours,
                                  age_s / 3600.0)
            return True
        _no_input_bypass_warned.pop(key, None)
        _warn_missing_artifact_bypass(dependent, dep_task)
        return False
    _missing_artifact_bypass_warned.pop(key, None)
    if dep_last_run is None:
        _warn_never_ran_bypass(dependent, dep_task, bypass_hours)
    return True


def _fmt_hours(value: float) -> str:
    """`36` for a declared bound, `12.5` for a fractional one. No false .0."""
    return f"{value:g}"


def _bypass_hold_detail(dependent: dict, dep_task: dict,
                        dep_last_run: Optional[datetime.datetime],
                        now: datetime.datetime,
                        all_tasks: list[dict], _seen: frozenset) -> str:
    """Why the dependent is STILL held although a `stale_bypass_hours` was declared.

    '' when no bound was declared at all, which is every refusal that predates
    #1538: those keep printing the bare `waiting on #N` and this function is not
    asked. Otherwise it names WHICH refusal this is, because for four days one
    identical `waiting on #38` stood for two completely different states and 48
    correct stall alerts could not tell a reader which clock had not run out
    (#1538 clause 4):

    * INSIDE the declared window — the upstream's last success is younger than
      the bound, so the elapsed check is the only thing holding the dependent and
      it releases on its own at the bound; and
    * PAST the declared window — the elapsed check has run out and something ELSE
      still suppresses the bypass: the upstream is `in_progress`, or (#1437) its
      declared `output_artifact` is not on disk. The in-window prediction is
      appended when the upstream is due this very tick, which is the difference
      between "the chain is one run behind" and "the chain is lost".

    The second of those two is only reachable for `MISSING_ARTIFACT_GRACE_HOURS`
    after the bound (#1551): past bound + grace the absent artifact releases the
    dependent instead, so a detail naming it is never asked, and what this function
    prints past the horizon is the `in_progress` case alone. It never contradicts
    the release — it is called only when `_dependency_bypassed` said NO.

    The never-ran branch gets no in-window suffix: `_upstream_due_in_window`
    measures elapsed time from a `last_run` that does not exist there, and
    guessing at it would print a prediction the elapsed gates cannot support.

    WHICH HOURS IT PRINTS (#4254): the `#42 ran N h ago` figure is
    `_unpaused_age_s` — the identical measure the release decision is reached
    with, so a fleet pause is absent from the sentence exactly as it is absent
    from the verdict. Across the measured 2026-11-18 hold that reads `inside its
    36 h stale_bypass window: #42 ran 20.2 h ago` and never the 42.0 h the wall
    clock says, which is the point: a held fleet stops every upstream, so the
    wall figure describes a silence no upstream was actually in.
    """
    bound = _stale_bypass_hours(dependent)
    if bound is None:
        return ""
    uid = dep_task.get("id")
    # #4254: the SAME deducted measure the gate decides on. Recomputing the wall
    # gap here would print a figure the release verdict was never reached with —
    # the two-functions-one-fact failure #870 names in this module.
    age_s = _unpaused_age_s(dep_last_run, now)
    age = None if age_s is None else age_s / 3600.0
    inside = age is not None and age <= bound
    if inside:
        head = (f"inside its {_fmt_hours(bound)} h stale_bypass window: "
                f"#{uid} ran {age:.1f} h ago")
    elif age is None:
        head = (f"stale_bypass {_fmt_hours(bound)} h window applies, but "
                f"#{uid} has never had a successful run")
    else:
        head = f"stale_bypass {_fmt_hours(bound)} h passed"
    parts = [head]
    if not inside:
        if str(dep_task.get("status", "")).strip() == "in_progress":
            parts.append(f"#{uid} is in_progress")
        elif _upstream_artifact_on_disk(dep_task, dep_last_run, now) == "":
            parts.append(f"#{uid}'s declared output_artifact is not on disk")
        if dep_last_run is not None and _upstream_due_in_window(
                dep_task, dep_last_run, all_tasks, now, _seen):
            parts.append(f"#{uid} is due in its window this tick")
    return "; ".join(parts)


def _bypass_decision(dependent: dict, dep_task: dict,
                     dep_last_run: Optional[datetime.datetime],
                     now: datetime.datetime,
                     all_tasks: list[dict], _seen: frozenset,
                     _explain: bool) -> Optional[str]:
    """The fail-forward verdict as a refusal: None when released, else detail.

    Shared by the three paths that reach `_dependency_bypassed` (no task file,
    dispatch-blocked upstream, upstream older than the freshness rule) so no
    path can describe its own hold better than the others."""
    if _dependency_bypassed(dependent, dep_task, dep_last_run, now):
        return None
    if not _explain:
        return ""
    return _bypass_hold_detail(dependent, dep_task, dep_last_run, now,
                               all_tasks, _seen)


def _upstream_due_in_window(dep_task: dict, dep_last_run: datetime.datetime,
                            all_tasks: list[dict], now: datetime.datetime,
                            seen: frozenset) -> bool:
    """Will the scheduler dispatch this windowed upstream on this very tick?

    A PREDICTION ABOUT THE NEXT TICK, asked from `_bypass_hold_detail` so a held
    dependent's `hold_reason` can say whether its upstream is about to run or is
    nowhere near running. It is not a gate on the dependent any more: until #1538
    this same question was asked inside `_dependency_refusal` one step BEFORE the
    `stale_bypass_hours` override and answered `return False`, which is what made
    a declared bound unreachable in exactly the hours the dependent is allowed to
    run — #42 held with #38's last success 36.1 h and 38.5 h old against a 36 h
    bound, four cycles, #39 behind it. The decision it used to make is now made
    by `_dependency_bypassed`; what it is still worth is the sentence.

    The upstream's own gates, in `_is_task_due`'s order, at `now`: `up_next`, no
    rest or cooldown, its elapsed-due instant passed, inside its window, its own
    `depends_on` met, and no successful run record for the current period. The
    last one is #1538 clause 3: every other gate reads only the task FILE, so a
    `last_run` a vault sweep reverted (#1296) makes them say "about to run" about
    a task the run record on disk says has already run this period — and
    predicting a dispatch the scheduler will veto is not merely useless, it is
    the claim the alert then prints. On 2026-09-24 `queue` holds no row for #38 at
    all while every in-window probe of #42 read "upstream due in-window".
    `depends_on` recurses up the chain; `seen` stops a cycle, which then reads as
    "not about to run"."""
    dep_id = str(dep_task.get("id", ""))
    if dep_id in seen:
        return False
    hours = _window_hours(dep_task)
    if hours is None or str(dep_task.get("status", "")).strip() != "up_next":
        return False
    if _in_infra_rest(dep_task, now) or _in_failure_cooldown(dep_task, now):
        return False
    due_at = _elapsed_due_at(dep_task, dep_last_run)
    if due_at is None or now < due_at:
        return False
    if _first_in_window_at_or_after(hours, now) != now:
        return False
    if not _is_dependency_met(dep_task, all_tasks, now=now, _seen=seen):
        return False
    # Last, exactly as in `_is_task_due`, so the run-record scan is paid only for
    # an upstream everything else already called about-to-run.
    return not _already_ran_this_period(dep_task, now=now)


def _is_dependency_met(task: dict, all_tasks: list[dict], *,
                       now: Optional[datetime.datetime] = None,
                       _seen: frozenset = frozenset()) -> bool:
    """Is `task`'s `depends_on` satisfied right now?

    The boolean projection of `_dependency_refusal`, which is where every rule
    and its history is documented. Dispatch asks this form; only `hold_reason`
    asks the explained one.
    """
    return _dependency_refusal(task, all_tasks, now=now, _seen=_seen) is None


def _upstream_output_fresh(task: dict, dep_task: dict,
                           dep_last_run: datetime.datetime,
                           now: datetime.datetime) -> bool:
    """Is the upstream's last run the input THIS cycle's dependent should consume?

    THE FRESHNESS RULE, one definition for the dependency gate and for the #4088
    consumer re-drive, because the two ask the same question of the same file: is
    this the artifact the dependent is waiting for, or is it last cycle's?

    The dependency must have completed within the current scheduling cycle (half
    this task's interval), not just "since my last run". Without this, yesterday's
    upstream run satisfies the gate and the nightly pipelines settle into a stable
    inverted order where downstream tasks always consume day-old upstream
    artifacts (observed June 2026: reflection ran 39→38/40→42, trajectory ran 57
    before 56).

    `or 86400.0` is defensive only. Both production callers of the dependency gate
    exclude a None interval before reaching here — `_is_task_due` returns False
    (and warns once) and `hold_reason` returns "no frequency" — so a task whose
    frequency is outside FREQUENCY_INTERVALS meets this line only by a direct
    call, where it is judged against a day's 12 h half-window rather than crashing
    (#815; tests/test_autonomy_dependency_fail_closed.py pins it).
    `_consumer_redrive` is the one caller that can arrive with no interval at all,
    and it is answered the same way.

    WINDOWS FIRST (#1437 Defect B). When both tasks declare a window and the
    dependent runs daily or slower, freshness is a fact of the two windows, not of
    an hour count: `_window_dependency_fresh` asks whether the upstream still owes
    a run before the dependent's current window closes. `interval / 2` straddled
    the window whenever the dependent's opened before its upstream's — safe in the
    healthy chain needed a bound over 21.9 h, releasing after a slip needed one
    under 21.0 h — so no `stale_bypass_hours` could serve both. The bypass stays an
    explicit override in the caller; the ordinary chain no longer needs it.
    """
    interval = _frequency_interval_seconds(task) or 86400.0
    fresh = _window_dependency_fresh(task, dep_task, dep_last_run, now)
    if fresh is None:
        fresh = (now - dep_last_run).total_seconds() <= interval / 2
    return fresh


def _dependency_refusal(task: dict, all_tasks: list[dict], *,
                        now: Optional[datetime.datetime] = None,
                        _seen: frozenset = frozenset(),
                        _explain: bool = False) -> Optional[str]:
    """Why `task`'s `depends_on` is NOT satisfied right now; None when it is.

    THE DEPENDENCY GATE. `None` means dispatch may run `task`; a string means it
    may not, and that string is the detail `hold_reason` puts inside
    `waiting on #N` — '' is the pre-#1538 bare refusal, printed when the
    dependent declares no `stale_bypass_hours` for the detail to describe.

    `_explain` is False for dispatch and for every recursive call and True only
    from `hold_reason`: a detail costs a run-record scan of the upstream plus a
    stat of its artifact, the caller that decides reads neither, and building it
    during the recursion is super-linear in chain length — how a diagnostic
    becomes a per-tick cost.

    `all_tasks` is the resolution set — pass `dependency_resolution_set()` in
    production; a test passes the tasks it means to exist. `now` is the instant
    the answer is about: the gate read the wall clock inside its own body until
    #813, which made it not a function of its inputs — two probes of a case near
    the freshness bound could legitimately disagree, so neither the gate nor a
    differential over it could be replayed. One evaluation reads one instant.

    FAILS CLOSED on an upstream that cannot be the source of the artifact
    (#558): no task file answers the id, or the file exists but
    `_dispatch_blockers` says dispatch will not run it — a parked status
    (`paused`, `draft`, `suspended`, a blank status) or an unreadable `grants:`
    block. Both answer NOT met and log a warning naming the upstream and what
    was found. The rule is Alan's ruling on the reopened item (2026-09-13), not
    this round's judgement: a `depends_on` naming nothing is the same shape as a
    deleted upstream, and under the old `return True` both silently unblocked
    every dependent of a task that will never produce its input. That is the
    2026-09-08 nightly chain: #42 `paused`, #39/#40 dispatched against a
    vacuously-satisfied gate, #42's handoff written 6 minutes later.

    `stale_bypass_hours` is the escape and it still works, past its own window
    and never while the upstream is `in_progress` — fail closed must not become
    fail forever (principle 3: forwarding on stale input beats not running). The
    one status that IS accepted with a warning-free pass is `failed`: dispatch
    will not run it again, its last SUCCESS still names a real artifact, and the
    freshness rule below is what decides whether that artifact is usable.

    THE OVERRIDE BEATS THE IN-WINDOW PREDICTION (#1538). When the upstream still
    owes this cycle a run, the gate used to ask "is it inside its window and due
    this very tick?" and `return False` before ever consulting the bound. That
    question is right about the danger — releasing now dispatches the dependent
    BESIDE its upstream, on the previous cycle's file — and it was asked at the
    one place a declared bound could not answer back, so the bound held nothing:
    at 2026-09-25 05:00Z #42 was 38.5 h past #38's last run and at 2026-09-27
    07:00Z 36.1 h past, both against its own `stale_bypass_hours: 36`, both
    inside the only hours it may run. The bound is an owner's explicit decision
    to forward on the previous cycle's input; a prediction about the next tick
    does not overrule a decision. What still protects the chain is the bound's own
    elapsed check: at the same instant with #38's last success 35.0 h old the
    dependent IS still held, so the race the prediction guarded against remains
    impossible unless the dependent's own file said forwarding is acceptable.
    """
    if now is None:
        now = _utcnow()
    dep_id = task.get("depends_on")
    if not dep_id or str(dep_id).strip().lower() in ("null", "none", ""):
        return None
    dep_id = str(dep_id).strip()
    dep_task = None
    for t in all_tasks:
        if str(t.get("id", "")).strip() == dep_id:
            dep_task = t
            break
    if not dep_task:
        # No task file answers this id: a typo, a deleted upstream, or a file
        # whose front matter the board could not parse. There is no `last_run` to
        # measure freshness against, so the declared bypass window is the only
        # signal there is — hence the synthetic dep_task, which
        # `_dependency_bypassed` reads for its `in_progress` guard alone.
        _warn_fail_closed(task, dep_id, "no task file answers this depends_on id")
        return _bypass_decision(task, {"id": dep_id, "status": "unknown"},
                                None, now, all_tasks, _seen, _explain)
    blockers = _dispatch_blockers(dep_task)
    if blockers:
        _warn_fail_closed(task, dep_id, "; ".join(blockers))
        return _bypass_decision(task, dep_task,
                                _parse_iso(dep_task.get("last_run")), now,
                                all_tasks, _seen, _explain)
    _clear_fail_closed(task, dep_id)
    dep_last_run = _parse_iso(dep_task.get("last_run"))
    if not dep_last_run:
        # Never succeeded — still eligible for a stale bypass.
        return _bypass_decision(task, dep_task, None, now, all_tasks, _seen,
                                _explain)
    # Freshness gate: is THIS cycle's upstream output on hand? The rule and its
    # whole history moved verbatim into `_upstream_output_fresh`, so the #4088
    # consumer re-drive is bounded by the same sentence and not by a second copy
    # of it that could drift.
    fresh = _upstream_output_fresh(task, dep_task, dep_last_run, now)
    if not fresh:
        # Not fresh: this cycle's input is not on hand, so the only question left
        # is the owner's — has the upstream gone longer without a success than the
        # dependent's declared bound tolerates? Nothing else gets a vote here
        # (#1538; see THE OVERRIDE BEATS THE IN-WINDOW PREDICTION above).
        return _bypass_decision(task, dep_task, dep_last_run, now, all_tasks,
                                _seen | {str(task.get("id", ""))}, _explain)
    my_last_run = _parse_iso(task.get("last_run"))
    if not my_last_run:
        return None
    # This cycle's output is already consumed (`_upstream_artifact_on_disk`'s
    # counterpart in time): the bare refusal, unchanged since before #1538.
    return None if dep_last_run > my_last_run else ""


_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})")


def _local_hour() -> int:
    """Current machine-local hour. Indirection exists so tests can pin it."""
    return datetime.datetime.now().hour


def _effective_preferred_hours(task: dict) -> Optional[list]:
    """preferred_hours, falling back to the hour in `scheduled_at`.

    Several tasks documented a schedule in `scheduled_at` (#60 "04:30", #81
    "05:00 is deliberate") while leaving `preferred_hours` null, so nothing
    enforced it — #81 ran at 17:57 and took the qmd daemon offline mid-afternoon.
    Hours are machine-local; a cron-expression scheduled_at yields no window.
    """
    pref = task.get("preferred_hours")
    if isinstance(pref, list) and len(pref) > 0:
        try:
            return [int(h) for h in pref]
        except (TypeError, ValueError):
            return None
    m = _HHMM_RE.match(str(task.get("scheduled_at") or ""))
    if m and int(m.group(1)) < 24:
        return [int(m.group(1))]
    return None


def _is_preferred_hour(task: dict) -> bool:
    hours = _effective_preferred_hours(task)
    if not hours:
        return True
    return _local_hour() in hours


# ── Window occurrences (#1437 Defect B) ──────────────────────────────────────
# `preferred_hours` are machine-local hours, so "the window" is a recurring
# span of local time — [22,23,0,1,2,3,4] opens at 22:00 and closes at 05:00 the
# next morning. Two things are measured against its OCCURRENCES, never against
# a fixed hour count: when a windowed task is next due (`_elapsed_due_at`) and
# whether an upstream's output belongs to a dependent's cycle
# (`_window_dependency_fresh`). On 2026-09-23 #38 and #56 ran at 14:25-14:31Z,
# outside their windows; `last_run + interval` then re-anchored both outside
# again, each lost its next window, and `interval / 2` could not call their
# output fresh anywhere inside a dependent's window — four daily jobs held two
# cycles, with no `stale_bypass_hours` value able to release them safely.

def _local_tz():
    """tzinfo the window hours are read in; None = this machine's zone.

    Indirection so a test can pin a fixed offset. None goes through
    `astimezone()` with no argument, which applies the zone's DST rule for each
    instant rather than today's offset."""
    return None


def _to_local(instant: datetime.datetime) -> datetime.datetime:
    """`instant` as naive machine-local wall time."""
    return instant.astimezone(_local_tz()).replace(tzinfo=None)


def _from_local(naive: datetime.datetime) -> datetime.datetime:
    """Naive machine-local wall time back to an aware UTC instant."""
    tz = _local_tz()
    aware = naive.astimezone() if tz is None else naive.replace(tzinfo=tz)
    return aware.astimezone(datetime.timezone.utc)


def _window_hours(task: dict) -> Optional[list]:
    """The task's window as sorted hours, or None when it has no real window.

    A window naming all 24 hours has no opening and is no window at all."""
    hours = _effective_preferred_hours(task)
    if not hours:
        return None
    hs = sorted({int(h) % 24 for h in hours})
    return hs if 0 < len(hs) < 24 else None


def _window_occurrences(hours: list, around: datetime.datetime,
                        days: int = 2) -> list:
    """(open, close) UTC instants of every window occurrence within `days`
    local days of `around`, sorted. A run of hours that wraps midnight is one
    occurrence, opening on the evening's date."""
    hs = set(hours)
    base = _to_local(around).date()
    out = []
    for d in range(-days - 1, days + 1):
        day = base + datetime.timedelta(days=d)
        for h in sorted(hs):
            if (h - 1) % 24 in hs:
                continue
            length = 1
            while (h + length) % 24 in hs:
                length += 1
            start = datetime.datetime.combine(day, datetime.time(h))
            out.append((_from_local(start),
                        _from_local(start + datetime.timedelta(hours=length))))
    out.sort()
    return out


def _latest_window_open(hours: list,
                        at: datetime.datetime) -> Optional[tuple]:
    """The occurrence that most recently OPENED at or before `at`."""
    best = None
    for occ in _window_occurrences(hours, at):
        if occ[0] <= at:
            best = occ
    return best


def _first_in_window_at_or_after(hours: list,
                                 at: datetime.datetime) -> datetime.datetime:
    """`at` itself when it is inside the window, else the next opening."""
    for start, end in _window_occurrences(hours, at):
        if start <= at < end:
            return at
        if start > at:
            return start
    return at  # unreachable for a real window; a due check must never raise


def _window_anchored(task: dict) -> Optional[list]:
    """Window hours when this task's CADENCE follows its window, else None.

    Only for a period of at least a day: a window occurs once per local day, so
    a sub-daily task's cycles cannot be window occurrences, and it keeps the
    pure elapsed-time rule. A task with no window keeps it too — unchanged."""
    interval = _frequency_interval_seconds(task)
    if interval is None or interval < 86400.0:
        return None
    return _window_hours(task)


def _elapsed_due_at(task: dict,
                    last_run: datetime.datetime) -> Optional[datetime.datetime]:
    """The instant a run that completed at `last_run` stops holding the task.

    ONE definition for the elapsed gate in `_is_task_due`, the run-record guard
    (`_already_ran_this_period`) and the `next_run` a completion writes
    (`_next_run_after`), so the guard can never hold what the intact stamp
    would release (#1296) and the board names the slot dispatch will use.

    Windowless, or sub-daily: `last_run + interval - slack`, exactly as before.

    Window-anchored: a run belongs to the window occurrence that last OPENED at
    or before it — for an out-of-window run, the one it slipped from — and the
    next cycle is that opening plus the interval, less the slack. So one
    out-of-window completion can no longer carry the next due instant past the
    next window: #38 done at 14:31Z comes due for 05:00Z the next morning, not
    13:31Z (after its window had closed). Floored at `last_run + interval / 2`
    so a run made just before a window opens is not repeated inside it. Never
    later than the old rule: the opening is at or before `last_run`, and the
    slack is at most a quarter period.
    """
    interval = _frequency_interval_seconds(task)
    if interval is None:
        return None
    slack = datetime.timedelta(seconds=_due_slack_seconds(task))
    period = datetime.timedelta(seconds=interval)
    hours = _window_anchored(task)
    occ = _latest_window_open(hours, last_run) if hours else None
    if occ is None:
        return last_run + period - slack
    return max(occ[0] + period - slack, last_run + period / 2)


def _next_run_after(task: dict,
                    completed: datetime.datetime) -> Optional[datetime.datetime]:
    """The `next_run` a successful completion writes.

    Windowless tasks keep `completed + interval`. A window-anchored task gets
    the first in-window instant at or after its elapsed-due instant — after an
    out-of-window run, `completed + interval` named an hour the window forbids,
    so the board showed a slot the scheduler could never use."""
    interval = _frequency_interval_seconds(task)
    if interval is None:
        return None
    hours = _window_anchored(task)
    if hours is None:
        return completed + datetime.timedelta(seconds=interval)
    return _first_in_window_at_or_after(hours, _elapsed_due_at(task, completed))


def _window_dependency_fresh(task: dict, dep_task: dict,
                             dep_last_run: datetime.datetime,
                             now: datetime.datetime) -> Optional[bool]:
    """Is the upstream's last run the one this dependent's cycle consumes?

    None when the windows cannot answer — either task has no window, or the
    dependent's cadence is sub-daily — and the caller keeps `interval / 2`.

    The dependent's cycle is its window occurrence that last opened at or
    before `now`, closing at C. The upstream OWES a run in that cycle when its
    own next slot — `_next_run_after(upstream, its last_run)`, the instant the
    scheduler will next dispatch it — falls before C. Owed means not fresh:
    the dependent waits for this cycle's upstream, whether the upstream's
    window opens before its own (#38 → #42, the same hours) or inside it (#56
    at local 01:00 → #57, open from 23:00). Not owed means the output on hand
    is the newest this cycle will get, in window or not. After #38 slipped to
    14:31Z it is owed 05:00Z, runs there, and #42 follows it in the same
    window, instead of being held 14.5-20.5 h past a 12 h bound.
    """
    mine = _window_anchored(task)
    if mine is None or _window_hours(dep_task) is None:
        return None
    occ = _latest_window_open(mine, now)
    slot = _next_run_after(dep_task, dep_last_run)
    if occ is None or slot is None:
        return None
    return slot >= occ[1]


# ── A window occurrence lost under a global block (#2552) ────────────────────
# `preferred_hours` is an ENQUEUE gate: `_is_task_due` refuses a windowed task
# outside its window, and `workers/sources/scheduled_task.py` is what calls it on
# the 60 s scan. A hold on CLAIMS therefore costs a windowed task its whole
# occurrence in a way it costs a windowless task nothing: on 2026-10-10 the pool
# was operator-held from 17:57:57Z to 14:49:34Z the next day, and #30 —
# `preferred_hours: []` — ran 11.5 min after the release on the queue row it had
# already accumulated, while #42, #39 and #40 lost the night outright: no queue
# row, no run record, no `memory/learnings/2026-10-10.md`.
#
# The record below is what makes that loss a fact some later scan can act on. It
# is written by `workers/fleet_watchdog.py`, never here, because the only process
# that can still SEE the block is one that runs while claims are held — the
# dispatch path is exactly what the block is refusing, and `_is_task_due` cannot
# ask "was I blocked?" (`git grep operator_paused -- app/autonomy.py` was empty
# before this). And it is the grant's ONLY authorisation: a row can exist only if
# a tick observed `(_pool, operator_paused)` held with a `since` at or before the
# occurrence's close, so "a known global block covered it" is what the durable
# record carries, not something a later reader infers from the clock.

#: Watermark source/prefix for the lost-occurrence records. Same table and
#: pattern the operator pause itself uses (`workers/pool.py:PAUSE_WM_SOURCE`), so
#: the record of a loss lives beside the row that caused it.
WINDOW_LOSS_WM_SOURCE = "scheduled-task"
WINDOW_LOSS_WM_PREFIX = "window_lost:"


def window_loss_key(task_id, window_open: datetime.datetime) -> str:
    """The watermark key for one task's one lost occurrence.

    The key carries the occurrence's opening instant so a second loss (next
    night's window) is a different row rather than an overwrite: `watermarks` is
    `PRIMARY KEY (source, key)`, so anything not in the key is invisible, and the
    thing the item was filed about is that the store could not say how many
    occurrences were lost.
    """
    return (f"{WINDOW_LOSS_WM_PREFIX}{task_id}:"
            f"{_to_local(window_open).strftime('%Y-%m-%dT%H:%M')}")


def window_loss_from_key(key: str) -> Optional[int]:
    """The task id a loss key belongs to, or None if it is not one.

    The open instant lives in the key's tail and the payload; this only has to
    separate loss keys from every other watermark the dispatch source owns
    (`evidence gaps`, `nextrun_alerted_at`), which a prefix does exactly."""
    if not key.startswith(WINDOW_LOSS_WM_PREFIX):
        return None
    rest = key[len(WINDOW_LOSS_WM_PREFIX):]
    task_part = rest.split(":", 1)[0]
    try:
        return int(task_part)
    except (TypeError, ValueError):
        return None


#: Prefix for the "this occurrence has already been explained in the log" marker.
#: Deliberately NOT the loss prefix: `window_loss_from_key` parses a task id out of
#: every `window_lost:` key and `window_loss_rows` turns each one into a grant, so a
#: row shape the ledger reader could mistake for a loss would authorise an out-of-window
#: run that no block ever starved. Same SOURCE as the loss rows, different prefix — the
#: marker is about the same occurrence and must be findable beside it (#4304).
WINDOW_CAUGHT_UP_LOG_WM_PREFIX = "window_caught_up_logged:"


def window_catch_up_log_key(loss_key: str) -> str:
    """The watermark key for "the catch-up line for this loss has already been emitted".

    Derived by re-prefixing the loss key rather than re-formatting the row's payload.
    The two carry the opening instant in different shapes — the KEY truncates to local
    `%Y-%m-%dT%H:%M` (`window_loss_key`) while the PAYLOAD's `window_open` is
    ISO-with-offset — so a marker built from `row["window_open"]` would not line up with
    the row it explains, and the identity of "one occurrence" is exactly what the key
    already encodes: task id plus opening instant, the two facts the sentence reports.
    """
    rest = loss_key
    if rest.startswith(WINDOW_LOSS_WM_PREFIX):
        rest = rest[len(WINDOW_LOSS_WM_PREFIX):]
    return f"{WINDOW_CAUGHT_UP_LOG_WM_PREFIX}{rest}"


def _log_window_catch_up(task: dict, row: dict,
                         now: datetime.datetime) -> None:
    """Say once that a starved occurrence is being caught up (#4304).

    The sentence is #2552's, unchanged in every field; only its FREQUENCY is this
    item's. It sits inside the per-tick due-ness predicate, so during a hold it fired
    48,404 times over the 2026-11-18T02:30Z→2026-11-19T00:19Z hold — task #56's single
    09:00Z→11:00Z occurrence alone 3,077 times in one 10 MB rotation, six stamps per
    ~65 s tick, because a dependent's own due-check re-enters the predicate for its
    upstream with the caller's loss row still threaded through (`_upstream_starting_now`)
    and every one of those re-entries reached this line. Three rotations of one sentence
    buried every other signal in `server.err`.

    The guard is a dedup key, not new machinery: the occurrence is already durably
    identified by `row["_key"]`, the loss row's own watermark key, so one marker row per
    occurrence is the whole change. It is durable and NOT a process-memory set —
    `_no_frequency_warned` is the in-file precedent this rejects, because a 47 h hold
    outlives every restart and an in-process set reloads empty and resumes the flood
    where it stopped.

    The marker keys on the OCCURRENCE, not on the task being evaluated, because that is
    what the line reports and what the count is measured in: one starved window is one
    sentence, whoever is holding the row when it is spoken.

    A store that cannot answer is not a reason to lose the line — the authorisation came
    out of that same store, and silent recovery is the failure mode #1682 is about — so
    both watermark calls are guarded and the fallback is today's behaviour, one line per
    tick. It is guarded rather than propagated because the dispatch is already authorised
    at this point and a broken marker must never become a refused run.
    """
    loss_key = str(row.get("_key") or "")
    if loss_key:
        key = window_catch_up_log_key(loss_key)
        try:
            from workers.queue import WorkQueue, configured_db_path
            q = WorkQueue(configured_db_path())
            if q.wm_get(WINDOW_LOSS_WM_SOURCE, key) is not None:
                return
            q.wm_set(WINDOW_LOSS_WM_SOURCE, key, now.isoformat())
        except Exception as e:
            logger.debug("could not mark the catch-up for %r as logged: %s",
                         loss_key, e)
    logger.info(
        "Task #%s (%s): dispatching outside its window — occurrence %s -> %s "
        "closed unrun with the operator pool held since %s, and the catch-up "
        "for it has not run yet", task.get("id"), task.get("name"),
        row.get("window_open"), row.get("window_close"),
        row.get("pause_since"))


def window_catch_up_row(task: dict, *, now: Optional[datetime.datetime] = None,
                        rows: Optional[dict] = None):
    """The lost occurrence that entitles `task` to one out-of-window catch-up.

    Returns the decoded record, or None. None means the hours gate holds exactly
    as it did before #2552 — which is the overwhelmingly common answer, and the
    one that must stay cheap, so every test here is a `queue`-free path.

    Three conditions, and the third is the spend:

    1. the task has a real window (all 24 hours is no window, `_window_hours`);
    2. a loss record exists for it — a record only a witnessed block can write;
    3. its completion stamp is still OLDER than the occurrence that was lost.
       `run_task` writes `last_run` on success, so the catch-up spends itself
       against the same stamp every other gate reads; there is no second
       "already caught up" flag to fall out of sync, and a failed catch-up leaves
       the authorisation standing, which is right — the occurrence is still
       unrun, and `_in_failure_cooldown` is what bounds the retry.
    """
    hours = _window_hours(task)
    if not hours:
        return None
    task_id = task.get("id")
    if task_id is None:
        return None
    if rows is None:
        rows = window_loss_rows()
    # The key round-trips through a string (`window_loss_from_key` parses an int
    # out of it) while a task file's front matter may hold either, so both spellings
    # are tried — a task whose id is the string "42" must not be locked out of its
    # own catch-up by a type mismatch on a lookup that is meant to be a fact.
    row = rows.get(task_id)
    if not row:
        try:
            row = rows.get(int(task_id))     # type: ignore[arg-type]
        except (TypeError, ValueError):
            row = None
    if not row:
        return None
    if not row.get("pause_since"):
        # A record that names no block authorises nothing. Written defensively:
        # every writer sets it, and the whole claim of the grant is that a known
        # block covered the occurrence.
        return None
    close = _parse_iso(row.get("window_close"))
    if close is None:
        return None
    if now is None:
        now = _utcnow()
    # The loss has to belong to a cycle that is STILL owed. One declared period
    # after the occurrence closed, the task's own elapsed gate is what decides
    # whether a run is owed at all, and by then it will be due inside its next
    # window — a two-weeks-old record authorising an out-of-window run tonight
    # would be a bypass with an expired reason attached.
    interval = _frequency_interval_seconds(task) or 2 * 86400.0
    if now - close > datetime.timedelta(seconds=interval):
        return None
    if not _last_run_older_than(task, close):
        return None
    return row


def _last_run_older_than(task: dict, instant: datetime.datetime) -> bool:
    """True when the task's completion stamp predates `instant` (or is absent).

    Absent counts as older: a task that has never run has certainly not run in
    that occurrence."""
    last_run = _parse_iso(task.get("last_run"))
    return True if last_run is None else last_run < instant


def window_loss_rows(queue=None) -> dict:
    """Every lost-occurrence record on the board, keyed by task id.

    `queue` exists for a caller that already holds the handle — the watchdog reads
    and writes the same table in one tick — and for a test, which must never read
    the LIVE `workers.db` through `configured_db_path()` to answer a question about
    a fixture. Everything below the handle is the same code either way.

    Newest occurrence wins when a task has more than one (the key carries the
    opening instant precisely so both survive), because the grant is for the
    cycle it is about to run. An unreadable store is reported as "nothing lost",
    which is the old behaviour and never a false dispatch — the failure mode of
    reading it wrong is a missed catch-up, and the failure mode of guessing is an
    out-of-window run of a chain whose output belongs to tonight.
    """
    out: dict = {}
    try:
        q = queue
        if q is None:
            from workers.queue import WorkQueue, configured_db_path
            q = WorkQueue(configured_db_path())
        keys = q.wm_keys(WINDOW_LOSS_WM_SOURCE)
    except Exception as e:
        # Warning, not debug, and the return stays. A store that cannot be read
        # means every catch-up silently evaporates — the dispatch-side failure mode
        # is a missed recovery, which is survivable, but it must be visible when it
        # happens (#1682: an instrument that cannot report its own failure reports
        # success).
        logger.warning("could not list the window-loss ledger: %s", e)
        return out
    for key in keys:
        task_id = window_loss_from_key(key)
        if task_id is None:
            continue
        try:
            row = json.loads(q.wm_get(WINDOW_LOSS_WM_SOURCE, key) or "")
        except Exception as e:
            # A row that will not parse is a loss on the board that reads as
            # "nothing lost", and naming the cycles a block cost is the only reason
            # this ledger exists. Skipped, so one bad row cannot poison the scan.
            logger.warning("window-loss row %r will not parse and was skipped: %s",
                           key, e)
            continue
        if not isinstance(row, dict):
            logger.warning("window-loss row %r is not an object: %r", key, row)
            continue
        row = {**row, "_key": key}
        prev = out.get(task_id)
        if prev is None or str(row.get("window_open") or "") > str(
                prev.get("window_open") or ""):
            out[task_id] = row
    return out


#: What `window_catch_up` holds for a caller that has NOT pre-read the ledger:
#: `_is_task_due` and `hold_reason` then read it themselves, so both answer the
#: question the same way when called bare (#870's one definition of due-ness).
#: `get_due_tasks` injects the one scan-level read it already paid for, and a
#: test injects None to assert the answer with no block on record.
_CATCH_UP_UNSET = object()


def _resolve_catch_up(task: dict, now: datetime.datetime, injected):
    """The authorised loss row for `task`: the caller's, else the ledger's.

    One resolver for both gates, because the two answers disagreeing is the
    failure this file has been naming since #870 — a board that says `held` while
    the scheduler dispatches, or the reverse."""
    if injected is not _CATCH_UP_UNSET:
        return injected or None
    return window_catch_up_row(task, now=now)


#: What `vault_lands` holds for a caller that has NOT pre-read the marker dir:
#: `_is_task_due` and `hold_reason` then read it themselves, so both answer the
#: question the same way when called bare (#870's one definition of due-ness).
#: `get_due_tasks` injects the one scan-level read it already paid for, and a
#: test isolates the dir by rebinding `scripts.automod.state.VAULT_LAND_DIR`
#: rather than injecting. The same shape as `_CATCH_UP_UNSET` above, for the
#: same reason (#2552's precedent for a tick-level fact that is in no task file).
_VAULT_LANDS_UNSET = object()

#: A marker naming the whole `autonomy/` dir could claim the config file, which
#: is not a task and must not gate anything. `_iter_task_files` skips
#: `_config.md` by literal name; this set is that skip, spelled for the holder.
_VAULT_LAND_TASK_EXCLUDE = frozenset({"_config.md"})


def live_vault_land_markers() -> list[dict]:
    """The live vault-land markers, as ONE read for a scan.

    Reached through `scripts.automod.state.live_vault_land_markers` and nothing
    else — the same liveness rule the land's own retry refusal
    (`vault_land_in_progress`) and the commit sweep's holdings door
    (`scripts/util/vault_land_holdings.py`, #5202) apply. A private re-spelling
    here could drift from it, and a marker that reads live to the dispatch hold
    but dead to the sweep (or the reverse) is exactly the #5202 disagreement in
    a new dress. The dir is resolved INSIDE that module — `_vault_land_dir()`
    reads `VAULT_LAND_DIR` at call time — so a test isolates the whole surface
    by rebinding `S.VAULT_LAND_DIR`, and there is deliberately NO literal
    marker path on this side of the seam.

    Anything the read raises returns []: this door HOLDS dispatch, so a missing
    state dir or a stripped deployment must read as the old behaviour (dispatch
    proceeds), never as a parked fleet. That is #2245's rule as
    `vault_land_holdings` applies it to the commit sweep — a door that fails
    closed there strands every nightly writer; failing closed here would strand
    every task.
    """
    try:
        from scripts.automod import state as S
        return S.live_vault_land_markers()
    except Exception:                                        # noqa: BLE001
        return []


def _task_vault_relpath(task: dict) -> str:
    """`task`'s file in the one spelling a land marker records: vault-relative.

    Two shapes, one reading. Production holds the real path under the vault
    (`AUTONOMY_DIR = vault_root() / "autonomy"`) and `relative_to` lands it in
    exactly the spelling `land()` passed to the marker; a sandboxed scan — every
    scheduler test monkeypatches `AUTONOMY_DIR` to a tmp dir — misses the vault,
    and the marker's spelling is rebuilt as `<AUTONOMY_DIR.name>/<file>`, which
    is what the real constant IS by construction, not an accident of the tmp
    path. A failure to resolve is "" — no match, dispatch proceeds: this door
    holds dispatch, so a miss reads as today's behaviour, never as a park.
    A `..` inside a marker entry is NOT normalised away; no real `land()` passes
    one, and a path that escapes the vault matches nothing here either way."""
    raw = str(task.get("_path") or "")
    if not raw:
        return ""
    p = Path(raw)
    try:
        return str(p.resolve().relative_to(Path(vault_root()).resolve()))
    except (ValueError, OSError):
        return f"{AUTONOMY_DIR.name}/{p.name}"


def _vault_land_holder(task: dict, markers: list[dict]) -> str:
    """Owner label of the live land whose marker names this task file, else ''.

    Matching is `scripts.util.vault_land_holdings.held_paths` — exact, or the
    task sitting UNDER a named entry, with the slash boundary that keeps
    `autonomy-2/x` from being claimed by an `autonomy` entry — and so is the
    owner wording (`owner_label`: `item 5263 (pid …, started …)`, or
    `session …` for an item-less prose land). Importing both rather than
    re-spelling them is what keeps the commit sweep and the due-scan unable to
    disagree about which paths one marker owns (#5202's rule; #870's, in this
    file). `markers` is the CALLER's list — this function reads nothing, so a
    scan pays one liveness sweep (`live_vault_land_markers`) for its whole
    task set, not one per file."""
    rel = _task_vault_relpath(task)
    if not rel or Path(rel).name in _VAULT_LAND_TASK_EXCLUDE:
        return ""
    try:
        from scripts.util import vault_land_holdings as H
        hits = H.held_paths([rel], Path(vault_root()), markers=markers)
    except Exception:                                        # noqa: BLE001
        # Same fail-open as `live_vault_land_markers`: no answer is the old
        # behaviour, and the old behaviour is to dispatch.
        return ""
    return hits[0][1] if hits else ""


# ── A period re-opened by an improved upstream (#4088) ──────────────────────
# A chain link that REFUSES its input still records a success and still stamps
# `last_run`, so both of this module's independent refusals — the elapsed gate on
# the stamp and `_already_ran_this_period` on the run record — then hold it for the
# rest of its period. That is correct for a link that consumed the cycle and wrong
# for one that consumed nothing, and nothing in the scheduler can tell the two
# apart from the record: on 2026-11-11 #42 died at 06:23Z, #39 refused the
# incomplete handoff at 06:44:29Z (`run_39_20261111_064429.md`, `status: success`,
# `stop_reason: stop`, over a note headed "Verdict: handoff REFUSED"), #42's retry
# completed the SAME handoff at 12:49:46Z — 10 min 14 s before #39's 13:00Z window
# closed — and #39 never ran again. The 40,189-byte recovered artifact was read by nobody: the
# next cycle's #39 consumed the fresh 11-12 handoff and the orphan stayed on disk.
#
# `_cap_out_gap` does not cover it either: it is reached only from the
# `stop_reason == "max_turns"` branch, so a refusal that stopped normally never
# consulted #39's own `artifact_complete_marker`, never incremented
# `failure_count`, and armed no cooldown, retry or auto-disable. The recovery half
# of the chain had no owner, and the drop was silent — `grep -ac "inside this
# task's period"` across three rotated logs is 0, 0, 0, because the elapsed gate
# returns False with no message at all.

#: Re-drive traces already emitted, keyed on (dependent, upstream, upstream run
#: id) — which is exactly the identity of "one re-drive per upstream success", so
#: a dispatch that keeps answering `due` for the same improved artifact (the pool
#: held, a queue row pending) is one line and not 1,440 a day. One key per
#: (dependent, upstream) is kept: the newest upstream success replaces its own
#: predecessor's entry, so the ledger cannot grow with uptime.
_redrive_traced: dict = {}

#: `_is_task_due` asks the re-drive question at the first gate that refuses and
#: carries the answer to the second, because both refusals are keyed on the same
#: success. `None` is an answer; this is "not asked yet" — the same distinction
#: `_CATCH_UP_UNSET` exists for (#870).
_REDIVE_UNASKED = object()


def _consumer_redrive(task: dict, all_tasks: list[dict],
                      now: datetime.datetime) -> Optional[dict]:
    """May this task re-enter a period its own last success already closed?

    None when the period stays closed; a trace dict naming the upstream, the
    upstream's improved run id and the artifact when it may not. The state this
    exists for is #4088's: a producer that died, a consumer that refused the
    incomplete artifact and recorded success doing so, then a producer that
    recovered the SAME artifact inside the consumer's own window.

    Four conditions, in the order that costs least:

    * the task has a `depends_on` whose task file answers it and DECLARES an
      `output_artifact`. A producer that declares no artifact hands its consumer
      nothing to re-consume, so its recovery is not a reason to re-run one.
    * that upstream's completion stamp is newer than this task's own. A
      front-matter read and no disk, and every tick of every healthy chain fails
      it — in a healthy chain the producer finished BEFORE the consumer.
    * the upstream's newest SUCCESS run record is newer than this task's newest
      success. The run records are the authority here, not the stamps: a stamp a
      vault sweep reverted is the #1296 failure, and a verdict keyed on it would
      inherit that corruption. This is also the whole of the "one re-drive per
      upstream success" bound — the moment the re-driven run records its own
      success, this task's newest success is the newer one and the answer is None
      forever after, however many ticks read the unchanged upstream record.
    * the artifact is on disk (`_upstream_artifact_on_disk`, the same reader the
      fail-forward bypass uses) AND the upstream's success is inside the freshness
      rule the dependency gate already applies (`_upstream_output_fresh`: the two
      windows, else `interval / 2`). An upstream success older than that bound is
      next cycle's input, not this cycle's, and re-driving on it would dispatch a
      consumer onto an artifact the gate itself has called stale.

    Read-only, and called only where a gate is about to refuse a dispatch, so the
    two run-record walks and the one stat are paid by an anomaly, never by a
    healthy tick. The returned dict is the subject of the single log line
    `_trace_consumer_redrive` emits; it carries no authority of its own.
    """
    dep_id = task.get("depends_on")
    if not dep_id or str(dep_id).strip().lower() in ("null", "none", ""):
        return None
    dep_id = str(dep_id).strip()
    dep_task = None
    for t in all_tasks:
        if str(t.get("id", "")).strip() == dep_id:
            dep_task = t
            break
    if not dep_task or not str(dep_task.get("output_artifact") or "").strip():
        return None
    dep_stamp = _parse_iso(dep_task.get("last_run"))
    my_stamp = _parse_iso(task.get("last_run"))
    if not dep_stamp or not my_stamp or dep_stamp <= my_stamp:
        return None
    dep_success, dep_run_id = newest_successful_run(dep_id)
    if dep_success is None:
        return None
    my_success, _mine = newest_successful_run(task.get("id"))
    if my_success is not None and dep_success <= my_success:
        return None
    if not _upstream_output_fresh(task, dep_task, dep_success, now):
        return None
    artifact = _upstream_artifact_on_disk(dep_task, dep_success, now)
    if not artifact:
        return None
    return {"upstream_id": dep_id,
            "upstream_run_id": dep_run_id,
            "upstream_success": dep_success,
            "dependent_success": my_success,
            "artifact": artifact}


def _run_record_hold(task: dict, all_tasks: list[dict], *,
                     now: datetime.datetime) -> bool:
    """Is the #1296 run-record hold standing, or has an improved upstream lifted it?

    `hold_reason` and `_is_task_due` answer this of one predicate (#870), so the
    board cannot print "already ran this period" for a dispatch the scheduler is
    about to make. The re-drive is asked only after the run record actually
    refuses, which is the only place it can matter.
    """
    if not _already_ran_this_period(task, now=now):
        return False
    return _consumer_redrive(task, all_tasks, now) is None


def _trace_consumer_redrive(task: dict, trace: dict) -> None:
    """The one durable line saying a closed period was re-opened (#4088).

    Before this the drop left nothing: the elapsed gate returns False silently and
    the #1296 INFO line fires only for a task everything else already called due,
    so a cycle lost to an orphaned artifact looked exactly like a night with
    nothing to do. The line names all three things a reader needs to reconstruct
    the incident — which link re-entered its period, WHICH upstream run improved,
    and the artifact it is now going to consume — because "the recovery was read by
    nobody" is only fixable by someone who can see the recovery happened.

    Deduplicated on the upstream run id for the reason every other ledger in this
    module exists: the scheduler re-answers this every 60 s tick, and a line that
    prints 1,440 times a day is read by nobody.
    """
    key = (str(task.get("id", "")), str(trace["upstream_id"]),
           str(trace["upstream_run_id"]))
    for stale in [k for k in _redrive_traced if k[:2] == key[:2] and k != key]:
        _redrive_traced.pop(stale)
    if _redrive_traced.get(key):
        return
    _redrive_traced[key] = True
    logger.info(
        "Task #%s (%s): RE-DRIVEN inside its own period — upstream #%s improved "
        "after this task's newest success (%s) with run %s completed %s, and its "
        "declared output_artifact %s is on disk inside the freshness rule. The "
        "in-period refusal is released once per upstream success (#4088).",
        task.get("id"), task.get("name"), trace["upstream_id"],
        trace["dependent_success"].isoformat() if trace["dependent_success"]
        else "never",
        trace["upstream_run_id"], trace["upstream_success"].isoformat(),
        trace["artifact"])


#: The hold #4135 adds: the dependency gate RELEASED this dependent — by
#: `stale_bypass_hours` and by nothing else — and the upstream whose input it
#: would forward past is being dispatched by this very pass. Deliberately not
#: `waiting on #N`: that string is the gate refusing, and it means the chain is
#: one cycle behind. This means the chain is about to overtake itself, and it
#: expires in one pass. One constant because `hold_reason` and `_upstream_starting_now`
#: answer two questions about one fact, and every pair of those two has disagreed
#: by construction since #870.
SAME_PASS_UPSTREAM_HOLD = ("waiting on #{uid} (this dispatch pass is starting #{uid}, "
                           "which will write its output; this dependent dispatches "
                           "next pass)")


#: #4299's hold: the pass declined this dependent because the upstream it was about
#: to forward past is ITSELF held this pass — not by its own schedule, which is what
#: `SAME_PASS_UPSTREAM_HOLD` says, but by a run higher in the same chain. That
#: sentence cannot carry the case honestly: it claims "this dispatch pass is starting
#: #N", and at 2026-11-19T00:24:17Z #42 was not starting, it was sitting on
#: `waiting on #38 (stale_bypass 36 h passed; #38 is in_progress)`. The held upstream
#: is named first because that is the id the acceptance clause and the board need, and
#: the run above it second because that is what the wait is for (#1739's ruling: a
#: hold pointing at nothing is worth nothing).
CHAIN_HELD_UPSTREAM_HOLD = ("waiting on #{uid} (#{uid} is itself held this pass by "
                            "its upstream #{bid}; this dependent dispatches once the "
                            "chain catches up)")


def _same_pass_hold(task: dict) -> str:
    """`SAME_PASS_UPSTREAM_HOLD` with the upstream's id filled into both blanks.

    `.replace`, not `str.format`, because the id appears twice in the template.
    Naming the upstream is not decoration: #1739's ruling is that a stall
    description pointing at nothing is worth nothing, and a dependent held by an
    upstream the board cannot see reads as a task that forgot to run.
    """
    return SAME_PASS_UPSTREAM_HOLD.replace("{uid}",
                                           str(task.get("depends_on")).strip())


def _chain_held_hold(task: dict, blocker: dict) -> str:
    """`CHAIN_HELD_UPSTREAM_HOLD` with the held upstream and the run above it filled in.

    Same `.replace` reason as `_same_pass_hold`: `{uid}` appears twice. `blocker` is
    the link `_chain_block_above` actually inspected, so the second id names a link the
    predicate walked rather than a re-lookup that could answer differently for an
    upstream the resolution set cannot resolve (#1739 clause 3).
    """
    return (CHAIN_HELD_UPSTREAM_HOLD
            .replace("{uid}", str(task.get("depends_on")).strip())
            .replace("{bid}", str(blocker.get("id"))))


def _upstream_task(task: dict, all_tasks: list[dict]) -> Optional[dict]:
    """The task `task`'s `depends_on` names in `all_tasks`, or None.

    The lookup `_dependency_refusal` does inline, factored out for the one caller
    that has to ask about an upstream WITHOUT re-asking the gate — the pass-level
    hold below. None means either no `depends_on` at all or an id no task file
    answers, and this caller reads both as "nothing to hold for": the fail-closed
    verdict for a missing upstream file belongs to `_dependency_refusal`, which is
    where #558 put it, and duplicating it here would be a second owner of it.
    """
    dep_id = task.get("depends_on")
    if not dep_id or str(dep_id).strip().lower() in ("null", "none", ""):
        return None
    dep_id = str(dep_id).strip()
    for t in all_tasks:
        if str(t.get("id", "")).strip() == dep_id:
            return t
    return None


def _chain_block_above(task: dict, all_tasks: list[dict], *,
                       now: datetime.datetime,
                       _seen: frozenset = frozenset(),
                       pass_catch_up=_CATCH_UP_UNSET,
                       pass_vault_lands=_VAULT_LANDS_UNSET) -> Optional[dict]:
    """The link directly above `task` that is in the way THIS pass, or None. (#4299)

    WHY A PREDICATE AND NOT `not _is_task_due(upstream)`. That one-liner is the
    tempting shape and it is #1551/#814's fail-forever in a new dress: it would also
    hold a dependent whose upstream sits outside its `preferred_hours` window, is
    serving a retry cooldown, already recorded a success this period, or is `paused`
    — states in which nothing above anyone is running and the chain has every reason
    to forward. So the question is narrowed to the one block that IS the chain being
    mid-flight: `task` is due on its own gates, and the link directly above it is
    either running (`status: in_progress`, the same fact
    `_dependency_bypassed`'s non-forwarding guard rests on), or is being started by
    this very pass (due by the same predicate dispatch is about to apply to it), or is
    itself chain-held — which is the third arm, and the recursion it costs nothing to
    pay for: the live nightly chain is four links deep (`38 → 42 → 39 → 40`), and
    `test_the_pass_hold_leaves_alone_everything_it_did_not_release` already refuses to
    assume `depends_on` chains are two links long.

    WHY `task`'s OWN GATES ARE ASKED WITH `_chain_probe`. `task` reaches here only
    because the pass declined something, and the pass declines for exactly two
    reasons: the dependency gate refused it, or the chain above it is in the way.
    Those are different facts, and only the second one should hold anyone downstream
    — the first is #1538's `waiting on #N`, which releases on its own clock and which
    downstream already reads through its own gate. `_chain_probe=True` therefore skips
    the dependency gate and the pass-level veto, and every other veto (the run-record
    backstop, `paused`/`draft`, `in_progress`, the cooldown, the window, no-frequency,
    the catch-up ledger, the retry cooldown, the preferred hours, the vault-land hold
    #5265) keeps its veto: an
    upstream that would not run this pass whatever the chain did is not a chain in
    flight, and holding a dependent for it would be a hold with no run to wait for.

    WHY THE HOLD IS FINITE (#1551's question, asked of the new arm). None of the three
    arms can persist on its own. `in_progress` cannot: `recover_stuck_tasks` resets a
    file left `in_progress` past its `timeout_seconds`, and a task that lands at
    `failed` is neither `in_progress` nor dispatch-due (`RUNNABLE_STATUSES` excludes
    it), so the recursion bottoms out. Being started this pass cannot: `last_run` is
    stamped at completion, the run record lands the same instant, and the next pass
    sees a completed upstream whose output is fresh — which is clause 5, and is the
    2026-11-19 shape releasing once #42 finished at 01:52:21.310Z. And the recursion
    cannot: a link already on the way stops the walk, both at the top of the body and at
    the link above it — the second guard is the one that matters, because
    `_upstream_starting_now` bails out of a cycle by answering False, which makes the cut
    link look dispatch-due to everything above it, and taking that answer as "this pass is
    starting it" would describe a run nobody is starting. A cycle therefore keeps the one
    sentence it already had, which is what
    `tests/test_autonomy_dependency_windows.py::test_a_dependency_cycle_cannot_recurse`
    pins.

    Returns the blocking LINK (not a bool) because the board sentence has to name it:
    #1739's ruling is that a stall description pointing at nothing is worth nothing,
    and here the actionable id is the run two hops up while the held one is only one
    hop up.
    """
    tid = str(task.get("id", "")).strip()
    if not tid or tid in _seen:
        return None
    if not _is_task_due(task, all_tasks, now=now, _seen=_seen | {tid},
                        window_catch_up=pass_catch_up, _chain_probe=True,
                        vault_lands=pass_vault_lands):
        return None
    gdep = _upstream_task(task, all_tasks)
    if gdep is None:
        return None
    gid = str(gdep.get("id", "")).strip()
    if gid and gid in _seen | {tid}:
        # A `depends_on` cycle: the link above is one this walk already consulted, so
        # the `_is_task_due` answer below would be the cycle cut's, not a dispatch. See
        # the docstring's recursion paragraph for why taking that answer as "this pass
        # is starting it" would describe a run nobody is starting.
        return None
    if str(gdep.get("status", "")).strip() == "in_progress":
        return gdep
    if _is_task_due(gdep, all_tasks, now=now, _seen=_seen | {tid},
                    window_catch_up=pass_catch_up,
                    vault_lands=pass_vault_lands):
        return gdep
    if _chain_block_above(gdep, all_tasks, now=now, _seen=_seen | {tid},
                          pass_catch_up=pass_catch_up,
                          pass_vault_lands=pass_vault_lands) is not None:
        return gdep
    return None


def _upstream_starting_now(task: dict, all_tasks: list[dict], *,
                           now: datetime.datetime,
                           _seen: frozenset = frozenset(),
                           pass_catch_up=_CATCH_UP_UNSET,
                           pass_vault_lands=_VAULT_LANDS_UNSET) -> bool:
    """Is the upstream this dependent would forward past being dispatched right now,
    or held this pass by a run higher in the same chain?

    #4135 asked the first half; #4299 adds the second, at this function's LAST line
    and nowhere else, because the incident it fixes is the first half working exactly
    as written. Both nightly reflection jobs came off a 46 h 43 m operator hold and
    were dispatched in ONE scheduler tick on 2026-11-15: #38 at
    03:58:40.328609Z and #42 at 03:58:40.510792Z — 182 ms apart, #42's entire
    683 s run inside #38's 852 s. #42 declares `depends_on: 38` and
    `stale_bypass_hours: 36`, and #38's last run was 93.8 h old, so the bound
    forwarded it past an upstream that was STARTING. #42's handoff then stated
    "This cycle's signal report is ABSENT" at 04:09:40Z, about a report #38
    finished writing 170 s later at 04:12:30Z — the fresh 27,170-byte report was
    read by nobody in that cycle. The same overlap had already occurred on
    2026-11-11, 471 ms apart.

    WHY THE GATE CANNOT SEE IT. `_dependency_bypassed` already refuses to forward
    past an upstream that is `in_progress`, and that guard is right; only its
    moment is missing. `status: in_progress` is written by `run_task`, which the
    pool reaches only after the due list is built — `get_due_tasks` filters one
    `dependency_resolution_set()` snapshot at one instant — so inside a pass the
    upstream's file still says `up_next`. Every in-flight guard in this module
    reads a state that does not exist yet at the moment the decision is made. What
    this function asks instead is the question the file CAN answer at that instant:
    is the upstream dispatch-due now, by the very predicate dispatch is about to
    apply to it. It is asked here, in the due pass, not inside the gate.

    THAT PLACEMENT IS THE #1538 RULING, NOT A WORKAROUND FOR IT. #1538 deleted the
    "is the upstream due this very tick?" question from `_dependency_refusal`
    because asked there it answered `return False` before the declared bound could
    speak, and a `stale_bypass_hours` no one can reach is not a bound. Nothing here
    puts it back: `_dependency_refusal` and `_is_dependency_met` are untouched, the
    bound still releases the dependent, and what this defers is the DISPATCH, for
    one pass. Two facts make one pass enough. The hold cannot outlive the pass it
    was made in — once the upstream's run starts, `in_progress` is held by the gate
    itself (`_dependency_bypassed`'s own guard), and once it completes, the
    freshness rule releases the dependent on real input; and the hold only ever
    applies to a dependent the BYPASS ALONE released, because
    `_dependency_bypassed` is asked first. A dependent released because its
    upstream's output is already fresh — the healthy chain, one cycle behind — is
    not touched, which is why this is not #1538's prediction wearing a different
    name: that prediction suppressed the bound, this one delays one 60 s tick.

    WHERE IT IS ASKED, AND WHY THERE. It is the LAST veto in `_is_task_due` — after
    the elapsed stamp, the gate, the window, the preferred hours, the infra hold, the
    retry cooldown and the run record — and the last answer `hold_reason` gives, at the
    same position, so it speaks only for a task every other gate called due and never
    overwrites a description another gate owns. That ordering is load-bearing for
    #1296/#3544: a dependent holding a `success` for this period must keep reading
    `already ran this period`, not this sentence, and a dependent the gate refused must
    keep reading `waiting on #N` with #1538's detail.

    #4299: THE ARM THAT MADE IT TRANSITIVE. The final line no longer stops at
    "is the upstream due"; when it is not, it asks `_chain_block_above` whether the
    upstream is due-but-held because ITS upstream is running or starting. That is the
    whole of the widening, and its boundary is the item's scope line: the arm keys ONLY
    to an upstream whose own block is a link above it, never to plain
    `not _is_task_due(upstream)` — which would also hold a dependent whose upstream is
    outside its `preferred_hours` window, serving a retry cooldown, sitting on a
    recorded success for this period, or `paused`, and none of those has a run coming.
    Those four are clause 4's exclusions, pinned dispatching in
    `tests/test_autonomy_scheduler.py`, and they are the same list #1551 and #814 wrote
    about: a bound, or a hold, that nothing can ever clear is not a fail-forward. The
    arms it DOES fire from are all finite: `recover_stuck_tasks` (`app/autonomy.py`)
    resets a file left `in_progress` past its `timeout_seconds`, and max-retries lands a
    failing task at `failed`, which is not runnable and not due, so the recursion stops.

    Answers False, leaving today's behaviour, for everything it is not sure about:
    no `depends_on`, no upstream file (#558's verdict, not a hold), an upstream that
    is not `up_next`, a dependent that declares no bound or is not past it, and a
    `depends_on` cycle that revisits a task already on the way (`_seen`, which is
    threaded through the recursive `_is_task_due` exactly as `_dependency_refusal`
    threads its own). That recursion is handed the caller's `pass_catch_up` untouched —
    the sentinel when production asked, which makes the upstream resolve the loss ledger
    for itself, and the injected value when a test did, so the pass and the board hear
    one catch-up answer for one instant instead of two (#2552's `window_catch_up=`
    injection is the precedent for a tick-level fact that is not in any task file).

    And False for an upstream that has NEVER run, which is a scope line, not an
    oversight. #814 made that branch forward unconditionally: with no `last_run` there
    is nothing to measure a bound against, so any declared window releases; and
    `_is_task_due` answers due on sight for a task with no run record whatever its
    `next_run` claims — measured True at `next_run` six hours ahead, six hours behind,
    and absent. A never-ran upstream is therefore in EVERY pass's due list, so a hold
    keyed to it is not one pass but forever: the dependent of an upstream that has
    never succeeded would stop dispatching outright. That is #1538's `a stale bypass
    no one can reach` in the opposite dress, and #814's fail-forward deleted. What the
    clause here is about is a bound past the upstream's LAST RUN, and the incident is
    exactly that shape — #38's last run was 93.8 h old at 182 ms. Nothing has ever been
    produced to be in flight, and #1551's warning already says so once per episode.
    """
    tid = str(task.get("id", "")).strip()
    if not tid or tid in _seen:
        return False
    dep_task = _upstream_task(task, all_tasks)
    if dep_task is None:
        return False
    if str(dep_task.get("status", "")).strip() != "up_next":
        return False
    dep_last_run = _parse_iso(dep_task.get("last_run"))
    if dep_last_run is None:
        return False
    # Asked in `_is_dependency_met`'s own order, because both can read True at one
    # instant and only one of them is this rule's business. A FRESH upstream releases
    # the dependent on real input — the healthy chain, one cycle behind, whose next
    # pass is supposed to run — and `_dependency_bypassed` measures only the upstream's
    # age against the declared bound, so a chain whose upstream ran 37 h ago and whose
    # window still counts that run as this cycle's answers True to the bypass question
    # while the gate released on freshness. Measured on #38/#42's own windowed fixture
    # (`test_the_bound_releases_the_dependent_inside_the_shared_window`): 37.0 h old,
    # inside the shared 05:00Z window, released fresh, and holding it there would be
    # exactly the "chain that can never catch up" #1538 was filed about.
    if _window_dependency_fresh(task, dep_task, dep_last_run, now):
        return False
    if not _dependency_bypassed(task, dep_task, dep_last_run, now):
        return False
    if _is_task_due(dep_task, all_tasks, now=now, _seen=_seen | {tid},
                    window_catch_up=pass_catch_up,
                    vault_lands=pass_vault_lands):
        return True
    # #4299: the upstream is not starting, but it is DUE-BUT-HELD because a link
    # higher in this same chain is in flight or starting. Serialising only the direct
    # edge is what let 2026-11-19 overtake itself: #38 ran 00:19:05.641Z→00:28:32.956Z
    # and #42 correctly held on it, yet #39 — released by its own 36 h bound past #42
    # — dispatched at 00:24:17.781Z and wrote this cycle's knowledge 66 minutes before
    # the handoff #42 finally produced at 01:52:21.310Z. Execution order that night was
    # 38, 39, 42, 40 against declared 38 → 42 → 39 → 40; on 11-16 and 11-17 the same
    # chain ran 38 06:00 / 42 06:06 / 39 09:00, so the direct-edge rule was working and
    # the leak is one hop up it. `git log -S'_upstream_starting_now'` answered exactly
    # one commit (06ce51cf) before this one.
    return _chain_block_above(dep_task, all_tasks, now=now, _seen=_seen | {tid},
                              pass_catch_up=pass_catch_up,
                              pass_vault_lands=pass_vault_lands) is not None


def _is_task_due(task: dict, all_tasks: list[dict], *,
                 now: Optional[datetime.datetime] = None,
                 window_catch_up=_CATCH_UP_UNSET,
                 vault_lands=_VAULT_LANDS_UNSET,
                 _seen: frozenset = frozenset(),
                 _chain_probe: bool = False) -> bool:
    # `all_tasks` is the dependency resolution set, not the dispatch candidates
    # — pass `dependency_resolution_set()`. `now` is one instant for this whole
    # evaluation, so `hold_reason` can be asked the same question at the same
    # instant and get the same answer (#870).
    #
    # `_chain_probe` is True for ONE caller, `_chain_block_above` (#4299), and skips
    # exactly the two chain-level vetoes at the end of this body — the dependency gate
    # and the pass-level hold. What it asks is "would this link dispatch were nothing
    # above it in the way?", and a link refused by its upstream is refused by the chain:
    # answering that question with the gate in place would report every held link as
    # not-due and let the new arm decide a verdict `_dependency_refusal` already owns
    # (#1538: `waiting on #N` releases on its own clock and must stay the gate's
    # sentence). Every other veto keeps its answer, including the window, the preferred
    # hours, the run-record backstop, the cooldown and the status gate — those are the
    # blocks that are NOT the chain, and clause 4 pins a dependent forwarding past each
    # of them. A probe never logs: the two warn-once ledgers below are once per process
    # for the board's benefit, and a probe runs several times per tick.
    if now is None:
        now = _utcnow()
    # A task is runnable if it has a skill_name (slug) or a full skill_path.
    # If both are empty, skip it.
    skill_name = str(task.get("skill_name", "") or "").strip()
    skill_path = str(task.get("skill_path", "") or "").strip()
    if not skill_name and not skill_path:
        # Loud skip: an empty skill_name otherwise dead-letters the task
        # forever with no signal (bit task 79 in June 2026).
        task_id = str(task.get("id", "?"))
        if not _chain_probe and task_id not in _no_skill_warned:
            _no_skill_warned.add(task_id)
            logger.warning(
                "Task #%s (%s) has no skill_name/skill_path — it will NEVER "
                "run until one is set", task_id, task.get("name"))
        return False
    # Only up_next dispatches. in_progress previously stayed "due", so the same
    # task could be enqueued while a copy of it was still running; `failed` is in
    # the runnable set purely so dependency lookups can see it.
    if str(task.get("status", "")).strip() != "up_next":
        return False
    # #5265: a vault land in flight owns THIS file — hold the dispatch until its
    # review has graded the bytes the scan is reading. The due-scan parses the
    # vault WORKING TREE, so a `status:` edit dispatches on the next 60 s tick
    # the instant it is written: on 2026-12-16 an autocode land wrote `up_next`
    # into autonomy/116-constraint-conflict-visibility-arms.md at 02:20:47Z and
    # the queue claimed row 34987 at 02:20:48.857582Z — 1.9 s into a land window
    # still open when the review landed `kind: unsound, blocking: true` at
    # 02:30:23Z, by which time the 50-minute run had long since taken the shared
    # engine. `hold_reason` asks the SAME helper at the SAME position (#870: one
    # definition of due-ness, and the board's `blocked` field says why the tick
    # was held). Liveness, not marker existence, bounds the hold —
    # `clear_vault_land_marker` runs only in the land's own `finally`, so dead
    # markers are the common case (5 of 5 at #5202's triage) and an
    # existence-keyed hold would park a task forever. This is NOT a
    # committed-state read: a working-tree edit no land owns still dispatches,
    # and the residual the item states out loud — a `vault_write` that has not
    # opened its marker yet, or a refused round's dirty `up_next` — is visible
    # to no liveness-keyed hold and gets its own ruling. Kept live for a
    # `_chain_probe` too, unlike the two chain vetoes this call skips: an
    # upstream whose file the review has not graded is not "starting this pass"
    # either, and describing it as one would be #1739's hold over nothing.
    lands = (vault_lands if vault_lands is not _VAULT_LANDS_UNSET
             else live_vault_land_markers())
    if _vault_land_holder(task, lands):
        return False
    interval = _frequency_interval_seconds(task)
    if interval is None:
        task_id = str(task.get("id", "?"))
        if not _chain_probe and task_id not in _no_frequency_warned:
            _no_frequency_warned.add(task_id)
            logger.warning(
                "Task #%s (%s) has frequency %r and no runs_per_day — not in "
                "%s, so it will NEVER run until one is set",
                task_id, task.get("name"), task.get("frequency"),
                sorted(FREQUENCY_INTERVALS))
        return False
    last_run = _parse_iso(task.get("last_run"))
    # `_REDIVE_UNASKED` until a gate actually refuses. Both refusals below are
    # keyed on the same last success, so the #4088 question is asked once and
    # applies to both: releasing one and not the other is a release that still
    # refuses the dispatch, which is what this item's jointly-worded clauses are
    # about (the elapsed gate alone was the 2026-11-11 blocker, silent).
    redrive = _REDIVE_UNASKED
    if last_run:
        # last_run is a COMPLETION time, so due-time drifts later by the run's
        # own duration every cycle. For a task pinned to a one-hour window that
        # drift eventually steps past the window and skips a day, so allow a
        # little slack when a window is in force — and a daily-or-slower
        # windowed task counts its period from the window opening its run
        # belonged to, so one out-of-window run cannot cost it the next window
        # (#1437 Defect B, `_elapsed_due_at`).
        if now < _elapsed_due_at(task, last_run):
            # The one thing that re-opens a period this task's own run already
            # satisfied is its upstream producing something NEW after that run
            # (#4088). Nothing else gets a vote, and the refusal stays exactly as
            # silent as it has always been for every task the predicate answers
            # None — which is every tick of every healthy chain, where the
            # producer finished before the consumer.
            redrive = _consumer_redrive(task, all_tasks, now)
            if redrive is None:
                return False
    # The infra ceiling (#1085), ABOVE the retry cooldown on purpose: a task
    # that just crossed it is inside both, and the cooldown would win the
    # explanation while being the weaker claim — 600 s against a whole period.
    # `hold_reason` answers this same predicate at the same instant, in this
    # same position, which is the #870 rule: one definition of due-ness.
    if _in_infra_rest(task, now):
        return False
    # A failed run keeps last_run untouched, so without this gate the task is
    # due again on the next tick — the retry storm.
    if _in_failure_cooldown(task, now):
        return False
    if not _chain_probe and not _is_dependency_met(task, all_tasks, now=now):
        return False
    if not _is_preferred_hour(task):
        # The window is the ONLY thing that can refuse a task here and have that
        # refusal be wrong (#2552): a hold on claims — the operator pause — keeps
        # this gate refusing after the occurrence it starved has closed, so the
        # cycle is lost rather than late. What answers it is not an opinion about
        # the clock but a durable record that a known block covered that exact
        # occurrence (`window_catch_up_row`); with no such record this line is
        # the behaviour every windowed task has had since #60.
        row = _resolve_catch_up(task, now, window_catch_up)
        if not row:
            return False
        # One sentence per starved occurrence, not one per tick (#4304). The marker
        # that makes that true is a durable watermark, so a restart inside a
        # multi-day hold does not resume the flood; the dispatch decision either side
        # of this call is untouched by it.
        _log_window_catch_up(task, row, now)
    # ── The work already ran this period ─────────────────────────────────
    # Last, on purpose: every gate above reads only the task file, so this is
    # the one place that asks a second, independent account — the run record on
    # disk — and it is only paid for by tasks that everything else already
    # called due. It exists because the file every gate above reads is in the
    # vault, and vault writers exist: task #82's completion stamp was reverted
    # by an arch-review sweep 48 s after it landed on 2026-09-20, `last_run`
    # went back a day, elapsed read a whole 24 h again on the next tick, and the
    # task dispatched a second time 27 s after it finished. `hold_reason` asks
    # the same helper, so the board cannot show runnable what the scheduler
    # refuses to run (#1296, and the #870/#558 pair this file keeps citing).
    ran_id = _already_ran_this_period(task, now=now)
    if ran_id:
        if redrive is _REDIVE_UNASKED:
            # The elapsed gate passed, so this arm is the refusal and it is keyed
            # on the same success the elapsed gate would have been asked about.
            redrive = _consumer_redrive(task, all_tasks, now)
        if redrive is None:
            logger.info(
                "Task #%s (%s): not due — run record %s reports `status: success` "
                "inside this task's period, whatever `last_run` (%r) says",
                task.get("id"), task.get("name"), ran_id, task.get("last_run"))
            return False
    if redrive is not _REDIVE_UNASKED and redrive is not None:
        _trace_consumer_redrive(task, redrive)
    # #4135, LAST on purpose — after the elapsed stamp, the dependency gate, the
    # window, the preferred hours, the infra hold, the retry cooldown and the run
    # record, so it is consulted only for a task every other gate already called due,
    # it never overwrites a description another gate earned (the #1296 rule that a
    # dependent with a success for this period is not left describing someone else's
    # stall), and it is asked at the SAME position in `hold_reason` (#870: one
    # definition of due-ness). This is not a dependency refusal — the gate RELEASED
    # this dependent. It is the pass declining to start it in the tick in which it
    # also starts the upstream whose input the bypass would have it consume nothing
    # of. `_seen` is threaded so a `depends_on` cycle terminates.
    if not _chain_probe and _upstream_starting_now(task, all_tasks, now=now,
                                                   _seen=_seen,
                                                   pass_catch_up=window_catch_up,
                                                   pass_vault_lands=vault_lands):
        return False
    return True


def _hour_windows(hours) -> str:
    """[23,0,1,2,3,4] -> "00-04,23". Contiguous runs collapse; gaps survive."""
    try:
        hs = sorted({int(h) % 24 for h in hours})
    except (TypeError, ValueError):
        return ""
    out: list[str] = []
    start = prev = None
    for h in hs:
        if start is None or h != prev + 1:
            if start is not None:
                out.append(f"{start:02d}" if start == prev else f"{start:02d}-{prev:02d}")
            start = h
        prev = h
    if start is not None:
        out.append(f"{start:02d}" if start == prev else f"{start:02d}-{prev:02d}")
    return ",".join(out)


def parked_declaration(task: dict) -> str:
    """The task's OWN declaration that it is parked on purpose, '' if it says nothing.

    `parked: true`, or `parked: <the reason>`, in a task file's front matter. The
    key exists because `status` cannot carry this meaning: #1121 widened the
    next_run stall scan to every status precisely because an unattributed
    `up_next -> draft` flip is how #68 went dark for ~50 cycles while the alarm
    built for that shape reported zero stalls. Anything derived from a status
    would undo that widening one line from the test that pins it, so a park is a
    sentence the file writes about itself and nothing infers it (#1592).

    Empty means "not declared", and the two spellings that mean it are a missing
    key and `parked: false`. Anything else that is not a bare `true` or a
    non-empty string is NOT a declaration either, which fails the ambiguous case
    toward the alarm naming the task: for a stall alarm, noise is the recoverable
    direction and silence is not.
    """
    value = task.get("parked")
    if isinstance(value, str):
        return value.strip()
    if value is True:
        return "true"
    return ""


def hold_reason(task: dict, all_tasks: list[dict], *,
                now: Optional[datetime.datetime] = None,
                window_catch_up=_CATCH_UP_UNSET,
                vault_lands=_VAULT_LANDS_UNSET) -> Optional[str]:
    """Why this task will not dispatch right now, or None if nothing holds it.

    Mirrors `autonomy._is_task_due`'s gates in its order and calls the very
    same predicates, because a second private definition of "due" is exactly
    how the Mission Control panel came to report six tasks overdue on a night
    when this scheduler considered none of them late. Four were nightly jobs
    sitting outside their `preferred_hours` window and two were `paused` — all
    six behaving precisely as configured. A nightly task is "late" for the
    eighteen hours a day it is not allowed to run, so `overdue_count` was
    never zero and therefore said nothing.

    The distinction any display has to draw is between *held* (something is
    deliberately keeping this task from running) and *overdue* (nothing is,
    and it still has not run). Only the second is worth a colour.

    One exception to that order, and it exists only on this side of the seam
    (#1739): where the dependency gate refuses and its explanation is EMPTY, the
    run record is consulted before the `waiting on #N` string is returned, so a
    dependent that already ran this period is reported as having run. An
    undescribed `waiting on #N` over a completed cycle is a hold with nothing
    behind it, and it is the claim that manufactured #1737. `_is_task_due`'s
    order does not move — its own comment says why.
    """
    if (not str(task.get("skill_name") or "").strip()
            and not str(task.get("skill_path") or "").strip()):
        # `_is_task_due` warns once and skips forever. A task that can never
        # run is the one thing here that always deserves a human.
        return "no skill"
    status = str(task.get("status") or "").strip()
    if status != "up_next":
        return status or "no status"
    # #5265: the SAME predicate at the SAME position as `_is_task_due` (#870: one
    # definition of due-ness, or the board paints runnable what the scheduler is
    # refusing). The board's `blocked` field (app/routers/autonomy.py) and the
    # watchdog's `hold` column must say WHY the tick was skipped — a skipped
    # tick with no sentence is how the 2026-12-16 incident would repeat
    # invisibly, which is the #1739 rule (a stall description pointing at nothing
    # is worth nothing).
    lands = (vault_lands if vault_lands is not _VAULT_LANDS_UNSET
             else live_vault_land_markers())
    if (owner := _vault_land_holder(task, lands)):
        return f"vault land in flight for {owner}"
    if _frequency_interval_seconds(task) is None:
        return "no frequency"
    if now is None:
        now = _utcnow()
    if _in_infra_rest(task, now):
        return _infra_rest_reason(task)
    if _in_failure_cooldown(task, now):
        return "failure cooldown"
    # The explained projection of the SAME gate `_is_task_due` consults, so the
    # board can name which dependency refusal this is without owning a second
    # definition of due-ness (#870). A dependent whose upstream is 20 h into a 36 h
    # `stale_bypass_hours` and one whose bound has run out but whose bypass is
    # suppressed by an `in_progress` upstream both used to print
    # `waiting on #N`, and the 48 stall alerts that fired for #42 across
    # 2026-09-23..26 therefore could not tell a reader which of the two the chain
    # was in (#1538). An empty detail keeps the bare string exactly as it was.
    refusal = _dependency_refusal(task, all_tasks, now=now, _explain=True)
    if refusal is not None:
        # A completed cycle wins the DISPLAY when the refusal carries no reason
        # (#1739). `''` is not a claim about the chain, it is the absence of one:
        # `_dependency_refusal` returns it from its "this cycle's output is
        # already consumed" line — the dependent's own `last_run` newer than the
        # upstream's — and from `_bypass_decision` when the dependent declares no
        # `stale_bypass_hours` for `_bypass_hold_detail` to describe. The first is
        # the HEALTHY nightly chain: on 2026-09-28 at 09:32Z #42, #39 and #40 had
        # each finished that night (run records `run_42_20260928_050613`,
        # `run_39_20260928_080049`, `run_40_20260928_090013`) and the board, the
        # dashboard and the stall path all printed `waiting on #38` / `#42` / `#39`
        # for them — the identical string a link gated by a dead upstream prints,
        # and the sentence #1737 was filed from. `_run_record_hold` — that
        # #1296 account, less a #4088 re-drive — is the only predicate in this
        # function that reads the second, independent account, so for an
        # undescribed hold it is asked here rather than after.
        # A refusal that DOES describe its clock is untouched: a dependent that
        # ran while its upstream still owes the cycle, inside its declared bound,
        # is genuinely waiting, and naming the clock is the point (#1538).
        # `_is_task_due`'s order does NOT move with this — there the run-record
        # scan is last because it is the only gate that pays a disk read and
        # dispatch is not served by a better sentence (#1296).
        if not refusal and _run_record_hold(task, all_tasks, now=now):
            return RUN_SUCCESS_HOLD
        return (f"waiting on #{task.get('depends_on')}"
                + (f" ({refusal})" if refusal else ""))
    if not _is_preferred_hour(task):
        # The same resolver, the same position: with no loss record on file this
        # is the string the board and the stall alert have always printed, and
        # with one the task is not held at all — which is what clause 2 and
        # clause 1 of #2552 each demand of the two fixtures.
        if not _resolve_catch_up(task, now, window_catch_up):
            window = _hour_windows(_effective_preferred_hours(task) or [])
            return f"outside hours {window}" if window else "outside hours"
        # Authorised: fall THROUGH to the run-record gate below, exactly as
        # `_is_task_due` does. Returning None here would paint green a dispatch
        # the run-record gate is about to refuse, and that pairing is #1296.
    # Same predicate, same position in the order, so the board never paints green
    # a dispatch the scheduler is refusing — nor refuses one it is making. This is
    # the state a reverted stamp leaves behind: `last_run` a day stale, the window
    # open, and the run record saying the job already ran — which a person has to
    # be able to SEE, or it reads as a scheduler that silently skipped a night
    # (#1296). `_run_record_hold` is `_already_ran_this_period` minus the #4088
    # lift, so a board that still says `already ran this period` over an improved
    # upstream would be the #870 disagreement all over again, one tick before
    # dispatch consumed the artifact the board claimed was already consumed.
    if _run_record_hold(task, all_tasks, now=now):
        return RUN_SUCCESS_HOLD
    # #4135, and the LAST answer here for the same reason it is the last veto in
    # `_is_task_due`: every gate above owns a description this rule must not overwrite,
    # and the #1296/#3544 pair in this file pins the one that matters most — a
    # dependent with a `success` for this period is not left describing somebody
    # else's stall, so `already ran this period` keeps winning over this sentence.
    # Asked directly, as every other gate here is asked directly: this function mirrors
    # `_is_task_due` gate by gate rather than calling it, and skipping a gate is
    # exactly how a held task comes to look green (#870). The gate RELEASED this
    # dependent — nothing above returned — and the only thing holding it is that this
    # pass is starting the upstream whose input the bypass would have it consume
    # nothing of. #42's file said `last_run: 2026-11-12` at 03:58:40Z, three days
    # stale, which is exactly the state that reaches this line.
    if _upstream_starting_now(task, all_tasks, now=now,
                              pass_catch_up=window_catch_up,
                              pass_vault_lands=vault_lands):
        # Two sentences answer one True, and which is true is decided in the SAME order
        # `_upstream_starting_now` asks its arms: the direct one first. Asked in any
        # other order this function would print #4299's chain sentence about the
        # 2026-11-15 shape, where #42 WAS starting this pass and nothing was above it —
        # a hold describing a link that is not being held, which is the failure mode
        # #1739 was filed for. `held` is resolved with `_upstream_task`, the same
        # lookup the predicate used, so the id the sentence names is one the board can
        # click rather than one re-derived from `depends_on` (#1739 clause 3).
        held = _upstream_task(task, all_tasks)
        if (held is not None
                and not _is_task_due(held, all_tasks, now=now,
                                     window_catch_up=window_catch_up,
                                     vault_lands=vault_lands)):
            blocker = _chain_block_above(held, all_tasks, now=now,
                                         pass_catch_up=window_catch_up,
                                         pass_vault_lands=vault_lands)
            if blocker is not None:
                return _chain_held_hold(task, blocker)
        return _same_pass_hold(task)
    return None


def _priority_key(task: dict) -> tuple:
    prio_map = {"critical": 4, "high": 3, "medium": 2, "low": 1, "background": 0}
    prio = prio_map.get(str(task.get("priority", "medium")).lower(), 2)
    last_run = _parse_iso(task.get("last_run"))
    overdue = (datetime.datetime.now(datetime.timezone.utc) - last_run).total_seconds() if last_run else 999999
    return (-prio, -overdue)


def get_due_tasks(*, now: Optional[datetime.datetime] = None) -> list[dict]:
    """Dispatch candidates, gated against the one dependency resolution set.

    Two inputs were one variable until #870: `_all_runnable_tasks()` was both
    the list to dispatch and the list `depends_on` was resolved against, while
    the board resolved against every task file. Same gate, different inputs,
    opposite answers for one task in one second. Candidates keep the status and
    grants filters (#534 fails a bad `grants:` block closed); resolution takes
    the whole board, so a `paused` upstream stays FINDABLE — the intent the
    `failed` status was let into the old runnable set to serve (see
    `dependency_resolution_set`).
    """
    if now is None:
        now = _utcnow()
    resolution = dependency_resolution_set()
    # ONE ledger read for the whole scan, injected into every task's hours gate
    # (`window_loss_rows` opens the queue's database, and the bare call inside
    # `_is_task_due` would pay it once per task file instead of once per tick).
    # The value injected is already the per-task answer — the spend test and the
    # age bound in `window_catch_up_row` are applied there, not here — so a task
    # whose catch-up ran gets None and stays inside its window.
    rows = window_loss_rows()
    # ONE live-marker sweep for the whole scan, injected exactly as the loss
    # ledger above is (the #2552 read-once-and-inject pattern): each marker
    # costs a pid-alive plus start-time read, and the bare call inside
    # `_is_task_due` would pay that once per task file instead of once per
    # tick. An empty list is the fail-open answer — no land in flight — which
    # is today's behaviour, never a parked fleet (#2245's rule as
    # `vault_land_holdings` applies it to the commit sweep).
    lands = live_vault_land_markers()
    due = [t for t in _all_runnable_tasks(resolution)
           if _is_task_due(t, resolution, now=now,
                           window_catch_up=window_catch_up_row(
                               t, now=now, rows=rows),
                           vault_lands=lands)]
    due.sort(key=_priority_key)
    return due


# ── Task execution via Claude Agent SDK ───────────────────────────────────────

def _load_skill_content(skill_name: str) -> Optional[str]:
    """Resolve a skill reference — a slug, or a path to a SKILL.md — to its content.

    A value containing / or ending in .md is a path and nothing else: it is read as
    given, and a miss there is terminal (None) — that value is never re-read as a
    slug. Anything else is a slug, found by `agent_mcp.skills.find_active_skill`.
    """
    skill_name = str(skill_name or "").strip()
    if not skill_name or skill_name.lower() in ("null", "none"):
        return None

    # Shape decides, once: a value shaped like a path is handled as a path only
    if "/" in skill_name or skill_name.endswith(".md"):
        expanded = Path(skill_name.replace("~", str(Path.home())))
        if expanded.exists():
            try:
                return expanded.read_text(encoding="utf-8")
            except Exception:
                return None
        # A path miss is terminal: this returns None, it never retries as a slug
        return None

    # A slug (~/obsidian/skills/<slug>, or any configured root) goes through the walker's
    # by-name lookup (2026-11-09): archive and `status:` quarantine skipped, `../x` refused.
    from agent_mcp.skills import SKILLS_DIRS, find_active_skill
    active = find_active_skill(skill_name, roots=[*SKILLS_DIRS, vault_root() / "skills"])
    try:
        return active.skill_file.read_text(encoding="utf-8") if active else None
    except Exception:
        return None


#: #4622 — say in a capped task's prompt what its cap counts.
#:
#: `max_tool_calls` is graded by `scripts/autoresearch/judge.py:723-728` as
#: `len(tools_called) <= int(val)` over `_names_in(trace, "tool_calls")`
#: (`judge.py:687`) — literally every call the harness dispatched, so the Read that
#: tails a backgrounded command's `_pipeline/tasks/*.log` and every `sleep`/`pgrep`
#: /`ls` poll in front of it each spend one of the budget. That is the shape the
#: breaches take: `scripts.autonomy.regrade_runs --days 30 --show-runs` on
#: 2026-11-26 printed 7 `graded_fail` rows whose named failing check is the cap,
#: over 6 capped tasks (#100 x3, #90, #80, #96, #104), and #96's was traced to
#: background-then-poll. No prompt surface said the cap worked that way:
#: `git grep -n max_tool_calls -- app/ agent_mcp/ workers/` returns only two
#: bench-authoring template strings (`workers/sources/bench_mine.py:610,614`), and
#: only `autonomy/96-djev-name-prior-probe.md` carried the wording out of the 18
#: task files that declare a cap.
#:
#: This is the bounded alternative to re-wording the fleet-wide background-bash
#: paragraph at `app/prompt_builder.py:613-622`, which #4524's owed-check declined:
#: 10 of those 18 cap at 4 calls or fewer, the paragraph reaches every agent's
#: prompt on every turn, and backgrounding is legitimate 292 times fleet-wide. So
#: the paragraph is untouched here and the sentence goes only to a worker whose own
#: task declares the check — read through `parse_acceptance`, the same reader that
#: produces the grade, so the sentence fires exactly when a cap will be graded and
#: an uncapped task's prompt is byte-for-byte what it was.
TOOL_CALL_CAP_NOTICE = (
    "[SYSTEM: This task caps the tool calls you may dispatch, and the cap counts "
    "every call you dispatch — including a Read of a `_pipeline/tasks/*.log` to see "
    "how a backgrounded command went, and every `sleep`, `pgrep` or `ls` poll you "
    "run while waiting for one — so backgrounding a command does not put the calls "
    "behind it outside the cap: a command you fear is long-running must carry "
    "`timeout` (max 600000 ms) rather than `run_in_background` to stay inside it.]"
)


def _declares_tool_call_cap(task: dict) -> bool:
    """Whether this task's run will be graded on a `max_tool_calls` check.

    `parse_acceptance` is the canonical reader (`app/run_acceptance.py:83`): it
    resolves the `acceptance.objective_checks` block, the bare-list shape too, and
    drops a check type the judge does not know — so a declaration the grader would
    score `acceptance_invalid` does not get a sentence about a cap that will never
    be graded. The `try` is for a tree whose bench-runner import failed, which
    leaves `CHECK_TYPES` None and makes the parse raise: that run records
    `grader_error` elsewhere, and still gets a prompt here.
    """
    try:
        spec = parse_acceptance(task)
    except Exception:
        return False
    if not spec:
        return False
    return any(c.get("type") == "max_tool_calls" for c in spec["checks"])


def _build_task_prompt(task: dict, skill_content: str) -> str:
    silent_hint = (
        "[SYSTEM: If you have a meaningful status report or findings, "
        "send them — that is the whole point of this task. Only respond "
        'with exactly "[SILENT]" (nothing else) when there is genuinely '
        "nothing new to report. [SILENT] suppresses delivery to the user. "
        "Never combine [SILENT] with content — either report your "
        "findings normally, or say [SILENT] and nothing more.]\n\n"
    )
    skill_name = task.get("name", "autonomy-task")
    parts = [
        silent_hint,
        f'[SYSTEM: You are executing autonomy task #{task.get("id")}: "{skill_name}". '
        f"Follow the skill instructions below.]",
        _skill_dir_notice(task),
        skill_content,
    ]
    description = str(task.get("description", "")).strip()
    if description:
        parts.extend(["", f"Task description: {description}"])
    if _declares_tool_call_cap(task):
        parts.extend(["", TOOL_CALL_CAP_NOTICE])
    return "\n".join(parts)


# ── Verifier-bound evidence claims (#525) ──────────────────────────────────
# A task's final text used to be the whole of its run record: `summary` is that
# text front-sliced, and nothing re-checked any number in it against the disk.
# The corrections log is the cost — the 08-24 handoff that reported the entity
# graph "restored to 12,131 relationships" against a same-night health report
# reading `| Total relationships | 0 |`, the 09-03 counts of 96/21 against 121/64
# on disk, the 09-04 "307KB" signals-latest.md that was 13,503 bytes. The fix so
# far has been a skill instruction ("verify on disk before claiming"), which
# binds only a willing model.
#
# The pilot is these seven tasks and nothing else, which is why this is a literal
# set rather than a config key: widening it is a change someone reads, and retiring
# it deletes seven lines. Membership, and why each id is here:
#   #38 #42 #39 #40 - the reflection chain, the original four (#525).
#   #53 Documentation Digester - joined 2026-10-09, the widening #2482 asked for,
#     after one of its runs filed a high-priority item over an audit store that has
#     no row anywhere on this box.
#   #24 Data Pipeline - joined 2026-10-14 (#2675). A 6x-daily unattended writer whose
#     activity line is a per-run count (`files_processed=133 facts=4969 failed=1048`
#     on 2026-10-13), the kind of number that has never once been bound to disk.
#   #56 Nightly Trajectory Extraction - joined the same day. It dumps tool-call
#     trajectories into one dated JSONL per day under `_pipeline/trajectories/`, so it
#     states how many sessions it wrote every run and has asserted that unverified.
#   #81 QMD Index Maintenance is held out on purpose: what it would claim is the qmd
#     embedding index's own state, which none of the four check kinds can read.
EVIDENCE_PILOT_TASK_IDS = frozenset({24, 38, 39, 40, 42, 53, 56})


def _evidence_pilot(task_id) -> bool:
    try:
        return int(task_id) in EVIDENCE_PILOT_TASK_IDS
    except (TypeError, ValueError):
        return False


def _evidence_gap_list(task_id) -> list[str]:
    """The gap list this task's previous run left behind, if any.

    Read from the queue's watermarks, not from the task file: the gap list is
    ledger state, and `~/obsidian/autonomy/*.md` is a human-edited file that a
    worker has no business rewriting hourly.
    """
    try:
        from workers.evidence import gaps_key, parse_gap_list
        from workers.queue import WorkQueue, configured_db_path
        q = WorkQueue(configured_db_path())
        return parse_gap_list(q.wm_get("scheduled-task", gaps_key(task_id)))
    except Exception as e:
        # Unevaluable carry-forward is worth a log line, but never worth losing
        # the run over.
        logger.warning("could not read the evidence gap list for task #%s: %s",
                       task_id, e)
        return []


def _evidence_prompt(task_id, gaps: Optional[list[str]] = None) -> str:
    """The evidence section appended to a pilot task's prompt.

    Static instruction first, dynamic gap list last: the whole point of #520 is
    that this harness is prefix-cache-sensitive, so the part that never changes
    goes where it can stay cached and the part that changes goes at the tail.
    The system prompt is not touched at all.
    """
    if not _evidence_pilot(task_id):
        return ""
    from workers.evidence import CLAIMS_INSTRUCTION, gaps_prompt
    return CLAIMS_INSTRUCTION + gaps_prompt(
        _evidence_gap_list(task_id) if gaps is None else gaps)


def _evidence_claims(final_response: str) -> list[dict]:
    """Pull the claims block out of a finished run's own final text."""
    from workers.evidence import parse_claims_block
    return parse_claims_block(final_response)


# Budget anchors, because an autonomy run is bounded by TWO clocks.
#
# The wall clock is `asyncio.timeout(timeout_seconds)`. Nothing told the model
# it existed until #80: `validate_okf.py` takes 2.4s, the budget was 300s, and
# three consecutive runs on 2026-09-08 spent all of it investigating and
# reported nothing. A timeout the model cannot see is a deadline it cannot meet.
#
# The iteration clock is `RunOptions.max_turns` — `agent.max_turns` below, which
# is 60. The comment here used to read that an autonomy run "is bounded by
# neither of those — it dies on `asyncio.timeout(timeout_seconds)`", and for the
# population that is now common that was false: `app/harness/loop.py` breaks
# with `stop_reason="max_turns"` the iteration past the cap, and
# `app/harness/finalizer.py` records no verdict for that death at all.
# `workers.db` holds 20 scheduled-task runs that died exactly there between
# 2026-09-04 and 2026-09-18, six of them task #39 — whose 2400s wall clock puts
# the deadline anchor's first level at 1680s, while all six died inside 1114s.
# The warning they needed was the chat path's, and it lived as a closure inside
# `app/routers/messages.py` with nothing to import (#1061).
#
# Both builders are in `app.deadline_anchor`, shared with the chat path, so each
# warning is one string rather than two that drift.
from app.deadline_anchor import (
    build_deadline_anchor,
    build_iteration_anchor,
    compose_state_anchors,
)


def _task_inner_voice(task: dict) -> bool:
    """Whether the Inner Voice observer watches this task's run.

    Frontmatter beats config, and the fleet default is **off**. Recording is
    cheap and universal; observing is not — the observer runs on the PRIMARY
    at priority 1 and spends a goal-extraction call plus a critique per
    observed turn. At ~120 autonomy runs a day, defaulting it on would put
    that load behind every chat turn for runs nobody asked to have watched.

    An unset value on the task means "ask the fleet default", which is what
    makes `autonomy.inner_voice: true` in config.yaml a working master switch
    while a single task can still opt in on a fleet that is off.
    """
    raw = task.get("inner_voice")
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
        raw = None
    if isinstance(raw, bool):
        return raw
    try:
        # `app.config.CONFIG`, not a fresh `yaml.safe_load` of config.yaml —
        # the same rule `_common._worker_run_options` learned the hard way.
        # Reading the file directly skips `${VAR}` expansion, the
        # `LLOYD_CONFIG_OVERLAY` a canary boots with, and the
        # `data/tool_overrides.yaml` merge, so a canary run would resolve this
        # against production's answer rather than its own.
        from app.config import CONFIG
        return bool((CONFIG.get("autonomy") or {}).get("inner_voice", False))
    except Exception:
        return False


def _resolve_task_max_turns(task: dict, global_max_turns: int) -> int:
    """The iteration budget this one task gets, per task (#823).

    The task's own frontmatter wins — the same way `timeout_seconds` does — and
    `agent.max_turns` is the fallback for a task that declares nothing, which is
    every task on the fleet today, so nothing's budget moves when this lands.

    Why a per-task key rather than a bigger global: `agent.max_turns` is not an
    autonomy-only knob. `app/routers/messages.py:157` and `app/routers/voice.py:127`
    take the same key as the default iteration budget for an interactive and a
    voice turn, so raising 60 to spare one nightly job re-bounds every chat turn
    on the primary too. `run_task` is the only site that can hand one job a
    larger budget without costing the fleet anything.

    A declared value is FLOORED at the global, never honoured as-is when it is
    smaller. Two task files carried a number that cannot mean an iteration
    budget — `autonomy/48-entity-resolution-sweep.md` carried `max_turns: 6` and
    `84-fact-improvement.md` carried `max_turns: 4`, each added believing the key
    capped something else — until vault `10665afa` (#3018) removed both keys on
    2026-10-19. The floor outlives those two keys because it defends the shape of
    the mistake, not the two files: a too-small budget is precisely the failure
    this item exists to fix — `app/harness/loop.py` breaks at the cap,
    `app/harness/finalizer.py` records no verdict for that death, and the run
    reports nothing after minutes of GPU. Honouring a below-global number would
    hand a working task that exact death, so the mismatch is logged at WARNING
    naming the task and both numbers instead of being applied or swallowed.

    The other direction is unbounded on purpose: a declared 5,000 is still cut
    off by `asyncio.timeout(timeout_seconds)` around the run, so the wall clock —
    not the iteration cap — is what bounds the GPU minutes an operator pays for.
    """
    task_id = task.get("id", "?")
    raw = task.get("max_turns")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return global_max_turns
    try:
        declared = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning(
            "Task #%s: max_turns=%r is not a number; running at the global "
            "agent.max_turns=%d instead", task_id, raw, global_max_turns)
        return global_max_turns
    if declared <= 0:
        logger.warning(
            "Task #%s: max_turns=%d is not a positive iteration budget; running "
            "at the global agent.max_turns=%d instead",
            task_id, declared, global_max_turns)
        return global_max_turns
    if declared < global_max_turns:
        logger.warning(
            "Task #%s declares max_turns=%d, below the global agent.max_turns=%d; "
            "running it at %d — a turn budget under the fleet default is never "
            "applied as-is (#823)",
            task_id, declared, global_max_turns, global_max_turns)
        return global_max_turns
    return declared


def _build_deadline_anchor(timeout_s: int):
    """The task-flavoured wall-clock anchor. One definition, in
    `app.deadline_anchor` — a second caller (the autocode worker turn) needs
    the identical behaviour, and two copies of "how close is the deadline"
    drift in the direction nobody is watching."""
    return build_deadline_anchor(timeout_s, what="task")


def _build_task_anchor(timeout_s: int, max_turns: int):
    """The one `state_anchor` a scheduled task gets, carrying both of its clocks.

    `timeout_s` must be the clamped value `asyncio.timeout` actually receives
    and `max_turns` the value handed to `RunOptions` — each warning is a
    fraction of one of those, and a fraction of a budget the run does not have
    arrives either too late to act on or after the run is already dead.

    A run with no wall clock still has a turn cap and still dies on it, so this
    returns an iteration-only anchor rather than `None`; `None` only when
    neither budget exists. That is the whole of #1061 — the wall-clock half has
    been here since #80, and 20 runs between 2026-09-04 and 09-18 died at
    `turns=61` with nothing said about iterations.
    """
    # Iteration levels first, then the wall clock — the order the chat path has
    # always emitted them in, so one run reading both messages sees them the way
    # every chat turn has.
    return compose_state_anchors(
        build_iteration_anchor(max_turns),
        _build_deadline_anchor(timeout_s),
    )


def _get_model_env(model_name: str) -> dict:
    config_path = LLOYD_HOME / "config.yaml"
    if not config_path.exists():
        return {}
    try:
        config = yaml.safe_load(config_path.read_text()) or {}
        models = config.get("models", {})
        if model_name in models:
            return models[model_name].get("env", {})
        for name, cfg in models.items():
            if cfg.get("alias") == model_name:
                return cfg.get("env", {})
    except Exception:
        pass
    return {}


def _configured_model_names() -> list[str]:
    """Every name a task may put in `model:`, in config order, deduplicated.

    The `models:` slot keys plus each slot's declared `alias` — the two forms
    `app.config._get_model_cfg` resolves, so the two forms that can reach the
    engine. Read through the module attribute rather than a snapshot so a test
    (or a reload) that replaces `MODEL_CONFIGS` is answered by the replacement.

    An empty list means CANNOT ADJUDICATE, never "nothing is valid": a validator
    that fails closed when its own config read failed would take the whole
    fleet down with the config file, which is a bigger outage than the one this
    exists to prevent.
    """
    try:
        from app.config import MODEL_CONFIGS
    except Exception:  # pragma: no cover - import failure is not fatal
        return []
    names: list[str] = []
    for key, cfg in (MODEL_CONFIGS or {}).items():
        for name in (key, (cfg or {}).get("alias")):
            if name and name not in names:
                names.append(str(name))
    return names


def _model_dispatch_refusal(task_id, task_model: str) -> Optional[str]:
    """Why this dispatch must not reach the engine, or None to let it through.

    #1209. Task #85 dispatched for the first time on 2026-09-16 carrying
    `model: eco` — an alias `config.yaml` never defined — and failed three
    times in 38 minutes at 0.3 s / 5.6 s / 0.3 s with `vLLM returned 404: The
    model `eco` does not exist`, then self-disabled. The string was passed
    straight to the engine because nothing between the task file and
    `create_session(model=...)` asked whether it named a configured slot:
    `resolve_model_alias` only rewrites `secondary`→`primary` when the secondary
    switch is off, and this module's `_get_model_env` swallows a miss into `{}`
    with no log line at all. So the first signal anyone got was the engine's
    404, and the second was the row reading `status: failed` — which, with
    `next_run` nulled, both stall alarms skip by construction.

    A typo is fully detectable here for the price of one membership test, so it
    is refused HERE: no engine call, no run record, no `failure_count`, and the
    text names both the offending value and the slots that exist, because
    "unknown model" alone would send whoever reads it looking at the engine.

    An empty `task_model` is deliberately let through. It is not an unvalidated
    name, it is the absence of one — the value a task with no `model:` lands on
    when `model.default` is unreadable too — and refusing it would turn a
    missing key into a new outage class for a bug that only ever came from a
    name that WAS present.
    """
    if not task_model:
        return None
    known = _configured_model_names()
    if not known or task_model in known:
        return None
    return (f"Task #{task_id}: model '{task_model}' is not a configured alias; "
            f"known: {', '.join(known)} — refusing dispatch instead of sending "
            f"an unvalidated model id to the engine")


# Refusals already written to a task's activity log, keyed `"<task id>:<model>"`.
# Same one-mark-per-process shape as `_no_skill_warned` above, for the same reason:
# the scheduler re-enqueues a refused task on the tick after the refusal (a
# refusal must not move the row — clause 3 of #1209 — so due-ness is untouched),
# so anything written unconditionally is written once per tick forever.
_model_refusal_logged: set[str] = set()


def _record_model_refusal(task_id, task_model: str, refusal: str) -> bool:
    """Mark the task file with its own refused dispatch. True if this call wrote it.

    The refusal returns a `skipped` queue row and a `logger.error`, and both are
    true at the instant they are written; what neither is is a record on the
    thing that is broken. The review rung of SM_20260921_091912 named exactly
    that: "the refusal is loud but not durable, and nothing backs a task off".
    The task file's own Activity Log is the durable surface that already exists
    here — it is where `DISABLED after 3 consecutive failures` landed for #85 and
    what the autonomy board renders — so the refusal gets one line there, naming
    the offending value and the real slots, written once per (task, model) per
    process. The repeated refusals themselves stay at log level on purpose: a
    config typo that outlives a person's attention must not append a hundred
    identical lines to a curated file, which is the same judgement
    `_no_skill_warned` reached from the other direction.
    """
    key = f"{task_id}:{task_model}"
    if key in _model_refusal_logged:
        return False
    _model_refusal_logged.add(key)
    try:
        _append_activity_log(task_id, refusal)
    except Exception as exc:  # noqa: BLE001 — a note is never worth the dispatch
        logger.warning("Task #%s: could not record the model refusal in its log: %s",
                       task_id, exc)
    return True


def _resolve_task_model(task_id, task: dict) -> str:
    """The model name this dispatch will hand the engine, after two rewrites.

    Both rewrites predate #1209 and are unchanged by it: an absent/`null`
    `model:` falls back to `model.default`, and `secondary` becomes `primary`
    when `secondary_enabled` is off — every other caller in the codebase goes
    through `resolve_model_alias` for that second one and the autonomy path did
    not, so a task pinned to a switched-off secondary failed instead of falling
    back. Split out of `run_task` so the refusal below has something to check
    that is not inline arithmetic, and so the empty-string case (no key, no
    readable default) is visibly the absence of a name rather than a name.
    """
    task_model = str(task.get("model", "") or "").strip()
    if not task_model or task_model.lower() in ("null", "none"):
        try:
            cfg = yaml.safe_load((LLOYD_HOME / "config.yaml").read_text()) or {}
            task_model = cfg.get("model", {}).get("default", "")
        except Exception:
            pass
    if not task_model:
        task_model = ""

    try:
        from app.config import resolve_model_alias
        resolved = resolve_model_alias(task_model)
        if resolved != task_model:
            logger.info("Task #%s: model %s -> %s (secondary_enabled=false)",
                        task_id, task_model, resolved)
            task_model = resolved
    except Exception as e:
        logger.warning("Model alias resolution failed for #%s: %s", task_id, e)
    return task_model


# ── Declared output artifact as evidence for run status (#832) ────────────────
#
# Run status used to be derived from one thing: whether the terminal assistant
# block had any characters in it. That block does not always exist. When the
# agent loop's last act is a tool call there is no text block after it, and five
# recorded runs ended that way — 2026-09-11 #38 (248 s, 19 turns, `signals-latest.md`
# written complete), 09-14 #57 (215 s, verdict ledger line landed), 09-16 #39,
# and 09-17 #39 twice (615.7 s / 52,579 output tokens and a 439.4 s retry), each
# of which committed a full nightly knowledge write under git. Every one was
# recorded `failed`, because `"".strip()` is empty.
#
# The cost is not the wrong word in a log line. `_record_failure` writes
# `last_attempt` and never `last_run`, and `_is_dependency_met` consumes only
# `last_run` — so an upstream that WORKED was indistinguishable from one that
# died, and the dependent in the nightly chain waited for a duplicate GPU run
# that survived only because it happened to sign off with prose.
#
# The 2026-09-01 change that stopped recording an empty response as a SUCCESS
# was correct and stays: this adds a second piece of evidence for the runs that
# demonstrably produced their deliverable, it does not restore any leniency. A
# run with no declared artifact, none on disk, a stub, or one older than its own
# start is still `failure_kind: task` and still leaves `last_run` absent.
_ARTIFACT_MIN_BYTES = 512
# Measured on this box 2026-09-19 over the declared outputs of the four nightly
# reflection tasks: the two truncated stubs are `knowledge-write-2026-09-14.md`
# (68 B) and `knowledge-write-2026-09-16.md` (69 B, front matter still
# `status: in-progress`, written by a 61-turn run scored `success` on non-empty
# preamble text), while every complete write in the window is at least 5,741 B
# (knowledge-write 5,741-14,153; knowledge-handoff 20,929-35,489; learnings
# 9,141-13,143). 512 B therefore sits ~11x under the smallest complete
# deliverable (5,741) and ~7x over the largest stub (69), which is the only place
# a floor like this can live
# without being either decorative or a coin flip. `wc -c` the two directories
# above before moving the number.
_DATE_MACRO = "{date}"


def _artifact_candidates(declared: str,
                         run_started: datetime.datetime) -> list[Path]:
    """Path(s) the task's `output_artifact` template names for THIS run.

    `{date}` resolves to the run's start date. Local (`America/Los_Angeles`)
    first, because the fleet's date-keyed deliverables are local-dated —
    `scripts/extract-trajectories.py:23-28` fixes that explicitly after UTC
    bucketing misfiled sessions a day late. But #42's handoff lands ~22:15 local,
    which is already the next UTC day, and #38/#39/#42 all declare `{date}`, so
    the other date of the same instant is a candidate as well. That is not
    leniency: the mtime test in `_declared_artifact_evidence` still has to pass,
    so a candidate can only win by having been written DURING this run. Without
    both spellings the mechanism exists and never fires on the chain it was
    built for.
    """
    text = str(declared or "").strip()
    if not text:
        return []
    if _DATE_MACRO not in text:
        return [Path(text).expanduser()]
    out: list[Path] = []
    for day in {run_started.astimezone().strftime("%Y-%m-%d"),
                run_started.strftime("%Y-%m-%d")}:
        p = Path(text.replace(_DATE_MACRO, day)).expanduser()
        if p not in out:
            out.append(p)
    return out


def _declared_artifact_evidence(task: dict,
                                run_started: datetime.datetime) -> Optional[dict]:
    """Qualifying evidence that this run wrote its declared output, else None.

    Qualifying = the task declares `output_artifact`, the file exists, it is at
    least `_ARTIFACT_MIN_BYTES` (512) bytes, and its mtime is at or after the
    run's start. `>=` and not `>`: a deliverable whose last write lands on the
    same microsecond the run began was written by this run as much as one a
    microsecond later, and a boundary that depends on a coin flip is not a
    gate. Returns the path, the byte count and the mtime so the run record can
    name its own evidence instead of merely asserting a status.

    `run_started` is when THIS run started, never the current time — "the file
    exists" is not the property; "this run produced it" is. Yesterday's
    8,918-byte knowledge write is real and says nothing about tonight.
    """
    declared = task.get("output_artifact")
    if not declared:
        return None
    for path in _artifact_candidates(str(declared), run_started):
        try:
            st = path.stat()
        except OSError:
            continue  # missing, or an unreadable ancestor: no evidence either way
        if st.st_size < _ARTIFACT_MIN_BYTES:
            continue
        modified = datetime.datetime.fromtimestamp(
            st.st_mtime, tz=datetime.timezone.utc)
        if modified < run_started:
            continue
        return {"path": str(path), "bytes": st.st_size,
                "modified_at": modified.isoformat()}
    return None


# The two `status_basis` values a turn-capped run can be recorded under. The first is
# #3596's and its spelling is load-bearing: it is what the run record and the health
# rollup are grepped for.
_MAX_TURNS_NO_ARTIFACT = "max_turns_without_declared_artifact"
_MAX_TURNS_MARKER_ABSENT = "max_turns_artifact_marker_absent"


def _cap_out_gap(task: dict,
                 run_started: datetime.datetime) -> tuple[Optional[str], dict]:
    """Why a run the harness stopped at its turn cap may NOT claim success, else None.

    Returns `(basis, evidence)`; `basis` is the `status_basis` the failure gets. Called
    from exactly one place — the `stop_reason == "max_turns"` branch of `run_task` —
    which is what keeps what it weighs off every other verdict path in this file.

    Half one is #3596, unchanged: a task declaring no `output_artifact` has nothing to
    weigh and is untouched; a declared artifact that is missing, a stub under
    `_ARTIFACT_MIN_BYTES`, or older than its own run earns `_MAX_TURNS_NO_ARTIFACT`.

    Half two is #3623. Bytes and mtime cannot see WHAT the file says, and this fleet's
    own producers defeat them: #42's Step 3 writes its handoff skeleton before its first
    source read — 905 B verbatim at
    `skills/nightly-reflection-knowledge-analysis/SKILL.md:86-145`, front matter
    `status: in-progress` — so a run capped at turn ~5 clears both arms on a document
    whose body is empty. Measured at filing: in-progress notes of 3,515 B and 816 B
    earning `status: success`, `failure_count` staying 0 so no cooldown and no
    auto-disable can ever arm, and #2614's consumer
    (`scripts/validate_handoff.py:448`, which waits for `failed`) short-circuiting at
    `if newest["status"] != "failed": return []` before it can look. So a task may
    declare `artifact_complete_marker` — the string completion looks like in its own
    artifact, e.g. `status: complete` — and a capped run whose artifact lacks it is
    recorded `failed` / `task` exactly as one that left no file.

    Two readings this fix takes on purpose:

    * `status: incomplete` does not contain `status: complete`, and it is #39's honest
      "the budget ran out" note. It counts as not-complete: the run records failed,
      `failure_count` increments and the cooldown arms. That is the intended meaning of
      "not complete" — the deliverable is not there, however honestly it was labelled.
    * An artifact that cannot be read demonstrates nothing either, so it is treated as
      marker-absent. Same posture as #3596: the cap is not a success claim, and the
      burden of proof is on the file.

    The marker is a substring test, not a YAML parse, because the producers write it into
    front matter: a value like `status: completed` contains the declared marker, so a
    task whose partial note would satisfy its own marker has declared the wrong marker.
    """
    if not task.get("output_artifact"):
        return None, {}                      # nothing to weigh: untouched
    evidence = _declared_artifact_evidence(task, run_started)
    if evidence is None:
        return _MAX_TURNS_NO_ARTIFACT, {}
    marker = str(task.get("artifact_complete_marker") or "").strip()
    if not marker:
        # An artifact and no marker: the byte/clock ruler alone. That is every task's
        # behaviour before #3623 and the default for every task that declares nothing.
        return None, evidence
    basis = f"{_MAX_TURNS_MARKER_ABSENT}: {marker}"
    try:
        text = Path(evidence["path"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return basis, {}
    if marker in text:
        return None, evidence
    return basis, evidence


def _acceptance_grade(task: dict, dispatch, final_text: str) -> Optional[dict]:
    """The run's acceptance grade (#623), or None when the task has `grader:
    false`. Never raises: a grading bug costs the grade, not the run record."""
    try:
        return grade_run(task, dispatch.as_trace(final_text))
    except Exception as e:
        logger.warning("Task #%s: acceptance grading failed: %s", task.get("id"), e)
        return {"grade": "grader_error", "error": f"{type(e).__name__}: {e}"}


async def _record_artifact_success(task: dict, task_id, run_id: str,
                                   started_at: str,
                                   started_dt: datetime.datetime, duration: float,
                                   artifact: dict, *, stop_reason, usage,
                                   num_turns, tool_errors: list,
                                   session_id: str,
                                   grade: Optional[dict] = None) -> dict:
    """Record a run whose terminal text was empty but whose declared deliverable
    is on disk and fresh. Single writer, so the run record, the activity line and
    the task fields can never disagree about which basis decided the status.
    """
    completed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    rel = artifact["path"]
    summary = (f"empty terminal text; status from artifact "
               f"{Path(rel).name} ({artifact['bytes']} B)")
    # Deliberately absent: `silent` and `silent_failure_indicators` are written
    # only when a terminal text block existed to scan, and #832's 4th instance is
    # precisely a run whose `silent_failure_indicators: 0` read as "checked and
    # clean" when there was nothing to scan. Absent means not evaluated; the
    # health report counts it as zero either way (`meta.get(...) or 0`).
    meta = {"stop_reason": stop_reason, "usage": usage, "num_turns": num_turns,
            "tool_errors": len(tool_errors),
            "session_id": session_id,
            # `empty` stays: the terminal block WAS empty, and that is a fact
            # worth querying for. `status_basis` is what makes the two kinds of
            # success distinguishable — a text-confirmed success carries no
            # `status_basis` at all.
            "empty": True, "status_basis": "artifact",
            "output_artifact": artifact}
    if grade is not None:
        meta[_ACCEPTANCE_GRADE_KEY] = grade
    record = _write_run_record(
        task_id=task_id, run_id=run_id, status="success",
        started_at=started_at, completed_at=completed_at,
        duration_seconds=duration, summary=summary,
        body=(f"## Response\n\n(empty — the loop's last block was a tool call, "
              f"so there was no terminal text to read; #832)\n\n"
              f"## Status evidence\n\nRecorded SUCCESS on its declared output "
              f"artifact, not on terminal text:\n\n"
              f"- path: `{artifact['path']}`\n"
              f"- bytes: {artifact['bytes']} (floor {_ARTIFACT_MIN_BYTES})\n"
              f"- modified_at: {artifact['modified_at']}\n"
              f"- run started: {started_dt.isoformat()}\n"),
        extra=meta,
    )

    interval = _frequency_interval_seconds(task)
    completed_dt = datetime.datetime.fromisoformat(completed_at)
    next_run_dt = _next_run_after(task, completed_dt) if interval else None
    next_run_iso = next_run_dt.isoformat() if next_run_dt else None
    # Both stamps, exactly as on a text-confirmed success: `last_run` is what
    # `_is_dependency_met` reads, and the cooldown gate reads
    # "last_attempt newer than last_run" as "the most recent attempt failed".
    _update_task_field(task_id, status="up_next", last_run=completed_at,
                       last_attempt=completed_at, updated=completed_at,
                       failure_count=0,
                       # Clause 2 of #1085 is about a SUCCESSFUL RUN, and a run
                       # has two shipped writers — this one, and the
                       # text-confirmed write in `run_task` that already clears the
                       # pair. Clearing on one path is not clearing: an
                       # artifact-backed success leaves the count standing, and
                       # because every success stamps `last_attempt` to its own
                       # completion, the next infra failure is inside the counting
                       # window by construction — so a 4 carried across a clean
                       # stretch rests the task a whole period on one later
                       # hiccup, which is a ceiling punishing a healthy task.
                       infra_failure_count=0, infra_rest_until=None,
                       **({"next_run": next_run_iso} if next_run_iso else {}))
    _append_activity_log(
        task_id,
        f"Run {run_id} — SUCCESS ({duration:.0f}s) ⚠ empty terminal text; "
        f"status from artifact {Path(rel).name} ({artifact['bytes']} B); "
        + _record_phrase(task_id, run_id, record is not None))
    logger.info("Task #%s completed in %.1fs on artifact evidence (%s, %d B, "
                "stop_reason=%s)", task_id, duration, Path(rel).name,
                artifact["bytes"], stop_reason)
    # `status` is "success", NOT a new "artifact_success" value. This dict
    # crosses into `workers/pool.normalize_result`, which validates it against
    # the closed set `RUN_STATUSES` and coerces anything else — logging "source
    # scheduled-task returned unknown status" and silently rewriting the value
    # (pool.py:135-141). An invented status would therefore have been renamed on
    # the way to the queue row anyway, so it buys nothing there, and it would
    # cost a warning on every occurrence plus a status that disagrees between the
    # two tables about what the same run was. The distinguishability clause 2
    # asks for lives in `status_basis`/`output_artifact` here and on the run
    # record's own front matter, which is the surface a human reads first, and
    # the text-confirmed path writes neither.
    result = {
        "success": True, "status": "success", "task_id": task_id,
        "run_id": run_id, "duration_seconds": round(duration, 1),
        "response_preview": "", "meta": meta,
    }
    if grade is not None:
        result[_ACCEPTANCE_GRADE_KEY] = grade
    if _evidence_pilot(task_id):
        result["claims"] = _evidence_claims("")
    return result


# ── Fast-failure alert (#1209) ────────────────────────────────────────────────
# A failure that completes in under half a minute is not a task that failed at
# its work. A run that reaches the engine and does something takes minutes;
# 0.3 s is a request refused on the way in — a model alias the server does not
# have, a route that is not there, a payload it rejects. #1209's task #85 logged
# exactly that (0.3 s / 5.6 s / 0.3 s, `vLLM returned 404: The model `eco` does
# not exist`) and the only trace was the task row reading `status: failed` with
# `next_run` nulled, which both stall alarms skip by construction and the one
# alert that fires is a no-op on an unconfigured transport. The shape is worth
# its own line in the one place a person reads daily.
_FAST_FAILURE_ALERT_SECONDS = 30.0
_FAST_FAILURE_ALERT_STREAK = 3


def _daily_note_dir() -> Path:
    """Where today's daily note lives: the vault's `memory/`, unless overridden.

    `LLOYD_DAILY_NOTE_DIR` exists for the test suite — the same env-var-at-read
    shape `tests/conftest.py` uses for the automod, guardian and manifest state
    dirs, for the same reason: the default is the live vault, and a fixture that
    fails three runs to prove an alert exists would otherwise write fiction into
    today's note. `app/post_capture._append_daily_note` hardcodes the vault
    path; this is the same target, made redirectable rather than duplicated.
    """
    env = os.environ.get("LLOYD_DAILY_NOTE_DIR")
    if env:
        return Path(env)
    return vault_root() / "memory"


# ── #1798: a mismatch also files one coalesced backlog item ──────────────────

#: The one item name this feature ever files. Coalescing is a prefix match on it, so
#: the create and the refresh have to agree on it character for character.
DAILY_NOTE_DROP_PREFIX = "[alerts] daily-note drop"
_DAILY_NOTE_DROP_ITEM = f"{DAILY_NOTE_DROP_PREFIX} — alert lines are not landing"
_DAILY_NOTE_DROP_BOARD = "lloyd"
#: The client bound on the loopback call, and it is a bound rather than a default
#: because `append_daily_alert_line` is `def` and is reached from a running event
#: loop: `workers/sources/scheduled_task.py::_alert` awaits `discord_alert`, which
#: calls `_survive_the_dropped_alert`, which calls this. A blocking `urlopen` on that
#: stack freezes the worker's loop for the whole client timeout, on exactly the path
#: where an alarm is already going out. Three seconds is generous for a localhost
#: route and small enough that a wedged backend costs one stalled tick, not a stalled
#: worker — the guardian posts this same route at 5.0 s (`notify.py:525`) and can
#: afford it because it is its own process and ticks nothing.
_BACKEND_ALERT_TIMEOUT_SECONDS = 3.0
_MISMATCH_COUNT_RE = re.compile(r"^Mismatches observed:[ \t]*(\d+)", re.MULTILINE)


def _backend_json(method: str, path: str, *, payload: Optional[dict] = None,
                  params: Optional[dict] = None):
    """One JSON round-trip against the backend's own HTTP API. None on any failure.

    The route, not an in-process writer: `POST /api/backlog/task-create` is the one
    backlog write every writer already shares — Mission Control's modal, the guardian
    (`agent-services/guardian/notify.py:532`) and the MCP tool all pass the board map,
    `check_board`, `_VALID_STATUSES` and the OKF front matter at
    `app/routers/backlog.py:704`. A fifth writer inside `app/autonomy.py` is how
    #1167's missing `segment` and #1517's two-clock stamp happened. It is also the
    only route from the process this runs in: the scheduler tick that drops an alert
    lives in `lloyd-agent-worker`, a separate supervisor program from `lloyd-backend`.

    Returns the decoded body, or None for a non-2xx, an unparseable body, or any
    exception — a refused connection included, which is the state most likely to
    coincide with a dropped alert, since a backend that is down and a vault that is
    misbehaving are the same outage wearing one coat. Never raises: the caller has an
    alarm to deliver, and this is its side effect.
    """
    import urllib.parse
    import urllib.request

    base = (os.environ.get("LLOYD_BACKEND_URL")
            or "http://127.0.0.1:8080").rstrip("/")
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method=method)
        with urllib.request.urlopen(req, timeout=_BACKEND_ALERT_TIMEOUT_SECONDS) as resp:
            if not 200 <= resp.status < 300:
                logger.warning("backlog route %s %s answered HTTP %s", method, path,
                               resp.status)
                return None
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else None
    except Exception as exc:  # noqa: BLE001 — a side effect never owns the alarm
        logger.warning("backlog route %s %s failed: %s", method, path, exc)
        return None


def _daily_note_drop_body(count: int, seen: str, note_path: Path, why: str,
                          entry: str) -> str:
    """The whole body of the coalesced item, regenerated on every mismatch.

    Regenerated rather than patched, because `task-update`'s `description` field
    replaces the ENTIRE body (`app/routers/backlog.py:600-617`): a body assembled by
    editing the last one would need its own read-back to be right, and a botched edit
    would cost the incident its account of itself. That is also what makes the
    caller's `force_body_replace` honest — this text is the item's whole content and
    this function is its only author — and what makes the trade visible: prose a
    person adds to the item is overwritten by the next mismatch, which is the price of
    a count that cannot drift.

    The numbers a reader acts on are named as their own lines (`Mismatches observed`,
    `Last seen`, `Note`) rather than folded into a sentence, because the refresh
    re-reads the count from this text: a tally in prose is a tally nobody can advance
    without guessing.
    """
    return (
        "One or more daily-note alert lines were written and then not readable back, "
        "so those alarms exist only in `~/lloyd-data/logs/server.err` and in no file a "
        "person opens. This item is the coalesced record; it is refreshed, not "
        "re-filed, while it stays open.\n"
        f"\nMismatches observed: {count}\n"
        f"Last seen: {seen}\n"
        f"Note: {note_path}\n"
        f"Most recent mismatch: {why}; line was `{entry[:400]}`\n"
        "\n## What the check is\n\n"
        "`append_daily_alert_line` (`app/autonomy.py`) appends `- HH:MM %Z — …` to "
        "today's daily note and then re-reads the file (#1736), so a returned True "
        "means the line was readable back at the moment it returned. This item is "
        "filed on the False. The check only sees a mismatch that is true AT RETURN "
        "TIME: a later whole-file rewrite composed from an older snapshot still "
        "returns True, so this is not the same claim as \"an alarm can no longer be "
        "lost\".\n"
        "\n## What to check\n\n"
        "- How many, over the logs: `grep -c \"daily-note alert line is NOT confirmed\""
        " ~/lloyd-data/logs/server.err*`\n"
        f"- Whether the note moved under the writer: `git -C ~/obsidian log --oneline"
        f" --since=14.days -- memory/{note_path.name}`\n"
        "- Whether the note is a symlink or an unreadable file (`/dev/null` and"
        " mode 000 both produce this signature), and whether the vault itself is"
        " healthy — a vault-wide failure takes this item's own file with it, since"
        " `~/obsidian/backlog` and `~/obsidian/memory` are the same tree.\n")


def _open_daily_note_drop_item() -> Optional[dict]:
    # The status vocabulary is imported HERE, not at the top of the module, for a
    # reason invisible from here: `tests/test_autonomy_jobs_doc_claims.py::
    # test_the_pilot_frozenset_citation_resolves_to_the_line_it_names` requires that
    # `architecture/autonomy-jobs.md` cite the line `EVIDENCE_PILOT_TASK_IDS` is really
    # defined on (#1520), so ANY module-level insertion above it moves that line and
    # turns that test red — measured here, a 5-line import at :85 moved 2493 to 2498 and
    # failed the gate's tests rung. `app/backlog_status.py` is stdlib-only (#1494), so
    # nothing about import order is being dodged: only line numbers are being kept.
    from app.backlog_status import OPEN_STATUSES, canonical_status

    """The one OPEN `[alerts] daily-note drop` row, or None if there is no such row.

    Asked of the board's own list route (`app/routers/backlog.py:515`, `?q=` matched
    over name and body) rather than answered by reading the backlog directory, for the
    same reason the create goes over its route: the board is the thing that knows
    whether an item is open. The open/closed line is what keeps a *closed* incident
    from absorbing tomorrow's drop — a person who closed this item closed that
    incident, and re-opening it by refresh would be the loop overruling them — and
    `canonical_status` folds the retired spellings (`closed`, `cancelled`) onto the
    vocabulary before that decision is made, because `app/backlog_status.py` exists
    precisely for readers that got this line wrong in the expensive direction.

    A None here on a transport failure means the next call FILES a new item rather
    than refreshing, which is the safe direction of the two: a duplicate item is
    visible and closeable, a silently stale count on the first one is neither.
    """
    rows = _backend_json("GET", "/api/backlog/tasks", params={
        "board_id": _DAILY_NOTE_DROP_BOARD, "q": DAILY_NOTE_DROP_PREFIX})
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not str(row.get("name") or "").startswith(DAILY_NOTE_DROP_PREFIX):
            continue
        if canonical_status(row.get("status")) in OPEN_STATUSES:
            return row
    return None


def _file_daily_note_mismatch(note_path: Path, why: str, entry: str) -> None:
    """File — or refresh — the one coalesced `[alerts] daily-note drop` item (#1798).

    Why the board is the second surface: the mismatch means the alarm reached no file
    a person reads, and the ERROR line that stays is in a rotating log. The other
    candidate transport is the one Alan left deliberately unconfigured
    (`discord.home_channel: null`, empty token), and `config.yaml` is off-limits to a
    round, so #1736's owed ruling named a destination without being able to open one.
    A backlog item is a surface the triage loop and the dashboard both walk, and it
    coalesces: five drops in a week are one item that says five, not five items and
    not five lines nobody greps.

    Board and priority follow the guardian's own alert filing, so an auto-filed
    operational alert sits where the other auto-filed alerts sit. The STATUS does not,
    deliberately: it is `draft`, the only status the autotriage pool reads
    (`TRIAGE_POOL_STATUS`, applied as `i.status == TRIAGE_POOL_STATUS` in
    `scripts/automod/backlog.py`). At any other status the item reaches neither reader —
    `ready_confirmed` takes the implement pool only alongside a confirmed triage verdict
    nothing auto-files, and the reconciler sends an untriaged item back to `draft` as
    never triaged — so the alarm sits there unread, which is the state #1893 measured.
    Whether `lloyd` is the right board for alerts at all is the ruling owed on #1798, and
    is a one-line change here if it comes out otherwise.

    Never raises, and it is called *after* the ERROR log for the same reason: this is
    a side effect of a failure that already has its record, so no bug in this function
    may cost the log line or the caller's False. Every branch is a `_backend_json`
    that returns None on failure — a refused connection, a 500, a `{"success":
    false}` — and the one remaining risk, a raised exception from assembling text, is
    caught here rather than propagated to a scheduler tick.
    """
    try:
        seen = datetime.datetime.now(
            datetime.timezone.utc).isoformat(timespec="microseconds")
        existing = _open_daily_note_drop_item()
        if existing is None:
            reply = _backend_json("POST", "/api/backlog/task-create", payload={
                "name": _DAILY_NOTE_DROP_ITEM[:120],
                "description": _daily_note_drop_body(1, seen, note_path, why, entry),
                "board": _DAILY_NOTE_DROP_BOARD,
                # NOT the guardian's status. `draft` is the only status autotriage's
                # pool filter reads, and the implement pool wants a confirmed triage
                # verdict an auto-filed item never has, so at any other value this
                # alarm is filed where nothing polls it (#1893 measured that state).
                "status": "draft",
                "priority": "high",
            })
        else:
            task_id = existing.get("id")
            detail = _backend_json("GET", f"/api/backlog/task/{task_id}")
            if not isinstance(detail, dict):
                # No read-back, no honest count. Posting `1` here would move a tally
                # that says 4 back to 1, which is worse than not refreshing: the
                # ERROR line and the existing item both still stand.
                logger.warning("daily-note mismatch: could not read backlog #%s to "
                               "advance its count, so the item was left as it is",
                               task_id)
                return
            description = str(detail.get("description") or "")
            found = _MISMATCH_COUNT_RE.search(description)
            count = (int(found.group(1)) if found else 0) + 1
            reply = _backend_json("POST", "/api/backlog/task-update", payload={
                "id": task_id,
                "description": _daily_note_drop_body(count, seen, note_path, why,
                                                     entry),
                # True because this function wrote the whole body it is posting, from
                # the text it just read back. Without it the route silently ignores a
                # body shorter than the one on disk (`app/routers/backlog.py:600-617`)
                # — and a later mismatch whose quoted line is shorter than the last
                # one's IS shorter, so the guard would drop the refresh and leave the
                # count stale, which is the failure clause 2 exists to catch.
                "force_body_replace": True,
            })
        if not isinstance(reply, dict) or not reply.get("success"):
            logger.warning("daily-note mismatch could not reach the backlog: %s",
                           reply if reply is not None else "no reply from the backend")
            return
        logger.info("daily-note mismatch filed as backlog #%s on board %s",
                    reply.get("id"), _DAILY_NOTE_DROP_BOARD)
    except Exception as exc:  # noqa: BLE001 — the alarm outlives its side effect
        logger.warning("daily-note mismatch could not file a backlog item: %s", exc)


# ---------------------------------------------------------------------------
# The witness for a confirmed daily-note append (#1799)
#
# `append_daily_alert_line` can only ever say "the line was readable back at the
# moment I returned" — that is what `landed` buys, and it is why the 2026-09-27
# 21:14 fleet-watchdog alarm stayed lost: the note's mtime moved ten minutes later
# with content byte-identical to HEAD, which is a rewrite this read-back cannot see
# because it had already said True. The writer cannot witness its own line after
# the return, so this writes one JSONL row per CONFIRMED append and the delayed
# check lives in the health script
# (`~/obsidian/skills/system-health-check/system_health_check.py`, component
# `daily_note_appends`), which re-reads the last 48 h of rows and names the note
# path and the row's sha for any line that is no longer in its note.
#
# One row per append, never a dedupe (#1727, and the same reason the read-back is
# a presence test for THIS line only): `~/obsidian/memory/2026-09-27.md` carries 13
# same-shaped alert lines in one day, and a ledger that collapsed them into one row
# would hide 12 re-fires from the very check that exists to catch a loss.
#
# The row carries the sha of the whole line and only a prefix of its text, so the
# delayed check compares hashes rather than reconstructing text from a hint: a
# `line_sha256` that matches no line of the note is the evidence, and the prefix is
# for the human reading the report.
# ---------------------------------------------------------------------------

#: Override for the witness ledger, honoured at every call. Same shape as
#: `LLOYD_DAILY_NOTE_DIR`: the default is the live data root, and a fixture that
#: proved an alarm by writing into the production ledger would be forging evidence.
#: The two are ONE pair, enforced at the write: note dir redirected with this
#: variable absent skips the witness loudly (#2213, `_witness_daily_note_append`).
DAILY_NOTE_APPEND_LEDGER_ENV = "LLOYD_DAILY_NOTE_APPEND_LEDGER"

#: How much of the line's text goes into the row as a human-readable hint.
WITNESS_ENTRY_PREFIX_CHARS = 80


def _daily_note_append_ledger() -> Path:
    """The JSONL ledger of confirmed daily-note appends, resolved per call.

    `DATA_ROOT/alerts/daily-note-appends.jsonl`, which on this box is
    `~/lloyd-data/alerts/daily-note-appends.jsonl` — under the data root rather
    than beside the notes, because the thing being recorded is an observation
    about a vault file, and an observation that lives inside the tree it observes
    is destroyed by whatever destroyed the file.
    """
    raw = os.environ.get(DAILY_NOTE_APPEND_LEDGER_ENV, "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    from app.paths import DATA_ROOT
    return DATA_ROOT / "alerts" / "daily-note-appends.jsonl"


def _witness_daily_note_append(note_path: Path, entry: str, now) -> None:
    """Append one witness row for an append the read-back already confirmed.

    Returns nothing and raises nothing into the caller — a witness that can break
    the writer is worse than no witness, because the caller is a scheduler tick
    and `append_daily_alert_line`'s contract is that a note never changes what the
    run record or the next tick says. A failed witness is a WARNING naming the
    ledger: the gap it opens is that this line can never be checked later, which is
    the state the delayed leg reads as fewer rows examined, never as a loss.

    #2213's skip, and why it lives HERE and not in `_daily_note_append_ledger`:
    the note directory and the witness ledger are one pair. A caller that
    redirects `LLOYD_DAILY_NOTE_DIR` without `LLOYD_DAILY_NOTE_APPEND_LEDGER` is
    a fixture — production sets neither variable — and its witness row landing at
    the default ledger is forged evidence: on 2026-10-04 one `mktemp -d` probe of
    exactly this shape added the live ledger's ONLY row, and the health leg
    reported `witnessed (1 rows examined, 0 lost)` off zero production appends.
    The resolver keeps answering the default under an overridden note dir,
    because `tests/test_daily_note_append_witness.py::test_the_writer_and_the_leg_default_to_the_same_ledger`
    compares its tail against the leg's hardcoded literal to catch a data-root
    cutover, and answering the note dir instead would break that drift check on
    the fixture. So the decision not to WRITE lives here, and it is loud: one
    WARNING naming both variables. A suppressed witness is not a green — the leg
    reads a ledger with no rows as `nothing-examined`, which is designed never to
    be a clean verdict.
    """
    import hashlib
    if (os.environ.get("LLOYD_DAILY_NOTE_DIR")
            and not os.environ.get(DAILY_NOTE_APPEND_LEDGER_ENV, "").strip()):
        # Truthiness mirrors `_daily_note_dir`'s own test, so "redirected" means
        # exactly what the note write reads as redirected.
        logger.warning(
            "skipping the daily-note append witness for %s: LLOYD_DAILY_NOTE_DIR "
            "is set (the daily notes are redirected into %r) while "
            "LLOYD_DAILY_NOTE_APPEND_LEDGER is not, so this row would land in the "
            "default ledger %s — the production witness, which must never hold a "
            "row a fixture manufactured (#2213). Set LLOYD_DAILY_NOTE_APPEND_LEDGER "
            "into the same scratch dir to witness for real.",
            note_path, os.environ.get("LLOYD_DAILY_NOTE_DIR"),
            _daily_note_append_ledger())
        return
    try:
        line = entry.strip("\n")
        row = {
            "ts": now.astimezone(datetime.timezone.utc).isoformat(),
            "note_path": str(note_path),
            "line_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
            "entry_prefix": line[:WITNESS_ENTRY_PREFIX_CHARS],
            # The WHOLE line, byte-identical to what was appended (#4658). Without it a
            # confirmed append that a later whole-file rewrite erases can never be put
            # back: `entry_prefix` is an 80-char hint — 4 of the 8 rows in the 2026-11-27
            # window are cut off mid-word at exactly 80 chars, against real alert lines
            # that run to 477 — so every pre-#4658 row is permanently `unrelandable` and
            # its loss is permanent too. This is the field the `daily_note_appends` leg
            # re-lands FROM, verbatim, keeping the line's own `- HH:MM` stamp. It is
            # never truncated, never re-derived and never what is hashed: the sha stays
            # over `line` exactly as before, which is what lets a re-land make the
            # EXISTING row's sha match again instead of hashing to a new one.
            "line": line,
        }
        ledger = _daily_note_append_ledger()
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception as exc:  # noqa: BLE001 — never witness-worthy, never fatal
        logger.warning("could not write the daily-note append witness row to %s: %s "
                       "— this append can never be checked for a later loss",
                       _daily_note_append_ledger(), exc)


def append_daily_alert_line(body: str) -> bool:
    """Append `- HH:MM %Z — <body>` to today's daily note. True if it is in the note.

    True means one specific, checkable thing (#1736): **the line was readable back
    from the note at the moment this returned.** It used to mean "a `write()` syscall
    returned", which on 2026-09-27 was a claim about a line no reader ever saw —
    the 21:14 fleet-watchdog ERROR is in `~/lloyd-data/logs/server.err` and its note
    line is not in `~/obsidian/memory/2026-09-27.md`, was not in any committed state
    of that file, and produced neither of the two fallback warnings this contract
    promises, because the writer had already said True and the caller believes it.

    The scope limit, stated because the fix does not buy more than this: a read-back
    taken here can only see a mismatch that is TRUE AT RETURN TIME. If the loss is a
    later whole-file rewrite composed from an older snapshot — the note's mtime was
    21:24, ten minutes on, with content byte-identical to `HEAD`, which is that
    signature — this check returns True and the alarm is still gone. So the claim is
    "a returned True means the line was there when we returned", NOT "an alarm can no
    longer be lost". Which of the two mechanisms the 09-27 instance actually was is a
    CLOSED question, not an open one: #1736 settled it on 2026-10-20 as UNSOLVABLE on
    exhausted evidence — every route that could have distinguished a
    returned-truthy-without-landing from a later whole-file rewrite is gone, and no
    surviving instrument on this box can settle it retroactively. Treat it as decided
    (the decision being that the mechanism stays unknown), not as something still
    being waited on. What DOES witness these appends after the return is a second
    surface, added for exactly that gap (#1799): a confirmed append writes one row
    to `~/lloyd-data/alerts/daily-note-appends.jsonl`, and the `daily_note_appends`
    leg of the system health check re-reads the last 48 h of those rows and reports
    any line whose sha is no longer in its note. It witnesses appends made after it
    landed, so it was never able to reach the 2026-09-27 instance — and #1736 closed
    that retroactive half with the question, rather than leaving it pending behind
    this leg.
    (`~/obsidian/memory/audit/writes.jsonl` is still not this: it records only the
    `vault_write` route.)

    A mismatch is logged at ERROR, not WARNING, and the return value is the other
    half of it: `app.discord_notify._survive_the_dropped_alert` reads False and emits
    `the daily note refused the alert too; it exists only in this log line`, which is
    the warning whose absence above is half of how the incident stayed silent. The
    mismatch also files itself as one coalesced `[alerts] daily-note drop` backlog
    item (#1798) — see `_file_daily_note_mismatch`, which is where the choice of board
    and the reason it is not the Discord transport are written down.

    There is deliberately no marker or dedupe check here (#1727's triage: every
    producer already paces itself). `~/obsidian/memory/2026-09-27.md` carries 13
    same-shaped alert lines in one day, so a presence test used as a dedupe key would
    have dropped 12 legitimate re-fires; the read-back asks only whether THIS line is
    in the file, never whether one like it already was.

    The one writer of the `LLOYD_DAILY_NOTE_DIR` route. Two callers, one
    destination: `_append_fast_failure_alert` (#1209), which reached the daily note
    by deciding NOT to call `discord_alert` and said so in its docstring, and
    `app.discord_notify.discord_alert` (#1592), which applies that same conclusion
    to the alarms that were still routing themselves into a transport this box does
    not configure — five scheduler alarms whose only trace was a WARNING in a
    rotating log. A person reads this file; nobody reads that log.

    Never raises, and that is load-bearing rather than tidy: the caller is a
    scheduler tick or a run's failure path, and a note that could not be written
    must not change what the run record, the retry budget or the next tick says.
    Every failure is logged and returned as False — including the new verification,
    whose own re-open raising is the same False plus an ERROR log and never an
    exception into the tick.

    The `body` carries its own prose and its own reason, so every alarm in the
    note reads the way the fast-failure line already does: `- HH:MM %Z — …`,
    America/Los_Angeles like `app/post_capture._append_daily_note`, which is also
    what decides the filename. A note that does not exist yet gets the same
    OKF-conformant header that function gives a fresh one — `type` is required by
    `scripts/vault/validate_okf.py`, and a note whose first line came from an
    alert must not be a conformance violation on arrival. Since #1887 that header is
    not merely the same SHAPE but the same call: `app.daily_note.fresh_header`, one
    builder shared with `_append_daily_note` and the watchdog's `_vault_note`. This
    function used to hold a second, independent copy of the literal, which is how a
    third writer with no header at all went unnoticed.
    """
    from zoneinfo import ZoneInfo

    from app.daily_note import fresh_header

    try:
        now = datetime.datetime.now(ZoneInfo("America/Los_Angeles"))
        entry = f"\n- {now.strftime('%H:%M %Z')} — {body}\n"
        path = _daily_note_dir() / f"{now.strftime('%Y-%m-%d')}.md"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic, and off-tree: the note is created in the vault's `memory/`,
            # so a truncate-then-write is a half-written daily note to anything
            # reading the vault meanwhile (Obsidian, `agent-obsidian-sync`, the
            # nightly vault pass), and a temp left by a killed writer would be a
            # stray inside the vault, which has no `*.tmp` ignore rule.
            # `scratch_dir_for` sends the temp to the off-tree scratch dir for
            # exactly this case and `os.replace` joins them.
            atomic_write_text(
                path,
                fresh_header(now, now.strftime("%Y-%m-%d")) + entry,
                tmp_dir=scratch_dir_for(path),
            )
        else:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(entry)
        # Read-back (#1736): `write()` returning is not the line being in the file.
        # The whole note is re-read rather than a tail window — a live note is ~6 KB
        # (`~/obsidian/memory/2026-09-27.md` is 6,342 B carrying 13 alert lines plus
        # the session captures), so this costs one read of a file the function just
        # opened, and a substring test over it cannot lose a line to an offset. An
        # unreadable note counts as NOT delivered: an unverified alarm is not an
        # alarm, and the choice is only which log line it survives in.
        why = "it is absent from the file its write claimed to land it in"
        try:
            landed = entry in path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 — unverified is not delivered
            landed, why = False, f"the file could not be read back to check ({exc})"
        if not landed:
            logger.error("daily-note alert line is NOT confirmed in %s because %s — "
                         "the alarm reaches no file a person reads, only this log "
                         "line, and the caller is told to say so: %r",
                         path, why, entry.strip())
            # The second surface (#1798), and deliberately after the ERROR above: the
            # log line is the record that already existed, so a filing that raises must
            # not cost it, and `_file_daily_note_mismatch` catches its own exceptions
            # for the same reason. A successful append never gets here, so a normal
            # alert files nothing.
            _file_daily_note_mismatch(path, why, entry.strip())
            return False
        # Confirmed, so it gets a witness row (#1799). After the read-back, never
        # before it: a row for a line that never landed would make the delayed
        # check report a loss the writer itself caused, which is the alarm this
        # ledger exists to make credible.
        _witness_daily_note_append(path, entry, now)
        return True
    except Exception as exc:  # noqa: BLE001 — a note is never worth the run
        logger.warning("could not write a daily-note alert line: %s", exc)
        return False


def _fast_task_failure_seconds(path: Path, *,
                               max_seconds: float) -> Optional[float]:
    """This run record's duration, when it IS a sub-`max_seconds` task failure.

    `None` means "this record is not part of a fast-failure streak", which the
    caller reads as STOP LOOKING, not as "skip it and keep going" — the
    distinction is the whole meaning of `consecutive`, see
    `_fast_failure_streak`. Includes a record whose front matter cannot be read
    or which carries no numeric `duration_seconds`: a streak the reader cannot
    certify is not a streak, and guessing from the neighbour either way is what
    this helper exists to refuse.
    """
    try:
        parts = path.read_text(encoding="utf-8").split("---\n", 2)
        if len(parts) < 2:
            return None
        fm = yaml.safe_load(parts[1])
    except (OSError, ValueError):
        return None
    if not isinstance(fm, dict) or fm.get("status") != "failed":
        return None
    if str(fm.get("failure_kind") or "task") != "task":
        return None
    duration = fm.get("duration_seconds")
    if not isinstance(duration, (int, float)) or duration >= max_seconds:
        return None
    return float(duration)


def _fast_failure_streak(task_id, *, max_seconds: float = _FAST_FAILURE_ALERT_SECONDS,
                         limit: int = 12) -> list[float]:
    """Durations of this task's trailing run of sub-`max_seconds` failures.

    Oldest first, so the caller can print them as a sequence. Consecutive in the
    literal sense: the walk goes newest-record-first and STOPS at the first
    record that is not itself a sub-`max_seconds` `failure_kind: task` failure —
    a success, an `infra` failure, a slow failure, an unreadable record. The
    first cut of this reader collected only the qualifying records and then
    measured the tail of that filtered list, so `0.3s, 0.3s, SUCCESS, 0.3s` read
    as a streak of three and the alert said "consecutive" about a task that had
    succeeded in the middle of it. A filter cannot express "consecutive";
    stopping can, which is what `test_a_successful_run_between_two_fast_failures_
    does_not_alert` now pins.

    An `infra` failure breaks the streak for the same reason it does not count
    toward it: the 2026-09-01 eleven-hour empty-server window produced nothing
    but those, and its remedy is patience, not a look at the task file. What a
    run of them does change is the *sequence* — after an outage the clock starts
    again, so the alert speaks about failures that are all post-outage.

    Read off the run records rather than a counter kept somewhere: the only
    per-task counter that survives a restart is `failure_count` in the task
    file, which cannot distinguish three 0.3 s refusals from three 600 s
    timeouts — and the durations ARE the signal here, and are already on disk in
    the one place every run is recorded. Filenames are the order: a run id is
    `run_<task>_<UTC date>_<HHMMSS>` made at dispatch, so a lexical sort of the
    directory is a chronological one and needs no timestamp parsing to agree
    with itself. Newest-first up to `limit` records, so a weekly job's month of
    history costs one directory of ~17 small files.
    """
    task_dir = AUTONOMY_RUNS_DIR / str(task_id)
    if not task_dir.is_dir():
        return []
    try:
        paths = sorted(task_dir.glob("run_*.md"))
    except OSError:
        return []
    streak: list[float] = []
    for path in reversed(paths[-limit:]):
        duration = _fast_task_failure_seconds(path, max_seconds=max_seconds)
        if duration is None:
            break
        streak.append(duration)
    return list(reversed(streak))


def _append_fast_failure_alert(task: dict, task_id, durations: list[float]) -> bool:
    """Write the one line a fast-failing task never had. True if it landed.

    Deliberately NOT routed through `app.discord_notify.discord_alert`, which is
    what the disable alert further below calls. Why it was first written that way
    is history: before #1592 an unconfigured `discord_alert` only logged a warning
    and returned, so #85's disable alert "fired" and reached nobody. That is not
    live behaviour — since #1592 the unconfigured branch logs the warning and hands
    the message to `_survive_the_dropped_alert` (app/discord_notify.py:566-569),
    which appends it to today's daily note. The bypass stands on two reasons that
    hold whatever the transport is configured to do. Routing this line through
    `discord_alert` would deliver it as a "Scheduler alert not delivered" alarm
    line carrying an alarm title, and this line is not that: it is a fast-failure
    sentence naming the task, the streak and the durations, with the run directory
    at the end. And `append_daily_alert_line` is the shared writer on both routes,
    so the longer way buys nothing but a second title. The daily note is a surface
    that demonstrably works here: it is the file
    `app/post_capture._append_daily_note` appends session summaries to, on the same
    America/Los_Angeles date filename, so the line lands where a person already
    reads rather than where a webhook would.

    The prose is all that lives here now: the create-or-append it used to do
    inline is `append_daily_alert_line`, shared with the alarm route #1592 added
    to `discord_alert`, and the line that reaches the note is byte-for-byte what
    this function wrote before the split (the fast-failure nodes in
    `tests/test_autonomy_failure_alert.py` are what would catch it otherwise). The
    task id stays in this function's own failure log even though the shared writer
    is the one that knows why the write failed.

    A failure to write is logged and reported as False; it never propagates,
    because a note that could not be written must not change what the run record
    or the retry budget say.
    """
    name = str(task.get("name") or "").strip() or "unnamed task"
    listed = ", ".join(f"{d:.1f}s" for d in durations)
    if append_daily_alert_line(
            f"**Autonomy #{task_id} ({name}): {len(durations)} consecutive "
            f"failures under {_FAST_FAILURE_ALERT_SECONDS:.0f}s each ({listed}).** "
            f"A run that reached the engine takes minutes; these were refused "
            f"before any work — check `model:` and the engine route in the task "
            f"file. Details: autonomy-runs/{task_id}/"):
        return True
    logger.warning("Task #%s: could not write the fast-failure alert", task_id)
    return False


async def _record_failure(task: dict, task_id, run_id: str, started_at: str,
                          started_dt: datetime.datetime, *, summary: str, body: str,
                          kind: str = "task", extra: Optional[dict] = None,
                          alert: bool = True) -> dict:
    """Single failure path for run_task: run record, backoff, activity log, alert.

    `kind="task"` means the task itself failed (timeout, exception mid-run, an
    empty response after real work) and increments `failure_count`, escalating
    to `status: failed` at `max_retries`. `kind="infra"` means the model server
    hiccuped (fast empty response, connection error); it gets a flat cooldown
    and never counts toward the retry budget, so an outage can't disable the
    whole fleet — on 2026-09-01 every task returned empty for 11 hours straight.
    The infra path is bounded separately (#1085): `_INFRA_CEILING` consecutive
    infra failures inside one declared period rest the task until its next
    period starts, alert once, and clear themselves then. Never reclassify an
    infra failure as `task` to make it consume the budget — that is the
    fleet-wide disable this split exists to prevent.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    completed_at = now.isoformat()
    duration = (now - started_dt).total_seconds()

    # The count this run is charged under, computed BEFORE the record is
    # written so the record can carry it. Zero of 4,800 run records carried an
    # attempt number before #1086, so reading one file could not tell the 1st
    # try from the 3rd: #78's five runs on 2026-09-08/09 had to be reconstructed
    # by hand from five timestamps. An infra failure does not spend the budget
    # (see below), so it carries the unchanged count — the number the next task
    # failure will be counted against either way.
    failures = int(task.get("failure_count") or 0) + (1 if kind == "task" else 0)
    # Name the pre-images before anything else, so the record a person opens at
    # 03:00 says what is revertable and how. Reads the ledger's index; writes
    # nothing, and reverting is not this path's call to make (#963).
    ledger_extra, ledger_block = _change_ledger_note(
        str((extra or {}).get("session_id") or ""), run_id)
    if ledger_block:
        body = f"{body}\n\n{ledger_block}"
    record = _write_run_record(
        task_id=task_id, run_id=run_id, status="failed",
        started_at=started_at, completed_at=completed_at,
        duration_seconds=duration, summary=_failure_summary(summary), body=body,
        extra={**(extra or {}), **ledger_extra,
               "failure_kind": kind, "failure_count": failures},
    )

    max_retries = max_retries_budget(task)
    fields: dict = {"status": "up_next", "last_attempt": completed_at,
                    "updated": completed_at}
    disabled = False
    if kind == "task":
        fields["failure_count"] = failures
        if failures >= max_retries:
            fields["status"] = "failed"
            disabled = True

    # #1085: the ceiling on the infra path. `kind == "task"` above owns the
    # retry budget and `status: failed`; nothing here may touch either, because
    # "an outage must not disable the fleet" is the property `1d1bbb6` was
    # written for. What the infra path gets instead is its own persisted
    # counter and, at the ceiling, a rest of one declared period — a bound on
    # how often this task may re-dispatch, which the flat 600 s cooldown never
    # was (`_in_failure_cooldown` recomputes `n = max(1, 0) = 1` for a task
    # whose budget was never spent, so it re-answers the same 600 s forever).
    infra_ceiling_crossed = False
    if kind == "infra":
        infra_n = _next_infra_failure_count(task, now)
        if infra_n >= _INFRA_CEILING:
            infra_ceiling_crossed = True
            fields["infra_rest_until"] = (now + datetime.timedelta(
                seconds=_infra_rest_seconds(task, now))).isoformat()
            # Spent. The rest is the state now; a counter left reading 5 would
            # put the next single hiccup one step from a second rest, and clause
            # 4 is a self-resuming task, not a permanently twitchy one.
            infra_n = 0
        elif _parse_iso(task.get("infra_rest_until")) and not _in_infra_rest(task, now):
            # An already-expired rest is dropped, so the file never carries a
            # resume time that `next_run` contradicts. An UNEXPIRED one is left
            # exactly as found: a run invoked by hand while the task is resting
            # must not lift the rest.
            fields["infra_rest_until"] = None
        fields["infra_failure_count"] = infra_n

    if disabled:
        fields["next_run"] = None
    elif infra_ceiling_crossed:
        # ONE timestamp for both surfaces: the hold reads `infra_rest_until` and
        # the stall alarms read `next_run`, so two values here would be two
        # stories about when this task comes back.
        fields["next_run"] = fields["infra_rest_until"]
    else:
        cooldown = (_failure_cooldown_seconds({**task, **fields}) if kind == "task"
                    else float(_FAILURE_BACKOFF_BASE))
        fields["next_run"] = (now + datetime.timedelta(seconds=cooldown)).isoformat()
    _update_task_field(task_id, **fields)

    note = (f"Run {run_id} — FAILED ({kind}): {summary[:280]} "
            + _record_phrase(task_id, run_id, record is not None, style="full"))
    if disabled:
        note += (f" — DISABLED after {failures} consecutive failures; "
                 f"set status back to up_next to re-enable")
    if infra_ceiling_crossed:
        note += (f" — INFRA CEILING: {_INFRA_CEILING} consecutive infra failures in one "
                 f"declared period, resting until {fields['infra_rest_until']}. Resumes "
                 f"by itself then; the retry budget is untouched, so nobody has to "
                 f"re-enable it")
    _append_activity_log(task_id, note)

    # The sub-30s streak gets one line in today's daily note (#1209), written
    # here rather than at the disable below because the two are different facts:
    # a task with `max_retries: 10` can burn three refusals and still be
    # retrying, and a task with `max_retries: 1` disables on its FIRST fast
    # failure — waiting for the disable to say anything would have kept #85's
    # first two refusals silent. `alert` gates both transports together: a
    # caller that says do-not-notify-this-failure means it for the note too.
    #
    # Computed after the record above, so this run's own duration is in the
    # streak it is counted as.
    if kind == "task" and alert:
        streak = _fast_failure_streak(task_id)
        # Exactly the threshold, never "threshold or more": a fourth and fifth
        # fast failure of the same streak must not append a fourth identical line
        # to the same note. One line per streak is what "exactly one alert line"
        # asks for, and the streak length is the only thing that can tell the
        # third failure from the fourth.
        if len(streak) == _FAST_FAILURE_ALERT_STREAK:
            if _append_fast_failure_alert(task, task_id, streak):
                logger.error("Task #%s: %d consecutive failures under %.0fs (%s) — "
                             "alerted in today's daily note", task_id, len(streak),
                             _FAST_FAILURE_ALERT_SECONDS,
                             ", ".join(f"{d:.1f}s" for d in streak))

    if disabled and alert:
        try:
            from app.discord_notify import discord_alert
            await discord_alert(
                f"Autonomy task #{task_id} ({task.get('name')}) disabled after "
                f"{failures} consecutive failures. Last: {_failure_summary(summary)}"
            )
        except Exception as e:
            logger.warning("Alert dispatch failed for task #%s: %s", task_id, e)

    # Exactly one message per crossing, from the same seam as the disable alert
    # the infra path could never reach (`disabled` is only ever True for
    # `kind == "task"`, which is why a 600 s loop ran silently for three weeks).
    # One, not one-per-failure-afterwards: the counter is zeroed by the crossing
    # and nothing dispatches during the rest, so the next message here is the
    # next crossing. `alert` gates it with the same flag the disable uses.
    #
    # The cadence that buys, stated so nobody mistakes it for silence. A crossing
    # needs 5 failures and consecutive dispatches are at least
    # `_FAILURE_BACKOFF_BASE` apart (both `next_run` and `_in_failure_cooldown`
    # floor there), so two crossings for one task cannot come closer than
    # 4 x 600 s of failures plus the rest between them — about one message an
    # hour even for the loudest possible talker, an `every 15 min` task whose
    # rest is only its own 900 s period, and far less for anything slower. The
    # whole infra corpus on this box is 8 records across 5 days, so the observed
    # rate is orders under that bound.
    if infra_ceiling_crossed and alert:
        try:
            from app.discord_notify import discord_alert
            await discord_alert(
                f"Autonomy task #{task_id} ({task.get('name')}) hit the infra "
                f"ceiling: {_INFRA_CEILING} consecutive infra-classified failures "
                f"inside one declared period. Resting until "
                f"{fields['infra_rest_until']}, and resuming by itself then — its "
                f"retry budget is untouched ({failures}/{max_retries}), because an "
                f"outage must not disable a schedule. Last: {_failure_summary(summary)}"
            )
        except Exception as e:
            logger.warning("Infra-ceiling alert dispatch failed for task #%s: %s",
                           task_id, e)

    logger.error("Task #%s failed (%s, %d/%d): %s", task_id, kind, failures,
                 max_retries, _failure_summary(summary))
    failed = {
        "success": False, "status": "failed", "task_id": task_id, "run_id": run_id,
        "error": summary, "duration_seconds": round(duration, 1),
        "failure_kind": kind, "disabled": disabled,
        "meta": {**(extra or {}), "failure_kind": kind, "disabled": disabled},
    }
    # A failed pilot run still gets a bundle — an empty one, which the verifier
    # records as "nothing this run asserted was checked". Silence in the ledger
    # would look like an un-piloted task, and the pilot's own coverage would be
    # the first thing nobody could measure.
    if _evidence_pilot(task_id):
        failed["claims"] = []
    return failed


# Who asked for a run, stamped on its run record as `trigger` (#1437). On
# 2026-09-23 #38 and #56 ran at 14:25-14:31Z, outside their windows, and that
# slip pinned both nightly chains for two cycles — yet 0 of 43 run records
# carried any field saying who dispatched them, so the event the damage traces
# to could not be attributed. Callers name themselves with `run_trigger(...)`;
# a call that does not is recorded `direct`. `in_window` says whether the local
# hour sat inside the task's `preferred_hours` when the run started (absent for
# a task with no window): an out-of-window run is the one that re-anchors
# `last_run` and moves the chain, so it is the one worth finding.
RUN_TRIGGER: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "autonomy_run_trigger", default=None)
_ACTIVE_RUN: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "autonomy_active_run", default=None)

# How old the queue row was when the pool claimed it, recorded on the run as
# `queue_age_seconds` (#4035). The worker pool binds it around a claimed job the
# way it binds `current_run_sessions` — a per-source hand-off would mean seventeen
# executors each remembering to pass the number on, and `trigger` (#1437) is what
# that bargain produced: 0 of 43 run records carried a field naming what dispatched
# them, on a slip that pinned two nightly chains for two cycles.
#
# The number is `claimed_at - enqueued_at`, whole seconds, and a run that was not
# dispatched from a queue row leaves it ABSENT rather than writing a 0. That
# distinction is the whole content of the field: a `person` hold of 2026-11-10 left
# task #38's row claimed 24 h 22 m after it was enqueued — older than the task's own
# `frequency: daily` period — so the 2026-11-10 nightly cycle executed on
# 2026-11-11, and its report's headline had to bound a `data_range` by today's clock
# while the dispatch intent was yesterday's. Nothing else on the record said so.
#
# `in_window` above is NOT this and must not be read as this: it is a
# `preferred_hours` test on the local hour the run started, so a row claimed the
# instant it was enqueued can be `in_window: false`, and a row two days stale can be
# `in_window: true`. Two unrelated reasons a run happened when it happened.
RUN_QUEUE_AGE: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar(
    "autonomy_run_queue_age", default=None)



def max_retries_budget(task: dict) -> int:
    """The consecutive-failure budget `_record_failure` will apply to `task`.

    One computation for one number, read by the scheduler AND by both read
    projections (`app/routers/autonomy.py::_autonomy_parse` for
    `GET /api/autonomy/tasks`, which is what Mission Control renders, and
    `agent_mcp/autonomy.py::_parse_task_file` for `autonomy_tasks` /
    `autonomy_get_task`). Before #2640 each of those two projections defaulted the
    field to a literal 3 of its own while this module retired a key-less task at
    `_DEFAULT_MAX_RETRIES`, so on a task file carrying no `max_retries:` key (five
    of them when #2640 landed, 2026-10-13) the budget a person read was not the
    budget that disabled the task, wrong in the direction that handed it two extra
    failures. Now a file omitting the key is retired at `_DEFAULT_MAX_RETRIES` and
    shows that number on both read surfaces.

    Nothing about retirement moves: a file declaring `max_retries: N` is still
    disabled at N, one omitting the key still at `_DEFAULT_MAX_RETRIES`. Only the
    two fallbacks changed, from a re-typed literal to this function, which reads
    the constant at call time — so a later change to the constant is reflected on
    both surfaces with no further edit.
    `tests/test_autonomy_fallback_field_parity.py` pins that property, and
    `tests/test_autonomy_failure_alert.py` pins the retirement halves.

    A falsy declared value is the scheduler's case, not a display nicety:
    `int(0 or _DEFAULT_MAX_RETRIES)` is `_DEFAULT_MAX_RETRIES`, and the projection
    now says exactly what the recorder will do.

    Placed here, inside the failure-accounting block rather than beside the
    constant at the top of the module: live prose in
    `architecture/autonomy-jobs.md` and three nodes in
    `tests/test_autonomy_jobs_doc_claims.py` cite `app/autonomy.py` lines by
    number, and an insertion next to `_DEFAULT_MAX_RETRIES` moves every one of
    them out from under the symbol it names. That drift is priced in this repo —
    which is itself the finding #2640 leaves behind.
    """
    return int(task.get("max_retries") or _DEFAULT_MAX_RETRIES)


async def charge_death_without_verdict(task_id, exc: BaseException, *,
                                       run_id: str, started_at: str) -> dict:
    """Charge the task file for a death that never reached a verdict (#2037).

    `run_task` records its own failures, and the pool's `except Exception` arm
    records the run row for everything else. Before #2037 those two surfaces
    covered every death EXCEPT one shape: an exception escaping before `run_task`
    ever wrote one. Three routes in, all measured — `scheduled_task.execute()`'s
    three opening imports outside any try (`run_task`, `run_trigger`,
    `_discord_notify_task_complete`; the third is task #74's `ModuleNotFoundError`
    of 2026-09-29), the ~270 lines of `run_task` before its first
    failure-recording `try`, and the source's own `RuntimeError: model server …
    unhealthy — deferring task` after the 90 s health wait. Such a run wrote a
    `runs` row and nothing else: no `failure_count`, no cooldown, no alert. Task
    #74 measured 41 failed rows behind 14 queue rows in 27 minutes with
    `failure_count: 0` and `max_retries: 3` in its file, and stopped only when the
    pool's poison sweep took the queue row — and the sweep cannot bound a TASK,
    because `mark_failed` NULLs the dedup key when it poisons and the next poll
    hands that key to a fresh row.

    The charge is `_record_failure`, chosen over a hand-rolled `failure_count += 1`
    on purpose: that function is where the retry budget, the backoff, the
    `status: failed` retirement, the run record, the Activity Log line and every
    alert live. Routing an unrecorded death through it is what makes the loop stop
    AND makes it say so — an import death is sub-second, so three of them inherit
    the `_fast_failure_streak` alert rather than needing a new transport (#1085).

    It is also why the kind here is `_failure_kind_of` and not a flat `task`: an
    infra-shaped exception CAN escape this far (the health-wait raise is one), and
    charging it as the task's own would spend a retry budget on an outage — the
    exact reclassification `_record_failure`'s own docstring forbids. This function
    therefore changes no classification policy, `_INFRA_CEILING` and
    `_INFRA_EXC_NAMES` included; it only stops the unclassifiable death from being
    free.

    Returns `{"failure_kind": …, "task_budget_charged": bool}` for the pool to
    stamp onto the run row, and never raises: a charge that cannot be written must
    not replace the exception the pool is already handling with one nobody asked
    about.
    """
    kind = _failure_kind_of(exc)
    out: dict = {"failure_kind": kind, "task_budget_charged": False}
    try:
        path = _find_task_file(task_id)
        task = _parse_task_file(path) if path else None
        if not isinstance(task, dict):
            logger.error("Task #%s: a death escaped with no readable task file, so "
                         "%s spent no retry budget — the queue row is the only "
                         "record this run ever made", task_id, type(exc).__name__)
            return out
        started_dt = _parse_iso(started_at) or datetime.datetime.now(
            datetime.timezone.utc)
        error_msg = f"{type(exc).__name__}: {exc}"
        await _record_failure(
            task, task_id, run_id, started_at, started_dt,
            summary=error_msg,
            body=("## Error before the task ran\n\n"
                  f"```\n{error_msg}\n```\n\n"
                  "Raised outside `run_task`, so this run never reached the engine "
                  "and wrote no verdict of its own; the pool charged it here, on "
                  f"the `kind={kind}` path `_failure_kind_of` chose."),
            kind=kind,
            extra={"exception": type(exc).__name__, "unrecorded_death": True})
        out["task_budget_charged"] = True
    except Exception as charge_exc:  # noqa: BLE001 — the death must survive this
        logger.error("Task #%s: charging the retry budget for an unrecorded death "
                     "itself failed (%s: %s); the queue row still stands",
                     task_id, type(charge_exc).__name__, charge_exc)
    return out


@contextlib.contextmanager
def run_trigger(name: str):
    """`with run_trigger("scheduler"): await run_task(...)` — names the caller."""
    token = RUN_TRIGGER.set(name)
    try:
        yield
    finally:
        RUN_TRIGGER.reset(token)


def _records_trigger(fn):
    """Scope the run's dispatch context to exactly one `run_task` call.

    Both keys here describe HOW the run got here, not what it did: `trigger` names
    who asked, and `queue_age_seconds` how long the queue row it came from had been
    waiting (`RUN_QUEUE_AGE`, #4035). A `None` age is filtered out by
    `_write_run_record`, so a run with no queue row publishes no key instead of a 0
    that would read as an instant claim. `run_task` adds `in_window` to this same dict
    afterwards, and only under its `_effective_preferred_hours(task)` guard, so a task
    with no `preferred_hours` publishes no `in_window` at all; and the record's keys
    come out sorted, because `_write_run_record` renders the front matter with
    `yaml.dump`. Nothing here is positional — the three are read by name.
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        token = _ACTIVE_RUN.set({"trigger": RUN_TRIGGER.get() or "direct",
                                 "queue_age_seconds": RUN_QUEUE_AGE.get()})
        try:
            return await fn(*args, **kwargs)
        finally:
            _ACTIVE_RUN.reset(token)
    return wrapper


def _stamp_session_start_cwd(session_id: str, task_id) -> str | None:
    """Record where this run's session's Bash starts when it names no directory.

    Why it belongs beside this mint and not the worker one: a scheduled autonomy turn
    never passes through `workers.sources._common.new_worker_session`. The pool's
    `scheduled-task` source hands the job straight to `run_task`
    (`workers/sources/scheduled_task.py:407`), and `run_task` mints its own session two
    lines below with `platform="autonomy"`. So a stamp on the worker mint covers every
    worker source and none of the 221 `platform: autonomy` session records on this box —
    among them `20260930_010013_autonomy_80fe`, the nightly uptake probe whose
    unmeasured `eval/uptake/classifier-report.json` landed in the tracked tree and
    started this item (#1906).

    The value lands in the session's own record, the one key
    `agent_mcp/builtin_bash.py::_start_cwd` reads, because that tool resolves a session
    and not a spawn: nothing has to be threaded through the harness to get it there.
    `app.session_cwd.stamp_new_session` refuses a directory inside the live checkout and
    refuses to mint a session record of its own, so this is a no-op on a run whose
    `create_session` failed rather than a half-written record — and it swallows its own
    failure, which is why the log line below fires on the returned None instead of
    around an exception: a run that silently kept the server's cwd is the case this
    item's writer was never able to be found for.

    Returns the recorded directory, or None. A run never fails over its start directory:
    without one the turn keeps today's behaviour (it inherits the server's cwd), which
    is the bug this is closing but not a reason to lose the task's output.
    """
    from app import session_cwd
    written = session_cwd.stamp_new_session(session_id)
    if written is None:
        logger.warning("Task #%s: recorded no start cwd for %s; its Bash inherits "
                       "the server's directory", task_id, session_id)
    return written


#: Marker line a monitoring script prints so its own exit code can survive the
#: agent turn it ran inside (#2619). `scripts/memory/knowledge-health-report.py`
#: is the first emitter: this box raised its alarm every night from 2026-10-10
#: to 2026-10-12 while `workers.db` recorded `status: success` beside every one
#: of them — the runner records the TURN's verdict, and the skill's own
#: invocation (`... 2>&1 | tail -80; echo EXIT=$?`) hides the script's exit even
#: from the shell. `_SILENT_FAILURE_PATTERNS` cannot cover this: it greps the
#: agent's PROSE for "exit code N", and on those three nights the prose never
#: mentioned the alarm, so `silent_failure_indicators` was 0. Scanning TOOL
#: RESULTS instead turns the line into `meta_json.script_alarm` on the run row,
#: which is what /api/autonomy/health counts and the watchdog prints. The
#: emitter prints the line to stdout AND stderr so a `| tail -N` keeps it.
#:
#: The home is deliberate: it sits below `EVIDENCE_PILOT_TASK_IDS`, the deepest
#: `architecture/*.md` citation into this file, because an insert above any of
#: the eight graded anchors moves every one of them off the definition its
#: sentence means (#2605: re-point a citation by the cited line's TEXT, never by
#: adding the diff's delta). Do not tidy it up next to its near-neighbour
#: `_SILENT_FAILURE_PATTERNS` — that costs eight doc anchors to save a scroll.
EXIT_SENTINEL_RE = re.compile(
    r"^LLOYD_SCRIPT_EXIT:\s+(\S+)\s+exit=([1-9]\d*)\s*$", re.MULTILINE)


def _scan_exit_sentinels(content: str) -> dict[str, int]:
    """{script: nonzero_exit} for sentinel lines in one tool result, {} for none.

    Nonzero only, deliberately: `exit=0` is every healthy run of every emitter,
    and recording it would make the marker mean "a script ran" instead of the
    one thing it exists to say — "a script is red".
    """
    return {script: int(code)
            for script, code in EXIT_SENTINEL_RE.findall(content or "")}


@_records_trigger
async def run_task(task_id, *, max_duration: int | None = None) -> dict:
    """Execute a single autonomy task via Claude Agent SDK."""
    path = _find_task_file(task_id)
    if not path:
        return {"success": False, "error": f"Task #{task_id} not found"}

    task = _parse_task_file(path)
    if not task:
        return {"success": False, "error": f"Failed to parse task #{task_id}"}
    active = _ACTIVE_RUN.get()
    if active is not None and _effective_preferred_hours(task):
        active["in_window"] = _is_preferred_hour(task)

    skill_name = str(task.get("skill_name", "") or "").strip()
    # Backward compat: if skill_name is empty but skill_path exists (old format), use it
    skill_path = str(task.get("skill_path", "") or "").strip() if not skill_name else ""

    if skill_name:
        skill_content = _load_skill_content(skill_name)
        if not skill_content:
            return {"success": False, "error": f"Skill not found: {skill_name}"}
    elif skill_path:
        skill_content = _load_skill_content(skill_path)
        if not skill_content:
            return {"success": False, "error": f"Skill not found: {skill_path}"}
    else:
        return {"success": False, "error": f"Task #{task_id} has no skill_name or skill_path"}

    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    run_id = f"run_{task_id}_{now.strftime('%Y%m%d_%H%M%S')}"
    # Every background run is recorded. This path used to leave nothing at
    # all — no transcript, no event log, no session — so the record of what a
    # scheduled task did was a 200-character summary, and on 2026-09-10 a task
    # could be neither confirmed nor cleared as the cause of a vault wipe
    # because its tool calls had never been written down.
    #
    # Recording is not observation: the session is created with Inner Voice
    # OFF unless the task asks for it, because the observer runs on the
    # primary and costs a goal-extraction call per turn, while the transcript
    # costs a few file appends.
    from app.sessions_io import create_session, new_background_session_id
    session_id = new_background_session_id("autonomy")

    # Refuse to start a second copy of a run that is already going. `_is_task_due`
    # never checked status and the manual/MCP entry points skip due-checks
    # entirely, so two runs of #38 once started 9 seconds apart and interleaved.
    if str(task.get("status", "")).strip() == "in_progress":
        updated = _parse_iso(task.get("updated"))
        stale_after = int(task.get("timeout_seconds") or 1800)
        if updated and (now - updated).total_seconds() < stale_after:
            msg = (f"Task #{task_id} is already in_progress (since "
                   f"{updated.isoformat()}); not starting a second run")
            logger.info("%s", msg)
            return {"success": False, "skipped": True, "status": "skipped",
                    "task_id": task_id, "error": msg}

    # Resolve the model, then refuse a dispatch whose `model:` names no slot the
    # engine has (#1209) — and refuse it HERE, above the `in_progress` flip, so a
    # refusal leaves the task file exactly as it was found. Below the flip the
    # refusal would strand the row at `in_progress` until the stale-run window
    # expired, which is a second bug wearing the first one's clothes.
    task_model = _resolve_task_model(task_id, task)
    refusal = _model_dispatch_refusal(task_id, task_model)
    if refusal:
        logger.error("%s", refusal)
        _record_model_refusal(task_id, task_model, refusal)
        # `skipped`, not `failed`: no run happened, so nothing may be charged
        # against the retry budget, and `failed` here would let one typo in one
        # field disable a schedule — the exact outcome this check exists to stop.
        # `skipped` carries the text because the queue's `normalize_result`
        # honours a bare `skipped` key as both the status and the summary, so the
        # board row reads as a refusal that names its reason.
        return {"success": False, "status": "skipped", "skipped": refusal,
                "task_id": task_id, "error": refusal,
                "refusal": "unconfigured_model"}

    _update_task_field(task_id, status="in_progress", updated=now_iso)
    # #5029 monitor mode: a declared cheap source runs BEFORE any session exists.
    # Unchanged → a `no_change` success and no model; failed → a task failure that
    # leaves the stored hash alone; changed → its diff is appended to the prompt.
    from app import autonomy_monitor
    try:
        monitor = await autonomy_monitor.check(task, run_id=run_id, now=now)
    except Exception as exc:  # noqa: BLE001 — a broken check is a failed source
        logger.exception("Task #%s: monitor check raised", task_id)
        monitor = autonomy_monitor.MonitorOutcome(
            ok=False, kind=str((autonomy_monitor.declared_source(task) or ("?",))[0]),
            error=f"monitor check raised {type(exc).__name__}: {exc}")
    if monitor is not None and not monitor.ok:
        return await _record_failure(
            task, task_id, run_id, now_iso, now,
            summary=f"monitor source failed: {monitor.error}",
            body=(f"## Monitor source failed\n\n{monitor.error}\n\nAn error, never a "
                  "change: the stored hash is untouched and no session was opened."),
            kind="task", extra=monitor.meta())
    if monitor is not None and not monitor.changed:
        return autonomy_monitor.record_no_change(task, task_id, run_id, now_iso, now,
                                                 monitor)
    if monitor is not None and max_duration:
        # The check spent part of the pool's cap; the session gets what is left.
        max_duration = max(1, int(max_duration - monitor.seconds))
    prompt = _build_task_prompt(task, skill_content)
    # #624: this route splices the whole SKILL.md in, uncapped, for the run —
    # the one where a shorter body is a real saving, so it is the one measured.
    from app.harness.skill_dispatch import ROUTE_AUTONOMY_TASK
    from app.skill_embed import record_skill_embed
    record_skill_embed(session_id, route=ROUTE_AUTONOMY_TASK,
                       skill=skill_name or skill_path, turn_id=run_id,
                       embedded_chars=len(skill_content),
                       source_chars=len(skill_content))
    # Appended payload only — see `_evidence_prompt` for the cache reasoning.
    prompt += _evidence_prompt(task_id)
    if monitor is not None and monitor.context_block:
        prompt += "\n\n" + monitor.context_block

    model_env = _get_model_env(task_model)
    declared_timeout = int(task.get("timeout_seconds") or 1800)
    timeout = declared_timeout
    if max_duration:
        # Stay strictly under the caller's cap. When the two were equal the POOL
        # timer won, cancelling this coroutine before its own handler could run:
        # no run record, no activity-log line, task left in_progress on disk.
        timeout = max(60, min(declared_timeout, int(max_duration) - _POOL_TIMEOUT_MARGIN))
        if declared_timeout > timeout:
            logger.warning(
                "Task #%s timeout_seconds=%ds exceeds the caller cap %ds; using %ds",
                task_id, declared_timeout, max_duration, timeout)

    logger.info("Running task #%s: %s (model=%s, timeout=%ds)",
                task_id, task.get("name"), task_model, timeout)
    task_inner_voice = _task_inner_voice(task)
    try:
        await asyncio.to_thread(lambda: create_session(  # off the loop (#5033)
            session_id, platform="autonomy", model=task_model,
            title=f"#{task_id} {str(task.get('name') or '').strip()}"[:80],
            source=f"autonomy-task:{task_id}",
            inner_voice=task_inner_voice,
            preview=str(task.get("description") or task.get("name") or ""),
        ))
        # #1906, immediately after the record exists — `stamp` reads and rewrites that
        # JSON, so a record never created is a silent no-op; a failure here is its own
        # log line, not the "could not create its session" one below. Both writes run
        # off the event loop: #5033's guard flagged this mint (132 calls in tests).
        await asyncio.to_thread(lambda: _stamp_session_start_cwd(session_id, task_id))
    except Exception as exc:  # noqa: BLE001 — a record is not the run
        logger.warning("Task #%s: could not create its session %s: %s",
                       task_id, session_id, exc)
    started_at = now_iso
    # Capture tool/script failures that happen INSIDE the run (e.g. a Bash command
    # exiting non-zero). The harness returns these to the model as tool_results with
    # is_error=True rather than raising, so without this they never reach the run
    # record. Defined before the try so the except path can reference it safely.
    tool_errors: list[str] = []
    # How many tool results came back WITHOUT `is_error`. `tool_errors` alone
    # cannot answer the question #4920 asks — "did the surface ever answer?" —
    # because a run with two dead-server refusals and one working Bash reads the
    # same as one with two refusals and nothing else. Declared with `tool_errors`
    # so the pair is never one measurement and a stale half.
    tool_results_succeeded = 0
    # #2619: alarms observed in this turn's tool results, {script: exit_code}.
    script_alarms: dict[str, int] = {}
    # Declared out here so the `finally` at the bottom can always close it,
    # including when the run fails before the observer is attached.
    iv_state = None
    # #2670: this turn's compiled capability ceiling and the tool names it
    # actually reached for. Both declared before the try so the `finally` can
    # write the one shadow row whatever the exit path — a run that times out or
    # raises is exactly the run whose tool use the enforcement denominator needs.
    # None until the ceiling compiles, and the ledger stays silent for a run that
    # never got as far as a tool surface (it dispatched no turn, so it is not a
    # missing measurement — see `TurnSurface.witness` for the denominator rule).
    ceiling_surface = None
    called_tool_names: list[str] = []

    try:
        from app.harness import run_query, RunOptions
        from app.harness.mcp_pool import DEFAULT_LLOYD_MCP_SERVERS
        from app.mcp_discovery import _get_disallowed_tools, _get_harness_kwargs
        from app.prompt_builder import build_system_prompt

        # `session_id` (#1879) is the run's own, minted at the top of this
        # function and already carried down to `RunOptions`. Without it the
        # builder skips `note_components` — that call sits inside its
        # `if session_id:` block — so every `stream_chat` line the run sent read
        # `components_captured: "unrecorded"` and the nightly prompt-diff
        # consumer could see none of its prompt parts: 13 of the 29 unrecorded
        # sessions on 2026-09-30 were autonomy runs.
        system_prompt = build_system_prompt(platform="autonomy",
                                            session_id=session_id)

        config = yaml.safe_load((LLOYD_HOME / "config.yaml").read_text()) or {}
        # Resolve the tool surface through the same helpers the chat and voice
        # routers use (app/routers/messages.py:1243). Two things were wrong
        # with building it here by hand:
        #
        #   * the raw yaml.safe_load bypassed ${VAR} expansion and
        #     data/tool_overrides.yaml — the same defect the 2026-09-04 review
        #     fixed in builtin_task, in a second location;
        #   * tool_search kwargs were never passed, so tool_search_baseline
        #     stayed empty and the harness fell back to _DEFAULT_BASELINE_TOOLS
        #     (Bash, Read, Write, Edit, Grep, Glob, Task). Every autonomy run
        #     therefore had Bash permanently visible while http_search and
        #     http_fetch sat behind a ToolSearch round-trip — and the nightly
        #     research jobs are what generate the trajectories the skill miner
        #     learns from, so the bias fed itself.
        disallowed_tools = _get_disallowed_tools()

        # #534 — this is a SECOND dispatch path, not the worker one: run_task
        # builds its own RunOptions, so gating `_worker_run_options` alone
        # would have left every scheduled task running ungated. Re-validating
        # here matters because the manual and HTTP entry points skip the
        # scheduler's load-time check entirely.
        from app.harness import HookRegistry
        from app.harness.safety import install_default_safety_hook
        from app.harness.policy import (
            GRANT_MINT_TOOL, GrantError, default_store, install_policy_hook,
            sync_task_grants, validate_task_grants,
        )

        grant_scope = f"autonomy-task:{task_id}"
        _, _errors = validate_task_grants(task.get("grants"))
        if _errors:
            return {"success": False, "task_id": task_id,
                    "error": f"Task #{task_id} declares an unreadable grants: "
                             f"block; refusing to run ungated: "
                             + "; ".join(_errors)}
        try:
            # #2313: called unconditionally, where this used to read
            # `if _specs:`. That guard skipped the whole call for exactly the
            # task that needs it: a file whose `grants:` block was deleted
            # declares nothing, so nothing ever revisited the row that block
            # minted and it stayed live to its own expiry — `authority_grants`
            # id 1 is that row, the #68 re-arm authority #2093 took out of
            # #40's file on 2026-10-06 and which still answered for
            # `{"id": 68, "status": "up_next"}` with the file silent. With
            # nothing declared `sync_task_grants` mints nothing and runs only
            # its withdrawal pass, loudly, once per withdrawn row.
            _new = sync_task_grants(default_store(), task_id=task_id,
                                    scope=grant_scope,
                                    grants=task.get("grants"))
            if _new:
                logger.info("Task #%s: materialized %d declared grant(s)",
                            task_id, _new)
        except (GrantError, OSError) as e:
            return {"success": False, "task_id": task_id,
                    "error": f"Task #{task_id} could not materialize its "
                             f"grants: {e}"}

        disallowed_tools = list(disallowed_tools) + [
            GRANT_MINT_TOOL, f"mcp__lloyd-mcp__{GRANT_MINT_TOOL}"]

        task_hooks = HookRegistry()
        # #4129 arms the destructive-Bash floor here, above `install_policy_hook`
        # so the catastrophic lane answers first, as `turn_options.py` orders it.
        # The same call brings #1136's content gate, armed with this task's own
        # scope: a scheduled run has no reviewer, and no autonomy entry point
        # binds `policy.current_scope`. It replaces this file's own gate arm.
        install_default_safety_hook(task_hooks, scope=grant_scope)
        # The credential-read deny (#3524, armed for every source by #3949, and on
        # THIS builder by #4726). `run_task` is the executor the `scheduled-task`
        # source hands every scheduled job to — and the manual `/api/autonomy/run`
        # route and the `autonomy_run_task` tool reach the same lines — so until this
        # call existed, the turns whose identity is `autonomy-task:<id>` were the one
        # recorded turn shape on this box with no read hook at all: `Read` has no path
        # policy of its own (`agent_mcp/builtin_fs.py::_read` checks only
        # absolute/exists/not-a-directory), the ceiling does not cover it either
        # because the compiled `scheduled-task` envelope CONTAINS `Read`, `Grep` and
        # `Glob`, and #3949's own docstring names this exact population as the reason
        # it armed the deny for every source. `grant_scope` is what the deny is armed
        # with because it is the identity this turn is recorded under — `create_session`
        # above writes the same string into the session row's `source` — and it is the
        # same string the floor, the grant gate and the content gate answer for.
        # `secret_read_deny.carve_out_roots` keys only on
        # `capabilities.UNTRUSTED_INGEST_SOURCES`, which this scope is not in, so the
        # turn keeps `CREDENTIAL_CARVE_OUT_LABELS` exactly as an attended turn does;
        # whether an unattended run should lose them is the ruling owed on #4726, not a
        # decision this line makes. Ordered after the floor and before the grant gate
        # so the catastrophic lane still answers first, as `turn_options.py` orders it.
        from app.harness.secret_read_deny import install_secret_read_deny
        install_secret_read_deny(task_hooks, source=grant_scope)
        install_policy_hook(task_hooks, scope=grant_scope)
        # The deterministic senses (stall rescue, repetition, failure
        # payloads), which the observer's opt-in used to gate. The session and
        # turn ids are read off the options the loop binds.
        from app.harness.turn_guards import install_turn_guards
        install_turn_guards(task_hooks, platform="autonomy",
                            source=str(task.get("name") or ""))

        # #2670: the declared `scheduled-task` ceiling, compiled through the
        # fleet's one compile point (`app.harness.capabilities.envelope_for`) and
        # widened by this job's OWN live grant rows — read through
        # `capabilities.live_grant_names(default_store(), grant_scope)`, after
        # `sync_task_grants` materialized the ones its file declares. The scope is
        # the same string `install_policy_hook` takes and the floor hands the
        # content gate, so the ceiling, the grant gate and the content gate all
        # answer for one identity rather than three spellings of it.
        #
        # Shadow mode — the default, and what ships — leaves `allowed_tools` as
        # None, which is what the harness means by "no allow-list": the dispatch
        # set stays the deny floor built above, byte for byte, so no scheduled
        # task loses a tool in this commit. What the ceiling WOULD have refused is
        # recorded in the `finally` at the bottom instead, and enforcement is a
        # later commit that the recorded rows license.
        from app.scheduled_ceiling import compile_surface
        ceiling_surface = compile_surface(
            grant_scope=grant_scope, task_id=task_id,
            disallowed_tools=disallowed_tools)

        # ONE number for the cap and for the warning about the cap. The harness
        # stops the run at `max_turns` (`app/harness/loop.py`), and the anchor
        # below counts down to it; read twice, the two drift and the warning
        # arrives at an iteration the run never reaches. The task's own
        # frontmatter decides that one number; `agent.max_turns` is both its
        # fallback and its floor, so a task that declares nothing is built
        # exactly as it was before this line existed (#823).
        global_max_turns = int(config.get("agent", {}).get("max_turns", 60))
        max_turns = _resolve_task_max_turns(task, global_max_turns)

        options = RunOptions(
            model=task_model,
            base_url=model_env.get("ANTHROPIC_BASE_URL", "http://127.0.0.1:8096"),
            system_prompt=system_prompt,
            max_turns=max_turns,
            mcp_servers=DEFAULT_LLOYD_MCP_SERVERS,
            disallowed_tools=disallowed_tools,
            # #2670: the declared ceiling for this source, or None in shadow mode.
            # Not the deny floor re-spelled — `disallowed_tools` above is unchanged
            # by this line and stays the layer that refuses the grant-mint tool and
            # whatever the operator switched off. `enforce` mode puts the compiled
            # envelope here; `shadow` puts None here, and None is the value this
            # field had before the line existed, so a shadow turn's dispatch set is
            # today's set. The one thing that changed in shadow is that the ceiling
            # is now COMPILED at all, which is what makes the ledger row writable.
            allowed_tools=ceiling_surface.allowed_tools,
            # A scheduled task has nobody at Mission Control; see
            # agent_mcp.annotations.hidden_on_surface.
            surface="worker",
            priority=1,
            hooks=task_hooks,
            state_anchor=_build_task_anchor(timeout, max_turns),
            # Both, and both for a concrete reason. `session_id` routes this
            # run's tool-result spills under its own session instead of the
            # process-wide default; `turn_id` is what switches on the per-turn
            # change ledger (`agent_mcp/_change_ledger.py`), so a scheduled
            # task's file writes now leave pre-images and are revertable. An
            # unattended run is the one that most needs an undo, and it was
            # the only path that had none.
            session_id=session_id,
            turn_id=run_id,
            # D4: the scope `task_hooks` was armed with, so a Task child
            # re-arms the same gate. Explicit because the manual and HTTP
            # entry points run outside the pool's `current_scope`.
            grant_scope=grant_scope,
            **_get_harness_kwargs(),
        )

        messages = [{"role": "user", "content": prompt}]
        # The Inner Voice observer, when this task asked for one. It attaches
        # to the direct path rather than needing the HTTP one:
        # `attach_observer_for_turn` creates a registry only if none exists,
        # so passing this run's `task_hooks` keeps the #534 grant gate AND
        # adds the observer. Its own gate fires for `turn_source="ambient"`
        # when the session's `inner_voice` is on, which is what
        # `create_session` wrote above.
        #
        # The ambient and clarify callbacks are None deliberately: both exist
        # to reach a human mid-turn, and nobody is reading. The observer's
        # remaining levers — inject, and the record it writes — are the ones
        # that mean anything here.
        #
        # Importing a router helper into this module is a layering smell.
        # Accepted rather than relocated: the alternative is a second
        # definition of "how a turn is watched", and the codebase has paid for
        # second definitions of "due", "healthy" and "tell the human" already.
        iv_cancel = asyncio.Event()
        if task_inner_voice:
            try:
                from app.routers._messages_inner_voice import (
                    attach_observer_for_turn,
                )
                iv_state = await attach_observer_for_turn(
                    session_id=session_id, turn_id=run_id,
                    turn_source="ambient", producer_source="autonomy",
                    user_request=prompt, options=options,
                    chat_messages_handle=messages, cancel_event=iv_cancel,
                    # Nobody reads a scheduled task's reply either, so the
                    # unattended profile applies here for the same reason.
                    platform="autonomy", source=str(task.get("name") or ""),
                )
                # The observer's `cancel` lever has to reach the loop or it is
                # a knob nothing reads. On the chat path `_run_turn` wires the
                # turn's own cancel event here; this path had none. It is the
                # lever that matters most for unattended work — a run going
                # somewhere it should not is the case this whole workstream
                # was opened for — and it is reachable only for a task that
                # asked to be watched.
                if iv_state is not None:
                    options.cancel_event = iv_cancel
                    from app.deadline_anchor import compose_state_anchors
                    from app.routers._messages_inner_voice import goal_card_anchor
                    options.state_anchor = compose_state_anchors(
                        options.state_anchor, goal_card_anchor(iv_state))
            except Exception as exc:  # noqa: BLE001 — watching is not the run
                logger.warning("Task #%s: could not attach the observer: %s",
                               task_id, exc)
        final_response = ""
        # #2704: the two facts a wall-clock kill used to lose. A run cut off here
        # records `stop_reason/usage/num_turns: null` because those arrive only on
        # the `result` event, which a killed run never sees, so its record read
        # exactly like a run that died before it started: task #86's four nightly
        # timeouts each had a landed iv-metrics row 4-12 s in, and nothing in the
        # ledger said so. `last_event_at` is the clock that separates "wedged idle
        # for 260 s waiting on the engine" from "cut off mid tool loop", and
        # `tool_calls_dispatched` is the half of that the age alone cannot give —
        # an idle-since-44 s run and a run at its 20th Bash call both have no
        # `result` event. Both are stamped on the record and into `meta_json`.
        # `last_tool_results` is what the run demonstrably DID: the tail of its last
        # completed non-error tool results, which is where the recorder's own verdict
        # line and the mirror's row count live (the pre-image ledger sees Write/Edit
        # only, so a run that appends through Bash leaves no file-level witness at
        # all — `changes_files: 0` for a run that wrote two files).
        last_event_at = time.monotonic()
        tool_calls_dispatched = 0
        last_tool_results: list[tuple[str, str]] = []
        # The run's TERMINAL assistant block: the text of the last
        # `assistant_message` event that carried any. `final_response` is the
        # join of every `text_delta` of every iteration, so a run that narrated
        # while it worked ("Now let me classify the hits…") can never equal the
        # `[SILENT]` sentinel however it signed off — the contract the harness
        # prints in every autonomy prompt was unreachable for exactly the runs
        # that did work. 65 of the 104 task-#68 records from Sep 14-16 that
        # ended `## Response` on `[SILENT]` were written `silent: false`.
        #
        # `None` means "no block event arrived", which is what the pre-existing
        # `text_delta`-only test fixtures and any stream that ends on a
        # tool-call iteration produce; those fall back to the join rather than
        # reading an empty terminal block. Only non-empty blocks count, so a
        # run that signs off with a tool call and no prose is still judged on
        # the last thing it said.
        last_block: Optional[str] = None
        # The same flushes as `(text, the tool names that iteration emitted)` in
        # iteration order, which is what the acceptance grade walks: a run whose
        # last block is a sign-off reached across a `TodoWrite` is graded on the
        # block before it (#5003). `last_block` above keeps reading the TRUE last
        # block, because the sentinel and the record read that one (#1507).
        blocks: list[tuple[str, list[str]]] = []
        stop_reason = None
        usage = None
        num_turns = None
        saw_tool_call = False
        # The run's own dispatch record, for the acceptance grade (#623): what
        # the harness dispatched, not what the final text says it did.
        dispatch = DispatchTrace()

        try:
            from app.harness.events import trim_discarded
            from app.run_recorder import record_events
            recorded = record_events(
                run_query(messages, options),
                session_id=session_id, turn_id=run_id, prompt=prompt,
                model=task_model, source="autonomy",
                disallowed_tools=list(
                    getattr(options, "disallowed_tools", None) or []),
            )
            async with asyncio.timeout(timeout):
                async for evt in recorded:
                    # #2704: every event is proof the run was alive, including a
                    # `text_delta` — the last thing task #86's 2026-10-14 attempt
                    # ever said was a thinking block 41 s after its last tool
                    # result, and the kill came 257 s after THAT.
                    last_event_at = time.monotonic()
                    if evt["type"] in ("tool_call", "tool_result"):
                        dispatch.observe(evt)
                    # #2619: an alarm a script exited with must reach the run
                    # row even when the agent's final text never mentions it, so
                    # this reads the tool RESULT — the bytes the model was shown,
                    # and the only place an exit code that died inside the turn
                    # still exists. Every tool result, not the `is_error` ones
                    # below: a script that exits 2 while the shell reports
                    # success (a pipe, an `|| true`) arrives is_error=False.
                    if evt["type"] == "tool_result":
                        for script, code in _scan_exit_sentinels(
                                str(evt.get("content") or "")).items():
                            script_alarms[script] = code
                    if evt["type"] == "text_delta":
                        final_response += evt["text"]
                    elif evt["type"] == "iteration_retry":
                        # A broken stream was re-requested (D7): its deltas
                        # are not part of the answer.
                        final_response, _ = trim_discarded(final_response, "", evt)
                    elif evt["type"] == "assistant_message":
                        # One event per agent-loop iteration, carrying THAT
                        # block's own text (`app/harness/events.py`, emitted at
                        # `app/harness/loop.py` end-of-iteration). The last
                        # non-empty one is how the run ended.
                        if evt.get("text"):
                            last_block = evt["text"]
                        blocks.append((str(evt.get("text") or ""),
                                       block_call_names(evt.get("tool_calls"))))
                    elif evt["type"] == "tool_call":
                        saw_tool_call = True
                        # #2670: the name, for the ceiling's would-strip record.
                        # Every `tool_call` the model emitted is collected,
                        # including a call some other rail then refused — a
                        # refused call is still evidence the job reached for the
                        # name, which is exactly what the enforcement rate counts.
                        called_tool_names.append(
                            str(evt.get("name") or ""))
                    elif evt["type"] == "result":
                        stop_reason = evt.get("stop_reason")
                        usage = evt.get("usage")
                        num_turns = evt.get("num_turns")
                    elif evt["type"] == "tool_result" and evt.get("is_error"):
                        content = evt.get("content")
                        if isinstance(content, list):
                            content = " ".join(
                                str(b.get("text", b)) if isinstance(b, dict) else str(b)
                                for b in content
                            )
                        tool_errors.append(str(content)[:600])
                    if evt["type"] == "tool_call":
                        # Counted here rather than read off `dispatch`, which files a
                        # call only when its result lands: a run killed between
                        # dispatching a call and receiving it has dispatched N and
                        # completed N-1, and the difference is the shape of the death.
                        tool_calls_dispatched += 1
                    elif evt["type"] == "tool_result" and not evt.get("is_error"):
                        # Completed and clean: the run demonstrably got this far. An
                        # error result is never the witness — those already leave as
                        # `tool_errors`, and one that could be an error would read as
                        # the recorder's verdict when it is a traceback. Two are kept,
                        # newest last: #86's artefact is written by ONE command whose
                        # recorder verdict and mirror summary are two results, and
                        # carrying only the newest would show `copied source=32` while
                        # the line saying the row was APPENDED (`BREACH iv-metrics: …
                        # rate=0.0688`) stayed in the session JSON nobody opens.
                        #
                        # A BLANK result is not kept at all. "The last completed
                        # non-error result" is not the same fact as "the last thing the
                        # run proved": a recorder that prints its verdict and is
                        # followed by two steps that print nothing would push the only
                        # witness of a landed row out of a two-deep list of raw
                        # results. Filtering at the collection site is what makes the
                        # depth mean "the last two results that could say something",
                        # and it keeps the section from quoting an empty fence. Pinned
                        # by test_a_silent_step_after_the_recorder_does_not_erase_the_
                        # witness.
                        # Counted BEFORE the blank filter below: a result that
                        # printed nothing still round-tripped, so it is proof the
                        # surface answered (#4920). What the filter decides is
                        # whether a READER can quote it, which is a different
                        # question from whether a tool ran.
                        tool_results_succeeded += 1
                        content = str(evt.get("content") or "")
                        if content.strip():
                            last_tool_results.append((str(evt.get("name") or ""),
                                                      content))
                            del last_tool_results[:-LAST_TOOL_RESULTS_KEPT]
        except asyncio.TimeoutError:
            # #2704: say what the run demonstrably did before saying it failed.
            idle_seconds = round(time.monotonic() - last_event_at, 1)
            logger.warning("Task #%s timed out after %ds (%.1fs since its last "
                           "harness event, %d tool call(s) dispatched)",
                           task_id, timeout, idle_seconds, tool_calls_dispatched)
            partial = (f"## Partial response before timeout\n\n{final_response}"
                       if final_response else "(no output before timeout)")
            errs = ("\n\n## Tool/script errors before timeout\n\n"
                    + "\n\n".join(f"```\n{e}\n```" for e in tool_errors[-5:])
                    ) if tool_errors else ""
            return await _record_failure(
                task, task_id, run_id, started_at, now,
                summary=f"timed out after {timeout}s",
                body=(f"## Prompt\n\n{prompt[:500]}...\n\n{partial}{errs}"
                      + _last_tool_result_section(last_tool_results)),
                kind="task",
                extra={"timeout": True, "timeout_seconds": timeout,
                       "stop_reason": stop_reason, "usage": usage,
                       "num_turns": num_turns, "tool_errors": len(tool_errors),
                       "session_id": session_id,
                       # The two keys a reader of `runs.meta_json` needs to tell a
                       # wedged-idle death from a busy one without opening the
                       # session JSON — which the fleet's own watchdog cannot do.
                       "idle_seconds": idle_seconds,
                       "tool_calls_dispatched": tool_calls_dispatched},
            )
        except asyncio.CancelledError:
            # The worker pool cancels via asyncio.wait_for. CancelledError is a
            # BaseException, so neither the timeout branch nor `except Exception`
            # below used to catch it: the run vanished with no record at all and
            # the task file was left in_progress until recover_stuck_tasks found
            # it. Record it, then re-raise so cancellation still propagates.
            duration = (datetime.datetime.now(datetime.timezone.utc) - now).total_seconds()
            logger.warning("Task #%s cancelled after %.0fs", task_id, duration)
            partial = (f"## Partial response before cancellation\n\n{final_response}"
                       if final_response else "(no output before cancellation)")
            await _record_failure(
                task, task_id, run_id, started_at, now,
                summary=f"cancelled by the worker pool after {duration:.0f}s",
                body=f"## Prompt\n\n{prompt[:500]}...\n\n{partial}",
                kind="task", alert=False,
                extra={"cancelled": True, "stop_reason": stop_reason,
                       "usage": usage, "num_turns": num_turns,
                       "tool_errors": len(tool_errors),
                       "session_id": session_id},
            )
            raise

        duration = (datetime.datetime.now(datetime.timezone.utc) - now).total_seconds()

        # An empty response used to be relabelled "(No response)" and recorded as
        # a SUCCESS: last_run advanced, failure_count reset, dependents unblocked.
        # That is how #79 (retention) went dark for a week on 0.6s "successes",
        # and how ~180 phantom runs passed during the 2026-09-01 empty window.
        if not final_response.strip():
            # First evidence, and it is not the text: a task that declares its
            # deliverable and left it on disk, fresh, at 8,918 bytes, did the
            # work whatever the loop's last block happened to be. See
            # `_declared_artifact_evidence` for the five runs this is about and
            # for why the 2026-09-01 "an empty response is not a success" rule
            # is intact — with no qualifying artifact this falls straight
            # through to the failure paths below, unchanged.
            artifact = _declared_artifact_evidence(task, now)
            if artifact:
                return await _record_artifact_success(
                    task, task_id, run_id, started_at, now, duration, artifact,
                    stop_reason=stop_reason, usage=usage, num_turns=num_turns,
                    tool_errors=tool_errors, session_id=session_id,
                    # Same walk as the success path below, and an empty run
                    # returns "" from it: this branch is reached because the
                    # join is empty, so the graded text is empty too unless a
                    # block carried prose the join lost — and the regrade of
                    # this transcript reads those same blocks (#5003).
                    grade=_acceptance_grade(
                        task, dispatch,
                        acceptance_text(blocks, (parse_acceptance(task) or {"checks": []})["checks"])))
            infra = (not saw_tool_call) and duration < _INFRA_EMPTY_MAX_SECONDS
            kind = "infra" if infra else "task"
            summary = (f"empty response after {duration:.0f}s "
                       f"(stop_reason={stop_reason}, turns={num_turns}, "
                       f"tool_errors={len(tool_errors)})")
            errs = ("\n\n## Tool/script errors\n\n"
                    + "\n\n".join(f"```\n{e}\n```" for e in tool_errors[:10])
                    ) if tool_errors else ""
            return await _record_failure(
                task, task_id, run_id, started_at, now,
                summary=summary,
                body=(f"## Prompt\n\n{prompt[:500]}...\n\n## Response\n\n"
                      f"(empty — the model returned no text){errs}"),
                kind=kind,
                extra={"empty": True, "stop_reason": stop_reason, "usage": usage,
                       "num_turns": num_turns, "tool_errors": len(tool_errors),
                       "saw_tool_call": saw_tool_call,
                       "session_id": session_id},
            )

        completed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # What the run's answer IS, as opposed to everything it said on the way
        # to it. The transcript, the `## Response` body, the record's summary
        # and `response_preview` all stay on the join (those are #642's and
        # #832's to change); only the two readings below — a verdict about the
        # run's terminal message — move to the last block. An indicator phrase
        # in mid-run narration ("this probe failed because the port is closed")
        # used to brand a run that signed off `[SILENT]` a silent failure. The
        # mirror case — a run whose terminal block was the sentinel but which
        # had narrated first — is the one that recorded `silent: false`. The
        # other three readers of the sentinel go through `app.silent_sentinel`
        # and defer to the flag written here (#1507).
        terminal_text = final_response if last_block is None else last_block

        silent_failures = _detect_silent_failures(
            terminal_text, task.get("expected_error_patterns"))
        body_parts = [f"## Prompt\n\n{prompt[:500]}...", f"## Response\n\n{final_response}"]
        if tool_errors:
            errs_md = "\n\n".join(f"```\n{e}\n```" for e in tool_errors[:10])
            body_parts.insert(1, f"## ⚠ Tool/script errors during run ({len(tool_errors)})\n\n{errs_md}")
        if silent_failures:
            indicators_md = "\n".join(f"- `{s}`" for s in silent_failures[:5])
            body_parts.insert(1, f"## ⚠ Silent failure indicators detected\n\n{indicators_md}")
            logger.warning(
                "Task #%s ran to completion but final response contains failure indicators: %s",
                task_id, silent_failures[:3],
            )

        # The whole terminal block, never a substring of anything: the sentinel
        # is how a run declines to be surfaced, and a run that said the words
        # mid-flight and then reported normally is not that.
        is_silent = is_silent_response(terminal_text)
        meta = {"stop_reason": stop_reason, "usage": usage, "num_turns": num_turns,
                "tool_errors": len(tool_errors), "silent": is_silent,
                "silent_failure_indicators": len(silent_failures),
                # The join from a run record to the transcript of that run.
                # Without it the two records exist and nothing connects them.
                "session_id": session_id,
                # #5029: `changed` / `first_run` / `redelivered` on a monitor task.
                **(monitor.meta() if monitor is not None else {})}
        # #4920: beside the literal `status="success"` below, never instead of it.
        # A run that reached a turn with no working MCP server is not a task that
        # claimed a completion it did not earn, and until this key existed the only
        # readings of `run_scheduled-task_20261206_130217_7598a3` (task #94, every
        # call answered `server 'lloyd' not open`, terminal text "Task #94 did not
        # run.") were `status: success` plus a `graded_fail`, which charged that
        # dispatch to the task as a false completion. The predicate is shared with
        # the regrade script and the health rollup through `app.tool_surface`, so no
        # two readers of the same row can disagree about which nights were dead.
        dead_servers = unusable_tool_surface(tool_errors, tool_results_succeeded)
        if dead_servers is not None:
            meta[TOOL_SURFACE_KEY] = True
            # Written where a person reads, not only in front matter: the errors
            # themselves are already in the body, but nothing there said the run
            # was excused rather than merely noisy.
            body_parts.insert(1, (
                "## ⚠ Unusable tool surface\n\n"
                f"Every tool call this run attempted was refused by the MCP pool as "
                f"`server '…' not open` ({len(tool_errors)} call(s); server(s): "
                f"{', '.join(dead_servers)}), and no tool result came back clean. "
                "The run is recorded as it happened — `status: success` is what the "
                "turn returned — but it is not counted as a false completion for "
                "this task, because a dispatch that could reach no tool produced "
                "nothing to complete."))
        # Recorded beside the literal `status="success"` below, never instead of
        # it: the grade decides nothing yet (#623, grade-only). The text it reads
        # is `acceptance_text`, not `terminal_text`: a run that printed its
        # mandated verdict token and then only reconciled its todo list is
        # graded on the verdict, while `terminal_text` two readings up still
        # decides silence and the record (#1507, #5003). With no block event at
        # all there is nothing to walk, so the join stands, exactly as the
        # sentinel's fallback reads it.
        grade = _acceptance_grade(
            task, dispatch,
            terminal_text if last_block is None else acceptance_text(
                blocks, (parse_acceptance(task) or {"checks": []})["checks"]))
        if grade is not None:
            meta[_ACCEPTANCE_GRADE_KEY] = grade
        # #2619: into the record file ONLY when an alarm was observed. On disk
        # the ABSENCE of the key has to mean "no script exited nonzero", so a
        # reader never has to tell an empty dict from a producer that stopped
        # honouring the marker — and a run that predates this change reads as a
        # clean night, which is true, not as a lost alarm.
        if script_alarms:
            meta["script_alarm"] = dict(script_alarms)

        # #3596: a run the harness stopped at its turn cap has, by definition, not
        # decided it was finished. Until now `stop_reason` was stored and then only ever
        # SUMMED (`max_turns_runs` in the health rollup), never consulted for the
        # verdict, so the record written beside it said `status: success`. What is
        # missing is this path's counterpart to the empty-terminal-text branch above:
        # the 512-byte artifact floor is reached only from `_record_artifact_success`, so
        # a run with plenty to say and nothing to show was never put near it. The
        # 2026-10-30 shape is `run_39_20261030_080034` — 91 turns against the task
        # file's `max_turns: 90`, 11 tool errors, neither declared section landed, a
        # 68-byte completion note still reading `status: in-progress` — recorded
        # `status: success` with `failure_count: 0`, `last_run` stamped and the task
        # back to `up_next`, which is exactly the state in which nothing downstream
        # alerts. So reaching the cap now has to produce the one claim the run can still
        # make: a task that declares an `output_artifact` and left no qualifying file on
        # disk did not succeed, and is recorded failed/task — `last_attempt` stamped,
        # `last_run` NOT. A task declaring no artifact is untouched (nothing to weigh,
        # and #623's rule that a verdict may not rest on the grade alone stands), and the
        # evidence test below is the SAME `_declared_artifact_evidence` the empty-text
        # path uses, so both sides read one ruler.
        #
        # #3623 widens what THIS branch weighs, and only this branch: a task may declare
        # `artifact_complete_marker`, so a capped run that left the right-size file but
        # not a finished one is recorded failed too. `_declared_artifact_evidence` is
        # deliberately untouched — the same four size/clock arms and the same signature —
        # because that ruler is shared with the empty-terminal-text path above, whose
        # "a qualifying artifact is enough" decision the item says is deliberate and
        # stays. `_cap_out_gap` has exactly one call site, this one.
        gap, cap_artifact = (_cap_out_gap(task, now)
                             if stop_reason == "max_turns" else (None, {}))
        if gap is not None:
            marker = str(task.get("artifact_complete_marker") or "").strip()
            on_disk = gap != _MAX_TURNS_NO_ARTIFACT
            if on_disk:
                weighed = (
                    f"the file was there — {cap_artifact.get('bytes')} bytes, modified "
                    f"`{cap_artifact.get('modified_at')}` — which is every claim a byte "
                    f"count and an mtime can make. `artifact_complete_marker` declares "
                    f"what completion looks like inside it, and "
                    f"`{marker}` is not in the file. A run the harness stopped cannot "
                    f"call a skeleton its deliverable.")
            else:
                weighed = (f"produced no file at or above {_ARTIFACT_MIN_BYTES} bytes "
                           f"with an mtime at or after the run start — the same evidence "
                           f"`_declared_artifact_evidence` demands of a run whose "
                           f"terminal text was empty. A run the harness stopped cannot "
                           f"call itself a success without it.")
            return await _record_failure(
                task, task_id, run_id, started_at, now,
                # #3596's wording stays byte-identical for its own basis: records already
                # on disk say this, and grep-ability across the change is worth more here
                # than a prettier sentence.
                summary=(f"stopped at max_turns ({num_turns} turns) with "
                         + ("its declared output_artifact not carrying the marker"
                            if on_disk else "no qualifying output_artifact on disk")),
                body=(f"## Prompt\n\n{prompt[:500]}...\n\n## Response\n\n"
                      f"{final_response}\n\n"
                      f"## Why this is recorded as a failure\n\n"
                      f"`stop_reason: max_turns`, and the task's declared "
                      f"`output_artifact` {weighed}"),
                kind="task",
                extra={**meta, "status_basis": gap,
                       "declared_artifact": str(task["output_artifact"]),
                       "artifact_complete_marker": marker or None,
                       "artifact_evidence": cap_artifact or None},
            )

        # #5340: the sentinel declines DELIVERY; it has never been a claim that the
        # task ran, and until now nothing on this path asked whether the run had
        # done anything to have news about. `run_108_20261219_212704` signed off
        # `[SILENT]` after one turn, 6.2 s and ZERO tool calls, and was booked
        # `status: success` with `failure_count: 0`, `last_run` stamped and the task
        # back to `up_next` — exactly the state in which nothing downstream alerts —
        # while the solidcraft fetch that task exists to run never happened:
        # `~/Projects/solidcraft/.git/FETCH_HEAD` stayed at the previous run's own
        # minute, `2026-12-18 13:26:11 -0800`. The empty-response branch above
        # already classifies this shape as infra when the block is literally empty
        # (`infra = (not saw_tool_call) and duration < _INFRA_EMPTY_MAX_SECONDS`), so
        # a turn that returned nothing failed and a turn that returned the sentinel
        # succeeded, on one and the same absence of work. The session's own reasoning
        # — 586 of its 593 output tokens — was spent deciding "There's no concrete
        # task here" over three blocks it named `autonomy_briefing`,
        # `meta_cognition` and `task_self_repair`, none of which exists in this
        # codebase; the prompt that was actually sent carried the whole SKILL.md.
        #
        # Both halves of the predicate are load-bearing, and the corpus says so. Of
        # the 1374 retained records under `autonomy-runs` that carry a `silent` key,
        # exactly 4 are `silent: true`; three of those did the work first and
        # legitimately declined delivery — `run_24_20261219_150312` (1015.4 s, 49
        # turns), `run_53_20261208_100907` (921.1 s, 52) and `run_53_20261214_203743`
        # (1394.2 s, 53). The sentinel alone would fail all three; the absence of a
        # tool call alone would fail every quiet night a task reported in prose
        # without opening one. Together they fire on one record in 1374.
        #
        # Nothing else in the tree reached this shape: #4920's tool-surface marker
        # needs erroring tool results, #3596's cap-out needs `stop_reason:
        # max_turns`, and the acceptance grade is deliberately verdict-free (#623),
        # which is why task #108's `graded_fail` on the identical `tool_called: Bash`
        # check — added 2026-11-03, sixteen days BEFORE the run, and byte-identical
        # to the one the adjacent run graded `graded_pass` score 1.0 on — charged a
        # false completion instead of a failure.
        #
        # A pure L0 block signal with no tool call did no task work. Reuse the
        # infra path so the success-only counter reset cannot charge a completion.
        block_payload = None
        if not saw_tool_call:
            try:
                block_payload = json.loads(final_response.strip())
            except (TypeError, ValueError):
                pass
        if (isinstance(block_payload, dict)
                and set(block_payload) == {"status", "reason"}
                and block_payload["status"] == "blocked"
                and isinstance(block_payload["reason"], str)
                and block_payload["reason"].strip()):
            return await _record_failure(
                task, task_id, run_id, started_at, now,
                summary=(f"terminal L0 block signal with 0 tool calls after "
                         f"{duration:.0f}s (stop_reason={stop_reason}, "
                         f"turns={num_turns}, tool_errors={len(tool_errors)})"),
                body=(f"## Prompt\n\n{prompt[:500]}...\n\n## Response\n\n"
                      f"{final_response}\n\n"
                      f"## Why this is recorded as a failure\n\n"
                      f"The run's entire response was the L0 block-signal JSON and it "
                      f"dispatched no tool call. It did no task work, so it is recorded "
                      f"as a no-work infra failure rather than a successful completion; "
                      f"the acceptance grade is retained in the record metadata."),
                kind="infra",
                extra={**meta, "saw_tool_call": False, "no_work": True,
                       "block_signal": True},
            )

        # `kind="infra"`, for the reason the empty branch gives: the model signed
        # off, which is not the task failing, so `failure_count` and the retry
        # budget are untouched and #1085's bounded rest is what applies.
        if is_silent and not saw_tool_call:
            return await _record_failure(
                task, task_id, run_id, started_at, now,
                # Names the sentinel and the missing work, and is deliberately NOT
                # the empty-response wording: "the turn returned nothing" and "the
                # turn signed off [SILENT] having run nothing" have to stay two
                # grep-able rows, so nobody opens a body to tell them apart.
                summary=(f"signed off {SILENT_SENTINEL} with 0 tool calls after "
                         f"{duration:.0f}s (stop_reason={stop_reason}, "
                         f"turns={num_turns}, tool_errors={len(tool_errors)})"),
                body=(f"## Prompt\n\n{prompt[:500]}...\n\n## Response\n\n"
                      f"{final_response}\n\n"
                      f"## Why this is recorded as a failure\n\n"
                      f"The run's terminal block was exactly `{SILENT_SENTINEL}` — "
                      f"how a task says it checked and found nothing worth "
                      f"surfacing — and it dispatched no tool call at all. A run "
                      f"that reached nothing cannot have checked anything, so the "
                      f"decline has no finding behind it. Charged as infra: the "
                      f"model signed off before working, which is not the task "
                      f"failing, so the retry budget stays the task's and the next "
                      f"scheduled fire runs it again."),
                kind="infra",
                # `silent` stays on the record: the sentinel is still exactly what
                # the run said, and #1507's flag means "the terminal block is the
                # sentinel" on every exit path, not only the successful one.
                # `empty` is deliberately absent — this turn said something, and the
                # two markers must never mean the same thing.
                extra={**meta, "saw_tool_call": False, "silent_zero_work": True},
            )

        record = _write_run_record(
            task_id=task_id, run_id=run_id, status="success",
            started_at=started_at, completed_at=completed_at,
            duration_seconds=duration, summary=_outcome_summary(final_response),
            body="\n\n".join(body_parts), extra=meta,
        )
        # Empty string when the record is on disk, which is every line's wording
        # today; the sentence only ever appears on a run whose record no reader
        # can open.
        missing_record = ("" if record is not None else
                          " ⚠ " + _record_phrase(task_id, run_id, False))

        interval = _frequency_interval_seconds(task)
        completed_dt = datetime.datetime.fromisoformat(completed_at)
        # The due gate's own definition: an out-of-window completion writes the
        # next in-window slot, not `completed + interval` (#1437).
        next_run_dt = _next_run_after(task, completed_dt) if interval else None
        next_run_iso = next_run_dt.isoformat() if next_run_dt else None
        # last_attempt tracks EVERY attempt; last_run only successes. The
        # cooldown gate reads "last_attempt newer than last_run" as "the most
        # recent attempt failed", so a success must set both.
        _update_task_field(task_id, status="up_next", last_run=completed_at,
                           last_attempt=completed_at,
                           updated=completed_at, failure_count=0,
                           # Clause 2 of #1085: one success ends a run of hiccups
                           # outright, so a server that stubs one turn an hour for
                           # a week never accumulates to a ceiling.
                           infra_failure_count=0, infra_rest_until=None,
                           **({"next_run": next_run_iso} if next_run_iso else {}))
        if silent_failures:
            _append_activity_log(
                task_id,
                f"Run {run_id} — success ({duration:.0f}s) ⚠ silent-failure indicators: "
                f"{silent_failures[0][:120]}{missing_record}",
            )
        elif tool_errors:
            _append_activity_log(
                task_id,
                f"Run {run_id} — success ({duration:.0f}s) ⚠ {len(tool_errors)} "
                f"tool error(s); " + _record_phrase(task_id, run_id, record is not None),
            )
        else:
            _append_activity_log(task_id,
                                 f"Run {run_id} — success ({duration:.0f}s){missing_record}")

        logger.info("Task #%s completed in %.1fs (stop_reason=%s)",
                    task_id, duration, stop_reason)
        result = {
            "success": True, "status": "success", "task_id": task_id, "run_id": run_id,
            "duration_seconds": round(duration, 1),
            "response_preview": _outcome_summary(final_response),
            "meta": meta,
        }
        if grade is not None:
            result[_ACCEPTANCE_GRADE_KEY] = grade
        # #2619: top level too, for the same reason `claims` had to be added
        # (#945): `workers/sources/scheduled_task.py`'s execute ends in a
        # hand-written whitelist that lifts NAMED keys out of this result, and a
        # key it does not name never reaches the queue row. Carried even when
        # empty so the lift sees a producer that honours the marker every run.
        result["script_alarm"] = dict(script_alarms)
        # #4920: top level for the same reason as `script_alarm` immediately
        # above — the adapter lifts NAMED keys, so a marker that lives only inside
        # `meta` never reaches the queue row. Carried every run, True only on a
        # dead surface, so a row without the key still means "the producer looked
        # and the surface answered" rather than "this run predates the check".
        # A bare bool: which server refused is for the record's body, and the row
        # only ever needs the fact that none of them answered.
        result[TOOL_SURFACE_KEY] = dead_servers is not None
        # Out unverified on purpose: the pool runs the checks when it writes the
        # row, so nothing that happened during the run — including this model's
        # own tool calls, which could have edited the file being claimed — can
        # affect the measurement of what the record asserts. An empty list is
        # still a bundle: "the model emitted no claims" is a gap the ledger has
        # to show, not an absence.
        if _evidence_pilot(task_id):
            result["claims"] = _evidence_claims(final_response)
        return result

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        tool_errs_md = ""
        if tool_errors:
            joined = "\n\n".join(f"```\n{err}\n```" for err in tool_errors[-10:])
            tool_errs_md = (f"\n\n## Tool/script errors before failure "
                            f"({len(tool_errors)})\n\n{joined}")
        # A model-server outage shouldn't burn the retry budget of every task.
        # `ToolDiscoveryError` reaches this same line when the aggregator was
        # mid-restart for a landing: it is in `_INFRA_EXC_NAMES`, and it is the
        # reason the classification is a function now, so that the test which
        # drives a real discovery failure through the raise site is charged by
        # the same code a real dispatch is (#1807).
        kind = _failure_kind_of(e)
        return await _record_failure(
            task, task_id, run_id, started_at, now,
            summary=error_msg,
            body=f"## Error\n\n```\n{error_msg}\n\n{traceback.format_exc()}\n```{tool_errs_md}",
            kind=kind,
            extra={"exception": type(e).__name__, "tool_errors": len(tool_errors),
                   "session_id": session_id},
        )
    finally:
        # One row per scheduled-task turn, whatever the exit path above was.
        # In shadow mode this write is the entire point of the compile: a turn
        # that dispatched today's set and recorded nothing is indistinguishable
        # from a turn that ran with no ceiling at all, and the rate the flip to
        # enforcement is gated on is a count over these rows. Idempotent and
        # non-raising by contract, so it cannot cost a run that already finished
        # its work; a run that died before `compile_surface` stays out of the
        # denominator because it dispatched nothing.
        if ceiling_surface is not None:
            ceiling_surface.witness(called_tool_names, run_id=run_id)
        # Always. A turn that ends any way other than through the `result`
        # event leaves non-terminal judgments running against a dead turn,
        # where they write observation rows and can append an inject to a
        # message list nobody will read again. Synchronous by contract.
        if iv_state is not None:
            try:
                from app.routers._messages_inner_voice import close_observer
                close_observer(iv_state)
            except Exception as ce:  # noqa: BLE001 — cleanup must not raise
                logger.warning("close_observer failed for %s: %s", run_id, ce)


# ── Fleet health ──────────────────────────────────────────────────────────────
# Nothing aggregated run outcomes before this: /api/autonomy/runs required a
# task_id, so the 237 pool-timeout rows with a NULL task_id (73.6 GPU-hours)
# were unreachable by design, and no view existed for failure rate, GPU-hours,
# [SILENT] rate or consecutive failures. A task that timed out on every single
# run was indistinguishable from a healthy one.

def _iter_task_files() -> list[dict]:
    """Every NN-*.md task, whatever its status (including paused/failed)."""
    out = []
    if not AUTONOMY_DIR.exists():
        return out
    for path in AUTONOMY_DIR.glob("*.md"):
        if not re.match(r"\d+-", path.name):
            continue
        task = _parse_task_file(path)
        if task:
            out.append(task)
    return out


def _row_task_id(row: dict) -> Optional[str]:
    tid = row.get("task_id")
    if tid:
        return str(tid)
    payload = row.get("queue_payload_json")
    if payload:
        try:
            pid = json.loads(payload).get("task_id")
            if pid is not None:
                return str(pid)
        except (ValueError, TypeError):
            pass
    return None


def _row_claims(row: dict) -> Optional[dict]:
    """Decode a run row's verified evidence bundle, or None when it has none.

    None means "no bundle" — a source outside the #525 pilot, a row from before
    it shipped, or a write that failed. It is never treated as a clean run: a
    task whose rows are all None reports a rate of None, because a metric that
    reads its own missing input as zero is the failure mode this file has now
    been burned on three times.
    """
    raw = row.get("claims_json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


# ── Cross-task / cross-artifact claim rollup (#713) ──────────────────────────
#
# `compute_health` answers "how is task N doing?". The corrections log asks a
# different question — *which artifact has this fleet repeatedly misreported
# about?* — and no per-task sum can answer it, because the refutations about one
# artifact are scattered across the tasks that each made a claim about it. The
# case in the item: #39 asserts something about
# `_pipeline/reflection/signals-latest.md` that #38's run later disproves. Each
# refutation reaches only its own task's next prompt (the `evidence_gaps:<id>`
# watermark), so the pair never meets.
#
# Three rules carried over from #525, in the order they bite:
#
# 1. **The denominator is claims, never runs.** A `[SILENT]` run asserted
#    nothing, so a run-level denominator would pull every rate toward zero
#    every time a job said less. `claims_checked` here is summed from the same
#    per-claim statuses `compute_health` counts, from the same decode, so the
#    two can only disagree if one of them stops calling `_claim_status`.
# 2. **`runs_without_bundle` dominates ⇒ no rate.** A window where most runs
#    carry no bundle at all has a rate computed over a slice nobody chose, and a
#    clean 0.000 there is the report that reads as healthy while measuring
#    nothing. It reports `None` plus the count instead.
# 3. **A claim with no `check.path` is counted, never dropped.** It cannot be
#    attributed to an artifact, so it lands in `claims_without_path` beside the
#    totals rather than silently lowering them — otherwise the rollup and the
#    per-task sums diverge by exactly the rows that were malformed, which is the
#    divergence the reconciliation test exists to catch.

_ROLLUP_STATUSES = ("verified", "refuted", "insufficient")


def _claim_status(claim: dict) -> str:
    """The verifier's verdict on one stored claim, or "" when it carries none.

    One extraction for both consumers (`compute_health`'s per-task tallies and
    the artifact rollup), so a status rename cannot land in one and not the
    other. Anything the verifier did not write — absent, misspelt, a claim that
    is not an object — is "" and is counted by neither, exactly as #525's
    per-task block already behaved.
    """
    if not isinstance(claim, dict):
        return ""
    status = str(claim.get("status") or "")
    return status if status in _ROLLUP_STATUSES else ""


def _claim_path(claim: dict) -> str:
    """The artifact a claim is about: its check's `path`, or "" for none.

    `check.path` is the group-by key because it is the thing the corrections log
    names — a relative artifact path — and it is the only field the verifier
    itself resolves. A missing, non-string or blank path yields "", which routes
    the claim to `claims_without_path`.
    """
    check = claim.get("check")
    if not isinstance(check, dict):
        return ""
    path = check.get("path")
    return path.strip() if isinstance(path, str) and path.strip() else ""


def _tally() -> dict:
    """One accumulator: the four claim counts plus the bundle split.

    Same key names as a `compute_health` task row, on purpose — the equality
    this module promises is between the two of them, and names that match are a
    comparison a reader can do by eye.
    """
    return {"runs_with_bundle": 0, "runs_without_bundle": 0,
            "claims_checked": 0, "claims_verified": 0, "claims_refuted": 0,
            "claims_insufficient": 0}


def _tally_add(tally: dict, status: str) -> None:
    tally[f"claims_{status}"] += 1
    tally["claims_checked"] += 1


def _tally_rate(tally: dict) -> Optional[float]:
    """Refuted-or-insufficient over the claims that were CHECKED.

    `None` over zero claims — the unevaluable reading, never 0.0.
    """
    checked = tally["claims_checked"]
    if not checked:
        return None
    unverified = tally["claims_refuted"] + tally["claims_insufficient"]
    return round(unverified / checked, 3)


def _rollup_new() -> dict:
    return {"paths": {}, "by_task": {}, "claims_without_path": 0}


def _rollup_add(rollup: dict, tid: str, bundle: Optional[dict]) -> None:
    """Fold one run row's bundle in, under both its task and its artifact.

    A claim about an artifact another task also claimed about lands in that
    entry's `task_ids` AND its `per_task` map under both ids: the entry is the
    artifact's record, and which jobs made the claim is half of what makes it
    worth reading.
    """
    task = rollup["by_task"].setdefault(tid, _tally())
    if bundle is None:
        task["runs_without_bundle"] += 1
        return
    task["runs_with_bundle"] += 1
    for claim in bundle.get("claims") or []:
        status = _claim_status(claim)
        if not status:
            continue
        _tally_add(task, status)
        path = _claim_path(claim)
        if not path:
            rollup["claims_without_path"] += 1
            continue
        entry = rollup["paths"].setdefault(path, {**_tally(), "task_ids": set(),
                                                 "per_task": {}})
        entry["task_ids"].add(tid)
        _tally_add(entry, status)
        _tally_add(entry["per_task"].setdefault(tid, _tally()), status)


def _rollup_finalize(rollup: dict) -> dict:
    """Shape the accumulated rollup: entries most-misreported first, plus the marker.

    `entries` holds the artifacts carrying at least one refuted-or-insufficient
    claim, because that is the list a reader came for; `artifacts_checked` is
    printed beside it so an empty `entries` reads as "N artifacts, all clean"
    and not as "the fleet asserts nothing".
    """
    entries = []
    for path, e in rollup["paths"].items():
        if not (e["claims_refuted"] + e["claims_insufficient"]):
            continue
        entries.append({
            "path": path,
            "claims_checked": e["claims_checked"],
            "claims_verified": e["claims_verified"],
            "claims_refuted": e["claims_refuted"],
            "claims_insufficient": e["claims_insufficient"],
            "refuted_or_insufficient": (e["claims_refuted"]
                                        + e["claims_insufficient"]),
            "refuted_or_insufficient_rate": _tally_rate(e),
            "task_ids": sorted(e["task_ids"]),
            "per_task": {tid: {**t, "refuted_or_insufficient_rate": _tally_rate(t)}
                         for tid, t in sorted(e["per_task"].items())},
        })
    # Most-misreported first. Count before rate: three refutations out of four
    # claims outranks one out of one, because the corrections log chases the
    # artifact the fleet gets wrong most often, not the one with the prettiest
    # ratio. Ties break on the claim count then the path, so the order is a
    # function of the rows and not of dict insertion order.
    entries.sort(key=lambda x: (-x["refuted_or_insufficient"],
                                -x["claims_checked"], x["path"]))

    totals = _tally()
    for t in rollup["by_task"].values():
        for k in totals:
            totals[k] += t[k]
    # Rule 2: the window-wide rate is a measurement only when most runs actually
    # carried a bundle. `>` is "strictly more", so a 50/50 window still reports
    # a rate and names its own `runs_without_bundle`.
    unevaluable = totals["runs_without_bundle"] > totals["runs_with_bundle"]
    return {
        "entries": entries,
        "artifacts_checked": len(rollup["paths"]),
        "artifacts_with_refutations": len(entries),
        "runs_with_bundle": totals["runs_with_bundle"],
        "runs_without_bundle": totals["runs_without_bundle"],
        "claims_checked": totals["claims_checked"],
        "claims_verified": totals["claims_verified"],
        "claims_refuted": totals["claims_refuted"],
        "claims_insufficient": totals["claims_insufficient"],
        "claims_without_path": rollup["claims_without_path"],
        "refuted_or_insufficient_rate": (
            None if unevaluable else _tally_rate(totals)),
        "unevaluable": unevaluable,
        "unevaluable_reason": (
            f"{totals['runs_without_bundle']} of "
            f"{totals['runs_with_bundle'] + totals['runs_without_bundle']} runs "
            "in the window carry no evidence bundle"
            if unevaluable else None),
        "per_task": {tid: {**t, "refuted_or_insufficient_rate": _tally_rate(t)}
                     for tid, t in sorted(rollup["by_task"].items())},
    }


def claim_artifact_rollup(rows: list[dict]) -> dict:
    """Roll verified evidence claims up across tasks and by artifact path.

    The window is whatever the caller passed in: production hands it the same
    `queue.list_runs_joined("scheduled-task", since)` rows `compute_health`
    reads, so the two agree over identical rows by construction — the row filter
    (`skipped`), the task attribution (`_row_task_id`) and the claim extraction
    (`_row_claims` + `_claim_status`) are all shared. `compute_health` emits this
    same structure under its `artifacts` key; this function is that same query
    standing on its own, for a caller that wants the artifacts and not the whole
    fleet report.
    """
    rollup = _rollup_new()
    for row in rows:
        if row.get("status") == "skipped":
            continue
        _rollup_add(rollup, _row_task_id(row) or "unattributed", _row_claims(row))
    return _rollup_finalize(rollup)


_GAP_ROW_KEYS = ("expected_interval_seconds", "hours_since_last_run",
                 "hours_past_next_run", "gap_ratio", "never_run")


def _health_gap_fields(task: dict, now: datetime.datetime) -> dict:
    """The elapsed-time half of a health row, from `next_run_gap`.

    Carried on EVERY row — a task with runs in the window, a task with none, and
    a task that has never run — because the row this field exists to catch is
    not the one with 0 runs in it. `past_next_run` is deliberately left out of
    the row: the verdict lives in one place, the top-level `stalled` list, so a
    reader cannot be handed a number and a bool that disagree."""
    gap = next_run_gap(task, now=now)
    return {k: gap[k] for k in _GAP_ROW_KEYS}


def _health_window_fields(now: datetime.datetime, days: int,
                          oldest_input: Optional[str],
                          observed: bool) -> dict:
    """How much of the requested window the report can actually speak over (#1401).

    Two keys, both null when the store covers the window so that `days` alone
    describes the verdict:

    * `oldest_input` — the ISO stamp of the oldest run row the store holds for
      this source, named only when the verdict does not span what it claims.
    * `window_clamped_to_hours` — the hours of the requested window the verdict
      rests on: `now - max(window_start, oldest_input)`, and `0.0` when the
      window holds no usable row at all. Present (non-null) only when that is
      less than `days * 24`, i.e. whenever a reader who took `days` at face
      value would be over-reading the evidence by an unknown factor.

    The reference is the caller-supplied store age, never the window-filtered
    rows: those are empty in the case that matters most (every row predates the
    window), and an absent field there would wear the same face as the clean
    bill of health this exists to expose. `observed` is False when the window
    returned no row that reached the tallies — no rows, or only `skipped` ones —
    which is a verdict over nothing, and nothing is shorter than any window.

    Shaped this way because `app/routers/dashboard.py:521-525` already does the
    same job for the worker rollup with `window_hours` beside `window_start`,
    and its comment says why: a reader must be able to reproduce the number
    instead of guessing at "roughly two days".

    The arithmetic is `app.window_clamp.health_window_fields`, imported inside this
    body rather than at module scope on purpose: an insertion above this `def` moves
    every line anchor the architecture docs cite further down the file, and the only
    cheaper way to keep those citations pointing at their function is not to move the
    lines they name. The cost is one import per health call.

    The same `workers.db:runs` store is read by direct SQL by three instruments
    (`scripts/automod/landed_outcomes.py`, `scripts/util/bench_drop_watch.py` and
    `scripts/reasoning_by_job_class.py`), so this delegation is what keeps the
    endpoint and them from publishing two different depths for one store (#5180)."""
    from app.window_clamp import health_window_fields
    return health_window_fields(now, days, oldest_input, observed)


def compute_health(rows: list[dict], tasks: list[dict], days: int,
                   now: Optional[datetime.datetime] = None,
                   oldest_input: Optional[str] = None) -> dict:
    """Aggregate run rows into per-task and fleet health. Pure function.

    `oldest_input` is the age of the store the rows came from — the caller reads
    it with `WorkQueue.oldest_run_completed_at`, unfiltered by the window — and
    it is what lets the payload say "this 7-day verdict rests on 21 hours"
    instead of asserting 7 days it never saw. See `_health_window_fields`.

    `now` is the one instant every elapsed-time field is measured against, and
    it defaults to `_utcnow()` for the same reason `_is_task_due` takes one: the
    gap arithmetic below has to be askable at a chosen instant or it cannot be
    tested near a bound, and a fleet report that mixes two clocks is two
    reports. Production passes nothing — the route reads the wall clock once,
    here, and every field below inherits that single reading.

    Where the counts come from, and what one shared id does to them (#3730). A row's
    `runs`, and the `runs_in_window` a `stalled` entry carries (that field is this
    row's `runs` read again, not a second count), come from `by_task` — the tally
    keyed by `_row_task_id(row)`, i.e. the worker run record's own `task_id`. That id
    is also the number naming each job's run record on disk, `autonomy-runs/<task_id>/`
    (`_record_phrase`'s `rel`), so the rollup and the directory are one key rather than
    two stores that happen to agree. **One id declared by two task files therefore
    merges their histories here**: the tally is attributed to whichever file
    `task_by_id` kept — a dict comprehension over `tasks`, so the last glob match wins
    — and the count then contradicts the identity printed beside it. That is what the
    live tree showed on 2026-11-03 with `104` declared by both
    `104-artcraft-repo-sync.md` (armed daily, five records in `autonomy-runs/104/`) and
    `104-scheduled-ceiling-flip-gate-daily-record.md` (never armed, never run): one
    `104` row read `never_run=True runs_in_window=5`, and ArtCraft appeared in none of
    `tasks`, `idle_tasks` or `stalled` — absorbed here at `task_by_id`, and again by the
    idle pass's `not in seen` filter. So a shared id is legible as a row whose
    `never_run` and `runs_in_window` disagree about the same job, and the only honest
    reading of that pair is that the id names more than one task.
    `scripts/autonomy/validate_tasks.py` refuses both a duplicated `id:` and an `id:`
    that disagrees with its `NN-` filename prefix, which is what keeps this row from
    being produced silently again."""
    if now is None:
        now = _utcnow()
    by_task: dict[str, dict] = {}
    task_by_id = {str(t.get("id")): t for t in tasks}
    # #713: the cross-task artifact rollup, accumulated in THIS pass over the
    # rows. A second pass over the same list would be a second row filter, and
    # two filters that drift are the divergence this payload must not have: the
    # whole reason `artifacts` is worth reading is that its per-task totals are
    # the same numbers the `tasks` rows above carry.
    rollup = _rollup_new()

    for row in rows:
        status = row.get("status")
        if status == "skipped":
            continue
        tid = _row_task_id(row) or "unattributed"
        try:
            meta = json.loads(row.get("meta_json") or "{}")
        except (ValueError, TypeError):
            meta = {}
        summary = str(row.get("summary") or "")
        response = str(row.get("response_json") or "")
        duration = float(row.get("duration_seconds") or 0.0)

        # Historical rows predate meta_json, and empty responses were recorded
        # as successes — reclassify them so the numbers reflect reality.
        empty = bool(meta.get("empty")) or response.strip() == "(No response)" \
            or summary.strip() == "(No response)"
        # #832: a run whose empty terminal text was overruled by its declared
        # artifact sitting fresh on disk is recorded `success` and advances
        # `last_run`, so the health report has to agree with the scheduler or
        # the two surfaces disagree about the same row — and this reclassification
        # exists precisely to catch rows the scheduler got wrong, so a row it
        # decided on evidence it could read has to count as the run it says it
        # was. Every other empty row keeps its verdict, including the
        # pre-meta_json phantoms of the 2026-09-01 window and #79's dark week,
        # which carry no `status_basis` because no run record from that era has
        # a meta block at all.
        artifact_backed = (meta.get("status_basis") == "artifact"
                           and bool(meta.get("output_artifact")))
        # #1137: a run killed by a restart or a pool cancel is recorded by the
        # boot-time sweep as `status='interrupted'` and carries no timeout meta
        # — it never reached a timeout, the process holding it died. Reading
        # only the meta and the summary text is what made those runs invisible:
        # they spent the wall clock, wrote no row, and the fleet reported zero
        # timeouts while items were re-queued from scratch. The status is the
        # fact; the summary is prose and is not consulted for it.
        # #642: the text fallback now needs a row that is actually not a success.
        # It matched `runs.summary`, which since this round is the CLOSING of the
        # model's response rather than its opening — so it reads ordinary report
        # prose, and prose about timeouts is what a report that recovered from one
        # contains. `run_scheduled-task_20260909_084821_30159b` is `status='success'`
        # with no timeout in its meta and was counted as a timeout because its
        # summary says "already retrying the CV files that timed out last run"; the
        # same sentence arriving inside the last 300 characters is now the common
        # case, not the accident. So narrative decides only for a row that is not a
        # success, which is every row the fallback was written for: 143 of the 163
        # `TimeoutError`-prefixed rows in `workers.db` are `status='failed'` with no
        # `meta_json` at all, and a head-sliced `TimeoutError: ...` prefix is the only
        # evidence they carry. A `success` row states its own verdict, and prose
        # cannot overturn it.
        narrative_timeout = bool(status) and status != "success" and (
            "timed out" in summary or summary.startswith("TimeoutError"))
        timeout = bool(meta.get("timeout")) or bool(meta.get("pool_timeout")) \
            or status == "interrupted" or narrative_timeout
        # An interrupted row is a failure too — the work did not complete — so
        # its `duration_seconds` lands in `wasted_hours` below and a restart
        # shows up in the number that exists to catch wasted GPU.
        failed = status != "success" or (empty and not artifact_backed)
        # Which side of the line a failure belongs to, read off the record's own
        # verdict: `_record_failure` puts `failure_kind` into the meta the pool
        # stores on this row, and an absent field means `task` — the same default
        # `_fast_task_failure_seconds` reads at :3527, so the two readers of the
        # field cannot disagree about a row that predates it (#1807).
        #
        # `failures` deliberately keeps counting EVERY non-success row. It is the
        # numerator of `fail_rate` and the gate on `wasted_hours`, and a dispatch
        # that died in a landing's MCP restart did spend its wall clock: dropping
        # those rows out of that number would make an outage week read as cheap,
        # which is the opposite of what the field exists to catch. What the split
        # adds is the half the total cannot say — how much of a task's failure
        # count is the task's own, which is the only half that decides whether the
        # task is broken.
        infra_failure = failed and str(meta.get("failure_kind") or "task") == "infra"
        # #1507: the run record's own verdict, never a substring of the text —
        # a report that mentions the token is a reporting run.
        silent = run_is_silent(meta, response)

        e = by_task.setdefault(tid, {
            "task_id": tid, "runs": 0, "successes": 0, "failures": 0,
            "task_failures": 0, "infra_failures": 0,
            # #4920: a run whose every tool call was refused `server '…' not
            # open` is recorded `success`, so it is in NONE of the counts above:
            # not `failures`, not `infra_failures` (nothing raised, so no
            # `failure_kind`), not `empty`. Task #94's dead 13.7 s dispatch on
            # 2026-12-06 left this payload entirely clean while the fleet
            # produced nothing that night — which is the same blind spot #2619
            # and #4664 closed for script exits and turn caps, one layer up.
            # A count beside `infra_failures` because it is the same question —
            # whose fault is a night with no work — and the answer here is
            # "neither the task's nor an exception's; the surface was not there".
            "tool_surface_unavailable_runs": 0,
            "timeouts": 0, "empty": 0, "silent": 0, "silent_indicator_runs": 0,
            "max_turns_runs": 0, "tool_error_runs": 0,
            "runs_with_bundle": 0, "runs_without_bundle": 0,
            "claims_checked": 0, "claims_verified": 0, "claims_refuted": 0,
            "claims_insufficient": 0, "gap_runs": 0,
            "gpu_hours": 0.0, "wasted_hours": 0.0, "total_seconds": 0.0,
            "max_seconds": 0.0, "consecutive_failures": 0, "last_success": None,
            # #2619: runs whose SCRIPT reported a nonzero exit. A count, not a
            # rate: a nightly whose alarm rail was red three straight nights at
            # `fail_rate` 0.0 is the exact failure this field exists to make
            # visible, and "3" is what the watchdog's line has to print.
            "script_alarm_runs": 0,
            # #5029: monitor-mode runs whose source was unchanged, so no session
            # opened. Successes, never failures, empty or silent runs — a count so
            # a watcher that skips most days reads as working, not as idle.
            "no_change_runs": 0,
            "_streak_open": True,
        })
        e["runs"] += 1
        # #525: the claims a run asserted and what the verifier found on disk.
        # Counted from the per-claim statuses rather than trusting the bundle's
        # own rate field, so a source cannot write its own score.
        bundle = _row_claims(row)
        _rollup_add(rollup, tid, bundle)
        if bundle is None:
            e["runs_without_bundle"] += 1
        else:
            e["runs_with_bundle"] += 1
            for claim in bundle.get("claims") or []:
                # One extraction, shared with the rollup, so the two tallies of
                # the same claim cannot be counted by two different rules.
                status = _claim_status(claim)
                if status == "verified":
                    e["claims_verified"] += 1
                elif status == "refuted":
                    e["claims_refuted"] += 1
                elif status == "insufficient":
                    e["claims_insufficient"] += 1
            if bundle.get("gap"):
                e["gap_runs"] += 1
        e["total_seconds"] += duration
        e["max_seconds"] = max(e["max_seconds"], duration)
        e["gpu_hours"] += duration / 3600.0
        if failed:
            e["failures"] += 1
            # The split, and it is exhaustive by construction: one `failed` row
            # lands in exactly one of the two, so `task_failures + infra_failures
            # == failures` for every row and every task. `consecutive_failures`
            # is deliberately NOT split — it is the streak of runs that did not
            # produce work, whatever the reason, and changing it would move a
            # stall alarm's reading for a reason outside this item.
            e["infra_failures" if infra_failure else "task_failures"] += 1
            e["wasted_hours"] += duration / 3600.0
            if e["_streak_open"]:
                e["consecutive_failures"] += 1
        else:
            e["successes"] += 1
            e["_streak_open"] = False
            if not e["last_success"]:
                e["last_success"] = row.get("completed_at")
        if timeout:
            e["timeouts"] += 1
        if empty:
            e["empty"] += 1
        if silent:
            e["silent"] += 1
        # #2619: read from this row's own `meta_json` — the marker sits beside
        # `status`, not inside it, which is what lets an alarm show up while the
        # turn that ran the script is still recorded as a success. A reader of
        # this field never has to open the report file.
        if meta.get("script_alarm"):
            e["script_alarm_runs"] += 1
        if meta.get("monitor") == "no_change":
            e["no_change_runs"] += 1
        # #4920: the run's own `meta_json` marker again, never a re-derivation
        # here — the writer, the regrade script and this rollup all read
        # `app.tool_surface`, so the count and the rate cannot disagree.
        if meta.get(TOOL_SURFACE_KEY):
            e["tool_surface_unavailable_runs"] += 1
        if meta.get("stop_reason") == "max_turns":
            e["max_turns_runs"] += 1
        if int(meta.get("silent_failure_indicators") or 0) > 0:
            e["silent_indicator_runs"] += 1
        if int(meta.get("tool_errors") or 0) > 0:
            e["tool_error_runs"] += 1

    out_tasks = []
    for tid, e in by_task.items():
        e.pop("_streak_open", None)
        runs = e["runs"] or 1
        e["fail_rate"] = round(e["failures"] / runs, 3)
        e["silent_rate"] = round(e["silent"] / runs, 3)
        # Denominator is the claims that were CHECKED, not the runs. A [SILENT]
        # run asserted nothing, so counting it in a run-level denominator would
        # pull a task's refutation rate toward zero every time it said less —
        # which is how a fleet reports itself clean by doing nothing (#525).
        e["claims_checked"] = (e["claims_verified"] + e["claims_refuted"]
                               + e["claims_insufficient"])
        unverified = e["claims_refuted"] + e["claims_insufficient"]
        e["refuted_or_insufficient_rate"] = (
            round(unverified / e["claims_checked"], 3) if e["claims_checked"]
            else None)
        e["avg_seconds"] = round(e["total_seconds"] / runs, 1)
        e["gpu_hours"] = round(e["gpu_hours"], 2)
        e["wasted_hours"] = round(e["wasted_hours"], 2)
        e["max_seconds"] = round(e["max_seconds"], 1)
        e.pop("total_seconds", None)
        t = task_by_id.get(tid)
        if t:
            e.update({
                "name": t.get("name"), "status": t.get("status"),
                "frequency": t.get("frequency"),
                "failure_count": int(t.get("failure_count") or 0),
                "timeout_seconds": t.get("timeout_seconds"),
                "last_run": t.get("last_run"), "last_attempt": t.get("last_attempt"),
            })
            e.update(_health_gap_fields(t, now))
        else:
            e["name"] = "(unattributed)" if tid == "unattributed" else f"task {tid}"
            e["status"] = "unknown"
            # No task file, so no declared frequency and no stamps: None, not a
            # 0.0 that would read as "on cadence" to anything summing this field.
            e.update({k: None for k in _GAP_ROW_KEYS[:-1]})
            e["never_run"] = False
        out_tasks.append(e)

    out_tasks.sort(key=lambda x: x["wasted_hours"], reverse=True)

    # Tasks with a file but no runs in the window are worth seeing too.
    #
    # `runs: 0` with a `fail_rate` of 0.0 was the defect (#1401): a task whose
    # task-file `last_run` sits inside the window while its run row does not —
    # which is what a young store does to every task older than the rebuild —
    # rendered byte-identically to a task that ran and passed. A rate over zero
    # runs is no rate, so these two are null, the same way
    # `refuted_or_insufficient_rate` below is null over zero claims and
    # `stalled[].fail_rate` is null over zero rows; `unobserved_in_window` is
    # the marker for a consumer flattening `tasks` and `idle_tasks` into one
    # table, where the list a row came from is no longer visible.
    seen = {t["task_id"] for t in out_tasks}
    idle = [{"task_id": str(t.get("id")), "name": t.get("name"),
             "status": t.get("status"), "frequency": t.get("frequency"),
             # The same key set a running row carries, so a consumer flattening
             # `tasks` and `idle_tasks` into one table reads a zero rather than a
             # KeyError off a task that simply did not run.
             "runs": 0, "successes": 0, "failures": 0,
             "task_failures": 0, "infra_failures": 0,
             # #4920: zero for the reason #2619 and #4664 give for their keys — a
             # watchdog printing a column for every row must not KeyError on the
             # idle one, which is precisely where a stopped task lands.
             "tool_surface_unavailable_runs": 0,
             "timeouts": 0, "empty": 0,
             "silent": 0, "fail_rate": None, "silent_rate": None, "gpu_hours": 0.0,
             "unobserved_in_window": True,
             # #2619: zero because NO run was observed in the window — not
             # "checked and clean", which is what a row with runs reports.
             # #4664 adds `max_turns_runs` for the same reason #2619's own node
             # names: an idle row is where a stopped task lands, and a watchdog
             # that prints a column for every row must not die on this one.
             "script_alarm_runs": 0, "max_turns_runs": 0, "no_change_runs": 0,
             "wasted_hours": 0.0, "avg_seconds": 0.0, "max_seconds": 0.0,
             "runs_with_bundle": 0, "runs_without_bundle": 0,
             "claims_checked": 0, "claims_verified": 0, "claims_refuted": 0,
             "claims_insufficient": 0, "gap_runs": 0,
             "refuted_or_insufficient_rate": None,
             "consecutive_failures": 0, "last_success": None,
             "failure_count": int(t.get("failure_count") or 0),
             "last_run": t.get("last_run"),
             # An idle row is where a stopped task actually lands, so the gap
             # fields have to be here as much as on a row with runs: `runs: 0`
             # on its own cannot tell an overdue daily job from a weekly task
             # that has never yet been due.
             **_health_gap_fields(t, now)}
            for t in tasks if str(t.get("id")) not in seen]

    # The stall list, and the reason it is built from `tasks` rather than from
    # the rows in the window: a task that is not running is precisely the task
    # whose rows are missing, so anything derived from `by_task` could not
    # contain it — the shape #68 was in. Same predicate the scheduler's alert
    # uses (`next_run_gap`), same instant, so the report and the alert agree.
    # `runs_in_window` and `fail_rate` are carried ALONGSIDE the entry rather
    # than as a filter on it: #68's 30 in-window successes scored 0.0 and were
    # the reason nothing listed it. A passing rate suppresses nothing here.
    stalled = []
    for t in tasks:
        gap = next_run_gap(t, now=now)
        if not gap["past_next_run"]:
            continue
        row = by_task.get(str(t.get("id")))
        stalled.append({
            "task_id": str(t.get("id")), "name": t.get("name"),
            "status": t.get("status"), "frequency": t.get("frequency"),
            "expected_interval_seconds": gap["expected_interval_seconds"],
            "hours_since_last_run": gap["hours_since_last_run"],
            "hours_past_next_run": gap["hours_past_next_run"],
            "gap_ratio": gap["gap_ratio"],
            "never_run": gap["never_run"],
            "runs_in_window": (row["runs"] if row else 0),
            "fail_rate": (row["fail_rate"] if row else None),
            "hold": hold_reason(t, tasks, now=now),
            # #3070: the task's OWN `parked:` ruling, so this payload can say
            # which of its stalls are decisions. It is the same accessor the
            # watchdog row carries (`workers/fleet_watchdog.py:653`) and the one
            # Mission Control exempts on (`app/routers/dashboard.py:707-708`:
            # `parked_declaration(fm)` gates it), so the three stall surfaces
            # read one declaration, not two holding it and guessing. `hold`
            # cannot stand in for it: for any status but `up_next` it is the bare
            # status string (see `hold_reason` above), which is how #68, #98,
            # #100 and #101 all reached the payload reading `hold: 'draft'` on
            # 2026-10-20 while only the first two were parked by ruling.
            # A LABEL, never a filter: this list is the widened scan #1121 built
            # because #68 went dark ~50 cycles with every surface calling it
            # healthy, and dropping a declared park from it would re-create that
            # hole behind the very field that names the park. Membership is
            # `past_next_run` and nothing else.
            "parked": parked_declaration(t),
        })
    stalled.sort(key=lambda s: (-(s["gap_ratio"] or 0.0), s["task_id"]))

    total_runs = sum(t["runs"] for t in out_tasks)
    total_fail = sum(t["failures"] for t in out_tasks)
    # ONE read of the evidence totals. Summing them again here — as this block
    # did until #713 — gave the payload two answers to one question: the rollup
    # applies the unevaluable rule (a window whose runs carry no bundle reports
    # no rate), the old sum divided whenever any claim existed, and on the real
    # 2026-09-24 window they differed by exactly that (3 bundles / 46 bare rows:
    # `artifacts.refuted_or_insufficient_rate: null` next to
    # `fleet.refuted_or_insufficient_rate: 0.0`). A counting guard whose two
    # denominators are computed twice is the failure mode this file keeps
    # re-recording, so the fleet block now quotes the rollup instead of redoing
    # its arithmetic.
    artifacts = _rollup_finalize(rollup)
    return {
        "days": days,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "fleet": {
            "runs": total_runs,
            "failures": total_fail,
            "fail_rate": round(total_fail / total_runs, 3) if total_runs else 0.0,
            # Summed from the per-task rows, the same way `failures` above is, so
            # the split and the total it partitions cannot be computed twice and
            # drift. A fleet whose `failures` are all `infra_failures` is an
            # outage; one whose are all `task_failures` is a broken task, and the
            # two readings call for different people (#1807).
            "task_failures": sum(t["task_failures"] for t in out_tasks),
            "infra_failures": sum(t["infra_failures"] for t in out_tasks),
            # #4920: summed from the per-task rows exactly as the two splits above
            # are, so the count and the totals it sits beside cannot be computed
            # twice and drift. It is deliberately OUTSIDE `failures`: these runs
            # succeeded as far as the turn loop knows, and moving them into
            # `fail_rate` would charge a dead surface to the task's own health,
            # which is #1085's counter-argument in reverse. What it buys is the
            # one thing the other three numbers cannot say about task #94's
            # 2026-12-06 13.7 s dispatch — that the fleet's `fail_rate: 0.0`
            # night was a night nothing could be dispatched at all.
            "tool_surface_unavailable_runs": sum(
                t["tool_surface_unavailable_runs"] for t in out_tasks),
            "gpu_hours": round(sum(t["gpu_hours"] for t in out_tasks), 2),
            "wasted_hours": round(sum(t["wasted_hours"] for t in out_tasks), 2),
            "empty_runs": sum(t["empty"] for t in out_tasks),
            # #2619: an alarm rail that refuses to clear moves this count and
            # no other fleet number — each of the 2026-10-10..12 nights left
            # fail_rate, silent_rate and consecutive_failures untouched.
            "script_alarm_runs": sum(t["script_alarm_runs"] for t in out_tasks),
            # #5029: monitor runs that opened no session (source unchanged).
            "no_change_runs": sum(t["no_change_runs"] for t in out_tasks),
            # #4664: a run the harness stopped at its turn cap is recorded
            # `success` whenever its task declares no `output_artifact` — #3596
            # and #3623's deliberate rule, untouched here — so #74's two cap
            # deaths on 2026-11-26 and 2026-11-27 (`stop_reason: max_turns`,
            # `num_turns: 61`, 1,260.3 s and 1,769.7 s of a declared 3,000) moved
            # NO fleet number: `failures`, `timeout_runs` and `empty_runs` each
            # kept their clean value, and the one job that reads this endpoint
            # every 15 minutes printed a clean night. Counted per task since
            # #3596; this is the same sum `script_alarm_runs` above takes, which
            # is what makes the condition that item names — "moves this count and
            # no other fleet number" — visible rather than merely documented.
            "max_turns_runs": sum(t["max_turns_runs"] for t in out_tasks),
            "timeout_runs": sum(t["timeouts"] for t in out_tasks),
            # #525 pilot coverage next to the rate it produces. A window with a
            # low rate but most runs in `runs_without_bundle` is a window where
            # the rate describes a slice nobody chose — so the two are read
            # together or not at all. Quoted from the rollup rather than summed a
            # second time: see the note above the return, and `artifacts` below
            # for the same numbers grouped by artifact. A null rate here means
            # `artifacts.unevaluable` — over zero claims, or over a window whose
            # runs carry no bundle.
            "claims_checked": artifacts["claims_checked"],
            "claims_verified": artifacts["claims_verified"],
            "claims_refuted": artifacts["claims_refuted"],
            "claims_insufficient": artifacts["claims_insufficient"],
            "runs_with_bundle": artifacts["runs_with_bundle"],
            "runs_without_bundle": artifacts["runs_without_bundle"],
            "refuted_or_insufficient_rate": artifacts["refuted_or_insufficient_rate"],
            "evidence_unevaluable_reason": artifacts["unevaluable_reason"],
            "active_tasks": len([t for t in tasks if str(t.get("status")) == "up_next"]),
            "failed_tasks": [str(t.get("id")) for t in tasks
                             if str(t.get("status")) == "failed"],
            "paused_tasks": [str(t.get("id")) for t in tasks
                             if str(t.get("status")) == "paused"],
            # `oldest_input` / `window_clamped_to_hours`: how much of `days` the
            # rows above actually cover. Null when they cover it. Without these
            # the block reports `fail_rate` under a label ("the last N days")
            # that a young store silently contradicts (#1401) — which is how
            # this endpoint read "fleet healthy, nothing to pause" over ~21 h.
            **_health_window_fields(now, days, oldest_input, bool(by_task)),
        },
        "tasks": out_tasks,
        # #713: the artifact half of the same evidence, grouped by `check.path`
        # over these very rows. `tasks` answers "which job is unhealthy"; this
        # answers "which artifact does the fleet keep getting wrong", which no
        # per-task sum can — the refutations about one path are spread over the
        # tasks that each claimed something about it.
        "artifacts": _rollup_finalize(rollup),
        "idle_tasks": idle,
        # Tasks more than one period past their own next_run, whatever their
        # status — the field whose absence let a `fail_rate: 0.0` stand in for
        # "healthy" about a job that had not run in ~50 cycles (#1121).
        "stalled": stalled,
    }


def slot_arm_block(task: dict | None, new_status: str) -> Optional[str]:
    """Refusal reason if arming `task` to `new_status` would dispatch it onto an
    optional LLM slot that is switched off; None when nothing blocks the write.

    A task that declares `requires_slot: <program>` exists to measure *that* engine
    against the primary, and `app.llm_slots.is_enabled` is the one authority on
    whether the program is meant to be running. Both status writers ignored it:
    vault commit `a6c363d6` parked #85 (`Secondary Routing Eval`) with its reason in
    the message — "#1328 uninstalled the secondary engine, so there is no slot to
    measure; flipping the flag now OOMs GPU 2" — and an unattributed write four days
    later moved it `draft -> up_next` with `secondary_enabled: false` still in force
    (#1555). With the slot off, `resolve_model_alias('secondary')` answers `primary`,
    so the run is 120 trials against the engine it claims to compare, on the box's
    main model, next to a loaded 95 GiB table.

    This one BLOCKS where `status_change_note` only reports, because the two
    situations differ: reporting is right for a transition a human may legitimately
    make (`up_next` -> `in_progress` is a job claiming its own task), and arming a
    slot-bound task is not one. The measurement script already refuses from the other
    side — `eval/secondary_routing_eval.py` returns `EXIT_SLOT_DISABLED = 7` when the
    slot is off (pinned by `test_a_disabled_secondary_slot_exits_7_before_the_first_
    request`), and the task's own body calls that "the job being parked, not a
    failure". Only the writers lacked it, and there is no bypass key: a bypass is
    what un-parking it looked like.
    """
    if str(new_status or "").strip() not in RUNNABLE_STATUSES:
        return None  # parking is never blocked, whatever the slot says
    slot = str((task or {}).get("requires_slot") or "").strip()
    if not slot:
        return None
    from app import llm_slots

    if llm_slots.is_enabled(slot):
        return None
    flag = next((f for f, prog, _on in llm_slots.slots() if prog == slot), slot)
    return (
        f"task #{(task or {}).get('id')} declares `requires_slot: {slot}` and "
        f"`{flag}` is false, so that engine is not booted: arming it would dispatch "
        f"the job onto the slot it exists to measure (the eval itself exits 7 on "
        f"that). Boot the engine or set `{flag}: true` — which needs the GPU headroom "
        f"the park noted — and it arms normally."
    )

# ── #3625: a numbered task file that forgot its own id ────────────────────────────
#
# `105-check-health-census-weekly.md` carried its number under `task_id:` instead of
# `id:`, so its dict had no `id` key at all. `GET /api/autonomy/health` rendered that as
# `task_id: 'None'` — `str(t.get("id"))` with no default, seven sites in this module —
# and the payload line was the least of it: the write-back looks a task's file up by
# its `NN-` name prefix, so with `task_id=None` `_find_task_file` finds nothing and
# `_update_task_field` returns without raising (the `if not path: return` above this
# block). A task whose file is mis-keyed therefore has every `status`, `last_run` and
# `failure_count` write dropped in silence, which is a worse failure than the cosmetic
# row that got it found. `~/lloyd-data/autonomy-runs/` has no `None` directory, so no
# such task ever dispatched while this was live — the loss was in the board's state, not
# in runs.
#
# The fix is here, at the one loader every consumer reads through, and not at the render
# sites: the filename prefix is already this codebase's id authority
# (`_find_task_file` resolves by `f"{id}-"`, `agent_mcp/autonomy.py::_next_task_id` mints
# new ids from the same prefix), and it is the only number that cannot disagree with the
# lookup the task has to survive. A `"?"` default at the render site would have renamed
# the symptom to `task_id: '?'` and left the silent write loss exactly where it was.
# The warning is not decoration: `scripts/autonomy/validate_tasks.py` drops an id-less
# numbered file from its id map with no message (`if tid: parsed[tid] = fm`), so without
# this line the file shape is invisible to every instrument on the board — and a repair
# nobody is told about is how one wrong key sat for a month.
#
# Placed at the bottom of the module, and the call site inside `_parse_task_file`
# replaced a line instead of adding one: `architecture/` cites this module by line
# number at :710, :2000, :2819, :2899, :4586, :4636 and :4938, and any line inserted
# above those moves all seven numbers out from under the prose that cites them.
# `agent_mcp/autonomy.py`'s `frontmatter.get("id", 0)` — which renders the same file as
# `task_id: 0` — is deliberately untouched; widening there is the owed-check's call.

def _id_from_filename(task: dict, path: Path) -> dict:
    """Give a numbered task file the id its front matter failed to declare.

    Returns `task` with `id` set to the `NN-` prefix of `path.name`, or unchanged in
    three cases: the file declares an id (even one that disagrees with its name —
    reconciling a disagreement is `validate_tasks`'s job, and overwriting a declared id
    from the name would make the two spellings fight), the name carries no leading
    number (`_config.md` and the report artifacts beside it, which `_iter_task_files`
    skips for the same reason and which must not gain an id or a nightly warning), or
    the value is blank. The int is what a declared `id: 105` already parses to, so a
    repaired task is indistinguishable from a healthy one downstream.
    """
    declared = task.get("id")
    if declared is not None and str(declared).strip():
        return task
    match = re.match(r"(\d+)-", path.name)
    if not match:
        return task
    task["id"] = int(match.group(1))
    logger.warning(
        "%s is a numbered task file with no `id:` in its front matter: using %s from "
        "its filename. Until that key is written, every status/last_run/failure_count "
        "write for this task reaches its file only because of that fallback, and "
        "`scripts/autonomy/validate_tasks.py` does not see the task in its id map.",
        path.name, task["id"])
    return task


# ── Run-record front matter, memoised ───────────────────────────────────────
#
# `_newest_run_record` walks every `run_*.md` of a task, and `hold_reason` asks
# it for every task on every dashboard pass (`_VAULT_SCAN_TTL_S`, 10 s) and every
# dispatch tick. Profiled 2026-11-12: 1,002 records across 42 tasks, 4.4 s of a
# 4.9 s `_autonomy` pass in `yaml.safe_load` — the pure-Python loader, and no
# cache, though a record is written once and never again. Kept per path on
# (mtime_ns, size), signature taken BEFORE the read (`app.frontmatter.FM_MEMO`
# explains that order), parsed with libyaml where it is built. The read rule is
# the one `_newest_run_record` always had — an unanchored split on "---\n" — so
# no record changes verdict; None means "skip it", exactly the old `continue`s.

try:
    _RunRecordLoader = yaml.CSafeLoader  # type: ignore[attr-defined]
except AttributeError:  # pragma: no cover
    _RunRecordLoader = yaml.SafeLoader

_RUN_RECORD_MEMO: dict[str, tuple[tuple[int, int], object]] = {}
_RUN_RECORD_MEMO_MAX = 50_000


def _run_record_fm(path):
    """The parsed front matter of one run record, or None when it must be skipped."""
    key = str(path)
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if sig is not None:
        hit = _RUN_RECORD_MEMO.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    try:
        parts = path.read_text(encoding="utf-8").split("---\n", 2)
        if len(parts) < 2:
            return None
        fm = yaml.load(parts[1], Loader=_RunRecordLoader)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if sig is not None:
        if len(_RUN_RECORD_MEMO) >= _RUN_RECORD_MEMO_MAX:
            _RUN_RECORD_MEMO.clear()
        _RUN_RECORD_MEMO[key] = (sig, fm)
    return fm


# ── Where a skill's own files live, named in the prompt that names them ───────
#
# A folder-skill's body is a map, not the procedure. `autonomy-data-pipeline`'s
# SKILL.md says "**Read the sibling before you run the step it belongs to**" and lists
# its siblings by bare filename, but `_load_skill_content` above returns text and drops
# the path it read it from, and `_build_task_prompt` splices that text with no directory
# anywhere in it — so a run told to open `step0-kg-health-snapshot.md` has to guess
# where skills live before it can obey. Measured through the real loader and builder on
# the live task-24 file: a 12,049-character prompt saying `Read the sibling` once and
# naming no directory at all. That guess is what a run spent its budget on:
# `run_scheduled-task_20261221_015543_d6eddf` globbed the code repo for the skill folder
# (no matches), escalated to a Glob rooted at the home directory, was refused there by
# the credential-read deny — correctly, since a pattern that runs past a root names what
# is inside it and the home holds the SSH private keys — and gave up, recording `success`
# with zero pipeline steps run and the `memory/vault-maintenance/<date>.md` log unwritten
# where 40 of its 41 traced sibling runs wrote it. The guard is right and stays exactly
# as it is; the prompt was the thing that was missing.
#
# Placed at the bottom of the module, and the call site inside `_build_task_prompt`
# replaced a line instead of adding one: `architecture/` and the doc-claim tests cite
# this module by line number, and any line inserted below those numbers moves every
# number beneath it out from under the prose that cites it.


def _skill_directory(reference: str) -> Optional[str]:
    """The absolute directory `reference` names a skill at, or None.

    The same shape rule and the same misses as `_load_skill_content`, one line above
    each of that function's own reads, so the answer is always the directory its content
    came from: a slash or a `.md` suffix is a path and nothing else, and its parent is
    returned only when the file is really there — a path miss is terminal, never
    reconciled against a slug's convention root, which would name a directory the
    content never came from. A slug goes through `find_active_skill` over the roots that
    loader passes — read late from the module, so a caller that points the roots at a
    fixture tree moves the content and this answer together. None is an answer, not a
    fallback, and `run_task` already refuses a run whose skill will not load, so a None
    here is reachable only from a caller that has content in hand.
    """
    ref = str(reference or "").strip()
    if not ref or ref.lower() in ("null", "none"):
        return None
    if "/" in ref or ref.endswith(".md"):
        expanded = Path(ref.replace("~", str(Path.home())))
        return str(expanded.parent) if expanded.is_file() else None
    from agent_mcp.skills import SKILLS_DIRS, find_active_skill
    active = find_active_skill(ref, roots=[*SKILLS_DIRS, vault_root() / "skills"])
    return str(active.skill_file.parent) if active else None


def _skill_dir_notice(task: dict) -> str:
    """The line telling a run where its skill's sibling files are, or "" for none.

    `skill_name` first and `skill_path` only when that is empty, which is the order
    `run_task` loads a skill in. An empty string is the whole answer for a task with no
    skill and for a reference that resolves nowhere: the prompt then keeps the exact
    bytes it has today, because a line reading `` would tell a run to open a file named
    nothing. When it does speak, the text it returns is wrapped in newlines so the
    header above and the skill body below each keep their own blank line.
    """
    reference = str(task.get("skill_name") or "").strip()
    if not reference:
        reference = str(task.get("skill_path") or "").strip()
    directory = _skill_directory(reference)
    if not directory:
        return ""
    return (
        f"\n[SYSTEM: This skill's SKILL.md was loaded from `{directory}`. When the body "
        "below names a file by bare filename — a sibling procedure or step file — that "
        f"file is in this same directory: open it at `{directory}/<filename>` with the "
        "Read tool. Do not go looking for it: a Glob rooted at the home directory is "
        "refused there by the credential-read deny, and the search spends a tool call "
        "this task may not have to spare.]\n"
    )
