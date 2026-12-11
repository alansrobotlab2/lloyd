"""Reaching Alan unprompted: one call, one policy, one journal.

Every producer that wants Alan to *know* something without him asking — a
reminder coming due, a calendar event about to start, a watch that found news,
an errand that finished or is blocked on him — calls `deliver()`. Nothing else
in `app/`, `workers/` or `agent_mcp/` should pick a channel itself, so "how does
Lloyd reach me" has one answer and one place to change it.

The channels already exist; this module only chooses among them:

* **desk** — the guardian's `Notifier.announce` (journal, desktop toast, the
  spoken line in Lloyd's voice). Speech keeps its own quiet hours and repeat
  window (`agent-services/guardian/speak.py`), so a 02:00 delivery is a toast,
  not a voice in the dark.
* **phone** — an ntfy publish through `agent-services/guardian/push.py`'s own
  config (`push.json`, projected from `guardian.push.ntfy` in config.yaml) and
  token (`LLOYD_NTFY_TOKEN`). Unconfigured ships empty, and then this channel
  is simply absent: nothing pretends a page went out.
* **note** — `app.next_session_notes`, so the next chat turn sees it. Always
  written for `normal` and `high`, whatever else fired: a toast nobody saw and a
  push to a phone in a drawer are both deliveries that can be missed, and the
  note is the copy that cannot. It carries no deadline of its own: the store's
  declared `NEXT_SESSION_NOTE_TTL_SECONDS` bounds it, and the store's #1149 date
  guard applies to it, because this writer reaches that store in-process and is
  therefore the store's problem, not the HTTP doors' (#5097).

Policy (`plan()`), read top to bottom:

1. `low` → note only. Digests and FYIs never make a sound.
2. Phone set up (Alan's iPhone/Watch app via APNs, else ntfy) → phone first,
   wherever he is; `high` also speaks at the desk unless he is `away`.
3. No phone, presence `away` (screen locked) → note only. Speaking to an empty
   room is not a delivery.
4. No phone, at the desk or unknown → desk channels.

Presence is deliberately coarse and cheap: `hyprlock` running means away; a
chat session written within `DESK_WINDOW_S` means at the desk; anything else is
`unknown`, treated like the desk because the toast and the note cost nothing
when nobody is there. No camera, no input sniffing.

Every decision appends one row to `$DATA_ROOT/delivery/deliveries.jsonl`
(`journal_path()`): what was asked, the presence read, which channels were
tried and which answered. That file is how "did Lloyd tell me?" gets answered
after the fact, and how the errand and watch scorecards count interruptions.

Repeat suppression: a `key` delivered within `repeat_s` is skipped and
journaled as `suppressed`, so a producer that fires on every tick cannot nag.

Tests: `LLOYD_DELIVERY=0` (set by `tests/conftest.py`) runs the policy and
writes the journal, and skips every planned channel except `note`: under the
mute the note is still sent and journaled. The exemption is deliberate — the
note is the copy that cannot be missed, and this is the one writer that reaches
the next-session store in-process, so a muted run still exercises it under that
store's cap and TTL. Removing the exemption is Alan's ruling, recorded in
`architecture/ambient-context-injection.md`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.paths import DATA_ROOT, SESSIONS_DIR

URGENCIES = ("low", "normal", "high")
DESK_WINDOW_S = 20 * 60
DEFAULT_REPEAT_S = 3600.0
MUTE_ENV = "LLOYD_DELIVERY"
JOURNAL_ENV = "LLOYD_DELIVERY_JOURNAL"
_CHAT_FILE_RE = re.compile(r"^\d{8}_\d{6}_iv[0-9a-f]+\.json$")
_TITLE_MAX = 120
_BODY_MAX = 1800


def journal_path() -> Path:
    override = os.environ.get(JOURNAL_ENV, "").strip()
    return Path(override) if override else DATA_ROOT / "delivery" / "deliveries.jsonl"


def _sent_path() -> Path:
    return journal_path().parent / "delivery-sent.json"


def _channels_on() -> bool:
    return str(os.environ.get(MUTE_ENV, "1")).strip().lower() not in ("0", "false", "no", "off", "")


# ── presence ────────────────────────────────────────────────────────────

def screen_locked() -> bool:
    try:
        r = subprocess.run(["pgrep", "-x", "hyprlock"], capture_output=True, timeout=2)
        return r.returncode == 0
    except Exception:
        return False


def last_chat_activity(sessions_dir: Path | None = None) -> float:
    """Newest mtime of a human chat session file (`<date>_<time>_iv<hex>.json`)."""
    root = Path(sessions_dir) if sessions_dir else SESSIONS_DIR
    newest = 0.0
    try:
        with os.scandir(root) as it:
            for e in it:
                if _CHAT_FILE_RE.match(e.name):
                    try:
                        newest = max(newest, e.stat().st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return newest


def presence(now: float | None = None, *, locked: bool | None = None,
             last_activity: float | None = None) -> str:
    """`away` | `desk` | `unknown`."""
    now = time.time() if now is None else now
    if (screen_locked() if locked is None else locked):
        return "away"
    last = last_chat_activity() if last_activity is None else last_activity
    if last and now - last <= DESK_WINDOW_S:
        return "desk"
    return "unknown"


# ── the guardian's channels, imported the way prefix_miss.py does ───────

def _guardian_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "agent-services" / "guardian"


def _import_guardian():
    gdir = _guardian_dir()
    if not (gdir / "notify.py").is_file():
        return None
    if str(gdir) not in sys.path:
        sys.path.insert(0, str(gdir))
    import gstate  # noqa: F401
    import notify as notify_mod
    import policy
    import push as push_mod
    return notify_mod, policy, push_mod, gstate


def phone_configured() -> bool:
    try:
        from app import phone_push
        if phone_push.ready():
            return True
    except Exception:
        pass
    try:
        g = _import_guardian()
        if not g:
            return False
        _, policy, push_mod, _ = g
        return push_mod.configured(push_mod.load_config(Path(policy.GUARDIAN_STATE)))
    except Exception:
        return False


def _send_desk(title: str, body: str, urgency: str, speak: bool) -> bool:
    g = _import_guardian()
    if not g:
        return False
    notify_mod, policy, _, gstate = g
    notifier = notify_mod.Notifier(
        ledger=gstate.AutomodState(Path(policy.AUTOMOD_STATE)).ledger,
        state_dir=Path(policy.GUARDIAN_STATE),
        vault_root=policy.VAULT_ROOT,
        voice=speak,
        voice_window=policy.VOICE_REPEAT_SECONDS,
    )
    level = "warning" if urgency == "high" else "info"
    res = notifier.announce(f"Lloyd: {title}", body, level=level)
    return any(bool(v) for v in res.values())


def _send_phone(title: str, body: str, urgency: str, source: str = "lloyd", key: str = "") -> bool:
    # Alan's own iPhone app first (APNs, `app/phone_push.py`); ntfy only as the fallback.
    try:
        from app import phone_push
        if phone_push.ready():
            return phone_push.send(title, body, urgency=urgency, source=source, key=key)
    except Exception:
        pass
    g = _import_guardian()
    if not g:
        return False
    _, policy, push_mod, _ = g
    if not push_mod.push_enabled():
        return False
    cfg = push_mod.load_config(Path(policy.GUARDIAN_STATE))
    if not push_mod.configured(cfg):
        return False
    # The guardian pages at ntfy 5 (breaks Do Not Disturb). A delivery is not an
    # incident: 4 for `high`, 3 (ntfy's default) otherwise.
    cfg = {**cfg, "priority": 4 if urgency == "high" else 3,
           "tags": ["speech_balloon", "lloyd"]}
    timeout = float(cfg.get("timeout") or 5.0)
    box: dict = {}

    def _run() -> None:
        box["r"] = push_mod.publish(cfg, title, body, os.environ.get(push_mod.TOKEN_ENV, ""))

    t = threading.Thread(target=_run, name="delivery-push", daemon=True)
    t.start()
    t.join(timeout + 1.0)
    ok, _detail = box.get("r", (False, "timeout"))
    return bool(ok)


def _send_note(source: str, title: str, body: str, key: str) -> dict:
    """Write the note channel and hand the store's own verdict back to `deliver`.

    No `ttl_seconds`: the store's declared `NEXT_SESSION_NOTE_TTL_SECONDS` is the
    channel's deadline and this producer used to override it with a private 72 h
    (#5097). That is not a longer reach, it is a longer reservation — five notes is
    the whole store, so a digest written at a quiet hour held one fifth of it for
    three days, and every note written behind it spent that time evicting the oldest
    unread note instead of the one whose day had come. If a reminder really has to
    survive a weekend the number to change is the declared one, where a reader of
    the store will find it.

    The return is `{queued, queue_depth, dropped, deduped, refused, path}` from
    `app.next_session_notes._insert`, not a bool. `dropped` names the source of
    every note this write evicted or superseded, and `queued` is 0 when this note
    was refused by the #1149 date guard the store now applies to every writer, or
    when the cap popped it inside the same write. A bare `True` here used to mean
    "the function returned", which is true of a delivery that stored nothing at all
    and of one that silently displaced tonight's brief.
    """
    from app.next_session_notes import write_next_session_note
    return write_next_session_note(source=f"delivery:{source}", summary=title,
                                   content=body, dedup_key=f"delivery:{key}")


# ── policy ──────────────────────────────────────────────────────────────

@dataclass
class Delivery:
    title: str
    body: str
    source: str
    urgency: str
    key: str
    presence: str
    planned: list[str] = field(default_factory=list)
    sent: dict[str, bool] = field(default_factory=dict)
    #: The note store's own verdict on this delivery's note write, journaled whole
    #: (`asdict`), because `sent["note"]` alone cannot say *how* a note failed:
    #: `dropped` names what this write evicted or superseded, `refused` holds the
    #: #1149 detail when the store would not hold the text, and `queued` is 0 when
    #: this note itself never survived the write (#5097). Empty for a delivery whose
    #: plan had no note, and for a test stub that returns a plain bool.
    note_result: dict[str, Any] = field(default_factory=dict)
    suppressed: bool = False
    muted: bool = False
    ts: float = 0.0

    @property
    def reached(self) -> bool:
        return any(self.sent.values())


def plan(urgency: str, where: str, phone: bool) -> list[str]:
    """Which channels to try, in order. Pure; pinned by tests."""
    if urgency == "low":
        return ["note"]
    if phone:
        # Alan's phone/watch is the primary channel when it is set up (2026-12-09:
        # "I always have my phone on me"; the watch is where a notification lands).
        # The room hears only `high`, and only when he may be in it.
        return ["phone"] + (["desk"] if urgency == "high" and where != "away" else []) + ["note"]
    if where == "away":
        return ["note"]
    return ["desk", "note"]


def _recently_sent(key: str, window: float, now: float) -> bool:
    """True if `key` went out inside `window`; records `now` otherwise. Locked."""
    path = _sent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            sent = json.loads(fh.read() or "{}")
        except ValueError:
            sent = {}
        last = float(sent.get(key) or 0)
        if last and now - last < window:
            return True
        sent = {k: v for k, v in sent.items() if now - float(v) < 7 * 86400}
        sent[key] = now
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(sent))
    return False


def _journal(d: Delivery) -> None:
    try:
        path = journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = asdict(d)
        row["ts_iso"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(d.ts))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:  # fail-open: a lost row never blocks a delivery
        print(f"delivery: journal write failed ({type(exc).__name__})", file=sys.stderr)


def deliver(title: str, body: str = "", *, source: str, urgency: str = "normal",
            key: str = "", repeat_s: float = DEFAULT_REPEAT_S,
            now: float | None = None, where: str | None = None) -> Delivery:
    """Tell Alan something. Blocking (subprocess + short HTTP): call off the event loop.

    Never raises. Returns the `Delivery` record that was journaled.
    """
    now = time.time() if now is None else now
    urgency = urgency if urgency in URGENCIES else "normal"
    title = " ".join(str(title).split())[:_TITLE_MAX] or "(untitled)"
    body = str(body or "").strip()[:_BODY_MAX]
    key = key or f"{source}:{title}"
    try:
        where = where or presence(now)
    except Exception:
        where = "unknown"
    d = Delivery(title=title, body=body, source=source, urgency=urgency, key=key,
                 presence=where, ts=now)
    try:
        if repeat_s > 0 and _recently_sent(key, repeat_s, now):
            d.suppressed = True
            _journal(d)
            return d
    except Exception:
        pass
    d.planned = plan(urgency, where, phone_configured())
    d.muted = not _channels_on()
    for ch in d.planned:
        if d.muted and ch != "note":
            d.sent[ch] = False
            continue
        try:
            if ch == "desk":
                d.sent[ch] = _send_desk(title, body, urgency, speak=urgency != "low")
            elif ch == "phone":
                d.sent[ch] = _send_phone(title, body, urgency, source, key)
            elif ch == "note":
                res = _send_note(source, title, body, key)
                # A stub (or a future producer) that answers a bare bool is taken
                # at its word; a store result is taken at the store's, and `queued`
                # is the only key that means "a turn can still read this".
                d.note_result = res if isinstance(res, dict) else {"queued": res}
                d.sent[ch] = bool(d.note_result.get("queued"))
        except Exception as exc:
            print(f"delivery: {ch} failed ({type(exc).__name__}: {exc})", file=sys.stderr)
            d.sent[ch] = False
    _journal(d)
    return d


async def deliver_async(title: str, body: str = "", **kw) -> Delivery:
    """`deliver` on a worker thread, for callers on the event loop."""
    import asyncio
    return await asyncio.to_thread(deliver, title, body, **kw)


def recent(limit: int = 50) -> list[dict]:
    """Newest-first rows from the journal (for Mission Control and the tools)."""
    path = journal_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out
