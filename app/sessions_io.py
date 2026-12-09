"""Session metadata persistence and per-session turn queue.

Session data lives as one JSON file per session under `SESSIONS_DIR`.

Concurrency model (task #296):
    Each session_id has a `SessionQueue` with two FIFO deques — one for
    user turns, one for ambient (background-producer) turns. User turns
    always win: the consumer pops `pending_user` before `pending_ambient`,
    and enqueueing a user turn while ambient is running sets the
    current-turn `cancel_event` so the user turn can take over.

    A lazy per-session consumer task drains both deques serially —
    replacing the old `_active_streams: dict[str, Event]` check-then-act
    model that raced on near-simultaneous POSTs.
"""

import asyncio
import contextvars
import json
import logging
import threading
import time as _time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional

from app.atomic_io import atomic_write_text
from app.paths import SESSIONS_DIR

logger = logging.getLogger("lloyd-server")


TurnSource = Literal["user", "ambient", "system"]


@dataclass
class SessionTurn:
    """A single enqueued turn. Payload is opaque; producer owns its shape.

    `events` is an unbounded asyncio.Queue. The consumer's `_run_turn`
    pushes `{"event": <name>, "data": <dict>}` or the sentinel `None` on
    end-of-turn. SSE responders subscribe by awaiting from this queue.
    """
    turn_id: str
    source: TurnSource
    payload: dict[str, Any]
    enqueued_at: datetime
    started_at: Optional[datetime] = None
    # Non-None iff turn was preempted by a user turn while running.
    preempted: bool = False
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    # What the turn is doing right now, for the dashboard's agent panel:
    # {"kind", "label", "detail", "at"}. Display-only and lossy by design
    # — the loop never reads it back. See `set_turn_activity`.
    activity: Optional[dict[str, Any]] = None
    #: The session this turn runs on, stamped by `enqueue_turn`. It lets
    #: `_emit` fan a turn's events out to a voice room's tap
    #: (`app/voice_tap.py`) without every emitter having to be told.
    session_id: str = ""


@dataclass
class SessionQueue:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_user: deque = field(default_factory=deque)
    pending_ambient: deque = field(default_factory=deque)
    current: Optional[SessionTurn] = None
    # Fresh Event per turn — consumer rotates this when a turn is promoted
    # to current. Readers must go through `get_cancel_event()` which also
    # checks that a turn is actually running.
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    consumer_task: Optional[asyncio.Task] = None


_session_queues: dict[str, SessionQueue] = {}


# ---------------------------------------------------------------------------
# Active-session tracking (task #295)
#
# Producers (autonomy, cron, pipelines) need to target "the user's current
# session" without knowing session IDs. We track the last session that
# received a user turn in-memory; fallback is mtime-sorted mission-control
# session files.
# ---------------------------------------------------------------------------

_last_user_session_id: Optional[str] = None

# Sessions that exist so a machine can run a turn in them, not so a human can
# read them. Neither is ever "the user's session": an ambient producer that
# resolves to one delivers its notification to nobody. `autonomy` was excluded
# from the start. `worker` joined it on 2026-09-07, when the morning brief
# (MockBOT meeting that night) was injected into a backlog-triage session that
# had finished 77 seconds earlier — worker turns go through the chat path, so
# it was the last session to receive a user-source turn — and answered there.
# A deny-list on purpose: a client this list has never heard of must keep
# receiving its briefs rather than silently losing them.
NON_USER_PLATFORMS = frozenset({"autonomy", "worker"})


def is_user_session(data: dict) -> bool:
    """False only for a platform known to be a machine's — a DENY-list.

    This is the *delivery* question: "may a brief, a summary, a fact pass or a
    turn budget reach this session?" It stays a deny-list for the reason above
    — a client this list has never heard of must keep receiving its briefs
    rather than silently losing them — and it is deliberately NOT the question
    the listings ask. That one is `is_conversation_session`, an allow-list:
    answering "is this a conversation a human will read" with the same bool is
    what let a platform nobody named (`e2e-harness`, `canary`) mint a session
    that sat in the user's chat history and exported into the corpus qmd
    embeds. Missing platform means the web UI, on both lists.
    """
    return (data.get("platform") or "mission-control") not in NON_USER_PLATFORMS


#: The platforms that name a surface a person reads their own conversation on.
#: `mission-control` is the web UI (and every session that predates the
#: `platform` field); `browser` is the Chrome side-panel extension, whose session
#: `chrome-extension/src/background/lloyd-client.ts`, `createBrowserSession` mints,
#: and the panel sends a real user turn per follow-up a person types (`fireKickoff`)
#: — so #493's open scope question about it notwithstanding,
#: excluding it here would delete 54 real conversations from the history.
#: Everything else is either a machine run (`autonomy`, `worker`, the
#: `e2e-harness` smokes, the gate's `canary` turn) or a client that has not
#: been classified yet, and an unclassified client keeps its session — in the
#: Background listing, not in the chat history. Widening THIS list is the safe
#: direction (a new client's chats appear); widening it wrongly hides nothing
#: from the machine, only from a listing, and the row is still reachable.
INTERACTIVE_PLATFORMS = frozenset({"mission-control", "browser"})


def known_platforms() -> frozenset:
    """Every platform this codebase knows the meaning of.

    One function rather than a fourth literal, so `POST /api/sessions/create`
    validates against the union of the two rules instead of a copy of one of
    them. A caller may only name a platform whose semantics exist somewhere:
    interactive (chat history, the embedded corpus), or a machine platform the
    deny-list already refuses delivery to. Anything else is a client that has
    not been classified yet, and the endpoint's job is to send it back with the
    list rather than file it under "human" by default.
    """
    return INTERACTIVE_PLATFORMS | NON_USER_PLATFORMS


#: A background session's id has four underscore-separated parts
#: (`20260910_120001_autocode_9f2a`); a chat session's has three
#: (`20260910_120001_9f2a1c`). That is a cheap discriminator, and it has to
#: exist because the alternative is parsing every session JSON in the
#: directory to answer "is this one a chat?" — the directory held 370-469
#: four-part files per day over 2026-10-13 to 10-15 against 1-5 chat-shaped
#: ones (read 2026-10-16 from the filename dates of the files still on disk,
#: which is not a count of what was minted), so that is the difference between a
#: bounded listing and one that grows with the fleet's throughput.
#:
#: Where the file is opened, its `platform` is the authority. But the chat
#: listings do not open a four-part file at all, so for that shape the NAME
#: decides — and that is safe only while nothing that creates a user session
#: mints a four-part id. Three mints exist: the chat path (`<ts>_<6hex>`),
#: `POST /api/sessions/create` (`<ts>_iv<4hex>`), and `new_background_session_id`
#: below, the only four-part one. `tests/test_session_platform_checks.py`
#: pins all three, because a future producer that named a user session in four
#: parts would vanish from the history without a word.
def is_background_session_name(name: str) -> bool:
    """True if this session *filename* looks like a background run's.

    Conservative in one direction only: an id this rule does not recognise
    reads as a chat session, is parsed, and is then classified by its
    `platform` — one wasted read. The other direction is not conservative — a
    four-part user session would be hidden from the history unread — and is
    closed at the creators instead of here.
    """
    stem = str(name or "")
    if stem.endswith(".json"):
        stem = stem[:-5]
    parts = stem.split("_")
    if len(parts) < 4:
        return False
    return (len(parts[0]) == 8 and parts[0].isdigit()
            and len(parts[1]) == 6 and parts[1].isdigit())


#: Bytes read from the head of a session file by `platform_from_head`. Every
#: writer of a session JSON in this tree puts `platform` in the first dozen
#: keys (`_save_session_meta`, `create_session`, the worker recorder), so the
#: word is found well inside this window on the live box: over all 10,083
#: four-part session files read on 2026-10-16 the key first appears at a median
#: byte 160 and a maximum of 215, so 2,048 covers the shape with room for a
#: long title. That maximum is one day's reading, not a bound on the shape. A
#: file it does not cover is not a miss — it is reported as unclassifiable and
#: the caller opens the whole file instead.
HEAD_PLATFORM_WINDOW = 2048

_HEAD_PLATFORM = None  # compiled lazily; `re` is cheap but this module is imported everywhere


def platform_from_head(text: str) -> Optional[str]:
    """The `platform` word from the head of a session file, or None.

    Exists so a listing can *classify* a transcript it has no intention of
    opening. A session JSON holds the whole conversation, so parsing one to read
    one scalar costs whatever the longest message is worth — 1.78 GiB across the
    10,083 four-part files of `sessions/` on 2026-10-16, read as file sizes that
    day. Reading a window instead turns
    "which of these runs is the anomaly" from a full parse of every file into a
    bounded scan, which is what lets `/api/background/sessions` promise that a
    mis-classified run is reachable at the row budget the UI asks for.

    Returns None when the word is not inside the window — including for a file
    with no platform at all, which is the pre-field case. Callers must treat
    None as *unknown*, never as *machine* or as *human*: this is a scanner, not
    a verdict.
    """
    global _HEAD_PLATFORM
    if _HEAD_PLATFORM is None:
        import re
        _HEAD_PLATFORM = re.compile(r'"platform"\s*:\s*"([^"]*)"')
    m = _HEAD_PLATFORM.search(text or "")
    return m.group(1) if m else None


def head_names_a_machine_platform(text: str) -> Optional[bool]:
    """`names_a_machine_platform` for a file that has not been opened.

    Three answers, not two: True and False are the class, None is "the word is
    not inside the window, so open the file and ask the dict". A caller that
    folds None into False has turned a read budget into a classification rule —
    the mistake that made `is_user_session`'s missing-platform default read as a
    human conversation for six weeks (#1064) — and the caller here is the
    listing that is supposed to *catch* that shape rather than repeat it.

    Membership is decided here, in the module that owns the lists, so the
    routers stay one question away from the definition instead of importing a
    list they could then test against by hand.
    """
    word = platform_from_head(text)
    return None if word is None else word in NON_USER_PLATFORMS


def names_a_machine_platform(data: dict) -> bool:
    """True only when the recorded platform positively names a machine.

    The Background listing needs the *class* of a run, not just its membership: a
    four-part transcript whose platform is `worker` or `autonomy` is one of
    333-569 sessions a day 2026-10-13 to 10-22 (filename date prefix over live
    .json plus .json.gz, so what survived, not a count of what was minted) and
    belongs in a newest-first window. One whose platform is `mission-control`,
    absent, or neither machine nor interactive (`browser` on a four-part id, an
    unclassifiable new client) is #1064's shape — a machine run in a human's
    label that no other surface shows and must never be aged out of the listing,
    so it has to be identifiable by *failing* rather than by matching anything.

    Not `is_user_session`: that one answers "may this session receive a brief"
    and deliberately says yes to a word it has never heard, which here is
    exactly backwards — an unclassifiable platform is precisely the reason to
    show the row.
    """
    return (data.get("platform") or "") in NON_USER_PLATFORMS


def session_now_iso() -> str:
    """Now, as a session body's `created_at`/`last_active` is written: local
    wall clock WITH its UTC offset (`2026-09-24T09:15:02.123456-07:00`).

    Until #1154 these were naive (`datetime.now().isoformat()`), and a naive
    value cannot be assumed local: eight `autonomy` files carry naive UTC. The
    offset makes each new stamp self-describing. Every reader already copes
    with both shapes, and old files are not rewritten: `_last_active_ts` and
    the retention sweep take `.timestamp()` (a naive value is read as host
    local, an aware one by its offset, so both land on one axis), the
    exporters and `trajectory_date_key` call `.astimezone()` the same way, and
    the Inner Voice writer has stamped `Z` for months. Nothing compares or
    sorts these strings raw.
    """
    return datetime.now().astimezone().isoformat()


def new_background_session_id(slug: str) -> str:
    """Mint a four-part background session id from a producer slug.

    The `YYYYMMDD_HHMMSS` prefix is LOCAL time, as every session-id mint in
    `app/` writes it (#1154), and it is a human-readable label, not a timestamp
    source: files minted before 2026-09-10 (and `iv` chats before 2026-09-24)
    carry a UTC prefix that nothing in the name distinguishes. Date a session
    from its body (`created_at`), never from its id.
    """
    import uuid as _uuid
    clean = "".join(ch for ch in str(slug or "bg") if ch.isalnum())[:12] or "bg"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{clean}_{_uuid.uuid4().hex[:4]}"


#: The producer slug inside a four-part id (`20260917_104051_autocode_0fa8` →
#: `autocode`). It is a SOURCE, not a platform — a slug names which job ran, a
#: platform names which surface it ran for — but it is the only thing a
#: background-shaped id that arrived with no file carries, so it is what the
#: Background tab gets to group by when it has to show one.
def background_slug(name: str) -> str:
    """The third part of a four-part session id, or "" for any other shape."""
    stem = str(name or "")
    if stem.endswith(".json"):
        stem = stem[:-5]
    parts = stem.split("_")
    if not is_background_session_name(stem):
        return ""
    return parts[2]


def is_conversation_session(name: str, data: dict) -> bool:
    """The one predicate the two listings and the markdown export share.

    True only for BOTH halves of "a human will read this": a chat-shaped id
    AND an allow-listed platform. Each half catches what the other cannot —
    the platform half excludes a machine run that was named like a chat
    (`e2e-harness`, `canary`); the shape half excludes a run named like a run
    whose file was stamped with a human's platform, which is how 12 sessions
    ended up in no listing at all: four-part, so the chat listings skipped
    them unread, and `platform: mission-control`, so the Background listing
    then dropped them. Reading shape here costs nothing, because every caller
    that asks this question already holds a filename — and it is what makes
    "no four-part id is ever a conversation" a property of the definition
    rather than an agreement between five call sites.
    """
    return (is_session_head(name) and not is_background_session_name(name)
            and (data.get("platform") or "mission-control")
            in INTERACTIVE_PLATFORMS)  # #3815: the name is asked BEFORE that default


#: Sessions created while a worker-pool job is claimed. The pool binds an
#: empty list around each job and reads it back when it writes the run row, so
#: every background run's record names the transcript(s) it produced —
#: whatever path made them, and without each source having to remember to
#: return the id. Two records of the same run with nothing joining them is
#: exactly what made a suspect autonomy run unreviewable on 2026-09-10.
#:
#: Default `None` means "nobody is collecting", which is what an interactive
#: turn and a bare script get; `create_session` then does nothing extra.
current_run_sessions: contextvars.ContextVar[Optional[list[str]]] = \
    contextvars.ContextVar("lloyd_run_sessions", default=None)


def note_run_session(session_id: str) -> None:
    """Attribute a session to the job currently claimed, if any."""
    bucket = current_run_sessions.get()
    if bucket is None or not session_id or session_id in bucket:
        return
    bucket.append(session_id)


#: Steps taken by the harness turns a worker-pool job ran. Same binder, same
#: reader and the same reason as `current_run_sessions` immediately above, so it
#: lives beside it rather than in a module of its own: the pool binds an empty
#: list around the claimed job and reads it back at the moment it writes the run
#: row, which is what puts `num_turns` on the row of a source that never
#: returned it. #2087 measured the consequence of not having this: the four
#: highest-volume sources — autotriage, autocode, owed-check, board-steward,
#: together 3,348 runs in the window — carry the key on none of them, because
#: each of them reads `num_turns` off the terminal event and then drops it on
#: the floor between there and `meta_json`. Autocode is also the one source that
#: genuinely runs long (median 98 tool calls per session), so the ledger could
#: not say how many steps its most expensive work takes.
#:
#: A list of per-turn counts and not a running total, because the sum is the
#: job's step count and one job may run several turns. It has to be a mutable
#: container for the same reason `current_run_sessions` is: the note is often
#: appended from inside `asyncio.wait_for`, whose task gets a COPY of the
#: context, so a `set()` there would be invisible to the pool while a mutation
#: of the shared object is not.
#:
#: Default `None` means "nobody is collecting" — an interactive turn, an
#: autonomy task that writes its own run row, a bare script.
current_run_turns: contextvars.ContextVar[Optional[list[int]]] = \
    contextvars.ContextVar("lloyd_run_turns", default=None)


def note_run_turns(num_turns: object) -> None:
    """Add one finished turn's step count to the job currently claimed.

    A turn that ended without reporting a count contributes nothing rather than
    a zero: `workers/pool.py` omits the key when the bucket is empty, and a run
    that ran no harness turn has to stay distinguishable from one whose turns
    took no steps. Non-numbers are dropped for the same reason — a stray `None`
    in the middle of a job must not poison the sum of the turns that did
    report.
    """
    bucket = current_run_turns.get()
    if bucket is None:
        return
    if isinstance(num_turns, bool) or not isinstance(num_turns, int):
        return
    bucket.append(num_turns)


def create_session(session_id: str, *, platform: str, model: str = "",
                   title: str = "", source: str = "",
                   inner_voice: bool = False, preview: str = "",
                   inner_voice_evaluate_user_turns: Optional[bool] = None,
                   experiment_id: Optional[str] = None,
                   exist_ok: bool = True,
                   sessions_dir: Optional[Path] = None) -> str:
    """Create a session file for a run that is about to start.

    One writer for every *create* — the background recorder,
    `workers.sources._common.new_worker_session`, and `POST
    /api/sessions/create` (the Inner Voice "+ new chat" pre-creator) all come
    through here. The chat path keeps `_save_session_meta`, which has to merge
    into an existing file on every turn; this one is a create, and a create is
    the only thing a background run and a pre-created stub both need. Until
    2026-09-20 the endpoint did not come through here: it built its own dict
    and wrote it with a bare `write_text`, so every session it had minted
    carried no `id` and no `source`, and it was the only create path that wrote
    non-atomically — a torn file there makes one live chat vanish from one
    dashboard poll. One field set, one atomic write, is the point of this
    helper.

    `sessions_dir` is for the one caller that owns the directory it reads back
    — the sessions router keeps its own module-level `SESSIONS_DIR` and the
    collision check, the write and the listing have to be about the same file.
    `exist_ok=False` raises `FileExistsError` instead of returning quietly,
    which is what lets that endpoint answer 409 rather than adopt a stranger's
    session.

    **The title is set here, at creation**, for two reasons that apply to
    different sessions. A direct-path run (autonomy, `run_prompt_on_primary`)
    never goes near the LLM titler — it is fired from the chat path only — so
    the title set here is the only one it will ever have. A session-backed
    worker does go through the chat path, ~70 a day in the week to
    2026-09-10, and `session_titles.should_title` now refuses it: the titler
    runs on the single-tenant secondary, where every chat turn already queues,
    and those would be ~70 model calls a day to relabel rows nobody asked
    about.

    Both `session_id` and `id` are written. `/api/sessions` reads
    `session_id` and falls back to the filename; the worker sessions that
    predate this helper wrote only `id`, and something may yet read it.
    `source` is the *producer* attribution — a session the web UI created has
    no producer, so it is written empty rather than invented: `_session_identity`
    in the message router feeds it to the grant gate, and a made-up value there
    is a policy change. `inner_voice_evaluate_user_turns` defaults to the master
    flag (`None`) but a caller that collected the two flags separately passes
    them separately — that is the difference between a critic that fires on
    chat turns and one that does not.
    Existing files are left alone — a multi-call job lands in one transcript.
    """
    note_run_session(session_id)
    directory = sessions_dir or SESSIONS_DIR
    path = directory / f"{session_id}.json"
    if path.exists():
        if not exist_ok:
            raise FileExistsError(f"session {session_id} already exists")
        return session_id
    directory.mkdir(parents=True, exist_ok=True)
    now = session_now_iso()
    evaluate_user_turns = (bool(inner_voice) if inner_voice_evaluate_user_turns is None
                           else bool(inner_voice_evaluate_user_turns))
    data = {
        "session_id": session_id,
        "id": session_id,
        "title": (title or "").strip()[:80],
        "model": model,
        "platform": platform,
        "source": source,
        "created_at": now,
        "last_active": now,
        "preview": preview[:60],
        "message_count": 0,
        "messages": [],
        "experiment_id": experiment_id,
        "inner_voice": bool(inner_voice),
        "inner_voice_evaluate_user_turns": evaluate_user_turns,
    }
    atomic_write_text(path, json.dumps(data, indent=2))
    return session_id


def set_last_user_session(session_id: str) -> None:
    """Record that a user turn just enqueued for this session. Called from
    `post_message_stream` so `get_active_session_id()` can resolve "current
    session" without scanning the filesystem on the hot path.
    """
    global _last_user_session_id
    _last_user_session_id = session_id


def get_active_session_id(max_age_hours: float = 24.0) -> Optional[str]:
    """Best-effort "current user session" for ambient producers.

    Resolution:
      1. `_last_user_session_id` if set, the session JSON still exists, AND
         it is a user session. Worker turns arrive through the chat path and
         set this too, which is how a brief once went to a triage session.
      2. Most-recent user session by mtime within `max_age_hours`.

    Both rules apply `is_user_session`: an `autonomy` or `worker` session
    never receives an injection, its own or anyone else's.

    Returns None if nothing qualifies — producers should treat this as a
    no-op (the user simply has no active chat session to notify).
    """
    if _last_user_session_id:
        p = SESSIONS_DIR / f"{_last_user_session_id}.json"
        if p.exists():
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError):
                data = None          # mid-write: keep the old answer
            if data is None or is_user_session(data):
                return _last_user_session_id

    if not SESSIONS_DIR.exists():
        return None

    cutoff = _time.time() - (max_age_hours * 3600)
    best: tuple[float, str] | None = None
    for sf in session_head_files(SESSIONS_DIR):   # #3815: never a sidecar's fresher mtime
        try:
            mtime = sf.stat().st_mtime
            if mtime < cutoff:
                continue
            data = json.loads(sf.read_text())
            if not is_user_session(data):
                continue
            if best is None or mtime > best[0]:
                best = (mtime, data.get("session_id", sf.stem))
        except Exception:
            continue
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Ambient prefetch queue (task #295, Mechanism 1)
#
# Producers push entries here for priority=`ambient` injections. On the
# user's next turn, `app/prefetch.py` drains pending entries for the target
# session and appends them to the <context> block. No SDK turn is fired;
# this is the cheap passive path.
# ---------------------------------------------------------------------------

@dataclass
class AmbientPrefetchEntry:
    source: str                # e.g. "autonomy:task-42"
    summary: str               # one-liner for the <context> block
    content: str = ""          # optional fuller body
    dedup_key: str = ""        # collapses with earlier entries of same key
    expires_at: float = 0.0    # unix ts; 0 means no expiry
    enqueued_at: float = 0.0


_ambient_prefetch_queue: dict[str, list[AmbientPrefetchEntry]] = {}
AMBIENT_PREFETCH_CAP = 5       # max stored per session before oldest is dropped
AMBIENT_PREFETCH_DRAIN_MAX = 3 # max injected into a single turn's <context>


def ambient_clock_stamp(epoch_seconds: float | None) -> str:
    """Render one measured instant as the wall clock the model is allowed to use.

    #1197. The autotriage brief of 2026-09-16 wrote `Brief + Triage — 2026-09-17`
    into its own header, asked the calendar for that invented day, got an empty
    list back legitimately, and reported Ben's Birthday as `(no events)` — 58 of
    147 dated headers named a day other than the run's own. The run had no clock
    in its context, so it composed one in prose, and nothing strips a composed
    date. Both ambient delivery paths now carry a measured one: this is the only
    formatter either path uses — the `<ambient-signals>` drain in
    `prefetch._format_context` and the `<ambient …>` envelope in
    `app.routers.messages.build_ambient_turn`.

    Box-local zone with its abbreviation, because that is the zone the user reads
    a calendar in; `astimezone()` with no argument is the system zone, so this
    tracks DST (`PST` in January, `PDT` in September) instead of a hard-coded
    offset.

    An unset instant — `0.0`, the dataclass default, meaning no producer ever
    stamped it — returns "". No measurement, no stamp: rendering it would hand
    the model a 1969 date as if it were evidence.
    """
    if not epoch_seconds:
        return ""
    try:
        when = datetime.fromtimestamp(float(epoch_seconds)).astimezone()
    except (TypeError, ValueError, OSError):
        return ""
    return when.strftime("%Y-%m-%d %H:%M %Z")


def _is_expired(entry: AmbientPrefetchEntry, now: float) -> bool:
    """Has this entry's deadline passed? `expires_at == 0.0` means none was set.

    The sentinel is checked first and is never expired. It is the dataclass
    default, so every producer that never thought about a TTL — and every test
    that enqueues with the field unset — arrives as 0.0. Reading it as an instant
    (epoch zero, permanently past) would make any purge silently delete signals
    that were never given a deadline, which is a worse failure than the one #910
    fixes: the old bug kept a signal too long, this one would drop it forever.
    """
    return entry.expires_at != 0.0 and entry.expires_at <= now


def _release_if_empty(session_id: str) -> None:
    """Drop `session_id`'s key once its list is empty; keep it otherwise.

    The dict lives for the process lifetime, so an empty list parked under a key
    is a permanent entry per session id that ever received a signal — the
    unbounded dimension #910 names, since `AMBIENT_PREFETCH_CAP` bounds entries
    but not keys. Callers use this after any step that can empty a list; the
    invariant is "a key is present iff it holds entries", so a drain that
    overflows `AMBIENT_PREFETCH_DRAIN_MAX` must NOT release its key, and neither
    must cap eviction, which drops the oldest and still leaves the cap.
    """
    if not _ambient_prefetch_queue.get(session_id):
        _ambient_prefetch_queue.pop(session_id, None)


def clear_ambient_prefetch(session_id: str) -> int:
    """Discard every ambient prefetch entry queued for `session_id`.

    For a caller that is destroying the session outright: the entries are
    drained only by a turn for this exact id, so once the session JSON is
    unlinked nothing in the process will ever read them. `DELETE
    /api/sessions/{id}` calls this — it already drained both tiers of the *turn*
    queue for the same reason (#909), and the prefetch dict was the one store it
    left behind.

    Returns how many entries were discarded.
    """
    dropped = _ambient_prefetch_queue.pop(session_id, [])
    return len(dropped)


def enqueue_ambient_prefetch(session_id: str, entry: AmbientPrefetchEntry) -> dict[str, Any]:
    """Push an ambient prefetch entry for `session_id`.

    Behavior:
      - Expiry is applied here as well as at the drain (#910). Expiry used to
        live only inside `drain_ambient_prefetch`, whose sole caller is
        `prefetch._prefetch_prepare` — so a signal's TTL could not fire until a
        turn ran **for its own session id**, and a producer that named a session
        which never takes one left the entry and its key in RAM for the life of
        the process. Purging on write makes every producer that touches a session
        reclaim that session's dead entries, and its `dropped` names them.
      - A signal already past its deadline is not stored at all. `queued` is 0
        then, because `session_inject_context` echoes this body as what was
        delivered and must not report a signal that can never reach anyone.
      - If `dedup_key` is set, collapses any existing entry sharing that
        key (newest wins — old is dropped so rapid producer re-fires don't
        stack). A signal that will not be stored does not spend a live entry.
      - Caps at `AMBIENT_PREFETCH_CAP`; oldest beyond cap is evicted.
      - The session's key is released whenever the list ends up empty.

    Returns a small dict describing what happened (for producer logging).
    """
    now = _time.time()
    q = _ambient_prefetch_queue.setdefault(session_id, [])
    dropped: list[str] = []

    expired = [e for e in q if _is_expired(e, now)]
    if expired:
        dropped.extend(e.source for e in expired)
        q[:] = [e for e in q if not _is_expired(e, now)]

    if _is_expired(entry, now):
        # Refused at the door: it could only ever be drained as expired. The
        # depth reported is what the session still holds — a refusal is not an
        # empty queue, and a producer reading `queue_depth: 0` would conclude its
        # earlier signals had already been delivered.
        dropped.append(entry.source)
        _release_if_empty(session_id)
        return {
            "queued": 0,
            "queue_depth": len(_ambient_prefetch_queue.get(session_id, [])),
            "dropped": dropped,
            "deduped": False,
        }

    deduped = False
    if entry.dedup_key:
        keep: list[AmbientPrefetchEntry] = []
        for e in q:
            if e.dedup_key == entry.dedup_key:
                dropped.append(e.source)
                deduped = True
            else:
                keep.append(e)
        q[:] = keep
    q.append(entry)
    while len(q) > AMBIENT_PREFETCH_CAP:
        old = q.pop(0)
        dropped.append(old.source)
    # No release check on this path: the append above put one entry in, so the
    # list cannot be empty and cap eviction cannot empty it (`AMBIENT_PREFETCH_CAP
    # = 5` — eviction only runs above 5 and stops at 5). The one write that can
    # end with nothing stored is the refusal above.
    return {
        "queued": 1,
        "queue_depth": len(q),
        "dropped": dropped,
        "deduped": deduped,
    }


def drain_ambient_prefetch(session_id: str) -> list[AmbientPrefetchEntry]:
    """Pop and return (up to `AMBIENT_PREFETCH_DRAIN_MAX`) unexpired entries
    for `session_id`. Safe to call when the queue is empty (returns []).

    An entry past its deadline is dropped and **named in the log**, the way the
    write path names its casualties in `dropped`. This filter is the backstop, not
    the primary — the write path refuses to store an expired signal at all — but a
    signal can still pass its deadline here, because it may wait in the queue
    between one write and the next drain. A silently-falling-signal path is what
    kept #910 invisible for as long as it did, so this drop is not silent either.

    Takes the key with the list, then puts back only what actually overflows —
    so an exhausted queue leaves no key behind (#910) while a drain that hit the
    per-turn cap keeps exactly the leftover entries under it.
    """
    q = _ambient_prefetch_queue.pop(session_id, [])
    if not q:
        return []
    now = _time.time()
    alive = [e for e in q if not _is_expired(e, now)]
    dead = [e.source for e in q if _is_expired(e, now)]
    if dead:
        logger.info(
            "ambient prefetch: dropped %d expired signal(s) for session %s: %s",
            len(dead), session_id, ", ".join(dead),
        )
    # Keep newest first for drain, then put any overflow back for next turn.
    alive.sort(key=lambda e: e.enqueued_at, reverse=True)
    drained = alive[:AMBIENT_PREFETCH_DRAIN_MAX]
    leftover = alive[AMBIENT_PREFETCH_DRAIN_MAX:]
    if leftover:
        _ambient_prefetch_queue[session_id] = leftover
    return drained


def peek_ambient_prefetch(session_id: str) -> list[AmbientPrefetchEntry]:
    """Snapshot without popping — for debug endpoints and tests."""
    return list(_ambient_prefetch_queue.get(session_id, []))


# ---------------------------------------------------------------------------
# Ambient-turn decision state (task #295, Slice 4; turn-scoped by #2599)
#
# When an agent calls `ambient_decide(session_id, surface=False)` during an
# ambient turn, the decision is recorded here under the session and stamped
# with the `turn_id` of the turn that made it. The harness `result` branch of
# `_run_turn` asks `take_ambient_decision(session_id, turn_id)` for it and, on
# a match with surface=False, suppresses normal assistant persistence and writes
# a muted breadcrumb instead.
#
# The id is the point (#2599). The read lives in that one branch, not in a
# cleanup path, so a turn that ends any other way — the user hit Stop, the
# harness raised, the consumer was cancelled — leaves its entry standing, and
# there is one slot per session, so the next ambient turn is the one that finds
# it. A decision may therefore be consumed only by the turn that recorded it:
# any other turn is answering for a different signal, and "silent" spent that
# way deletes the reply the turn was going to give the user and replaces it with
# somebody else's reasoning.
# ---------------------------------------------------------------------------

_ambient_decisions: dict[str, dict[str, Any]] = {}


def set_ambient_decision(session_id: str, decision: dict[str, Any]) -> None:
    """Record one ambient turn's decision, overwriting any earlier one.

    `decision` has to carry the deciding turn's `turn_id`: a slot with no id in
    it can never be matched again, so `take_ambient_decision` discards it as
    belonging to somebody else.
    """
    _ambient_decisions[session_id] = decision


def take_ambient_decision(session_id: str, turn_id: str) -> Optional[dict[str, Any]]:
    """Pop the session's ambient decision, and hand it back only to its owner.

    Returns the decision when the recorded `turn_id` is `turn_id` — the turn
    that called `ambient_decide` and has to persist its own breadcrumb. Returns
    `None` when nothing is recorded, and when the entry belongs to another turn:
    a late call from a preempted turn, or one left behind by a turn that ended
    without reaching the read at all. That mismatch is a discard, not a
    hold-back — the entry is removed either way, because every later ambient
    turn of the session is equally not its owner, and it is logged naming both
    ids so a crossed silencing is readable in the log instead of inferred from
    a missing reply (#2599).
    """
    decision = _ambient_decisions.pop(session_id, None)
    if decision is None:
        return None
    recorded = decision.get("turn_id")
    if recorded == turn_id:
        return decision
    logger.warning(
        "ambient decision for session %s was recorded by turn %s and discarded "
        "when turn %s asked for it: a silent decision silences only the turn that "
        "made it (#2599)",
        session_id, recorded, turn_id)
    return None


def _get_or_create_queue(session_id: str) -> SessionQueue:
    q = _session_queues.get(session_id)
    if q is None:
        q = SessionQueue()
        _session_queues[session_id] = q
    return q


def is_session_active(session_id: str) -> bool:
    """True if a turn is running OR pending for this session."""
    q = _session_queues.get(session_id)
    if q is None:
        return False
    return q.current is not None or bool(q.pending_user) or bool(q.pending_ambient)


def active_turn_summary() -> dict:
    """Process-wide turn liveness: {"active": N, "queued": M, "sessions": [...]}.

    Nothing else answers "is any turn in flight anywhere". `is_session_active`
    needs a session id; `/api/sessions/active` returns a heuristic *current*
    session for ambient producers rather than a liveness answer; and
    `/api/sessions/active-procs` only finds legacy SDK subprocesses, which the
    in-process harness no longer spawns.

    This is the idle gate for self-modification: the promoter must not restart
    the backend out from under a running turn. Cheap by construction — a dict
    walk over `_session_queues`, no filesystem and no locking (a torn read
    just means the promoter waits one more poll).
    """
    active = 0
    queued = 0
    busy_sessions: list[str] = []
    for sid, q in list(_session_queues.items()):
        running = q.current is not None
        pending = len(q.pending_user) + len(q.pending_ambient)
        if running:
            active += 1
        queued += pending
        if running or pending:
            busy_sessions.append(sid)

    # Session queues are not the whole story. Worker jobs, the IDE routes and
    # post-session capture all call `run_query` directly and never appear in
    # `_session_queues`, so an idle gate built on the queues alone reads a box
    # running a ten-minute research job as perfectly quiet — and restarts the
    # backend out from under it. `harness_runs` is the process-wide count of
    # agent loops actually in flight, whoever started them.
    try:
        from app.harness.loop import active_run_count
        harness_runs = active_run_count()
    except Exception:
        harness_runs = 0

    return {"active": active, "queued": queued, "harness_runs": harness_runs,
            "sessions": sorted(busy_sessions)}


def get_cancel_event(session_id: str) -> Optional[asyncio.Event]:
    """Cancel-event for the currently-running turn, or None if idle."""
    q = _session_queues.get(session_id)
    if q is None or q.current is None:
        return None
    return q.cancel_event


# Argument worth showing for a tool call, in preference order. A tool not
# listed falls back to its first short string argument, which names the
# thing being worked on far more often than it doesn't.
_ACTIVITY_ARG_KEYS = (
    "command", "file_path", "pattern", "path", "query",
    "description", "prompt", "url", "content",
)


def tool_activity_detail(args_json: str, limit: int = 80) -> str:
    """One-line summary of a tool call's arguments, for display.

    `Bash` alone says nothing; `Bash · supervisorctl restart` says what the
    agent is doing. Never raises — a tool whose arguments failed to parse
    still deserves to have its name shown.
    """
    try:
        args = json.loads(args_json or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        return ""
    if not isinstance(args, dict):
        return ""

    def _flatten(value: str) -> str:
        one_line = " ".join(value.split())
        return one_line[: limit - 1] + "…" if len(one_line) > limit else one_line

    for key in _ACTIVITY_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _flatten(value)
    for value in args.values():
        if isinstance(value, str) and value.strip():
            return _flatten(value)
    return ""


def set_turn_activity(
    session_id: str, kind: str, label: str = "", detail: str = ""
) -> None:
    """Record what the running turn is doing right now.

    Feeds the dashboard's agent panel, which otherwise can only say that a
    session is busy — true of a turn that is thinking, one that has been
    running `Bash` for four minutes, and one that is wedged, which are not
    the same situation to an operator.

    Best-effort: a no-op when nothing is running, and unchanged states are
    dropped so the streaming path can call this per token without churning
    a timestamp.
    """
    q = _session_queues.get(session_id)
    cur = q.current if q else None
    if cur is None:
        return
    prev = cur.activity
    if (
        prev is not None
        and prev.get("kind") == kind
        and prev.get("label") == label
        and prev.get("detail") == detail
    ):
        return
    cur.activity = {
        "kind": kind,
        "label": label,
        "detail": detail,
        "at": datetime.now().isoformat(),
    }


def get_current_turn(session_id: str) -> Optional[SessionTurn]:
    q = _session_queues.get(session_id)
    if q is None:
        return None
    return q.current


def get_queue_state(session_id: str) -> dict[str, Any]:
    """Snapshot of queue state for the /queue endpoint."""
    q = _session_queues.get(session_id)
    if q is None:
        return {
            "current": None,
            "pending_user": 0,
            "pending_ambient": 0,
            "depth": 0,
        }
    cur = q.current
    cancelling = bool(cur is not None and q.cancel_event is not None
                      and q.cancel_event.is_set())
    return {
        "current": {
            "turn_id": cur.turn_id,
            "source": cur.source,
            "started_at": cur.started_at.isoformat() if cur.started_at else None,
            # Its cancel was requested and it has not yet stopped: a turn
            # behind it is waiting on a cancel, not on an investigation.
            "cancelling": cancelling,
        } if cur else None,
        "cancelling": cancelling,
        "pending_user": len(q.pending_user),
        "pending_ambient": len(q.pending_ambient),
        "depth": len(q.pending_user) + len(q.pending_ambient),
    }


#: What an eviction record says for a queued ambient whose payload names no
#: producer. `build_ambient_turn` sets `producer_source`; the compaction-flush turn
#: is built by `build_flush_turn` and never passes through it, so a casualty can
#: legitimately have no producer to name. A record that simply omitted the field
#: would read as a formatting bug; an explicit marker says "unknown", which is the
#: fact.
UNKNOWN_PRODUCER = "<unknown-producer>"


def _ambient_producer_name(turn: SessionTurn) -> str:
    """The producer named in this turn's payload, or `UNKNOWN_PRODUCER`.

    Reads `payload["producer_source"]` and nothing else: `turn.source` is the
    *tier* (`"ambient"` — `SessionTurn`), so logging it as the producer would
    blame the queue for a signal some background job fired.
    """
    payload = turn.payload if isinstance(turn.payload, dict) else {}
    named = payload.get("producer_source")
    if isinstance(named, str) and named.strip():
        return named.strip()
    return UNKNOWN_PRODUCER


# Max queued ambient turns per session. Producers can spam —
# drop the oldest beyond this cap so the queue doesn't grow unbounded.
#
# Neither this cap nor the dedup collapse below may throw a signal away in
# silence: both are a signal that died with its producer still believing it was
# queued, which is the #910 shape this queue's own page names ("a signal that
# dies without a trace is how this defect stayed invisible"). Each casualty gets
# one log record below, carrying the three facts the prefetch drain's drop log
# carries — which turn, which policy, which producer (#4054).
AMBIENT_QUEUE_CAP = 3


async def enqueue_turn(session_id: str, turn: SessionTurn, consumer_factory) -> dict[str, Any]:
    """Enqueue a turn on the appropriate tier.

    `consumer_factory` is a zero-arg callable returning a coroutine — used
    to lazily spawn the per-session consumer task (passed in to avoid a
    circular import between sessions_io and routers.messages).

    User turns: appended to `pending_user`. If an ambient turn is
    currently running, sets `cancel_event` to preempt it.

    Ambient turns: appended to `pending_ambient`, with two policies:
      - `dedup_key` in payload collapses duplicates (newest wins — old
        entry is dropped so producers can spam safely).
      - Queue is capped at `AMBIENT_QUEUE_CAP`; oldest ambient is
        dropped when the cap is exceeded.

    Both policies throw away a signal some producer already believes it
    delivered, and in the caller's own dict the only trace is a turn id in
    `dropped` — invisible to the two producers that discard this return value
    entirely (`app/routers/messages.py`'s Inner Voice follow-up and the
    compaction flush). So every casualty is also logged here, one record each,
    naming its turn id, which policy took it, and its `producer_source` (#4054).
    A casualty is never the turn this call is enqueueing: the append below puts
    that turn at the right end of the tier and the cap loop pops the left end,
    and a dedup casualty always shares the caller's key — the same producer's
    superseded firing, which is what "newest wins" means.

    Returns: turn_id, source, preempted, dropped (list of dropped turn_ids
    from dedup+cap), dedup (bool).
    """
    q = _get_or_create_queue(session_id)
    if not turn.session_id:
        turn.session_id = session_id
    preempted = False
    dropped: list[str] = []
    deduped = False
    async with q.lock:
        if turn.source == "user":
            q.pending_user.append(turn)
            if q.current is not None and q.current.source == "ambient":
                q.current.preempted = True
                q.cancel_event.set()
                preempted = True
        else:
            dedup_key = turn.payload.get("dedup_key") if isinstance(turn.payload, dict) else None
            if dedup_key:
                # Collapse: newest wins. Drop any queued ambient sharing this key.
                keep = deque()
                for t in q.pending_ambient:
                    t_key = t.payload.get("dedup_key") if isinstance(t.payload, dict) else None
                    if t_key == dedup_key:
                        t.preempted = True
                        try: t.events.put_nowait(None)
                        except Exception: pass
                        t.done.set()
                        dropped.append(t.turn_id)
                        deduped = True
                        logger.info(
                            "ambient queue: dedup collision — dropped queued turn "
                            "%s (session %s, dedup_key=%s); the newer signal wins, so "
                            "this one never runs. producer_source=%s",
                            t.turn_id, session_id, dedup_key, _ambient_producer_name(t),
                        )
                    else:
                        keep.append(t)
                q.pending_ambient = keep
            q.pending_ambient.append(turn)
            # Cap: drop oldest until within limit.
            while len(q.pending_ambient) > AMBIENT_QUEUE_CAP:
                depth_before_eviction = len(q.pending_ambient)
                old = q.pending_ambient.popleft()
                old.preempted = True
                try: old.events.put_nowait(None)
                except Exception: pass
                old.done.set()
                dropped.append(old.turn_id)
                logger.info(
                    "ambient queue: cap eviction — dropped queued turn %s "
                    "(session %s, %d queued ambients over AMBIENT_QUEUE_CAP=%d); "
                    "the oldest goes, so this one never runs. producer_source=%s",
                    old.turn_id, session_id, depth_before_eviction,
                    AMBIENT_QUEUE_CAP, _ambient_producer_name(old),
                )
        if q.consumer_task is None or q.consumer_task.done():
            q.consumer_task = asyncio.create_task(consumer_factory())
    # Broadcast state to the currently-running turn's subscribers so they
    # see queue depth change in real time.
    await _broadcast_queue_state(session_id)
    return {
        "turn_id": turn.turn_id,
        "source": turn.source,
        "preempted": preempted,
        "dropped": dropped,
        "deduped": deduped,
    }


def active_sessions_snapshot() -> list[dict[str, Any]]:
    """Every session with a running or queued turn, for the dashboard.

    Exposed as a function rather than letting callers walk
    `_session_queues` themselves: the dict is mutated by the turn
    consumer under `q.lock`, and a reader iterating it directly races
    that. Building the list in one pass here keeps the private state
    private and the snapshot self-consistent.
    """
    out: list[dict[str, Any]] = []
    for session_id, q in list(_session_queues.items()):
        cur = q.current
        if cur is None and not q.pending_user and not q.pending_ambient:
            continue
        out.append({
            "session_id": session_id,
            "running": cur is not None,
            "turn_id": cur.turn_id if cur else None,
            "source": cur.source if cur else None,
            "started_at": cur.started_at.isoformat() if cur and cur.started_at else None,
            "enqueued_at": cur.enqueued_at.isoformat() if cur else None,
            "preempted": bool(cur.preempted) if cur else False,
            "activity": dict(cur.activity) if cur and cur.activity else None,
            "pending_user": len(q.pending_user),
            "pending_ambient": len(q.pending_ambient),
        })
    # Running turns first, then longest-queued — the order an operator
    # scanning the panel wants.
    out.sort(key=lambda e: (not e["running"], e["started_at"] or ""))
    return out


async def _broadcast_queue_state(session_id: str) -> None:
    """Push a `queue_state` event into the running turn's broker so any
    SSE subscriber sees queue changes.

    No-op if no turn is currently running. (Clients with no active
    subscription fall back to polling GET /api/sessions/{id}/queue.)
    """
    q = _session_queues.get(session_id)
    if q is None or q.current is None:
        return
    state = get_queue_state(session_id)
    try:
        await q.current.events.put({"event": "queue_state", "data": state})
    except Exception:
        pass


#: What `drain_pending` may be asked to clear. `"all"` is the one value here
#: that is not a `TurnSource`: it names both tiers at once, for a caller that
#: is destroying the session and must leave nothing queued (#909).
DrainSource = Literal["user", "ambient", "system", "all"]


async def drop_pending_user_turns(session_id: str, keep) -> list[SessionTurn]:
    """Remove the queued user turns `keep(turn)` rejects, oldest first.

    Each dropped turn's reader gets a `superseded` event and the end of its
    stream; the turn never runs. The voice inject uses it for a spoken
    request that a newer one supersedes (it folds their words into its own
    message, so nothing said is lost). Never touches the running turn or the
    ambient tier.
    """
    q = _session_queues.get(session_id)
    if q is None:
        return []
    dropped: list[SessionTurn] = []
    async with q.lock:
        kept = deque()
        for t in q.pending_user:
            if keep(t):
                kept.append(t)
                continue
            t.preempted = True
            try:
                t.events.put_nowait({"event": "superseded", "data": {"turn_id": t.turn_id}})
                t.events.put_nowait(None)
            except Exception:
                pass
            t.done.set()
            dropped.append(t)
        q.pending_user = kept
    if dropped:
        await _broadcast_queue_state(session_id)
    return dropped


async def drain_pending(session_id: str, source: Optional[DrainSource] = None) -> int:
    """Remove queued turns. If source is None, drains ambient only
    (the documented behavior for /cancel?drain_pending=true — user turns
    are never silently dropped). Returns number drained.

    Pass `source="all"` for both tiers in one call: it drains the ambient
    queue then the user queue and returns the summed count. The pop is
    permanent — a drained turn never runs — so only a caller that discards
    the session outright may ask for it. `DELETE /api/sessions/{id}` does: a
    queued user turn it left behind would run to completion for a transcript
    whose file is already unlinked, and every write it made would no-op in
    `mutate_session`.
    """
    q = _session_queues.get(session_id)
    if q is None:
        return 0
    drained = 0
    async with q.lock:
        if source is None or source == "ambient" or source == "all":
            while q.pending_ambient:
                t = q.pending_ambient.popleft()
                t.preempted = True
                try:
                    t.events.put_nowait(None)
                except Exception:
                    pass
                t.done.set()
                drained += 1
        if source == "user" or source == "all":
            while q.pending_user:
                t = q.pending_user.popleft()
                # Same drop signature as the ambient tier. `preempted` is what
                # the dashboard snapshot reports and what the ambient-cancel
                # breadcrumb reads, so a dropped turn has to carry it or the
                # panel shows a queue that is empty and nothing saying why.
                t.preempted = True
                try:
                    t.events.put_nowait(None)
                except Exception:
                    pass
                t.done.set()
                drained += 1
    if drained:
        await _broadcast_queue_state(session_id)
    return drained


# Per-session file locks. All mutations to a session's JSON file must go
# through `mutate_session` (or helpers built on it) to prevent concurrent
# read-modify-write from clobbering each other's changes. Previously,
# post_capture would read a snapshot, await for 10+ seconds on a
# secondary-model call, then write the stale snapshot back — wiping any
# messages that had been appended in the meantime.
_file_locks: dict[str, asyncio.Lock] = {}


def _get_file_lock(session_id: str) -> asyncio.Lock:
    lock = _file_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _file_locks[session_id] = lock
    return lock


async def mutate_session(session_id: str, fn, *, path: Path | None = None) -> bool:
    """Atomic read-modify-write on a session file.

    Acquires the per-session lock, reads fresh data from disk, calls
    `fn(data)` (which mutates in place), writes back. Returns True if the
    mutation ran, False if the file doesn't exist.

    `fn` MUST be synchronous and fast — never await or do I/O inside it.
    Expensive work (LLM calls, etc.) must happen OUTSIDE this helper;
    only apply the result via a small `fn` callback.

    **The read, `fn`, the dump and the write run in a worker thread** (P13.5),
    with the lock held by the awaiting coroutine across it — so the ordering
    guarantee is unchanged and the event loop keeps serving every other session
    while a multi-megabyte transcript is parsed and re-serialised. Measured on a
    1.1 MB session (`eval/measure_session_io_stalls.py`, architecture/harness.md
    "P13.5"): every append stalled the loop past 10 ms before (max 16-25 ms),
    none after (max 6-8 ms, the GIL-held `json.loads`). So `fn` runs
    off the loop thread: it may mutate `data` and the variables of its own
    closure, and must not touch asyncio objects (an Event, a Queue, the loop).
    `indent=2` is kept; the format is its own measurable item.

    `path` names the file when it is not `SESSIONS_DIR/<id>.json` — the
    compaction record (D2) is saved beside whatever file the turn-start stack
    was handed, which in an eval or a test is not the live directory. The
    lock is still keyed by `session_id`.
    """
    meta_path = Path(path) if path is not None else SESSIONS_DIR / f"{session_id}.json"

    def _rmw() -> bool:
        if not meta_path.exists():
            return False
        data = json.loads(meta_path.read_text())
        fn(data)
        atomic_write_text(meta_path, json.dumps(data, indent=2))
        return True

    async with _get_file_lock(session_id):
        return await asyncio.to_thread(_rmw)


#: `read_session_fields` cache: path -> (stat key, fields). Bounded: one
#: entry per session touched, oldest dropped past the cap. Only files that were
#: already older than `_FIELDS_RACY_NS` when they were read are cached — git's
#: "racily clean" rule: file times tick at the kernel's coarse clock (a jiffy),
#: so a same-size in-place rewrite inside that tick would carry an identical
#: key; a file that had been quiet for 50 ms when it was read cannot be
#: rewritten later with the time it already has.
_FIELDS_CACHE: dict[str, tuple[tuple, dict]] = {}
_FIELDS_CACHE_MAX = 256
#: Readers run on the loop and in `asyncio.to_thread` workers alike.
_FIELDS_LOCK = threading.Lock()
_FIELDS_RACY_NS = 50_000_000


def _session_fields_of(data: dict) -> dict:
    """The small, per-turn fields of a parsed session — everything a turn's
    options are built from, and nothing that grows with the transcript."""
    return {
        "exists": True,
        "model": data.get("model", "") or "",
        "platform": data.get("platform") or "",
        "source": data.get("source") or "",
        "todos": data.get("todos") or [],
        "plan": data.get("plan") or {},
        "goal": data.get("goal") or {},
        "inner_voice": bool(data.get("inner_voice", False)),
        "inner_voice_evaluate_user_turns":
            bool(data.get("inner_voice_evaluate_user_turns", False)),
        # Real user turns only — ambient producer rows and background-task
        # notifications are also role="user" but carry a non-user source.
        "user_turns": sum(
            1 for m in data.get("messages", [])
            if m.get("role") == "user" and (m.get("source") or "user") == "user"),
    }


def read_session_fields(path: Path) -> dict | None:
    """The session's small fields (`_session_fields_of`), parsed at most once
    per version of the file (P13.4/P13.5).

    Keyed by `(st_ino, st_mtime_ns, st_ctime_ns, st_size)`: every writer goes
    through `atomic_write_text`, which renames a fresh file into place, so a
    write changes the inode as well as the times; and a file younger than
    `_FIELDS_RACY_NS` is parsed but never cached, so even an in-place rewrite
    inside one clock tick cannot be answered from a stale entry. The per-iteration
    plan-mode refresher and the todo anchor read through this, and on a long
    session each of those used to re-parse the whole transcript.

    Returns None when the file does not exist, and raises what `json.loads`
    raises on a malformed file, like the reads it replaces — callers keep
    their own fallbacks. Returns a deep copy, so a caller mutating what it got
    cannot poison the cache.
    """
    import copy
    import os

    read_start_ns = _time.time_ns()
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    key = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    cache_key = str(path)
    with _FIELDS_LOCK:
        hit = _FIELDS_CACHE.get(cache_key)
        if hit is not None and hit[0] == key:
            return copy.deepcopy(hit[1])
    fields = _session_fields_of(json.loads(Path(path).read_text()))
    if read_start_ns - max(st.st_mtime_ns, st.st_ctime_ns) < _FIELDS_RACY_NS:
        return fields  # racily fresh: parsed, not cached
    with _FIELDS_LOCK:
        _FIELDS_CACHE.pop(cache_key, None)
        _FIELDS_CACHE[cache_key] = (key, fields)
        while len(_FIELDS_CACHE) > _FIELDS_CACHE_MAX:
            _FIELDS_CACHE.pop(next(iter(_FIELDS_CACHE)))
    return copy.deepcopy(fields)


async def _save_session_meta(session_id: str, model: str, preview: str = "",
                             platform: str | None = None):
    """Save session metadata to JSON file (creates if missing).

    The create branch is the lazy half of the chat path: every turn the Chat
    tab, the side panel or a session-backed worker posts goes through here, and
    a caller-supplied id with no file yet gets whatever the caller is presumed
    to be — this function is the ONLY place that decides that, and until #1064
    it answered `mission-control` unconditionally, for every id shape. That is
    what minted the orphans: `20260917_104051_autocode_0fa8` and eleven others
    are four-part ids — a worker's recorder never wrote them — stamped with a
    human's platform, so the chat listings skipped them by name and the
    Background listing dropped them by platform. Neither listing had them.

    A four-part id that reaches the chat path with no file is a machine run
    whose recording step was skipped, so it is stamped `worker`: the one
    platform word the router already treats as "a machine turn arrived on the
    chat path" — it honours `final_schema`, arms the authority gate, and keeps
    the transcript out of the chat history and out of the embedded corpus
    (`scripts/automod/review.py:write_session` stamps the same word for the
    same reason). The slug from the name is recorded as `source` so the
    Background tab can group it. Nothing in the tree creates a *user* session
    with a four-part id — the two chat mints are pinned to three parts in
    `tests/test_session_platform_checks.py` — so this branch cannot hide a
    conversation; if that ever stops being true, that test fails first.

    `platform` is a caller's *request*, honoured only for a chat-shaped id and
    only when the word is already a machine platform. An unclassifiable word
    arriving here must not buy a session a place in the chat corpus — the same
    asymmetry `POST /api/sessions/create` now enforces with a 400 — and the shape
    outranks any requested value, because the chat listings would skip the file
    unread whatever its platform says.
    """
    meta_path = SESSIONS_DIR / f"{session_id}.json"
    now = session_now_iso()
    background_shaped = is_background_session_name(session_id)
    requested = platform if platform in NON_USER_PLATFORMS else None

    def _write() -> None:
        if meta_path.exists():
            data = json.loads(meta_path.read_text())
            data["last_active"] = now
            if preview:
                data["preview"] = preview[:60]
            data["message_count"] = data.get("message_count", 0) + 1
        else:
            data = {
                "session_id": session_id,
                "model": model,
                "created_at": now,
                "last_active": now,
                "preview": preview[:60],
                "message_count": 1,
                "messages": [],
                "platform": ("worker" if background_shaped
                             else requested or "mission-control"),
                "source": background_slug(session_id) if background_shaped else "",
                # Inner Voice (#345): A/B linkage tag. Sessions sharing an
                # experiment_id (typically Chat-tab + Inner-Voice-tab runs
                # of the same task) can be joined for meta-review.
                "experiment_id": None,
                # Inner Voice opt-in flag — the critic ensemble fires only on
                # sessions where this is True. Stage 0 always False.
                "inner_voice": False,
            }
            # The IV on/off A/B (IV plan R3): a new chat inside the window
            # gets its arm here, as the same flags every reader already
            # consults. A worker session and a session created with explicit
            # flags (it has a file by now) are never assigned.
            if data["platform"] == "mission-control":
                try:
                    from app.inner_voice.ab import assignment as _iv_ab
                    data.update(_iv_ab(session_id) or {})
                except Exception:  # noqa: BLE001 — an experiment never blocks a chat
                    pass
        # This is the writer that mints a transcript, and it can be the first one
        # in a process: `app.paths` no longer creates `SESSIONS_DIR` at import
        # (#712), so cover it here the way `create_session` already does rather
        # than relying on something else in the boot having run first.
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_text(meta_path, json.dumps(data, indent=2))

    # Off the loop, like `mutate_session` (P13.5): the parse and dump of a
    # long transcript used to stall every other session for tens of ms per POST.
    async with _get_file_lock(session_id):
        await asyncio.to_thread(_write)


async def _append_messages(session_id: str, new_messages: list[dict]):
    """Append messages to session metadata file."""
    def _append(data):
        msgs = data.get("messages", [])
        msgs.extend(new_messages)
        data["messages"] = msgs
        data["last_active"] = session_now_iso()
    await mutate_session(session_id, _append)


#: The session sources that are autoresearch/bench *trials*: one transcript per
#: variant of a hypothesis round, machine-titled (`bench <task> · <variant>`,
#: `mine ledger loser bench_002_recall_user_fact`), written by
#: `scripts/autoresearch/bench_runner_sdk.py` (`source="bench"`) and
#: `workers/sources/bench_mine.py` (`SESSION_SOURCE = "bench-mine"`).
#:
#: #2197 deliberately did NOT class these as background sessions — they keep their own
#: `source`, are not jobs, and `worker` would erase which harness wrote each one. That
#: choice is why a trial was a *user* session to every policy, and with 1,590 `bench` +
#: 424 `bench-mine` live transcripts measured 2026-10-13 (19% of the directory's live
#: `.json`; one grid wrote 273 on 2026-10-07, more than the Background tab's whole
#: 150-row window), every surface that shows "everything that is not a chat" inherited a
#: class no human reads. #2648 gives the family its own handling rather than a platform: a
#: 7-day archive horizon, and a default-hidden background listing.
BENCH_SOURCES = frozenset({"bench", "bench-mine"})


def is_bench_source(source: object) -> bool:
    """Is this `source` value one of the bench-family trial writers?

    The one place the family is named, because the two consumers — the sweep's archive
    age (#2648 clause 1) and the background listing's default filter (clauses 2-4) —
    must not be able to disagree about which sources are trials. The comparison is
    exact, so a near-miss (`benchmarked`, `bench-mine-todo`) is not a trial and keeps
    the 30-day horizon and a visible listing.
    """
    return isinstance(source, str) and source in BENCH_SOURCES


#: `BENCH_SOURCES` spelled the way a SESSION ID spells it (#2663). A trial's
#: document carries the writer's own source word — `bench`, or `bench-mine` with
#: a hyphen — while the id is minted by `new_background_session_id(source)`,
#: which filters the slug down to its alphanumeric characters, so the
#: hyphen is gone by the time the id exists: `workers/sources/_common.py:666`
#: passes `bench_mine.SESSION_SOURCE` ("bench-mine") and the file is
#: `20260922_183424_benchmine_6d65.json`. `bench_runner_sdk` mints its id from
#: `RECORDED_SESSION_SLUG = "bench"`, unchanged. So this set is built by applying
#: THAT mint rule to `BENCH_SOURCES`, not by re-listing slugs: a third trial
#: writer joins the family in one place and cannot be present as a source and
#: absent as a slug. Measured over `usage.db` rows carrying a `stop_reason` since
#: 2026-09-25: `_bench_` 1,556 rows / 295 `max_turns`, `_benchmine_` 362 rows /
#: 19 `max_turns` — a predicate keyed on the slug `bench` alone loses the whole
#: second shape. The other way it goes wrong is `LIKE '%bench%'`, which matches
#: any id CONTAINING the substring and so classes a future producer slugged
#: `benchmarked` as a trial; this rule is the slug, compared exactly.
BENCH_SESSION_SLUGS = frozenset(
    "".join(ch for ch in source if ch.isalnum())[:12] for source in BENCH_SOURCES)


def is_bench_session_id(session_id: object) -> bool:
    """Was this session id minted for a bench-family trial?

    The id-derived twin of `is_bench_source`, and the only one a SQL store can
    use: `usage.db` has no `source` column and no join to the session document,
    so #2663's split of bench turns from production turns has to decide from the
    id alone. The decision is `background_slug` — the third part of a four-part
    background id — against `BENCH_SESSION_SLUGS`, so a chat id
    (`20260924_100311_a1b2c3`), a `task_…` id, an id carrying a surface prefix
    (`worker:arch-review:abc`) and every other producer's slug are production
    here. A slug this rule does not recognise reads as production, which is the
    direction an instrument may err: it under-claims bench, exactly as the
    unsplit query did, and never inflates it.
    """
    return background_slug(session_id) in BENCH_SESSION_SLUGS


def is_session_head(name: str) -> bool:
    """True for a filename that is a session TRANSCRIPT, False for a sidecar's.

    The name-only fast path the session listers and the counters need, and the only
    place in this module that decides what a sidecar is. `microcompact` writes its
    reduction record into the same ``sessions/*.json`` glob as the transcripts
    (109 of them against 11,891 heads at #3815's measurement), so every
    ``SESSIONS_DIR.glob("*.json")`` in the app was counting bookkeeping as a
    conversation: Mission Control's published ``total_session_count`` read 12,000
    where the corpus is 11,891, and `get_active_session_id` could return a sidecar
    because the sidecar is written minutes AFTER the head it describes and so is
    always the fresher file.

    The rule itself lives in `app.harness.microcompact`, next to the suffix and the
    path builder that write the file; importing it here is what keeps this module
    from holding a second spelling. It is imported inside the body because this file
    is on the backend's start-up path and `microcompact` imports the compactor's
    own machinery — an eager import here would put that on every boot for a
    string test.
    """
    from app.harness.microcompact import is_reduction_sidecar

    return not is_reduction_sidecar(str(name or ""))


def session_head_files(directory) -> list:
    """The ``*.json`` files in `directory` that are session heads, sidecars excluded.

    For the sites that enumerate a directory rather than ask about one name. Sorted
    first so a caller that reads the list in order gets the same order the plain
    glob's callers never had (glob order is arbitrary) — a lister that truncates to
    its window now truncates deterministically. The 109 live sidecars are untouched
    on disk: #3815 changes what is COUNTED, not what exists.
    """
    return [f for f in sorted(directory.glob("*.json")) if is_session_head(f.name)]


#: How many session files a whole-file walk may open. One number for the three
#: walkers that read TRANSCRIPTS (`app/routers/dashboard.py::_scan_recent_sessions`,
#: `app/routers/mc_ui.py::_summarize_background`, `app/routers/mc_ui.py::_summarize_chat`),
#: which until #4267 each spelled its own: `400` bare at the top of the background
#: brief's loop, `_CHAT_SCAN_CEILING` (400) below it and `_RECENT_CEILING` (400) in
#: the dashboard. All three agreed by coincidence, so a change to one — the only
#: one anyone would ever make, because the store grows — silently left the other
#: two budgeting a different number of reads of the same directory.
#:
#: `app/routers/sessions.py::_BACKGROUND_PLATFORM_SCAN_CEILING = 600` deliberately
#: stays OUT and keeps its own value: it budgets 2 KB head reads of the
#: chat-shaped half only (`_read_head`) and its loop `continue`s rather than
#: breaking, so a file past the budget is unclassified rather than absent — the
#: semantics `tests/test_session_platform_checks.py` pins through #1064's
#: mis-labelled-exemption fixtures. Folding it in would move a bound those tests
#: grade, which is a decision of its own, not a consolidation.
SESSION_SCAN_CEILING = 400


def scan_session_heads(directory, ceiling: int = SESSION_SCAN_CEILING, *,
                       skip_names=None):
    """Walk a session store newest-first, opening at most `ceiling` files.

    The ONE whole-file enumeration of `SESSIONS_DIR`. Yields ``(path, data)`` for
    every session HEAD whose JSON parses, in mtime-descending order, and consumes
    one unit of `ceiling` per file it opens — a unit is a READ, so the
    sidecars #3815 and any name `skip_names` refuses cost the walk nothing.

    Lazily, deliberately: a caller that stops after its own row cap (`_RECENT_KEPT`
    chats, the Chat brief's 5 rows, the Background brief's walk) leaves the
    generator un-advanced and reads nothing further. That is what makes a row
    cap and a read budget two different things in one loop instead of two
    competing `break`s that disagree about which files were opened.

    Every caller skips differently AFTER the read — the dashboard and the Chat
    brief refuse a background-shaped NAME before opening it, the Background brief
    wants those and refuses a conversation instead — so the skip is a parameter
    (`skip_names`, a predicate on the filename, applied before the read) and the
    classification is the caller's. What is NOT parameterised is the order and the
    budget, which is the point: before #4267 the two chat walkers and the dashboard
    each re-implemented the same mtime sort of `session_head_files()` and each
    decided on its own line when to stop, and the Background brief globbed the raw
    directory, sidecars included, and hard-coded `400`.

    An unreadable or unparseable file is skipped and still spends its unit: it was
    opened, and the budget is about I/O. A payload that is not an object is skipped
    too, because every caller reads it as one.
    """
    paths = sorted(directory.glob("*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    opened = 0
    for path in paths:
        if not is_session_head(path.name):
            continue
        if skip_names is not None and skip_names(path.name):
            continue
        if opened >= ceiling:
            break
        opened += 1
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        yield path, data


# ---------------------------------------------------------------------------
# #5033 — the write path's event-loop guard. Every session write in this module
# lands through `atomic_write_text` (looked up in this module's globals at call
# time), so rebinding it here covers `create_session`, `mutate_session` and
# `_save_session_meta` at once — appended rather than threaded through each
# writer, so no line the docs cite moves. The two `to_thread` bodies never fire
# (P13.5); a synchronous `create_session` from a coroutine does, once per call
# site (`app/loop_guard.py`). Never raises.
# ---------------------------------------------------------------------------

from app import loop_guard as _loop_guard  # noqa: E402

_raw_atomic_write_text = atomic_write_text
#: The inner closures' names, mapped to the public writer they belong to.
_WRITER_NAMES = {"_rmw": "mutate_session", "_write": "_save_session_meta"}


def _guarded_atomic_write_text(path, *args, **kwargs):
    try:
        import sys as _sys
        name = _sys._getframe(1).f_code.co_name
        _loop_guard.check(f"sessions_io.{_WRITER_NAMES.get(name, name)}")
    except Exception:  # noqa: BLE001 — the guard never costs a write
        pass
    return _raw_atomic_write_text(path, *args, **kwargs)


atomic_write_text = _guarded_atomic_write_text  # noqa: F811
