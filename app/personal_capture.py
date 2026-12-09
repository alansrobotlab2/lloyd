"""Commitments and people, captured at the chat boundary — grounded or not at all.

A pass beside post-chat fact extraction (`app.post_capture`), over the SAME
window that pass just read (messages `start..end` of one human session). It does
not touch the fact prompt: #5028 measured a "grounded" rewrite of that prompt
losing grounded facts in 14 of 53 windows, so this is a second, narrower question
with its own schema, not a change to the first.

The model is asked for a JSON object under a schema (guided decoding: vLLM's
`response_format.json_schema`, llama.cpp's top-level `json_schema`, the same two
spellings `app.harness.finalizer` sends). Its answer is a proposal. What is kept:

1. **Grounded.** Every item carries `evidence`, which must appear VERBATIM —
   modulo whitespace runs and curly quotes — inside the full text of one
   user or assistant message of the window that a human or Lloyd actually wrote
   (machine-injected user rows, #1647, are not evidence). An item whose quote is
   not found is dropped and counted. A person's name must also appear in the
   quote, and a birthday is kept only when the quote contains its day number.
2. **Dated by the message, not the model.** `due_text` (the phrase heard) is
   resolved by `app.personal_dates.resolve` against the timestamp of the message
   that holds the quote, read in Alan's zone. The model's own `due_date` is used
   only when the phrase does not parse, and only inside a sane window around
   that message (a day before to 400 days after).
3. **Deduped.** Against the open commitments in the store (content-word Jaccard,
   `personal_store.DEDUPE_JACCARD`, counterparties not disagreeing) and within
   the batch.

Every pass appends one row to `$DATA_ROOT/personal/capture.jsonl`: proposed,
kept, dropped as ungrounded, duplicates — the numbers that say whether the
grounding gate is too tight or too loose. Switch: `personal.capture.enabled`
(default true).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from app import personal_store as ps
from app.personal_dates import resolve as resolve_date

logger = logging.getLogger("lloyd-server")

#: Chars of one message the model is shown. Grounding is checked against the
#: whole message, so a quote from past the cut still grounds — the model just
#: cannot see it, which is the safe direction.
MESSAGE_CHAR_CAP = 600
TRANSCRIPT_BUDGET = 4000
MIN_EVIDENCE_CHARS = 8
MAX_ITEMS = 5

SCHEMA: dict = {
    "title": "personal_capture",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "commitments": {
            "type": "array", "maxItems": MAX_ITEMS,
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "text": {"type": "string", "maxLength": 200},
                    "owner": {"enum": ["alan", "lloyd", "other"]},
                    "counterparty": {"type": "string", "maxLength": 60},
                    "due_text": {"type": "string", "maxLength": 60},
                    "due_date": {"type": "string", "maxLength": 10},
                    "evidence": {"type": "string", "maxLength": 300},
                },
                "required": ["text", "owner", "counterparty", "due_text", "due_date", "evidence"],
            },
        },
        "people": {
            "type": "array", "maxItems": MAX_ITEMS,
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "maxLength": 60},
                    "relation": {"type": "string", "maxLength": 60},
                    "birthday": {"type": "string", "maxLength": 10},
                    "note": {"type": "string", "maxLength": 200},
                    "evidence": {"type": "string", "maxLength": 300},
                },
                "required": ["name", "relation", "birthday", "note", "evidence"],
            },
        },
    },
    "required": ["commitments", "people"],
}

SYSTEM = ("You read a conversation between Alan and his assistant Lloyd and list only "
          "explicit promises, deadlines, reminders and facts about people. You answer "
          "with one JSON object and nothing else.")

PROMPT = """\
Each line is one message: [message time, Alan's local time] SPEAKER: text.

List:
- commitments: something someone said they WILL do, or asked to be reminded of, or a \
deadline. owner = "alan" when Alan will do it or asked to be reminded ("I'll send Dani \
the file Friday", "remind me to renew the domain"); "lloyd" when Lloyd is asked to or \
promises to do it later ("Lloyd, follow up on the RMA next week"); "other" when someone \
else owes it. counterparty = the person it is for or with, or "". due_text = the time \
words exactly as said ("Friday", "next week", "by Dec 12"), or "". due_date = that day \
as YYYY-MM-DD counted from the message's own time, or "". Not commitments: things \
already done, the assistant's work inside this same conversation, hypotheticals, \
general wishes.
- people: a named person with a relation to Alan, a birthday, or something worth \
remembering about them. birthday = MM-DD or YYYY-MM-DD only if stated, else "".

evidence = a short quote copied EXACTLY, character for character, from ONE message \
above, that states the item. An item you cannot quote is not an item. When there is \
nothing, return {"commitments": [], "people": []}.

Conversation:
"""


# ── the window ──────────────────────────────────────────────────────────────

def _cfg() -> dict:
    return dict(ps._personal_cfg().get("capture") or {})


#: `0` mutes the model call (tests/conftest.py sets it): a pass with no injected
#: model then stops before reaching an engine.
MUTE_ENV = "LLOYD_PERSONAL_CAPTURE"


def enabled() -> bool:
    val = _cfg().get("enabled", True)
    return val is not False and str(val).lower() not in ("false", "0", "off", "no")


def _msg_instant(msg: dict, fallback: datetime) -> datetime:
    ts = msg.get("timestamp")
    dt = ps.parse_instant(ts) if ts else None
    if dt is None or (isinstance(ts, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ts.strip())):
        return fallback
    return dt


def window_messages(messages: list, start: int, end: int,
                    fallback: datetime | None = None) -> list[dict]:
    """The window's quotable rows: `{idx, role, text, at}` for every user or
    assistant row with text that is not a control/envelope row and not a
    machine-injected user row. `at` is aware; a row with no timestamp inherits
    the previous row's (or `fallback`)."""
    from app.post_capture import _machine_user_row, _rendered_text, _transcript_line

    out: list[dict] = []
    last = fallback or ps.utcnow()
    for idx in range(max(0, start), min(len(messages), end)):
        msg = messages[idx]
        if not isinstance(msg, dict):
            continue
        last = _msg_instant(msg, last)
        if _transcript_line(msg) is None or _machine_user_row(msg):
            continue
        text = _rendered_text(msg)
        if not text:
            continue
        out.append({"idx": idx, "role": msg.get("role"), "text": text, "at": last})
    return out


def render_transcript(rows: list[dict], tz=None, budget: int = TRANSCRIPT_BUDGET) -> str:
    tz = tz or ps.zone()
    lines, used = [], 0
    for r in rows:
        stamp = r["at"].astimezone(tz).strftime("%a %Y-%m-%d %H:%M")
        label = "ALAN" if r["role"] == "user" else "LLOYD"
        text = " ".join(r["text"].split())
        if len(text) > MESSAGE_CHAR_CAP:
            text = text[:MESSAGE_CHAR_CAP] + " [...cut]"
        line = f"[{stamp}] {label}: {text}"
        if used + len(line) + 1 > budget and lines:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


# ── grounding ───────────────────────────────────────────────────────────────

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", " ": " "})


def _norm(text: str) -> str:
    return " ".join(str(text or "").translate(_QUOTES).split())


def ground(evidence: str, rows: list[dict]) -> Optional[dict]:
    """The window row whose full text holds `evidence` verbatim, or None."""
    ev = _norm(evidence).strip(" .\"'")
    if len(ev) < MIN_EVIDENCE_CHARS or len(ev.split()) < 2:
        return None
    for r in rows:
        if ev in _norm(r["text"]):
            return r
    return None


def _due_from(item: dict, row: dict, tz) -> tuple[Optional[str], str]:
    """`(YYYY-MM-DD or None, how)`: the phrase resolved against the message's own
    local date first, the model's date second (bounded), else undated."""
    said_on = row["at"].astimezone(tz).date()
    phrase = (item.get("due_text") or "").strip()
    if phrase:
        d = resolve_date(phrase, said_on)
        if d is not None:
            return d.isoformat(), "phrase"
    raw = (item.get("due_date") or "").strip()
    if raw:
        try:
            d = date.fromisoformat(raw)
        except ValueError:
            return None, "unreadable"
        if said_on - timedelta(days=1) <= d <= said_on + timedelta(days=400):
            return d.isoformat(), "model"
        return None, "implausible"
    return None, "none"


def _birthday_grounded(bday: str, evidence: str) -> bool:
    day = str(int(bday.split("-")[-1]))
    return re.search(rf"(?<!\d)0?{day}(?!\d)", evidence) is not None


def select(proposal: dict, rows: list[dict], *, tz=None) -> dict:
    """Split a model proposal into kept commitments/people and drop reasons.

    Pure (no store, no model): the whole grounding rule in one place, so a test
    can pin it on a hand-written proposal.
    """
    tz = tz or ps.zone()
    kept_c, kept_p, dropped = [], [], []
    seen: list[str] = []
    for it in (proposal.get("commitments") or [])[:MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        text = " ".join(str(it.get("text") or "").split())
        row = ground(it.get("evidence") or "", rows)
        if not text or row is None:
            dropped.append({"kind": "commitment", "why": "ungrounded", "text": text[:120]})
            continue
        owner = str(it.get("owner") or "alan").lower()
        owner = owner if owner in ps.OWNERS else "alan"
        if any(ps.similarity(text, s) >= ps.DEDUPE_JACCARD for s in seen):
            dropped.append({"kind": "commitment", "why": "batch-duplicate", "text": text[:120]})
            continue
        seen.append(text)
        due, how = _due_from(it, row, tz)
        kept_c.append({"text": text, "owner": owner,
                       "counterparty": " ".join(str(it.get("counterparty") or "").split()),
                       "due": due, "due_how": how, "evidence": _norm(it["evidence"]),
                       "message_idx": row["idx"]})
    for it in (proposal.get("people") or [])[:MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        name = " ".join(str(it.get("name") or "").split())
        ev = it.get("evidence") or ""
        row = ground(ev, rows)
        if not name or row is None or name.split()[0].lower() not in _norm(ev).lower():
            dropped.append({"kind": "person", "why": "ungrounded", "text": name[:60]})
            continue
        bday = None
        raw_b = (it.get("birthday") or "").strip()
        if raw_b:
            try:
                bday = ps.normalize_birthday(raw_b)
            except ValueError:
                bday = None
            if bday and not _birthday_grounded(bday, _norm(ev)):
                dropped.append({"kind": "birthday", "why": "ungrounded", "text": name[:60]})
                bday = None
        kept_p.append({"name": name, "relation": " ".join(str(it.get("relation") or "").split()),
                       "birthday": bday, "note": " ".join(str(it.get("note") or "").split()),
                       "evidence": _norm(ev), "message_idx": row["idx"]})
    return {"commitments": kept_c, "people": kept_p, "dropped": dropped}


# ── the model call ──────────────────────────────────────────────────────────

def _post(url: str, payload: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_model(transcript: str, *, timeout: float = 60.0,
               post: Callable[[str, dict, float], dict] | None = None) -> Optional[dict]:
    """One schema-bound completion; the parsed object, or None on any failure.

    Routed as job `personal` through `secondary_models._endpoint` (so it lands on
    the primary while the secondary is off, like every routed job). The vLLM
    spelling goes first; a 400 retries once with llama.cpp's.
    """
    from app.secondary_models import _endpoint, _record_manifest

    post = post or _post
    url, model = _endpoint("personal")
    base = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": PROMPT + transcript}],
        "temperature": 0.0,
        "max_tokens": 900,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    spellings = (
        {"response_format": {"type": "json_schema", "json_schema": {
            "name": SCHEMA["title"], "schema": SCHEMA, "strict": True}}},
        {"json_schema": SCHEMA},
    )
    for extra in spellings:
        payload = dict(base, **extra)
        try:
            _record_manifest(url, payload)
            body = post(url, payload, timeout)
        except urllib.error.HTTPError as e:
            if e.code == 400:
                continue
            logger.warning("personal capture: model call failed: HTTP %s", e.code)
            return None
        except Exception as e:  # noqa: BLE001
            logger.warning("personal capture: model call failed: %s", e)
            return None
        try:
            content = body["choices"][0]["message"].get("content") or ""
            obj = json.loads(content)
        except Exception:  # noqa: BLE001
            m = re.search(r"\{.*\}", content if isinstance(content, str) else "", re.S)
            try:
                obj = json.loads(m.group(0)) if m else None
            except ValueError:
                obj = None
        return obj if isinstance(obj, dict) else None
    return None


# ── the pass ────────────────────────────────────────────────────────────────

_in_flight: set[tuple] = set()
_done: dict[tuple, float] = {}
_lock = threading.Lock()
_DONE_MAX = 500


def journal_path() -> Path:
    return ps.db_path().parent / "capture.jsonl"


def _journal(row: dict) -> None:
    try:
        p = journal_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("personal capture: journal write failed", exc_info=True)


def capture_window(session_id: str, messages: list, start: int, end: int, *,
                   created_at: str | None = None,
                   call: Callable[[str], Optional[dict]] | None = None) -> dict:
    """Run the pass over `messages[start:end]` and write what survives. Blocking:
    callers on the event loop run it in an executor. Never raises."""
    report = {"session": session_id, "window": [start, end], "proposed_c": 0, "proposed_p": 0,
              "written_c": 0, "duplicates": 0, "people": 0, "dropped": [], "status": "ok"}
    if not enabled():
        report["status"] = "disabled"
        return report
    key = (session_id, start, end)
    with _lock:
        if key in _in_flight or key in _done:
            report["status"] = "already-run"
            return report
        _in_flight.add(key)
    try:
        fallback = ps.parse_instant(created_at) if created_at else None
        rows = window_messages(messages, start, end, fallback=fallback)
        if not any(r["role"] == "user" for r in rows):
            report["status"] = "no-human-rows"
            return report
        transcript = render_transcript(rows)
        if call is None and os.environ.get(MUTE_ENV, "1").strip().lower() in ("0", "false", "off"):
            report["status"] = "muted"
            return report
        proposal = (call or call_model)(transcript)
        if proposal is None:
            report["status"] = "no-answer"
            return report
        report["proposed_c"] = len(proposal.get("commitments") or [])
        report["proposed_p"] = len(proposal.get("people") or [])
        picked = select(proposal, rows)
        report["dropped"] = picked["dropped"]
        for c in picked["commitments"]:
            try:
                rec = ps.add_commitment(c["text"], owner=c["owner"], counterparty=c["counterparty"],
                                        due=c["due"], source="capture", source_session=session_id,
                                        evidence=c["evidence"])
            except Exception as e:  # noqa: BLE001
                report["dropped"].append({"kind": "commitment", "why": f"store: {e}",
                                          "text": c["text"][:120]})
                continue
            if rec.get("duplicate_of"):
                report["duplicates"] += 1
            else:
                report["written_c"] += 1
        for p in picked["people"]:
            try:
                ps.upsert_person(p["name"], relation=p["relation"] or None, birthday=p["birthday"],
                                 append_note=p["note"] or None, source="capture", overwrite=False)
                report["people"] += 1
            except Exception as e:  # noqa: BLE001
                report["dropped"].append({"kind": "person", "why": f"store: {e}",
                                          "text": p["name"][:60]})
        return report
    except Exception as e:  # noqa: BLE001
        logger.warning("personal capture failed for %s: %s", session_id, e)
        report["status"] = f"error: {type(e).__name__}"
        return report
    finally:
        with _lock:
            _in_flight.discard(key)
            if report["status"] in ("ok", "no-human-rows"):
                if len(_done) >= _DONE_MAX:
                    _done.clear()
                _done[key] = time.time()
        if report["status"] != "disabled":
            report["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _journal(report)
            if report["written_c"] or report["people"] or report["dropped"]:
                logger.info("personal capture %s [%d..%d]: %d commitment(s) written, %d dup, "
                            "%d people, %d dropped", session_id, start, end, report["written_c"],
                            report["duplicates"], report["people"], len(report["dropped"]))
