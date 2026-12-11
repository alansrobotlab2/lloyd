"""Session-list / transcript / active-proc / cancel / inject endpoints."""

import asyncio
import json
import logging
import os
import time

import psutil
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from datetime import datetime, timezone

from app import sessions_io
from app.date_fidelity import refusal_detail
from app.next_session_notes import peek_next_session_notes, write_next_session_note
from app.paths import SESSIONS_DIR
from app.sessions_io import (
    HEAD_PLATFORM_WINDOW,
    head_names_a_machine_platform,
    is_background_session_name,
    is_conversation_session,
    is_user_session,
    is_session_active,
    names_a_machine_platform,
    get_cancel_event,
    get_queue_state,
    drain_pending,
    get_active_session_id,
    enqueue_ambient_prefetch,
    clear_ambient_prefetch,
    peek_ambient_prefetch,
    set_ambient_decision,
    get_current_turn,
    mutate_session,
    AmbientPrefetchEntry,
)


router = APIRouter()
logger = logging.getLogger("lloyd-server")


def _last_active_ts(path, data: dict) -> float:
    """When the *conversation* was last active, not when its file was last
    written.

    Background writers touch a session file long after the talking stopped
    — post-session capture stamps `captured`, the titler writes `title`,
    TodoWrite persists a checklist. Under an mtime sort each of those
    silently promotes an old session to the top of the history, and a
    backfill that touches every session at once reorders the whole list.
    `last_active` is written by the message-append path only, so it means
    what the list is actually trying to show.
    """
    raw = data.get("last_active") or ""
    try:
        # Offset-bearing local ISO since #1154 (`sessions_io.session_now_iso`),
        # naive local before it, `Z` from the old Inner Voice stub. `.timestamp()`
        # puts all three on one axis — a naive value is read as host local —
        # so a mixed directory sorts by instant and never compares naive with
        # aware.
        return datetime.fromisoformat(raw).timestamp()
    except (TypeError, ValueError):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0


def _collect_chat_sessions(dir_path, limit: int = 50) -> dict:
    """Build the chat listing for `dir_path`: every session that is a conversation.

    BLOCKING by design — it walks a directory of whole transcripts — and the
    handler below is what keeps it off the event loop. It is the shape
    `_collect_background_sessions` already has for the other half of the
    bifurcation, and for the same reason: everything here is pure reads over a
    snapshot list with no shared mutable state, so the WHOLE body can be handed
    to a worker thread unchanged — the `*.json` walk, the four-part name skip,
    the whole-file reads and the row build. Nothing in it is loop-local, and the
    walk is a third of the hold (`SESSIONS_DIR.glob("*.json")` measured 21-35 ms
    over two passes on 2026-10-16 through a ~10,170-entry directory, against the
    read+parse 53 ms of the 86 chat-shaped files), so offloading only the reads
    would leave that on the loop.

    Every whole-file read goes through `_read_session_json`, the same seam the
    background collector reads through, and through the MODULE-LEVEL name rather
    than a local alias: that is what lets
    `tests/test_session_platform_checks.py` slow the reads and prove the walk is
    not holding the event loop. A local alias would be unpatchable, and the test
    would silently measure an unslowed read.

    `limit` slices the ROWS; `count` stays the total the walk settled. The
    Session list page asks for no window, so the default is the one the handler
    has always returned — but the two numbers are deliberately different, and a
    collector that sliced before counting would report a 50-session directory
    where 86 conversations were read (#2650 learned this from the other
    endpoint's `count`).
    """
    sessions = []
    loaded: list[tuple[float, dict, object]] = []
    for sf in sessions_io.session_head_files(dir_path):   # #3815: a sidecar is not a session
        # The filename fast path. A background run's id has four
        # underscore-separated parts and a chat's has three, so nearly all of
        # this directory can be skipped without opening it — 10,083 of its
        # 10,169 files were four-part on 2026-10-16, a reading of a live
        # directory that moves between readings rather than a floor. A
        # session JSON carries its whole transcript, so "skip it without
        # parsing" is the difference between a bounded listing and one that
        # grows with the fleet's throughput. For a four-part id the shape is
        # the whole decision: it is skipped unread, which is safe only while
        # no user-session creator mints one (pinned in
        # tests/test_session_platform_checks.py), and `is_conversation_session`
        # re-states exactly that rule for the files it does open — so the fast
        # path and the parsed path cannot disagree about a four-part id.
        if is_background_session_name(sf.name):
            continue
        # None means unreadable or unparsable, and skips the file exactly as the
        # `except Exception: continue` this replaced did — one wasted read, never
        # a row built from a half-read transcript.
        data = _read_session_json(sf)
        if data is None:
            continue
        # Chat history is conversations, and "conversation" is one predicate
        # (`sessions_io.is_conversation_session`), not this endpoint's opinion.
        # `worker` never belonged here any more than `autonomy` did — worker
        # turns go through the chat path, so a backlog-triage session sat in the
        # user's history looking like something they had said — and neither did
        # a run whose platform nobody had named: `is_user_session` is a
        # deny-list tuned for brief delivery, so `e2e-harness` (3 automod smoke
        # transcripts, 93-203 messages each) and the gate's `canary` turn read
        # as user sessions there. Being listed is the one thing a deny-list must
        # NOT hand out, because a listed session is also exported into the
        # corpus qmd embeds and recalled as something the user discussed.
        if not is_conversation_session(sf.name, data):
            continue
        loaded.append((_last_active_ts(sf, data), data, sf))
    loaded.sort(key=lambda row: row[0], reverse=True)

    for last_active_ts, data, sf in loaded:
        try:
            delta = time.time() - last_active_ts
            if delta < 60:
                relative_time = "just now"
            elif delta < 3600:
                relative_time = f"{int(delta / 60)}m ago"
            elif delta < 86400:
                relative_time = f"{int(delta / 3600)}h ago"
            else:
                relative_time = f"{int(delta / 86400)}d ago"

            sessions.append({
                "id": data.get("session_id", sf.stem),
                "session_key": data.get("session_id", sf.stem),
                # Few-word label written by the secondary (app/session_titles.py).
                # Empty until the first turn has been titled; every consumer
                # falls back to `preview`, then to the id.
                "title": (data.get("title") or "").strip(),
                "preview": data.get("preview", ""),
                "last_active": relative_time,
                "platform": data.get("platform", "mission-control"),
                "model": data.get("model", ""),
                # Inner Voice (#345): surface experiment tag + opt-in flag
                # for the Inner Voice tab's session list.
                "experiment_id": data.get("experiment_id"),
                "inner_voice": bool(data.get("inner_voice", False)),
                # Chrome side-panel sessions stash {url, title}; `SessionRow`
                # (web/src/components/SessionsPanel.tsx) renders the page label.
                "browser_metadata": data.get("browser_metadata"),
            })
        except Exception:
            continue

    return {"sessions": sessions[:limit], "count": len(sessions)}


@router.get("/api/sessions")
async def list_sessions():
    """The user's chat history: every session `is_conversation_session` accepts.

    The listing is `_collect_chat_sessions`, and the only thing this handler adds
    is that the walk runs on a worker thread. It used to run here, inline on the
    event loop: `await list_sessions()` against the live directory measured
    73-90 ms on 2026-10-16, and `server.py` boots uvicorn with no `workers=`, so
    one loop serves everything — that hold was every other in-flight request's
    latency, `/health` and the agent's own loopback HTTP included. It is a stall,
    not a slow endpoint, and it is invisible in this endpoint's own latency
    number. Pinning it is
    `tests/test_session_platform_checks.py::test_the_chat_listing_gives_the_loop_back_while_it_reads`.

    Offloading moves where the reads happen, never what they decide: the rows,
    their fields, their order, the 50-row window and `count`'s meaning as the
    UNSLICED total are `_collect_chat_sessions`' behaviour, unchanged, and pinned
    by `tests/test_api_contracts.py::test_sessions_list_shape` and
    `::test_the_two_listings_are_complements` with their assertions unedited.
    """
    return JSONResponse(
        await asyncio.to_thread(_collect_chat_sessions, SESSIONS_DIR))


#: How many *ambiguous* session files the background listing may open. A
#: four-part name is decided by its shape and costs no read, so the only files
#: worth opening are the chat-shaped ones — the half of the directory where a
#: machine run can hide behind a human-looking id. That half is small (86 of
#: 10,169 files on 2026-10-16, a reading of a live directory rather than a
#: bound) and grows with human conversation volume, not with
#: machine throughput. The walk is mtime-ordered, so the budget spends itself on
#: the newest of them.
_BACKGROUND_PLATFORM_SCAN_CEILING = 600


def _read_head(sf) -> str:
    """The first `HEAD_PLATFORM_WINDOW` bytes of a session file, as text.

    The one read the four-part half of the directory pays for, so it is a
    function rather than an inline `with` for one reason: it is the seam a
    background listing's file I/O goes through, which is what lets
    `tests/test_session_platform_checks.py` slow it down and prove the walk is
    not holding the event loop.
    """
    with sf.open("r", encoding="utf-8", errors="ignore") as fh:
        return fh.read(HEAD_PLATFORM_WINDOW)


def _read_session_json(sf):
    """A whole session file parsed, or None if it cannot be read or parsed.

    A session JSON carries its entire transcript, so this is the expensive read
    — the one the row budget exists to keep rare, and the one that dominates the
    cost of a background listing (#2650).
    """
    try:
        return json.loads(sf.read_text())
    except Exception:
        return None


def _collect_background_sessions(dir_path, limit: int,
                                 include_bench: bool = False) -> dict:
    """Build the background listing for `dir_path`: every run that is not a conversation.

    BLOCKING by design — it walks a directory of whole transcripts — and the
    handler below is what keeps it off the event loop. Everything here is pure
    reads over a snapshot list with no shared mutable state, so the whole body
    can be handed to a worker thread unchanged: nothing in it is loop-local.

    The other half of the bifurcation, and the *complement* of `/api/sessions`
    rather than its mirror image by filename: this listing shows everything
    `is_conversation_session` refuses. That matters for two shapes the old
    four-part-name fast path could not see.

    * A four-part id stamped with a human platform — 0 of the 10,083 four-part
      files on 2026-10-16, read from the head window — historically minted by
      the chat path's lazy create. The chat listings skip a four-part name
      unread, so when this endpoint also dropped them as user-labelled they
      existed in no listing at all, which is why the class is exempt from the
      row window below even on a day it is empty.
    * A three-part id stamped with a machine platform: the 3 `e2e-harness`
      automod smokes and the gate's `canary` turns. They used to sit in the
      user's chat history, which was wrong but visible; the allow-list takes
      them out of it, so a name-based skip here would have made them invisible
      instead.

    Dropping the name fast path costs almost nothing, because chats are rare
    next to the background runs beside them: the newest 600 files by mtime held
    6 chat-shaped ones on 2026-10-16, against the 600 this budget already
    spends, and the directory held 370-469 four-part files per day over
    2026-10-13 to 10-15 against 1-5 chat-shaped — files still on disk, which is
    not the same count as files minted. The ceiling is what bounds this walk
    either way.

    Rows carry `platform` and `source` because that is how the tab groups
    them: `autonomy-task:39` and `autocode` are different kinds of unattended
    work and are read for different reasons.

    `include_bench` is #2648. An autoresearch grid writes one transcript per trial,
    and one day of one grid (2026-10-07) wrote 273 of them — more than this endpoint's
    whole 150-row window — so a default-on listing let a grid decide which runs the tab
    could see. Hidden by default, and the count of what was hidden travels with the
    answer: the row window and the hidden count are two different numbers, and a caller
    that sees only `count: 150` cannot tell "a busy day" from "148 of these are trials".
    Two properties the parameter deliberately does NOT have:
    * it does not shrink the walk — the budget is still `limit * 6` newest files and
      every other class is pooled as before, so asking for bench rows cannot push an
      incident run out of the window;
    * it is not a ceiling on bench rows either — no separate quota is imposed, because
      the caller who asks for them is the one caller who has decided they want the grid.
    """
    if not dir_path.exists():
        return {"sessions": [], "count": 0}
    try:
        paths = sorted(sessions_io.session_head_files(dir_path),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError as e:
        return {"sessions": [], "count": 0, "error": str(e)}

    # Phase 1: decide membership, and settle as much of it as possible without
    # opening a file. A four-part name is decided free, because the shape answers
    # it — `is_conversation_session` refuses four parts before it looks at a
    # platform — so the bulk of the directory costs a stat and no read. The read
    # budget goes to the chat-shaped half, the only place a machine run can hide
    # behind a human-looking id.
    #
    # Budgeting *reads* rather than *reach* is what makes the orphan half of #1064
    # true on live data instead of only in a test. The loop's previous shape opened
    # the newest 600 files whatever they were, and the four-part
    # `mission-control` orphans #1064 found all sat past rank 600 in mtime order,
    # so that listing could not have returned one of them even with the membership
    # rule fixed. A rule bounded by a scan window is a rule that silently stops
    # applying to everything older than the window.
    #
    # A candidate settled for free must not then be dropped by the ROW budget,
    # which is the half this endpoint got wrong on its first pass: slicing the
    # candidate list to `limit * 2` before building rows reproduced the same
    # blindness at a different number — those orphans sat past index 1200 of the
    # four-part candidates while the Background tab asks for 150 rows
    # (`web/src/components/pages/BackgroundPage.tsx:101`). So a four-part
    # candidate is split here by `platform_from_head` — one 2 KB read, 125 ms for
    # all 10,083 of them on 2026-10-16 — into the ordinary machine runs, which
    # are what `limit` is for, and the mis-labelled or unclassifiable ones, which
    # are what this endpoint exists to show and are therefore exempt from the
    # window. A platform word outside the window reads as unknown and gets the
    # file opened rather than a guess: 0 of the 10,083 four-part files read on
    # 2026-10-16 needed that fallback, and the branch stays because a key order
    # that pushed `platform` past 2 KB would.
    ordinary: list[tuple[float, dict | None, object]] = []  # machine-named runs
    special: list[tuple[float, dict | None, object]] = []   # mis-labelled, or unknown
    opened = 0
    for sf in paths:
        if is_background_session_name(sf.name):
            try:
                head = _read_head(sf)
            except OSError:
                continue
            known = head_names_a_machine_platform(head)
            row = (_last_active_ts(sf, {}), None, sf)
            # `None` is not `False`: the word was outside the window, so the row
            # is read in phase 2 and lands in whichever pool the file says.
            if known is True:
                ordinary.append(row)
            else:
                special.append(row)
            continue
        if opened >= _BACKGROUND_PLATFORM_SCAN_CEILING:
            continue
        opened += 1
        data = _read_session_json(sf)
        if data is None:
            continue
        # The same predicate the chat listing applies, from the other side, so
        # "in exactly one listing" is a property of the two endpoints sharing
        # one definition rather than an agreement maintained by hand.
        if not is_conversation_session(sf.name, data):
            row = (_last_active_ts(sf, data), data, sf)
            (ordinary if names_a_machine_platform(data) else special).append(row)

    # Phase 2: pay for rows. The mis-labelled class is read first, in full, and
    # never sliced: it is the class no other surface shows, and clause 3 of #1064
    # is precisely the promise that it is not aged out. On 2026-10-16 it held 0 of
    # the 10,083 four-part files — what the exemption looks like on a quiet day,
    # read then, not a bound that holds forward. What is left of `limit` then goes
    # to the ordinary runs.
    def _read(row):
        ts, data, sf = row
        if data is not None:
            return (ts, data, sf)
        fresh = _read_session_json(sf)
        if fresh is None:
            return None
        return (_last_active_ts(sf, fresh), fresh, sf)

    mislabelled: list[tuple[float, dict, object]] = []
    for row in special:
        read = _read(row)
        if read is None:
            continue
        # A head-window miss that resolves to a machine platform was an ordinary
        # run after all: it joins the pool rather than the exemption, so the
        # exemption holds only for the class it is meant for.
        if names_a_machine_platform(read[1]):
            ordinary.append(read)
        else:
            mislabelled.append(read)

    keep = max(0, limit - len(mislabelled))
    # mtime ordered the unread half, and for a machine run `last_active` sits
    # within seconds of mtime (measured over 400 of them on 2026-10-16: median
    # 0.0 s, max 0.2 s). The slack covers the case `_last_active_ts`'s own
    # docstring names —
    # a backfill that re-touches mtimes and reorders the walk — and is why the
    # slice happens after that sort and not before it.
    window = sorted(ordinary, key=lambda row: row[0], reverse=True)
    take = keep + max(8, keep // 4)
    window = window[:take]
    loaded = [r for r in (_read(row) for row in window) if r is not None]
    loaded.sort(key=lambda row: row[0], reverse=True)
    # #2648: the bench family leaves the pool BEFORE the cut, not after it. The order
    # is the whole point — dropping trials from the finished 150 would leave the grid
    # holding the window and the tab showing an empty list, which is the failure this
    # is here to stop; taking them out first lets the runs that were crowded out have
    # their place back. `sessions_io.is_bench_source` compares exact source names, so
    # `benchmarked` (the eval corpus's own source, live on this box) stays in, and a row
    # whose head will not name its source stays in as well — the same fail-longer,
    # don't-guess direction the archive sweep takes.
    trials: list = []
    kept: list = []
    bench_rows: list = []
    for row in loaded:
        (trials if sessions_io.is_bench_source(row[1].get("source"))
         else kept).append(row)
    if include_bench:
        # ADDITIVE, never merged. Revealing the trials must not take a row away from a
        # run that was on screen a moment ago — otherwise the control that exists to
        # look at a grid also evicts whatever the reader was looking at, and a page
        # reload is the only way back. So `limit` bounds EACH class here, not the sum:
        # the non-bench window is byte-for-byte the one the default request got, and the
        # trials join it from the same scanned slice (bounded by it, capped at `keep`).
        hidden_bench = 0          # nothing was withheld, so nothing is reported withheld
        bench_rows = trials[:keep]
    else:
        hidden_bench = len(trials)
        # No refill. Hiding a class must not *shorten* the window by more than the
        # shortfall the non-bench pool cannot cover, and the temptation to backfill the
        # difference from the withheld pool is refused by clause 2 outright: a response
        # that returns "whatever it takes to hit `limit`" is a listing where the grid
        # decides again, just further into the day. A short window is the truth, and
        # `bench_hidden` + the panel's copy make it legible rather than looking broken.
    kept.sort(key=lambda row: row[0], reverse=True)
    # `kept[:keep]` is #1064's cap on the non-bench half and is unchanged by #2648;
    # the opt-in trials are joined AFTER it, not inside it, because they are additive by
    # design — a row that was on screen before the toggle must still be on screen after
    # it. Worst case this doubles a page's rows (keep + keep), bounded by the same slice
    # the default request already opened, and only on the one request that asked.
    loaded = (kept[:keep] + bench_rows + mislabelled)
    loaded.sort(key=lambda row: row[0], reverse=True)
    out = []
    for ts, data, sf in loaded:
        out.append({
            "id": data.get("session_id", sf.stem),
            "session_key": data.get("session_id", sf.stem),
            # Written at creation, so unlike a chat row this is never empty
            # and never waited on the LLM titler.
            "title": (data.get("title") or "").strip(),
            "preview": (data.get("preview") or "")[:120],
            "platform": data.get("platform", ""),
            "source": data.get("source", ""),
            "model": data.get("model", ""),
            "inner_voice": bool(data.get("inner_voice", False)),
            "message_count": len(data.get("messages") or []),
            "last_active": datetime.fromtimestamp(
                ts, timezone.utc).isoformat().replace("+00:00", "Z"),
        })
    # `count` is rows returned; `total` is what the directory holds after this
    # pass settled it (settled machine runs plus the mis-labelled class), and
    # `unclassified` is the chat-shaped remainder the read ceiling could not
    # reach — the three fields are the honest version of a listing that is
    # deliberately bounded. The Background tab reads none of them today; they
    # exist so `count: 150` is not silently read as "there are 150".
    #
    # `bench_hidden` is #2648 and belongs to that same family of fields: it is how many
    # bench-family transcripts this response withheld. It is not folded into `count` or
    # `total`, because those already mean something specific to their callers — `count`
    # is rows returned, `total` is what the pass settled — and a reader has to be able
    # to tell "150 rows" from "150 rows, 148 trials withheld". It is 0 when the caller
    # asked for the trials, because then nothing was withheld. Like the other three it
    # is absent from the two earliest returns (missing directory, unreadable directory),
    # which carry no accounting fields at all.
    chat_shaped = sum(1 for p in paths if not is_background_session_name(p.name))
    return {"sessions": out, "count": len(out),
            "scanned": opened,
            "total": len(ordinary) + len(mislabelled),
            "unclassified": max(0, chat_shaped - opened),
            "bench_hidden": hidden_bench}


@router.get("/api/background/sessions")
async def list_background_sessions(limit: int = 100, include_bench: bool = False):
    """Every run that is not a conversation: autonomy tasks and worker jobs.

    `include_bench` (#2648) decides WHICH background runs are eligible: bench trials —
    `source: bench` from the autoresearch runner and `source: bench-mine` from the
    ledger-mining worker — are withheld by default, because one day of one detached
    grid wrote 273 transcripts (2026-10-07), more than this endpoint's entire 150-row
    window, so a default-on listing let a grid choose which runs the Background tab got
    to show. `?include_bench=true` puts them back. It is a class filter, not a size one:
    newest-first ordering and the `keep` cap are the same either way, and
    `bench_hidden` in the envelope says how many were withheld (0 on a request that
    asked for them). `_collect_background_sessions` decides all of that; this handler
    only passes the flag down.

    The listing itself is `_collect_background_sessions`, and the only thing
    this handler adds is that the walk runs on a worker thread. It used to run
    here, inline on the event loop: 10,533 four-part session files opened for a
    2 KB head (`_read_head`), then the 187 whole transcripts a `limit=150` page
    reads (`_read_session_json`, via `keep + max(8, keep // 4)`). Measured on
    this box on 2026-10-13 that held the loop for 0.741 s and 0.608 s, and
    `/health` — which opens no file at all — answered in 0.705 s during a walk
    against a 0.001 s idle baseline. `server.py` boots uvicorn with no
    `workers=`, so one loop serves everything: that hold was every other
    in-flight request's latency, including the agent's own loopback HTTP.
    Pinning it is
    `tests/test_session_platform_checks.py::test_the_background_listing_gives_the_loop_back_while_it_reads`.

    Offloading moves where the reads happen, never what they decide: the
    envelope, the meaning of `_BACKGROUND_PLATFORM_SCAN_CEILING` and the
    mis-labelled exemption from clause 3 of #1064 are all
    `_collect_background_sessions`' behaviour, unchanged, and pinned there by
    the tests in `tests/test_api_contracts.py` and
    `tests/test_session_platform_checks.py`.
    """
    return JSONResponse(
        await asyncio.to_thread(_collect_background_sessions, SESSIONS_DIR, limit,
                                include_bench))


@router.get("/api/sessions/{session_id}/todos")
async def get_session_todos(session_id: str):
    """Return the session's TodoWrite checklist (empty list if unset).

    The TodoWrite MCP tool persists the array under the ``todos`` key in
    the session JSON. The frontend re-fetches this endpoint after every
    TodoWrite tool result; no SSE event needed.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    return JSONResponse({"todos": data.get("todos", [])})


@router.get("/api/sessions/{session_id}/plan")
async def get_session_plan(session_id: str):
    """Return the session's committed plan (Plan B). Empty when no plan.

    The shape mirrors what `agent_mcp/builtin_plan.py::ExitPlanMode`
    persists: `{plan_mode, plan_md_path, stages, created_at, committed_at}`.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    return JSONResponse({"plan": data.get("plan") or {}})


@router.get("/api/sessions/{session_id}/plan/document")
async def get_session_plan_document(session_id: str):
    """Return the markdown body of the session's plan, if committed.

    The plan document lives in the vault at the path stored in
    `session.plan.plan_md_path` (`~/obsidian/plans/<session_id>.md`).
    Returns `{plan_md: ""}` when no plan exists or the file is missing.
    """
    from pathlib import Path
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    plan = data.get("plan") or {}
    md_path = plan.get("plan_md_path") or ""
    body = ""
    if md_path:
        try:
            p = Path(md_path)
            if p.exists():
                body = p.read_text(encoding="utf-8")
        except Exception:
            body = ""
    return JSONResponse({"plan_md_path": md_path, "plan_md": body})


@router.post("/api/sessions/{session_id}/plan_mode/enter")
async def enter_plan_mode(session_id: str):
    """Slash-command entry point for `/plan`.

    Flips `session.plan.plan_mode = true` and prepends a system reminder
    so the next harness turn sees the constraint. Distinct from the
    `EnterPlanMode` MCP tool primary calls itself for auto-entry; both
    paths converge on the same session state. Caller injects the
    follow-up user message; this endpoint just updates session state.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    import datetime
    now = datetime.datetime.now().isoformat()

    def _apply(data: dict) -> None:
        existing = data.get("plan") or {}
        data["plan"] = {
            "plan_mode": True,
            "plan_md_path": existing.get("plan_md_path", ""),
            "stages": existing.get("stages", []),
            "created_at": existing.get("created_at") or now,
            "drafted_at": now,
        }

    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")
    return JSONResponse({"plan_mode": True, "session_id": session_id})


@router.post("/api/sessions/{session_id}/plan_mode/exit")
async def exit_plan_mode(session_id: str):
    """Slash-command exit point for `/exit-plan`.

    User-initiated abandon: flips `plan_mode=false` without committing
    a plan. Doesn't touch todos. Mirrors `ExitPlanMode(cancel=true)`
    but originates from the user side.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    import datetime
    now = datetime.datetime.now().isoformat()

    def _apply(data: dict) -> None:
        existing = data.get("plan") or {}
        data["plan"] = {**existing, "plan_mode": False, "cancelled_at": now}

    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")
    return JSONResponse({"plan_mode": False, "session_id": session_id})


@router.get("/api/sessions/{session_id}/goal")
async def get_session_goal(session_id: str):
    """Return the session's persistent goal (the /goal target).

    Shape: ``{text, set_at, achieved_at, attempts}`` or ``{}`` when no
    goal is set. Set by `SetGoal` MCP tool or the POST endpoint below;
    cleared by `ClearGoal` or DELETE.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    return JSONResponse({"goal": data.get("goal") or {}})


@router.post("/api/sessions/{session_id}/goal")
async def set_session_goal(session_id: str, request: Request):
    """Slash-command entry point for `/goal <text>`.

    Stores ``session.goal = {text, set_at, achieved_at: null, attempts: 0}``
    and auto-enables inner voice so the post-turn evaluator actually runs.
    The frontend follows this POST with a normal `/api/message/stream`
    call carrying the goal text as the first user turn — that kicks off
    the loop. Replaces any prior goal wholesale.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    body = await request.json()
    text = (body or {}).get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=400, detail="text (non-empty string) is required")
    text = text.strip()
    if len(text) > 4000:
        raise HTTPException(status_code=400, detail="text must be <= 4000 chars")
    import datetime
    now = datetime.datetime.now().isoformat()

    def _apply(data: dict) -> None:
        data["goal"] = {
            "text": text,
            "set_at": now,
            "achieved_at": None,
            "attempts": 0,
        }
        # Mirror builtin_goal.SetGoal: auto-enable IV so the loop runs.
        data["inner_voice"] = True
        data["inner_voice_evaluate_user_turns"] = True

    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")
    return JSONResponse({
        "session_id": session_id,
        "goal": {"text": text, "set_at": now, "achieved_at": None, "attempts": 0},
    })


@router.delete("/api/sessions/{session_id}/goal")
async def clear_session_goal(session_id: str):
    """Slash-command exit point for `/clear-goal`.

    Drops ``session.goal`` entirely. Leaves the IV opt-in flags as-is so
    the user keeps explicit control of whether the observer runs.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")

    def _apply(data: dict) -> None:
        data.pop("goal", None)

    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")
    return JSONResponse({"session_id": session_id, "cleared": True})


_SPILL_NAME = __import__("re").compile(r"^[A-Za-z0-9_.-]{1,200}$")
_SPILL_MEDIA = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp", "gif": "image/gif",
    "txt": "text/plain; charset=utf-8", "json": "application/json",
}


@router.get("/api/sessions/{session_id}/tool-results/{name}")
async def get_tool_result_file(session_id: str, name: str):
    """One file from a session's `<sid>.tool-results/` spill directory.

    Screenshots a tool returned live there (app/harness/tool_images.py) and
    the chat renders them from here; so do spilled text results. Both path
    pieces are validated against a plain-filename pattern — no `..`, no
    separators — and the resolved file must sit inside the spill directory.
    Files are written once per (call, index), so they cache forever.
    """
    from fastapi.responses import FileResponse
    if not _SPILL_NAME.match(session_id) or not _SPILL_NAME.match(name) \
            or ".." in session_id or ".." in name:
        raise HTTPException(status_code=400, detail="bad name")
    base = (SESSIONS_DIR / f"{session_id}.tool-results").resolve()
    path = (base / name).resolve()
    if path.parent != base or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return FileResponse(
        path, media_type=_SPILL_MEDIA.get(ext, "application/octet-stream"),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/api/messages/{session_id}")
async def get_messages(session_id: str):
    """Load messages for a session from stored session metadata."""
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    return JSONResponse({
        "session_key": session_id,
        "model": data.get("model", ""),
        "messages": data.get("messages", []),
        # Inner Voice: surface experiment tag + opt-in flag +
        # user-turn evaluation flag for the Inner Voice chat tab.
        "experiment_id": data.get("experiment_id"),
        "inner_voice": bool(data.get("inner_voice", False)),
        "inner_voice_evaluate_user_turns": bool(
            data.get("inner_voice_evaluate_user_turns", False)
        ),
    })


@router.patch("/api/sessions/{session_id}")
async def patch_session(session_id: str, request: Request):
    """Patch session metadata. Stage 0 (#345): supports `experiment_id`
    (string or null) and `inner_voice` (bool) for Inner Voice opt-in.

    Future fields can be added here without breaking the wire shape:
    callers send a partial dict; only known keys are applied.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")

    # Whitelist of patchable keys. Anything else is silently ignored —
    # keeps the endpoint forward-compatible with frontend builds that
    # may try to send unknown fields.
    allowed_keys = {"experiment_id", "inner_voice", "inner_voice_evaluate_user_turns"}
    patch: dict = {}
    for k, v in body.items():
        if k not in allowed_keys:
            continue
        if k == "experiment_id":
            if v is not None and not isinstance(v, str):
                raise HTTPException(status_code=400, detail="experiment_id must be string or null")
            patch[k] = v
        elif k in ("inner_voice", "inner_voice_evaluate_user_turns"):
            if not isinstance(v, bool):
                raise HTTPException(status_code=400, detail=f"{k} must be bool")
            patch[k] = v

    if not patch:
        return JSONResponse({"session_key": session_id, "patched": {}, "noop": True})

    # Use mutate_session for atomic read-modify-write.
    from app.sessions_io import mutate_session
    def _apply(data):
        for k, v in patch.items():
            data[k] = v
    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")

    # Re-read to return the canonical state.
    data = json.loads(meta_path.read_text())
    return JSONResponse({
        "session_key": session_id,
        "patched": patch,
        "experiment_id": data.get("experiment_id"),
        "inner_voice": bool(data.get("inner_voice", False)),
        "inner_voice_evaluate_user_turns": bool(
            data.get("inner_voice_evaluate_user_turns", False)
        ),
    })


@router.patch("/api/sessions/{session_id}/metadata")
async def patch_session_metadata(session_id: str, request: Request):
    """Merge browser-side metadata (url + title) into the session JSON.

    Stored under a single ``browser_metadata`` object, shipped per row by
    ``_collect_chat_sessions`` and drawn as the page label by ``SessionRow``
    in ``web/src/components/SessionsPanel.tsx``, through ``browserPageLabel``
    (``web/src/lib/sessionLabel.ts``). Kept on its own endpoint so chrome-only
    fields never collide with Inner Voice flags.
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")

    patch: dict = {}
    for key in ("url", "title"):
        if key in body:
            value = body[key]
            if value is not None and not isinstance(value, str):
                raise HTTPException(status_code=400, detail=f"{key} must be string or null")
            patch[key] = value

    if not patch:
        return JSONResponse({"session_key": session_id, "patched": {}, "noop": True})

    def _apply(data):
        existing = data.get("browser_metadata") or {}
        existing.update(patch)
        data["browser_metadata"] = existing

    ok = await mutate_session(session_id, _apply)
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")

    meta_path = SESSIONS_DIR / f"{session_id}.json"
    data = json.loads(meta_path.read_text())
    return JSONResponse({
        "session_key": session_id,
        "browser_metadata": data.get("browser_metadata"),
    })


# ---------------------------------------------------------------------------
# Stub session creation — Inner Voice tab needs to pre-create sessions with
# `inner_voice: true` BEFORE the first turn so the critic fires on turn 1.
# Regular Chat sessions are still created lazily via post_message_stream;
# this endpoint is for callers that need flags set ahead of time.
# ---------------------------------------------------------------------------


@router.post("/api/sessions/create")
async def create_session(request: Request):
    """Pre-create a stub session JSON with optional Inner Voice flags.

    Body (all optional):
      {
        "model": "primary" | "haiku" | ...           — default model alias
        "platform": "mission-control" | "autonomy" | "inner_voice"
        "inner_voice": true,                          — opt into the critic
        "inner_voice_evaluate_user_turns": true,      — fire on chat turns
        "experiment_id": "stage5-bench-001"           — A/B tag
      }

    Returns (200):
      {
        "session_key": "20260501_213044_iva3b1",
        "session_id":  "20260501_213044_iva3b1",
        "model":       "primary",
        "platform":    "mission-control",
        "inner_voice": true,
        "inner_voice_evaluate_user_turns": true,
        "experiment_id": null,
      }

    The session JSON file is created with empty messages list; the next
    `post_message_stream` call will use the existing session_id and
    append turns to it. The file itself is written by
    `sessions_io.create_session` — the one create-path writer — so it carries
    that helper's whole field set (`id`, `source` and `title` included) rather
    than a stub-shaped subset, and it lands atomically. The id keeps the
    three-part `<ts>_iv<4hex>` shape, which is what keeps this session out of
    the Background tab's four-part-name fast path; the shape is pinned by
    test_session_platform_checks.py and the written keys by
    test_api_contracts.py.
    """
    try:
        body = await request.json() if request.headers.get("content-length") else {}
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    # Generate the session_id in the same shape the chat path uses:
    # YYYYMMDD_HHMMSS_<6 hex>. The "iv" prefix on the suffix makes Inner
    # Voice sessions visually distinguishable in `ls sessions/`. The prefix is
    # LOCAL time like every other mint (#1154): this one was UTC, so one
    # directory listing carried two clocks the prefix could not tell apart.
    import datetime as _dt
    import secrets
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "iv" + secrets.token_hex(2)
    session_id = f"{ts}_{suffix}"

    # Validate optional fields.
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        raise HTTPException(status_code=400, detail="model must be a string")
    # `platform` is not free text. Everything downstream — both listings, the
    # chat-tab summary, brief delivery, and which markdown corpus qmd embeds —
    # is keyed off this one word, so a value nobody has named was worth less
    # than nothing: `is_user_session` is a deny-list and read any new word as
    # "a human wrote this". 54 of the sessions this endpoint minted were
    # `platform: browser` (the Chrome side panel's `createBrowserSession`) and
    # 3 were `e2e-harness` (the automod smoke harness) — the first genuinely
    # human, the second a harness that had to be told, not guessed. An unknown
    # word is now a 400 with the real choices, so a new caller names itself
    # here, in the diff that adds it, instead of quietly opting into the human
    # corpus. The word list is `sessions_io`'s, not a second copy: an entry
    # that stops being interactive stops being mintable, one edit.
    #
    # A 400 across a process boundary needs every sender re-read before it ships,
    # and the two trees that send this word are TypeScript, so nothing in this
    # repo's import graph reaches them: `chrome-extension/src/background/lloyd-client.ts`
    # mints `browser` with `createBrowserSession`, and `fireKickoff` sends the follow-up
    # turn; `web/src/components/RightChatSidebar.tsx:199` (`api.createSession`) plus
    # `web/src/components/pages/InnerVoicePage.tsx:145` post `mission-control`.
    # `tests/test_session_platform_checks.py::
    # test_every_client_that_names_a_platform_to_the_endpoint_names_a_known_one`
    # sweeps both trees on every run, so a rename there fails here rather than as
    # a side panel that can no longer start a conversation. In-process callers
    # pass the kwarg instead of the body and are unaffected by this check:
    # `workers/sources/_common.py:409`/`:620` (`worker`), `app/autonomy.py:1956`/
    # `:2108` (`autonomy`), `scripts/autoresearch/bench_runner_sdk.py:513`
    # (`worker`).
    platform = body.get("platform") or "mission-control"
    if not isinstance(platform, str):
        raise HTTPException(status_code=400, detail="platform must be a string")
    if platform not in sessions_io.known_platforms():
        raise HTTPException(
            status_code=400,
            detail=(f"unknown platform {platform!r}; send one of "
                    f"{sorted(sessions_io.known_platforms())}, or omit the field "
                    f"for a Mission Control chat"),
        )

    iv = bool(body.get("inner_voice", False))
    iv_user = bool(body.get("inner_voice_evaluate_user_turns", False))
    if iv_user and not iv:
        # User-turn evaluation requires the master flag too — surface a
        # clear error rather than silently dropping.
        raise HTTPException(
            status_code=400,
            detail=(
                "inner_voice_evaluate_user_turns requires inner_voice=true; "
                "set both or neither"
            ),
        )

    experiment_id = body.get("experiment_id")
    if experiment_id is not None and not isinstance(experiment_id, str):
        raise HTTPException(status_code=400, detail="experiment_id must be string or null")

    # Write through the shared create helper — the same one the background
    # recorder and `workers.sources._common.new_worker_session` use — so this
    # session has every field they guarantee (`id`, `source`, `title`) and
    # lands in one atomic write, not a truncate-and-fill a 2 s dashboard poll
    # can read half-way through. `sessions_dir` is this module's binding, not
    # the one `sessions_io` resolved at import: the listings that answer for
    # this endpoint read `SESSIONS_DIR` as imported here, and the collision
    # check, the write and the listing have to be about one file.
    try:
        await asyncio.to_thread(lambda: sessions_io.create_session(  # off the loop (#5033)
            session_id, platform=platform, model=model or "",
            inner_voice=iv, inner_voice_evaluate_user_turns=iv_user,
            experiment_id=experiment_id, exist_ok=False,
            sessions_dir=SESSIONS_DIR))
    except FileExistsError:
        # Astronomically unlikely with the timestamp+token shape, but
        # surface rather than overwrite if it ever fires.
        raise HTTPException(status_code=409, detail="session_id collision; retry")

    return JSONResponse({
        "session_key": session_id,
        "session_id": session_id,
        "model": model or "",
        "platform": platform,
        "inner_voice": iv,
        "inner_voice_evaluate_user_turns": iv_user,
        "experiment_id": experiment_id,
    })


def _find_active_claude_procs() -> list[dict]:
    """Find live claude SDK subprocesses spawned by this server process."""
    server_pid = os.getpid()
    results = []
    try:
        parent = psutil.Process(server_pid)
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return results

    # The in-process harness spawns no `claude` subprocess, so on this tree
    # there is normally none. Look for one before paying for the session map
    # below: it stats every `*.json` in the sessions dir (12,004 on
    # 2026-11-05) and parses 200 of them, and Mission Control polls this
    # route every 3 s from every open tab.
    def _is_claude(p) -> bool:
        try:
            return "claude" in p.name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
    children = [c for c in children if _is_claude(c)]
    if not children:
        return results

    sdk_to_session: dict[str, str] = {}
    for sf in sorted(sessions_io.session_head_files(SESSIONS_DIR), key=lambda f: f.stat().st_mtime, reverse=True)[:200]:
        try:
            data = json.loads(sf.read_text())
            sdk_id = data.get("sdk_session_id")
            if sdk_id:
                sdk_to_session[sdk_id] = data.get("session_id", sf.stem)
        except Exception:
            continue

    for child in children:
        try:
            if "claude" not in child.name():
                continue
            cmdline = child.cmdline()
            resume_id = None
            model = None
            if "--resume" in cmdline:
                idx = cmdline.index("--resume")
                if idx + 1 < len(cmdline):
                    resume_id = cmdline[idx + 1]
            if "--model" in cmdline:
                idx = cmdline.index("--model")
                if idx + 1 < len(cmdline):
                    model = cmdline[idx + 1]

            session_id = sdk_to_session.get(resume_id) if resume_id else None
            preview = ""
            created_at = None
            if session_id:
                try:
                    sf_data = json.loads((SESSIONS_DIR / f"{session_id}.json").read_text())
                    preview = sf_data.get("preview", "")
                    created_at = sf_data.get("created_at")
                except Exception:
                    pass

            results.append({
                "pid": child.pid,
                "sdk_session_id": resume_id,
                "session_id": session_id,
                "model": model,
                "preview": preview,
                "created_at": created_at,
                "streaming": is_session_active(session_id) if session_id else False,
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    return results


@router.get("/api/sessions/active-procs")
async def get_active_procs():
    """List active SDK subprocess sessions — includes ones whose SSE connection has dropped.

    Off the event loop: this ran the scan inline in an `async def`, and the
    py-spy samples of a backend at 100% CPU on 2026-11-05 were all here."""
    return JSONResponse({"procs": await asyncio.to_thread(_find_active_claude_procs)})


@router.post("/api/sessions/{session_id}/kill-proc")
async def kill_session_proc(session_id: str):
    """Kill the SDK subprocess for a session (hard kill, bypasses cancel signal)."""
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    sdk_session_id = data.get("sdk_session_id")

    cancel_event = get_cancel_event(session_id)
    if cancel_event:
        cancel_event.set()

    server_pid = os.getpid()
    killed = False
    try:
        parent = psutil.Process(server_pid)
        for child in parent.children(recursive=True):
            try:
                if "claude" not in child.name():
                    continue
                cmdline = child.cmdline()
                if sdk_session_id and "--resume" in cmdline:
                    idx = cmdline.index("--resume")
                    if idx + 1 < len(cmdline) and cmdline[idx + 1] == sdk_session_id:
                        child.kill()
                        killed = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

    return JSONResponse({"killed": killed, "session_id": session_id})


@router.get("/api/sessions/{session_id}/meta")
async def get_session_meta(session_id: str):
    """Display metadata for one open session — title, preview, platform.

    The chat header needs a label for the session it is showing. Pulling
    the whole session list to find one row is wasteful when a slot only
    ever shows one session at a time.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    data = json.loads(meta_path.read_text())
    return JSONResponse({
        "session_id": data.get("session_id", session_id),
        "title": (data.get("title") or "").strip(),
        "preview": data.get("preview", ""),
        "platform": data.get("platform", "mission-control"),
        "model": data.get("model", ""),
        "message_count": data.get("message_count", 0),
        "inner_voice": bool(data.get("inner_voice", False)),
    })


@router.get("/api/sessions/{session_id}/status")
async def get_session_status(session_id: str):
    """Check whether a session has an active or queued turn."""
    return JSONResponse({"streaming": is_session_active(session_id)})


@router.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str):
    """Wipe a session's history.

    Cancels the current turn (if any), drains the queued turns in **both**
    tiers — ambient then user — discards the session's **ambient prefetch**
    entries, and removes the session JSON. The next message lands in a fresh
    session at the same id.

    The prefetch entries go for the same reason the queued turns do: only a turn
    for this exact session id reads them, so once the JSON is unlinked nothing
    will ever drain them and the key sits in the process for its whole life —
    expiry at drain time is expiry that never happens (#910).

    The user tier has to be drained here even though `/cancel` deliberately
    leaves it alone: a queued user turn that survives this delete still runs
    (the consumer pops it and spends a full model turn), and every write it
    makes no-ops, because `_append_messages` goes through `mutate_session`,
    which returns False once the JSON is gone — a turn spent on a transcript
    nobody will read again. Reachable over HTTP; the shipped Mission Control
    UI does not call this route today (the voice page's reset button posts
    `/api/sessions/{id}/cancel?drain_pending=true`, which is ambient-only by
    design). See #909.
    """
    cancel_event = get_cancel_event(session_id)
    if cancel_event is not None:
        cancel_event.set()
    await drain_pending(session_id, source="all")
    clear_ambient_prefetch(session_id)
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    removed = False
    try:
        meta_path.unlink()
        removed = True
    except FileNotFoundError:
        pass
    # The spill directory goes with the transcript that points into it. Since
    # D1 (review 2026-09-24) every tool result over 2 KB lives there, and the
    # next session at this id would otherwise inherit files named by call ids
    # it never made. Only a plain name whose directory sits directly in
    # SESSIONS_DIR is removed — this is an rmtree reachable over HTTP.
    spills_removed = False
    if _SPILL_NAME.match(session_id) and ".." not in session_id:
        spill_dir = SESSIONS_DIR / f"{session_id}.tool-results"
        try:
            if spill_dir.is_dir() and not spill_dir.is_symlink() \
                    and spill_dir.resolve().parent == SESSIONS_DIR.resolve():
                import shutil
                shutil.rmtree(spill_dir)
                spills_removed = True
        except OSError as exc:
            logger.warning("delete_session: spill dir for %s not removed: %s",
                           session_id, exc)
    return JSONResponse({"deleted": removed, "session_id": session_id,
                         "spills_removed": spills_removed})


@router.post("/api/sessions/{session_id}/cancel")
async def cancel_session(session_id: str, request: Request):
    """Request cancellation of the currently-running turn.

    Query params:
        drain_pending: if "true" (or "1"), also clear queued ambient
            turns. User turns are never silently dropped by this call.
        turn_id: (also accepted as a JSON body field) cancel only if this is
            the turn running now; otherwise answer `cancelled: false` and touch
            nothing. The voice worker names the turn it decided to cancel: it
            reads `/queue` and then posts here, and a typed turn that started
            between the two used to be the one cancelled (2026-11-09 review,
            C7). Without it the cancel is unconditional, as the browser's
            Stop button needs.
    """
    cancel_event = get_cancel_event(session_id)
    drain = request.query_params.get("drain_pending", "").lower() in ("true", "1", "yes")
    want = (request.query_params.get("turn_id") or "").strip()
    if not want:
        # A caller that builds its own request (the mitigation drill, the
        # tests) may carry query params only — no body to read.
        read = getattr(request, "body", None)
        try:
            raw = await read() if read is not None else b""
            body = json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001 — an unreadable body names no turn
            body = {}
        if isinstance(body, dict):
            want = str(body.get("turn_id") or "").strip()
    if want:
        cur = (get_queue_state(session_id) or {}).get("current") or {}
        if cur.get("turn_id") != want:
            return JSONResponse({"cancelled": False, "drained": 0,
                                 "detail": "turn not running",
                                 "current": cur.get("turn_id")})

    drained = 0
    if drain:
        drained = await drain_pending(session_id, source="ambient")

    if cancel_event is None:
        payload = {"cancelled": False, "drained": drained}
        if drained == 0:
            payload["detail"] = "Session is not streaming"
        return JSONResponse(payload)

    cancel_event.set()
    return JSONResponse({"cancelled": True, "drained": drained})


@router.post("/api/sessions/{session_id}/turns/{turn_id}/revert")
async def revert_turn(session_id: str, turn_id: str, request: Request):
    """Put back the files a turn wrote.

    Proxies to the aggregator, which owns the change ledger because it owns
    the filesystem tools. Then stamps `reverted_at` onto the matching
    assistant message's persisted `stats.files_changed`, so a reload shows
    the footer in its reverted state rather than offering the button again.

    Per-file outcomes are returned as they came back: a file something else
    has written since is `refused`, by name, because restoring the pre-image
    there would destroy that write. Partial success is the normal case and
    the caller has to see which half.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    paths = body.get("paths")
    paths = [str(p) for p in paths] if isinstance(paths, list) else None

    import httpx

    from app.aggregator_config import auth_headers_for, route

    revert_url = route("changes_revert")
    payload = {"session": session_id, "turn": turn_id}
    if paths:
        payload["paths"] = paths
    try:
        async with httpx.AsyncClient(timeout=10.0) as cli:
            # The credential matters most here: this route takes a session and a
            # turn id from the request body and undoes that turn's writes, so
            # before #1053 any local process could revert a turn it named.
            resp = await cli.post(revert_url, json=payload,
                                  headers=auth_headers_for(revert_url))
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"change ledger unreachable: {exc}") from None
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code,
                            detail=resp.text[:300])
    results = resp.json().get("results") or []

    reverted = {r["path"] for r in results
                if r.get("status") in ("restored", "deleted")}
    if reverted:
        def _stamp(data: dict) -> None:
            now = time.time()
            for msg in data.get("messages") or []:
                fc = (msg.get("stats") or {}).get("files_changed") or {}
                if fc.get("turn_id") != turn_id:
                    continue
                for f in fc.get("files") or []:
                    if f.get("path") in reverted:
                        f["reverted_at"] = now
        await mutate_session(session_id, _stamp)

    return JSONResponse({"session_id": session_id, "turn_id": turn_id,
                         "results": results})


@router.get("/api/sessions/{session_id}/queue")
async def get_session_queue(session_id: str):
    """Return a snapshot of the session's turn queue."""
    return JSONResponse(get_queue_state(session_id))


@router.post("/api/sessions/{session_id}/inject")
async def inject_ambient_turn(session_id: str, request: Request):
    """Enqueue an ambient (background-producer) turn on this session.

    Body: {
      "text": "...",                    # required
      "dedup_key": "..." (optional),
      "priority": "notable"|"urgent",   # default "notable"
      "source": "autonomy:task-42",     # for prompt envelope + logging
      "summary": "..."                  # short label, optional
    }

    Response: { "turn_id": "...", "source": "ambient", "preempted": false,
                "dropped": [...], "deduped": false, "queue": {...} }

    Producers (autonomy, `session_inject_context` MCP tool) call this to
    hand the agent context that should be processed as a real turn.
    `notable` = "mention if worth it", `urgent` = "surface now". Both fire
    a full SDK call — use `/inject-prefetch` for cheap passive signals.

    When `dedup_key` is supplied, any queued ambient with the same key
    is dropped (newest wins) — safe for producers that may re-fire the
    same context while the previous version is still queued.

    A text whose weekday word and ordinal cannot both be true (`Fri Sept 19`
    in 2026) is refused with 400 naming the fragment, before the target session
    is even consulted: the payload is malformed whatever it is addressed to
    (#1149, `app/date_fidelity.py`).
    """
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")

    # Content before target: a self-contradictory date is a defect in the
    # payload, and 400 says so whether or not this session is a readable one.
    refusal = refusal_detail([text, data.get("summary") or ""])
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)

    # A worker or autonomy session is not a place to tell the user anything;
    # 409 rather than a 200 "skipped" so `session_inject_context` reports
    # ok=false and no producer records the notification as delivered.
    from app.sessions_io import is_user_session
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    try:
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    except (OSError, ValueError):
        meta = {}
    if not is_user_session(meta):
        raise HTTPException(status_code=409, detail=(
            f"session {session_id} is a {meta.get('platform')} session; "
            "ambient turns are not delivered where nobody reads them"))
    dedup_key = (data.get("dedup_key") or "").strip() or None
    priority = (data.get("priority") or "notable").strip().lower()
    if priority not in ("notable", "urgent"):
        priority = "notable"
    producer_source = (data.get("source") or "producer").strip()
    summary = (data.get("summary") or "").strip()

    # Imported here to avoid an import cycle at module load time.
    from app.routers.messages import build_ambient_turn, enqueue_ambient

    turn = await build_ambient_turn(
        session_id, text,
        dedup_key=dedup_key, priority=priority,
        source=producer_source, summary=summary,
    )
    result = await enqueue_ambient(session_id, turn)
    result["queue"] = get_queue_state(session_id)
    result["priority"] = priority
    return JSONResponse(result)


@router.post("/api/sessions/{session_id}/inject-prefetch")
async def inject_ambient_prefetch(session_id: str, request: Request):
    """Push an ambient signal into the session's prefetch queue (no SDK turn).

    Mechanism 1 for #295: drained by `prefetch_context()` on the user's
    NEXT turn and appended to the <context> block. Cheap and passive —
    zero SDK cost, zero transcript noise until the user naturally engages.

    Body: {
      "source": "autonomy:task-42",      # required
      "summary": "3 new emails",          # required — one-liner
      "content": "...",                   # optional fuller body
      "dedup_key": "autonomy-42",         # default = source
      "ttl_seconds": 3600                  # default 1h
    }

    Response: { "queued": 1, "queue_depth": N, "dropped": [...], "deduped": bool }

    If the target session doesn't exist (e.g. producer called with a
    stale session_id), returns 404. Producers should consult
    `GET /api/sessions/active` first or pass `session_id=""` to let the
    server resolve to the most recent user session.

    A session whose platform is in `NON_USER_PLATFORMS` is refused with **409**,
    as `/inject` has done since 2026-09-07. This endpoint checked only that the
    file existed, so a producer that passed an explicit worker or autonomy id got
    a 200 and an entry that accumulated forever: those sessions take no user
    turn, and until #910 expiry ran only inside the drain, so a signal queued
    where nobody reads it was also a signal nothing could reclaim. 409 rather
    than a 200 "skipped" so `session_inject_context` reports ok=false and no
    producer records the notification as delivered.

    Refused with 400, naming the fragment, when `summary` or `content` carries
    a weekday word and an ordinal that cannot both be true (`Fri Sept 19` in
    2026) — the same guard `/inject` applies, because both endpoints are the
    only two doors a producer has (`app/date_fidelity.py`, #1149).
    """
    import time as _time

    meta_path = SESSIONS_DIR / f"{session_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")

    # Deny-list, not allow-list: an unreadable or platform-less file is treated
    # as the web UI it almost certainly is, so a client this code has never heard
    # of keeps receiving its briefs rather than silently losing them.
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        meta = {}
    if not is_user_session(meta):
        raise HTTPException(status_code=409, detail=(
            f"session {session_id} is a {meta.get('platform')} session; "
            "ambient signals are not queued where nobody reads them"))

    data = await request.json()
    source = (data.get("source") or "").strip()
    summary = (data.get("summary") or "").strip()
    if not source:
        raise HTTPException(status_code=400, detail="source is required")
    if not summary:
        raise HTTPException(status_code=400, detail="summary is required")

    content = (data.get("content") or "").strip()
    refusal = refusal_detail([summary, content])
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)

    dedup_key = (data.get("dedup_key") or source).strip()
    ttl_seconds = int(data.get("ttl_seconds") or 3600)
    now = _time.time()

    entry = AmbientPrefetchEntry(
        source=source,
        summary=summary,
        content=content,
        dedup_key=dedup_key,
        expires_at=now + ttl_seconds if ttl_seconds > 0 else 0.0,
        enqueued_at=now,
    )
    result = enqueue_ambient_prefetch(session_id, entry)
    return JSONResponse(result)


@router.post("/api/next-session-note")
async def api_next_session_note(request: Request):
    """Queue one note for whichever chat turn comes next (#1516).

    No session id in the path, and no 404/409 for not having one — that absence is
    the whole reason this door exists. The `/inject-prefetch` door above delivers to
    a session that is already open: it 404s on an unknown id and 409s a platform
    session with "ambient signals are not queued where nobody reads them". Both are
    right there, and together they make the overnight case impossible: a nightly
    pass at 03:00 has no chat session to name, and the resolution that might find
    one for it is documented to answer None when nothing qualifies, which its own
    tool documents as a producer no-op (`session_inject_context`).

    So this writes through `app.next_session_notes`: a file under the data root,
    bounded and expiring on the numbers that module declares, drained once by
    `prefetch._prefetch_prepare` and rendered inside the prefetched `<context>`
    block. Delivery is not this door's business, and nothing on it touches the
    system prompt — position 0 is frozen for the turn (`architecture/harness.md`).

    The date guard carries over, because target-less delivery does not lower the bar
    for what arrives — but since #5097 it is not this door's check to make. It is
    `write_next_session_note`'s: the same #1149 matcher `refusal_detail` applies at
    `/inject` and `/inject-prefetch`, now run by the store every time anything is
    written to it, because a door check leaves the in-process writers unjudged and
    `app.delivery.deliver` is the busiest writer this channel has. A nightly brief
    inventing its own day is #1197 wearing this item's hat — the producer that
    delivers to no one still has a clock problem, and the note it writes is read by
    a human the next morning. So the 400 here is the store's `refused` text, verbatim
    and unchanged in shape: the same words a producer hears from the store when it
    writes it directly, so one defect has one description whoever asked.

    The two 400s this door can now give are ordered by what they are. An unparseable
    `ttl_seconds` is refused before the store is asked, because that payload is a
    malformed request rather than a note, and a door that stored the note first and
    then complained would have half-delivered the thing it just rejected. A date
    contradiction is the store's answer to a well-formed request.
    """
    data = await request.json()
    source = (data.get("source") or "").strip()
    summary = (data.get("summary") or "").strip()
    if not source:
        raise HTTPException(status_code=400, detail="source is required")
    if not summary:
        raise HTTPException(status_code=400, detail="summary is required")

    try:
        ttl_raw = data.get("ttl_seconds")
        ttl = None if ttl_raw in (None, "") else int(ttl_raw)
    except (TypeError, ValueError):
        # An unparseable ttl is a bug in the caller, not a value to guess at.
        raise HTTPException(status_code=400,
                            detail=f"ttl_seconds must be an integer, got {data.get('ttl_seconds')!r}")

    content = (data.get("content") or "").strip()
    result = write_next_session_note(
        source=source,
        summary=summary,
        content=content,
        dedup_key=(data.get("dedup_key") or "").strip(),
        ttl_seconds=ttl,
    )
    refusal = result.get("refused")
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)
    # No event log here: `app.event_log.log_event` is per-session, and the whole
    # point of this door is that there is no session to write against. The store
    # itself logs what it dropped at delivery time, which is the moment a human
    # would ask about.
    return JSONResponse({"ok": True, **result})


@router.get("/api/next-session-notes")
async def get_next_session_notes():
    """Debug endpoint — peek at the next-session channel without draining (#2601).

    The mirror of `/api/sessions/{session_id}/prefetch-queue` below, for the
    file-backed store: it serves `peek_next_session_notes` and consumes nothing, so
    the note is still there for the turn afterwards. Until now the POST door above
    was the whole public surface of a channel whose delivery is destructive, and the
    question "did tonight's pass write anything, and is it still here?" was
    answerable only by reading the store file by hand between turns — on a box that
    runs background jobs continuously, a race with the turn that takes the note.

    Nothing is filtered. A note past its deadline comes back with `expires_at` in
    the past rather than omitted, because expiry is logged only inside a drain: a
    note that sat out its TTL with no turn arriving has no other record, and a peek
    that hid it would report "expired" and "never written" as the same empty
    channel. What the entry keys are, and why `content` is not one of them, is the
    prefetch peek's shape — the two queues are meant to be read side by side.
    """
    notes = peek_next_session_notes()
    return JSONResponse({
        "depth": len(notes),
        "notes": [
            {
                "source": n.source,
                "summary": n.summary,
                "dedup_key": n.dedup_key,
                "expires_at": n.expires_at,
                "enqueued_at": n.enqueued_at,
            }
            for n in notes
        ],
    })


@router.get("/api/sessions/active")
async def get_active_session_endpoint():
    """Return the current "active" session ID for ambient producers.

    Resolution order (see `app.sessions_io.get_active_session_id`):
      1. Last session that received a user turn in-memory, re-validated
         against its session JSON
      2. Most-recent user session by mtime (≤24h — the `max_age_hours` default)
      3. None

    Which sessions are the user's is not decided here. Both rules apply
    `app.sessions_io.is_user_session`, which rejects any platform in
    `NON_USER_PLATFORMS` — `worker` as well as `autonomy`, because a worker
    turn arrives through the chat path and is often the last session to take a
    user-source turn. A platform absent from that deny-list stays eligible, so
    a client this code has never heard of keeps receiving its briefs rather
    than silently losing them. Which platforms are accepted is deliberately
    not listed here: an enumeration in this docstring is how the rule gets
    re-narrowed back to one client, and only the tests would notice.

    Returns `{"session_id": null}` when nothing qualifies — producers should
    treat null as "user has no active session, skip injection."
    """
    sid = get_active_session_id()
    return JSONResponse({"session_id": sid})


@router.get("/api/sessions/{session_id}/prefetch-queue")
async def get_prefetch_queue(session_id: str):
    """Debug endpoint — peek at a session's ambient prefetch queue without draining."""
    entries = peek_ambient_prefetch(session_id)
    return JSONResponse({
        "depth": len(entries),
        "entries": [
            {
                "source": e.source,
                "summary": e.summary,
                "dedup_key": e.dedup_key,
                "expires_at": e.expires_at,
                "enqueued_at": e.enqueued_at,
            }
            for e in entries
        ],
    })


@router.post("/api/sessions/{session_id}/ambient-decide")
async def post_ambient_decide(session_id: str, request: Request):
    """Record an ambient-turn decision. Called by the `ambient_decide` MCP tool.

    Only valid when the session's current turn is `source: ambient`, and the
    decision is stamped with that turn's id: the stored answer belongs to the
    turn that gave it, and `take_ambient_decision` hands it back to nobody else
    (#2599). `surface=false` also cancels the running turn so the agent stops
    generating further output; the rewriting of that turn's persistence — muted
    breadcrumb instead of the normal response — happens on the consumer's
    harness `result` branch, which is where the decision is read back.

    Body: {
      "surface": bool,         # required
      "message": str = "",     # if surface=true, the agent's intended reply
                               # (informational — the agent's actual output
                               # is what lands in the transcript)
      "reasoning": str = ""    # why silent; shown in the breadcrumb
    }
    """
    data = await request.json()
    current = get_current_turn(session_id)
    if current is None or current.source != "ambient":
        raise HTTPException(
            status_code=400,
            detail="ambient_decide is only valid during an ambient turn",
        )

    surface = bool(data.get("surface"))
    message = (data.get("message") or "").strip()
    reasoning = (data.get("reasoning") or "").strip()

    # One dict for both halves: what goes into the slot is exactly what the
    # response names, so neither the tool nor a later reader can be told the
    # decision belongs to a turn the store has never heard of (#2599).
    decision = {
        "surface": surface,
        "message": message,
        "reasoning": reasoning,
        "turn_id": current.turn_id,
    }
    set_ambient_decision(session_id, decision)

    # Silent decision → ask the loop to stop after the current iteration
    # so the agent doesn't waste further output tokens. We can't set the
    # cancel_event synchronously here: the in-flight tool call that
    # triggered this handler is racing against cancel_event in the
    # harness loop, so a synchronous set would cancel the ambient_decide
    # dispatch itself and surface a misleading "Tool 'ambient_decide'
    # cancelled by user" result. Schedule it on a delay so the tool
    # result propagates back to the harness first; the loop's
    # top-of-iteration cancel check then stops the turn cleanly.
    # Capture the event reference now — if the turn ends naturally
    # before the delay elapses, we set a now-orphaned event, which is
    # a no-op for any later turn.
    if not surface:
        ev = get_cancel_event(session_id)
        if ev is not None:
            asyncio.create_task(_deferred_ambient_cancel(ev))

    return JSONResponse({
        "decision_recorded": True,
        "surface": surface,
        # Read out of the recorded dict rather than off `current` again: the
        # handler already knows whose turn it is answering for, and this is the
        # value the consumer will match against (#2599).
        "turn_id": decision["turn_id"],
    })


async def _deferred_ambient_cancel(event: asyncio.Event) -> None:
    """Set cancel_event after a brief delay so the in-flight
    ambient_decide tool dispatch completes first. See post_ambient_decide
    for the race we're avoiding."""
    await asyncio.sleep(0.5)
    event.set()


@router.post("/api/sessions/clear")
async def clear_session(request: Request):
    data = await request.json()
    session_id = data.get("session_id", "")
    if session_id:
        meta_path = SESSIONS_DIR / f"{session_id}.json"
        if meta_path.exists():
            meta_path.unlink()
    return JSONResponse({"success": True})


# ── Reply feedback: thumbs on one assistant reply ─────────────────────────────
#
# Appended last: this file's line numbers are cited by docs (`sessions.py:1158`,
# `:1413`, …). The store is `usage.db` `reply_feedback` (`app.usage_store`, the one
# writer); `eval/assistant_signals.py` reads it. A rating is keyed by the PERSISTED
# message id, resolved here against the transcript, because the chat client shows
# provisional ids while a turn streams and replaces them on its next poll — a
# rating on an id the transcript does not hold would join to nothing, so it is a
# 409 the client retries after that poll, never a row.

import re as _re  # noqa: E402 — appended block; see the note above

_FEEDBACK_SESSION_RE = _re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _locate_reply(session_id: str, message_id: str) -> tuple[int, dict] | None:
    """(index, message) of a rateable assistant reply in the transcript, or None."""
    data = json.loads((SESSIONS_DIR / f"{session_id}.json").read_text())
    for i, m in enumerate(data.get("messages") or []):
        if m.get("id") == message_id:
            text = "".join(str(c.get("text") or "") for c in (m.get("content") or [])
                           if isinstance(c, dict))
            if m.get("role") == "assistant" and not m.get("tool_calls") and text.strip():
                return i, m
            return None
    return None


@router.get("/api/sessions/{session_id}/feedback")
async def get_reply_feedback(session_id: str):
    """`{"feedback": {message_id: {rating, note, …}}}` for one session."""
    from app import usage_store
    if not _FEEDBACK_SESSION_RE.match(session_id):
        raise HTTPException(status_code=400, detail="bad session id")
    rows = await asyncio.to_thread(usage_store.reply_feedback_for_session, session_id)
    return JSONResponse({"session_key": session_id, "feedback": rows})


@router.post("/api/sessions/{session_id}/feedback")
async def set_reply_feedback(session_id: str, request: Request):
    """Alan's thumb on one reply: `{"message_id", "rating": "up"|"down"|null,
    "note"?}`. `null` clears it. 404 for an unknown session, 409 for a message id
    the transcript does not hold as a final assistant reply (yet)."""
    from app import usage_store
    if not _FEEDBACK_SESSION_RE.match(session_id):
        raise HTTPException(status_code=400, detail="bad session id")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    message_id = body.get("message_id")
    rating = body.get("rating")
    note = body.get("note")
    if not isinstance(message_id, str) or not message_id:
        raise HTTPException(status_code=400, detail="message_id is required")
    if rating not in (*usage_store.REPLY_RATINGS, None):
        raise HTTPException(status_code=400, detail="rating must be 'up', 'down' or null")
    if note is not None and not isinstance(note, str):
        raise HTTPException(status_code=400, detail="note must be a string")
    if not (SESSIONS_DIR / f"{session_id}.json").exists():
        raise HTTPException(status_code=404, detail="Session not found")
    try:
        found = await asyncio.to_thread(_locate_reply, session_id, message_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"transcript unreadable: {type(exc).__name__}")
    if found is None:
        raise HTTPException(status_code=409, detail="not a saved assistant reply in this "
                                                    "session yet — retry after the transcript refreshes")
    index, msg = found
    row = await asyncio.to_thread(
        usage_store.set_reply_feedback, session_id, message_id, rating, note=note,
        turn_id=msg.get("turn_id"), message_index=index)
    return JSONResponse({"session_key": session_id, "message_id": message_id,
                         "rating": rating, "feedback": row})
