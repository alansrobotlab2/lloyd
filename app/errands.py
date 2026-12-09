"""Durable errands: multi-step jobs Alan hands Lloyd that outlive a chat turn.

A chat turn is the wrong container for "pull the Zoom link out of my mail,
download the recording, upload it to YouTube Studio and reply-all": it dies at
`agent.max_turns`, and when it needs Alan (a sign-in in the browser tab, a
decision, a grant) it simply stops, with nothing left that remembers the work
was half done. The 2026-11-16/17 "RSSC November YouTube Upload" took three chat
sessions over two days for exactly that reason.

An errand is the durable record of such a job. The chat tools
(`agent_mcp/errands.py`) create and answer it; the `errand` worker source
(`workers/sources/errand.py`) works it in ONE visible worker session that every
later run of the same errand continues, so the transcript and the TodoWrite list
survive a block, a resume and a timeout; and every transition reaches Alan
through `app.delivery.deliver`.

This module is the store's ONE writer. Every process that touches errands — the
aggregator (chat tools), the backend (routes, the worker pool) — goes through the
functions below, which take an exclusive `flock` on a sidecar lock file and
replace the JSON file atomically, so two processes can never interleave a
read-modify-write.

Status machine::

    queued ──claim──▶ running ──finish──▶ done | blocked | failed
      ▲                  │                        │
      │                  └─requeue (timeout, ─────┤
      │                     max_turns, engine)    │
      └──────────── resume (Alan's note) ◀────────┘
    any open state ──cancel──▶ cancelled

Bounds (config `workers.sources.errand`): at most `max_open` errands are open
(queued, running or blocked) at once; at most `max_attempts` runs happen without
new input from Alan before an errand fails (a resume resets the count); a
`blocked` errand reminds Alan once after `remind_after_seconds` and then waits.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

STATUSES = ("queued", "running", "blocked", "done", "failed", "cancelled")
OPEN_STATUSES = ("queued", "running", "blocked")
TERMINAL_STATUSES = ("done", "failed", "cancelled")
#: What a run may report. `running` and `cancelled` are the store's, not the model's.
VERDICTS = ("done", "blocked", "failed")
#: States a note from Alan may re-open.
RESUMABLE = ("blocked", "failed", "done")

DIR_ENV = "LLOYD_ERRANDS_DIR"
SOURCE = "errand"

DEFAULTS: dict[str, Any] = {
    "max_open": 5,
    "max_attempts": 3,
    "remind_after_seconds": 86400,
}

GOAL_MAX = 2000
CONTEXT_MAX = 8000
NOTE_MAX = 4000
TEXT_MAX = 2000
ARTIFACTS_MAX = 20
EVENTS_MAX = 100


class ErrandError(ValueError):
    """A request the store refuses (unknown id, wrong state, over a bound)."""


# ── where, and with which bounds ─────────────────────────────────────────

def store_dir() -> Path:
    override = os.environ.get(DIR_ENV, "").strip()
    if override:
        return Path(override)
    from app.paths import ERRANDS_DIR
    return ERRANDS_DIR


def store_path() -> Path:
    return store_dir() / "errands.json"


def settings() -> dict[str, Any]:
    """`workers.sources.errand` over `DEFAULTS`. Read per call (the Tools page mutates CONFIG)."""
    out = dict(DEFAULTS)
    try:
        from app.config import CONFIG
        block = ((CONFIG.get("workers") or {}).get("sources") or {}).get(SOURCE) or {}
        for key in DEFAULTS:
            if block.get(key) is not None:
                out[key] = int(block[key])
    except Exception:  # noqa: BLE001 — a bad config value keeps the default bound
        pass
    return out


def scope_for(errand_id: Any) -> str:
    """The authority scope this errand's runs borrow: a grant to it covers this errand only."""
    from app.harness.policy import grant_scope_for_source
    return grant_scope_for_source(SOURCE, {"errand_id": errand_id})


# ── time ─────────────────────────────────────────────────────────────────

def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


def _epoch(stamp: Any) -> float:
    if not stamp:
        return 0.0
    try:
        value = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if value.tzinfo is None:
        value = value.astimezone()  # a bare local time, as a person types it
    return value.timestamp()


def parse_not_before(value: Any, now: float | None = None) -> str:
    """An ISO-8601 instant, or `+<n>m|h|d` relative to now. '' when absent."""
    text = str(value or "").strip()
    if not text:
        return ""
    now = time.time() if now is None else now
    if text.startswith("+") and text[-1:].lower() in ("m", "h", "d") and text[1:-1].isdigit():
        mult = {"m": 60, "h": 3600, "d": 86400}[text[-1].lower()]
        return _iso(now + int(text[1:-1]) * mult)
    ts = _epoch(text)
    if not ts:
        raise ErrandError(f"not_before {text!r} is neither ISO-8601 nor +<n>m/h/d")
    return _iso(ts)


# ── the locked read-modify-write ─────────────────────────────────────────

def _empty() -> dict:
    return {"next_id": 1, "errands": {}}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except ValueError as exc:
        # An unreadable store is not an empty one: refusing keeps every open
        # errand recoverable from the file a human can still open.
        raise ErrandError(f"errand store {path} is unreadable: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("errands"), dict):
        raise ErrandError(f"errand store {path} has an unexpected shape")
    data.setdefault("next_id", 1)
    return data


@contextlib.contextmanager
def _locked(write: bool = True) -> Iterator[dict]:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / "errands.lock", "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        data = _read(path)
        yield data
        if write:
            tmp = path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)


def _event(e: dict, kind: str, text: str = "", now: float | None = None) -> None:
    now = time.time() if now is None else now
    e.setdefault("events", []).append(
        {"at": _iso(now), "kind": kind, "text": str(text or "")[:TEXT_MAX]})
    e["events"] = e["events"][-EVENTS_MAX:]
    e["updated_at"] = _iso(now)


def _get(data: dict, errand_id: Any) -> dict:
    e = data["errands"].get(str(_as_id(errand_id)))
    if e is None:
        raise ErrandError(f"no errand #{errand_id}")
    return e


def _as_id(errand_id: Any) -> int:
    try:
        return int(str(errand_id).lstrip("#"))
    except (TypeError, ValueError):
        raise ErrandError(f"errand id {errand_id!r} is not a number") from None


def _open_count(data: dict) -> int:
    return sum(1 for e in data["errands"].values() if e.get("status") in OPEN_STATUSES)


# ── create / read ────────────────────────────────────────────────────────

def create(goal: str, context: str = "", *, created_from: str = "",
           not_before: Any = None, now: float | None = None) -> dict:
    goal = " ".join(str(goal or "").split())
    if not goal:
        raise ErrandError("an errand needs a goal")
    now = time.time() if now is None else now
    nb = parse_not_before(not_before, now)
    limit = settings()["max_open"]
    with _locked() as data:
        if _open_count(data) >= limit:
            raise ErrandError(
                f"{limit} errands are already open (workers.sources.errand.max_open); "
                "finish, answer or cancel one first")
        eid = int(data["next_id"])
        data["next_id"] = eid + 1
        e = {
            "id": eid, "goal": goal[:GOAL_MAX],
            "context": str(context or "").strip()[:CONTEXT_MAX],
            "created_from": str(created_from or ""), "session_id": "",
            "status": "queued", "blocker": "", "result": "", "artifacts": [],
            "attempts": 0, "runs_since_input": 0, "not_before": nb, "briefed": False,
            "pending_note": "", "created_at": _iso(now), "updated_at": _iso(now),
            "blocked_at": "", "reminded_at": "", "finished_at": "", "events": [],
        }
        _event(e, "created", goal, now)
        data["errands"][str(eid)] = e
        return dict(e)


def get(errand_id: Any) -> dict | None:
    with _locked(write=False) as data:
        e = data["errands"].get(str(_as_id(errand_id)))
        return dict(e) if e else None


def list_errands(status: str | None = None, limit: int = 50) -> list[dict]:
    """Newest first. `status` is one status, or `open` for queued+running+blocked."""
    with _locked(write=False) as data:
        rows = list(data["errands"].values())
    if status == "open":
        rows = [e for e in rows if e.get("status") in OPEN_STATUSES]
    elif status:
        rows = [e for e in rows if e.get("status") == status]
    rows.sort(key=lambda e: int(e.get("id") or 0), reverse=True)
    return [dict(e) for e in rows[:max(1, int(limit))]]


def due(now: float | None = None) -> list[dict]:
    """Queued errands whose `not_before` has passed, oldest first."""
    now = time.time() if now is None else now
    with _locked(write=False) as data:
        rows = [dict(e) for e in data["errands"].values()
                if e.get("status") == "queued" and _epoch(e.get("not_before")) <= now]
    rows.sort(key=lambda e: int(e.get("id") or 0))
    return rows


# ── the worker's transitions ─────────────────────────────────────────────

def claim(errand_id: Any, now: float | None = None) -> dict | None:
    """queued → running, counting the run. Returns the errand WITH the note it
    must deliver (and clears it from the store), or None when it is not queued
    any more (cancelled, or another claim won)."""
    now = time.time() if now is None else now
    with _locked() as data:
        e = data["errands"].get(str(_as_id(errand_id)))
        if not e or e.get("status") != "queued":
            return None
        claimed = dict(e)
        e["status"] = "running"
        e["attempts"] = int(e.get("attempts") or 0) + 1
        e["runs_since_input"] = int(e.get("runs_since_input") or 0) + 1
        e["pending_note"] = ""
        _event(e, "run", f"run {e['attempts']}", now)
        claimed.update(status="running", attempts=e["attempts"],
                       runs_since_input=e["runs_since_input"])
        return claimed


def release(errand_id: Any, reason: str, *, note: str = "", now: float | None = None) -> None:
    """running → queued without spending a run (a landing drained the backend)."""
    with _locked() as data:
        e = _get(data, errand_id)
        if e.get("status") != "running":
            return
        e["status"] = "queued"
        e["attempts"] = max(0, int(e.get("attempts") or 0) - 1)
        e["runs_since_input"] = max(0, int(e.get("runs_since_input") or 0) - 1)
        if note and not e.get("pending_note"):
            e["pending_note"] = note
        _event(e, "released", reason, now)


def set_session(errand_id: Any, session_id: str) -> None:
    with _locked() as data:
        e = _get(data, errand_id)
        if not e.get("session_id"):
            e["session_id"] = str(session_id)
            _event(e, "session", str(session_id))


def mark_briefed(errand_id: Any) -> None:
    """The errand's session has been handed the goal: later runs continue it."""
    with _locked() as data:
        e = _get(data, errand_id)
        e["briefed"] = True


def finish(errand_id: Any, status: str, *, summary: str = "", blocker: str = "",
           artifacts: list[str] | None = None, now: float | None = None) -> dict | None:
    """running → done | blocked | failed. None when the errand is no longer
    running (Alan cancelled it mid-run: his decision stands over the run's)."""
    if status not in VERDICTS:
        raise ErrandError(f"verdict {status!r} is not one of {VERDICTS}")
    now = time.time() if now is None else now
    with _locked() as data:
        e = _get(data, errand_id)
        if e.get("status") != "running":
            return None
        e["status"] = status
        e["result"] = str(summary or "").strip()[:TEXT_MAX]
        e["blocker"] = str(blocker or "").strip()[:TEXT_MAX] if status == "blocked" else ""
        if artifacts:
            merged = list(e.get("artifacts") or [])
            for a in artifacts:
                a = str(a).strip()
                if a and a not in merged:
                    merged.append(a)
            e["artifacts"] = merged[-ARTIFACTS_MAX:]
        if status == "blocked":
            e["blocked_at"], e["reminded_at"] = _iso(now), ""
        else:
            e["finished_at"] = _iso(now)
        _event(e, status, e["blocker"] or e["result"], now)
        return dict(e)


def requeue(errand_id: Any, reason: str, *, delay_s: float = 0.0,
            now: float | None = None) -> dict | None:
    """running → queued for another run of the same session (the turn ran out of
    iterations or time, or the engine never answered) — or → failed once
    `max_attempts` runs have passed without Alan saying anything new.
    None when the errand is no longer running."""
    now = time.time() if now is None else now
    cap = settings()["max_attempts"]
    with _locked() as data:
        e = _get(data, errand_id)
        if e.get("status") != "running":
            return None
        if int(e.get("runs_since_input") or 0) >= cap:
            e["status"] = "failed"
            e["result"] = (f"stopped after {cap} runs without new input: {reason}")[:TEXT_MAX]
            e["finished_at"] = _iso(now)
            _event(e, "failed", e["result"], now)
        else:
            e["status"] = "queued"
            e["not_before"] = _iso(now + delay_s) if delay_s > 0 else ""
            _event(e, "requeued", reason, now)
        return dict(e)


def running() -> list[dict]:
    with _locked(write=False) as data:
        return [dict(e) for e in data["errands"].values() if e.get("status") == "running"]


def stale_blocked(now: float | None = None) -> list[dict]:
    """Blocked errands older than `remind_after_seconds` that have not been
    reminded about yet. Marks them reminded: one reminder, then they wait."""
    now = time.time() if now is None else now
    after = settings()["remind_after_seconds"]
    out = []
    with _locked() as data:
        for e in data["errands"].values():
            if (e.get("status") == "blocked" and not e.get("reminded_at")
                    and _epoch(e.get("blocked_at")) and now - _epoch(e["blocked_at"]) >= after):
                e["reminded_at"] = _iso(now)
                _event(e, "reminded", e.get("blocker", ""), now)
                out.append(dict(e))
    return out


# ── Alan's transitions ───────────────────────────────────────────────────

def resume(errand_id: Any, note: str, now: float | None = None) -> dict:
    """blocked | failed | done → queued, carrying Alan's note into the SAME session.

    A note on a queued errand is appended to the one already waiting. A running
    errand refuses: its run is mid-flight and will report; answer it then.
    """
    note = str(note or "").strip()[:NOTE_MAX]
    if not note:
        raise ErrandError("a resume needs a note: what Alan did, decided or added")
    now = time.time() if now is None else now
    with _locked() as data:
        e = _get(data, errand_id)
        status = e.get("status")
        if status == "running":
            raise ErrandError(f"errand #{e['id']} is running; wait for it to report, "
                              "or cancel it")
        if status == "cancelled":
            raise ErrandError(f"errand #{e['id']} was cancelled; start a new one")
        if status == "queued":
            e["pending_note"] = (e.get("pending_note", "") + "\n\n" + note).strip()[:NOTE_MAX]
            _event(e, "note", note, now)
            return dict(e)
        if status not in RESUMABLE:
            raise ErrandError(f"errand #{e['id']} is {status}")
        if status in TERMINAL_STATUSES and _open_count(data) >= settings()["max_open"]:
            raise ErrandError("too many errands are open to reopen this one; "
                              "cancel or finish one first")
        e.update(status="queued", pending_note=note, runs_since_input=0,
                 not_before="", reminded_at="")
        _event(e, "resumed", note, now)
        return dict(e)


def cancel(errand_id: Any, reason: str = "", now: float | None = None) -> tuple[dict, str]:
    """Any open state → cancelled. Returns (errand, the status it had)."""
    with _locked() as data:
        e = _get(data, errand_id)
        was = str(e.get("status"))
        if was not in OPEN_STATUSES:
            raise ErrandError(f"errand #{e['id']} is already {was}")
        e["status"] = "cancelled"
        e["finished_at"] = _iso(time.time() if now is None else now)
        _event(e, "cancelled", reason, now)
        return dict(e), was


# ── views ────────────────────────────────────────────────────────────────

def brief(e: dict) -> dict:
    """The row a list shows: no event log, no full context."""
    return {k: e.get(k) for k in ("id", "goal", "status", "blocker", "result", "attempts",
                                  "session_id", "not_before", "created_at", "updated_at")}


def describe(e: dict) -> dict:
    """The full record plus where to read the work and whose authority it borrows."""
    out = dict(e)
    out["scope"] = scope_for(e.get("id"))
    if e.get("session_id"):
        out["session_pointer"] = (f"session_read(session_id='{e['session_id']}') "
                                  "shows the errand's own transcript")
    return out
