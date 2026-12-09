"""session-distill source — mines ~/lloyd-data/sessions/*.json for patterns.

Each eligible session becomes one queue item; the handler asks the primary
model to identify repeated failures, unresolved questions, or gap signals, and
writes findings to
`~/lloyd-data/_pipeline/vault-derived/pending-research/session-distill/{yyyy-mm-dd}/`
— the leaf is this module's own `NAME`, one dated directory per run.

**A session is distilled once, after it goes quiet.** The four gates below
each exist because the original selection had none of them, and the cost was
not subtle: one chat was distilled 44 times, another 22, and the eight worst
account for 138 of this source's runs.

  * *Once.* Selection keyed on an `mtime > last_mtime` watermark, and a
    session's mtime advances with every message it receives. So an active chat
    crossed the watermark again on the very next tick, forever, and the queue's
    `dedup_key` could not help — `mark_completed` releases it by design, since
    most sources do want to re-run the same key later. Per-session `done:`
    markers replace the moving watermark, and they also fix its mirror-image
    bug: a session that was skipped while busy used to be stranded below the
    advanced watermark and never looked at again.
  * *Quiet.* A chat still being typed into is not a transcript to learn from.
  * *A user session.* `platform: worker` and `platform: autonomy` sessions are
    this system talking to itself. Distilling them fed Lloyd's own triage
    transcripts back in as observations about the user, and 12 of them had
    already been mined that way.
  * *A transcript, not a sidecar.* A reduction sidecar shares this directory and
    this `*.json` glob with the sessions it records, and it is not a conversation:
    its whole payload is the call ids the reducer dropped. It walks through the
    other three gates untouched, because it names no platform and
    `is_user_session` is a deny-list that reads a missing platform as the web UI.
    `app.harness.microcompact.is_reduction_sidecar`, imported rather than
    restated, is the one rule that tells the two files apart (#3815, #3934).
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from workers.queue import WorkQueue, QueueItem
from workers.sources import DECLINED
from workers.sources._common import (
    parse_confidence, run_prompt_on_primary, staged_pending_bound_hit,
    write_staging_note,
)

logger = logging.getLogger("lloyd-workers.session_distill")

NAME = "session-distill"
DEFAULT_PRIORITY = 70
from app import kg_store  # read here to count this run's own writes (#1743)
from app.harness.microcompact import is_reduction_sidecar  # #3815's one naming rule
from app.paths import SESSIONS_DIR  # anchored to DATA_ROOT, not $HOME/lloyd

_MAX_ENQUEUE_PER_TICK = 3

#: How many of this source's staged notes may sit `review_status: pending`
#: before it stops offering work at all (#3530). The operator's number is
#: `workers.sources.session-distill.max_staged_pending` — a key that did not
#: exist when this was written, and the reason it exists now is that this
#: source's per-tick output was a hard-coded `_MAX_ENQUEUE_PER_TICK` above, so
#: until the pile bound landed the only lever on this producer at all was
#: switching the whole source off.
#:
#: 60 sits BELOW the 105 `pending` notes measured in this source's staging tree
#: on 2026-10-28, all 105 of them pending, so the bound bites the day it lands.
#: It is lower than bench-mine's 150 because this pile is smaller and its one
#: partial consumer — `skills/research-queue-generator/SKILL.md`, which reads
#: the `## Gaps` sections of the LAST THREE DAYS of notes on job #65 — stops
#: reading a note on day four, so a note older than three days is unreviewed in
#: every sense. Not a tuned number: #3530's owed entry rules the value once the
#: lane takes a promotion.
DEFAULT_MAX_STAGED_PENDING = 60

#: Iteration ceiling for one distill turn, when `workers.sources.session-distill`
#: names no `max_turns`. It was a literal at the call site, so moving it took a
#: code change and a deploy, while 42% of runs to 2026-09-11 died on
#: `stop_reason=max_turns` (#1460, bench-mine's #896 treatment). The value
#: rides the queue payload, so an item enqueued under one budget runs under it.
DEFAULT_MAX_TURNS = 15

# How long a session must have sat untouched before it is worth distilling.
_QUIET_SECONDS = 30 * 60

# The head of a session file is read first to find its platform: most
# producers write the field within the first few keys, while the file itself
# carries the whole transcript and runs to megabytes, and this check happens
# per candidate, per tick. A head with no `platform` in it is NOT read as a
# user session (#1271): the chat path's `_save_session_meta` merges keys into
# an existing file, so a session can carry `platform` after an 8 KB messages
# array — measured 2026-09-19, 104 of 3,502 files, 7 of them `worker` and 24
# `browser`, mined as human chats. A miss parses the whole file and reads the
# top-level key, cached per (path, mtime) so an unchanged file is parsed once.
# A top-level key only: the regex would also match a nested "platform" inside
# a message's structured content, which is not the session's.
_PLATFORM_PREFIX_BYTES = 8192
_PLATFORM_RE = re.compile(r'"platform"\s*:\s*"([^"]*)"')
_FULL_PARSE_CACHE: dict[str, tuple[int, str]] = {}
_FULL_PARSE_CACHE_MAX = 4096


def _done_key(name: str) -> str:
    return f"done:{name}"


def _session_platform(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            head = f.read(_PLATFORM_PREFIX_BYTES)
    except OSError:
        return ""
    # Only trust the head when it opens the top-level object and the match is
    # the object's first-level key region, i.e. before any nested structure.
    m = _PLATFORM_RE.search(head)
    if m and "{" not in head[1:m.start()]:
        return m.group(1)
    return _full_platform(path)


def _full_platform(path: Path) -> str:
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return ""
    key = str(path)
    hit = _FULL_PARSE_CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    value = data.get("platform") if isinstance(data, dict) else None
    platform = value if isinstance(value, str) else ""
    if len(_FULL_PARSE_CACHE) >= _FULL_PARSE_CACHE_MAX:
        _FULL_PARSE_CACHE.clear()
    _FULL_PARSE_CACHE[key] = (mtime, platform)
    return platform


def _eligible(path: Path, mtime: float, now: float) -> tuple[bool, str]:
    """Whether this session file is worth distilling, and why not if it isn't.

    The name test comes first and is not redundant with the three gates below it, which
    a sidecar walks straight through: `reduction_sidecar_path` writes its record with no
    `platform` key, and `is_user_session` is a deny-list that reads a missing platform as
    the web UI. Measured on the live store 2026-11-08: of 147 sidecar files, `_eligible`
    answered `(True, "")` for 145 — the other 2 were written inside `_QUIET_SECONDS` and
    failed the quiet gate, not this one — and `_scan` returned 156 candidates of which 145
    were sidecars, oldest-first, so one sat third in `_MAX_ENQUEUE_PER_TICK = 3`.
    `is_session_active(path.stem)` does not catch one either: the stem carries the
    suffix, so no live session matches it.

    One site, not one in `_scan` as well: `_scan` is `_eligible`'s only caller and calls
    it per candidate, so a second test would be a second place to be wrong. The naming
    rule is #3815's, imported — the suffix is spelled in exactly one module.
    """
    from app.sessions_io import is_session_active, is_user_session

    if is_reduction_sidecar(path.name):
        return False, "a reduction sidecar, not a transcript"
    if now - mtime < _QUIET_SECONDS:
        return False, "still active"
    if is_session_active(path.stem):
        return False, "a turn is running"
    if not is_user_session({"platform": _session_platform(path)}):
        return False, "not a user session"
    return True, ""


def _scan(now: float, already_done: set[str]) -> list[tuple[float, Path]]:
    """Oldest-first eligible sessions. Blocking; called via a thread."""
    out: list[tuple[float, Path]] = []
    for p in SESSIONS_DIR.glob("*.json"):
        if p.name in already_done:
            continue
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        ok, _why = _eligible(p, m, now)
        if ok:
            out.append((m, p))
    out.sort()
    return out


_LEGACY_CURSOR = "last_mtime"


def _migrate_legacy_cursor(queue: WorkQueue) -> int:
    """Convert the old `last_mtime` cursor into per-session markers, once.

    Without this the fix is a regression on its own history: the old cursor
    was the only record that a session had been considered, so dropping it
    makes every session below it eligible again — 143 files here, most of
    them already distilled, re-offered three per tick.

    A session at or below the cursor was enqueued at some point, because the
    cursor only ever advanced over items that were. The key is deleted after,
    so the markers are the sole authority from here on and no cursor is left
    for a session to be stranded behind.

    A sidecar is skipped, and not because it was ever enqueued: this walk does not
    consult `_eligible` — its question is "was this considered", not "is this worth
    distilling now" — so without the test it would file a permanent `done:` marker for a
    record that was never a session, which is what a marker here means. Dead code on the
    live box in one sense (`last_mtime` was deleted by the first run that found it, so
    this returns 0 today and no marker count moves when it lands), correct code in every
    sense, and pinned by a seeded cursor.
    """
    cursor = queue.wm_get(NAME, _LEGACY_CURSOR)
    if cursor is None:
        return 0
    try:
        cutoff = float(cursor)
    except ValueError:
        cutoff = 0.0
    seeded = 0
    for p in SESSIONS_DIR.glob("*.json"):
        if is_reduction_sidecar(p.name):
            continue
        try:
            if p.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        if queue.wm_get(NAME, _done_key(p.name)) is None:
            queue.wm_set(NAME, _done_key(p.name),
                         json.dumps({"why": "migrated from last_mtime cursor",
                                     "at": time.time()}))
            seeded += 1
    queue.wm_delete(NAME, _LEGACY_CURSOR)
    logger.info("session-distill: migrated the last_mtime cursor into %d markers", seeded)
    return seeded


async def enqueue_if_due(queue: WorkQueue, src_cfg: dict) -> str | None:
    """Offer a session to distil, unless the pile this source already staged is
    still unreviewed past `max_staged_pending` (#3530), when it returns
    `DECLINED` and offers nothing.

    The bound returns BEFORE the scan, the enqueue and the cursor migration, so
    it touches no watermark at all: the `done:<session>.json` markers are what
    keep one session from being distilled twice, and a skipped tick that
    dropped them would re-distill every eligible session the first time the
    pile drained. Nothing here marks a session done on a skipped tick either, so
    the same slate is offered again rather than retired.
    """
    import asyncio

    if await staged_pending_bound_hit(NAME, src_cfg, DEFAULT_MAX_STAGED_PENDING):
        return DECLINED

    if not SESSIONS_DIR.exists():
        return

    await asyncio.to_thread(_migrate_legacy_cursor, queue)

    # One watermark row per session already handled. Read whole rather than
    # queried per candidate: it is a few hundred rows against one connection.
    done = {k[len("done:"):] for k in queue.wm_keys(NAME) if k.startswith("done:")}
    candidates = await asyncio.to_thread(_scan, time.time(), done)

    enqueued = 0
    for m, p in candidates[:_MAX_ENQUEUE_PER_TICK]:
        new_id = queue.enqueue(
            source=NAME,
            kind="distill",
            payload={"session_path": str(p), "mtime": m,
                     "max_turns": int(src_cfg.get("max_turns", DEFAULT_MAX_TURNS))},
            priority=int(src_cfg.get("priority", DEFAULT_PRIORITY)),
            dedup_key=f"session-distill:{p.name}",
        )
        if new_id is not None:
            enqueued += 1
    if enqueued:
        logger.info("Enqueued %d session-distill items (%d eligible, %d already done)",
                    enqueued, len(candidates), len(done))


def _facts_without_source(session_id: str) -> int | None:
    """How many facts this run's session wrote that landed with no `source_doc`.

    The leak is #1743: the prompt told the turn to call `fact_add` and never told
    it to stamp a source, and 9 rows reached `facts_idx` with `source_doc IS
    NULL` — a fact with no source has no handle to revert it by, and the only
    surface that noticed was the next knowledge health report, a day later. This
    is the run's own write record instead: `facts_idx` attributes rows by the
    session id the harness forwards in the call's `_meta` (#1709), so the run that
    leaks is the run that says so.

    `None`, never `0`, when there is nothing to read. An index that will not open
    or a turn that never got a session id produced no measurement, and a zero
    here is a claim of a clean run — the failure shape this whole function exists
    to prevent is a check that reports success because it measured nothing.
    """
    if not session_id:
        return None
    try:
        rows = kg_store.store().facts_idx.for_session(session_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable index is not a clean run
        logger.warning("session-distill: could not read the write record for %s: %s",
                       session_id, exc)
        return None
    return sum(1 for r in rows if not str(r.get("source_doc") or "").strip())


def _turn_budget(item: QueueItem) -> int:
    """The iteration budget this item was enqueued under.

    An item queued before the key existed carries none and runs at the
    default, so a config change never strands already-queued work.
    """
    return int((item.payload or {}).get("max_turns") or DEFAULT_MAX_TURNS)


def distill_prompt(session_path: str) -> str:
    """The prompt one distill turn runs, for the transcript at `session_path`.

    A function rather than a literal inside `execute` so a measurement can run
    this job's turn byte for byte: `eval/run_scratchpad_ab.py` (#1632) replays
    it, and a copy of the prose there would drift the way
    `scripts/replay_run_state.py::distill_prompt` already has (it predates the
    guardrail and provenance paragraphs).
    """
    return (
        f"You are analyzing a saved Lloyd session transcript to distill what we can "
        f"learn from it. The session file is at: {session_path}\n\n"
        f"Read the file using the Read tool, then identify:\n"
        f"1. Any repeated user struggles or failed assistant attempts\n"
        f"2. Knowledge gaps — questions Lloyd couldn't confidently answer\n"
        f"3. Patterns that could become a skill (if the same sequence of tools is "
        f"invoked in a reliable order)\n"
        f"4. Durable facts about the user that should be captured\n\n"
        f"CRITICAL GUARDRAIL: If the session is trivial (health check, empty, routine "
        f"maintenance, <5 messages, no substantive content), return sections with "
        f"'- none' or '- N/A' for each category. Do NOT create entities, facts, or "
        f"observations about the session itself (e.g., 'the session was short', "
        f"'had no unresolved threads', 'involved no external papers'). Only extract "
        f"facts about actual topics discussed, not metadata about the session's "
        f"characteristics. Sessions themselves are never entities. When calling "
        f"fact_add, ONLY create entities for real-world topics (people, companies, "
        f"technologies, concepts) — never for the session, the conversation, or "
        f"metadata about the interaction. If the session has no substantive topics, "
        f"return the distillation sections with '- none' and do NOT call fact_add.\n\n"
        f"PROVENANCE: every fact_add call you make must pass `source_doc` set to the "
        f"transcript you are distilling — {session_path}. Pass that path verbatim, "
        f"in full, and do not substitute a vault note, an entity name or an empty "
        f"string. A fact with no `source_doc` cannot be attributed to this run or "
        f"reverted later, so the tool refuses one declared EXTRACTED or INFERRED: "
        f"omitting the field does not skip the check, it loses the fact.\n\n"
        f"Return in this structure:\n"
        f"## Struggles\n- ...\n\n## Gaps\n- ...\n\n## Skill Candidates\n- ...\n\n"
        f"## Durable Facts\n- ...\n\n## Confidence\n<0.0-1.0>: <justification>\n"
    )


async def execute(item: QueueItem) -> dict[str, Any]:
    session_path = item.payload.get("session_path", "")
    session_name = Path(session_path).stem

    prompt = distill_prompt(session_path)
    turn = await run_prompt_on_primary(
        prompt, max_turns=_turn_budget(item), source=NAME,
        title=f"distill {session_name}")
    # The turn may have written facts before it died, so the leak count belongs on
    # both outcomes — a run that hit `max_turns` after three unsourced writes is
    # still the run that made them (#1743).
    without_source = _facts_without_source(turn.session_id)
    if not turn.ok:
        # 135 of this source's 356 notes have the body "(no response)". An
        # empty turn is a failed run, and the retry is this source's own: the
        # pool completes an in-band failure rather than requeueing it, so the
        # next scan is what tries again, and `_mark_done_if_exhausted` is what
        # stops that being a cycle.
        logger.warning("session-distill %s: %s", session_name, turn.failure_summary())
        _mark_done_if_exhausted(item)
        return {"status": "failed",
                "summary": f"{session_name}: {turn.failure_summary()}",
                "meta": {"empty_response": True, "stop_reason": turn.stop_reason,
                         "num_turns": turn.num_turns,
                         "facts_without_source": without_source}}

    if without_source:
        # Loud in the log as well as on the run row: this is the field the next
        # knowledge health report would otherwise be the first to notice.
        logger.warning("session-distill %s: %s fact(s) landed with no source_doc",
                       session_name, without_source)
    conf = parse_confidence(turn.text)
    path = write_staging_note(
        source=NAME,
        slug=session_name[:40],
        body=turn.text,
        confidence=conf,
        rationale=f"distilled from {session_name}",
        source_refs=[session_path],
    )
    _mark_done(Path(session_path).name, "distilled")
    _clear_failures(Path(session_path).name)
    # One finding from a HUMAN chat session → one draft `class: improvement` item
    # naming the bench that would show it fixed (`workers/sources/_distill_filing.py`,
    # `workers.sources.session-distill.file_improvements`, default on). Off the loop,
    # bounded, journaled, and it never raises into the distill.
    from workers.sources import _distill_filing as distill_filing
    filing = await distill_filing.maybe_file(session_path, turn.text)
    return {
        "status": "success",
        "summary": f"distilled {session_name}",
        "response": turn.text,
        "artifact_path": str(path),
        "meta": {"stop_reason": turn.stop_reason, "num_turns": turn.num_turns,
                 "facts_without_source": without_source,
                 "improvement_filing": {k: filing.get(k) for k in
                                        ("decision", "item_id", "metric", "why")}},
    }


def _clear_failures(file_name: str) -> None:
    """Forget earlier failed attempts once a session finally distils."""
    try:
        from workers.queue import get_queue
        get_queue().wm_delete(NAME, _fail_key(file_name))
    except Exception:
        pass


def _mark_done(file_name: str, why: str) -> None:
    """Record that this session will not be offered again."""
    try:
        from workers.queue import get_queue
        get_queue().wm_set(NAME, _done_key(file_name),
                           json.dumps({"why": why, "at": time.time()}))
    except Exception as exc:
        logger.warning("could not record session-distill marker for %s: %s",
                       file_name, exc)


def _fail_key(name: str) -> str:
    return f"fail:{name}"


def _mark_done_if_exhausted(item: QueueItem) -> None:
    """Count a failed attempt, and give up once there have been enough.

    **The count cannot come from the queue item.** This reads `item.attempts`
    in its first cut, on the belief that a returned `{"status": "failed"}`
    goes back through the queue's retry path and increments it. It does not:
    `workers/pool.py` records the failed run and then calls `mark_completed`
    on the item regardless, so only a *raised* exception ever reaches
    `mark_failed`. `item.attempts` is therefore 1 on every failed distill, the
    give-up branch never fired, and the session came back on the next tick
    with no marker to stop it — 39 failed runs in the eight hours after that
    shipped, one session enqueued 21 times.

    So the attempt count is a watermark of this source's own, beside the
    `done:` markers, and it is cleared when a session finally succeeds.
    """
    from app.config import CONFIG

    name = Path(item.payload.get("session_path", "")).name
    if not name:
        return
    max_attempts = int((CONFIG.get("workers") or {}).get("max_attempts", 3))
    try:
        from workers.queue import get_queue
        queue = get_queue()
        attempts = int(queue.wm_get(NAME, _fail_key(name)) or 0) + 1
        if attempts >= max_attempts:
            _mark_done(name, f"abandoned after {attempts} failed attempts")
            queue.wm_delete(NAME, _fail_key(name))
        else:
            queue.wm_set(NAME, _fail_key(name), str(attempts))
    except Exception as exc:
        logger.warning("could not record a session-distill attempt for %s: %s",
                       name, exc)
