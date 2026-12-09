"""Phone push for critical guardian incidents, through an ntfy server (#5038).

Every other channel in `notify.py` needs someone at the machine: the toast and the
spoken line need a person in the room, the journal, ALERT.md and the ledger need a
person at a terminal, and the daily note and the backlog task need a person who
looks tomorrow. A rollback that escalates to BROKEN at 02:00 while Alan is away
from the desk reached nobody until he came back. ntfy is a plain HTTP publish —
one POST, no SDK — so it fits the guardian's stdlib-only rule.

The idea and the auth-header rule (`user:pass` → Basic, anything else → Bearer)
are adapted from hermes-agent `plugins/platforms/ntfy/adapter.py` (MIT). Hermes
runs ntfy as a two-way chat platform; this is one-way and fire-and-forget.

Contract, each half pinned by `tests/test_guardian_push.py`:

* **Critical `alert()` only.** `notify.Notifier.alert` calls `dispatch` for
  `level == "critical"`; `announce()` never does, because the nag re-announces an
  incident that `alert` already pushed, every 15 minutes, for as long as it lasts.
* **Off until configured.** `push.json` in the guardian state dir is written at
  stage time by `agent-services/bin/sync-voice-config.py` from config.yaml
  `guardian.push.ntfy`. No file, an empty `server` or an empty `topic` → nothing
  is sent and `dispatch` answers False. Production ships with both empty.
* **The token comes from the environment, never from a file this module reads.**
  `LLOYD_NTFY_TOKEN` on the guardian unit (its optional `EnvironmentFile=`);
  config.yaml is tracked and `push.json` is a projection of it.
* **Fail-open with a short timeout.** Every failure — no route, DNS, refused,
  HTTP error, a bad config — returns False and is logged to `push.log`; nothing
  raises. The POST runs on a daemon thread joined for `timeout + 1` s, so even a
  name lookup that ignores the socket timeout cannot hold the tick (the unit
  watchdogs the loop at 90 s).
* **Repeat-suppressed on disk**, one push per title per `repeat_seconds`
  (default 3600), because the guardian's own 900 s dedupe is in memory and a
  guardian restart would re-page the phone for the same incident.
* **`LLOYD_PUSH_ALERTS=0`** mutes it at dispatch time, like the journal and the
  toast; `tests/conftest.py` sets it for every test.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

CONFIG_NAME = "push.json"
SENT_NAME = "push_sent.json"
LOG_NAME = "push.log"
_LOG_CAP = 128 * 1024
TOKEN_ENV = "LLOYD_NTFY_TOKEN"
MUTE_ENV = "LLOYD_PUSH_ALERTS"
#: ntfy's own message-body limit (hermes adapter `MAX_MESSAGE_LENGTH`).
MAX_MESSAGE_CHARS = 4096

DEFAULTS: dict = {
    "server": "",            # e.g. http://lloyd-box.tailnet.ts.net:2586 or https://ntfy.sh
    "topic": "",
    "priority": 5,           # ntfy 1..5; 5 = "max/urgent", breaks through Do Not Disturb on Android
    "tags": ["rotating_light", "lloyd-guardian"],
    "timeout": 5.0,
    "repeat_seconds": 3600.0,
    "click": "",             # optional URL the notification opens (Mission Control)
}


def push_enabled() -> bool:
    return str(os.environ.get(MUTE_ENV, "1")).strip().lower() not in (
        "0", "false", "no", "off", "")


def load_config(state_dir: Path) -> dict:
    """DEFAULTS overlaid with push.json, which never has to exist."""
    cfg = dict(DEFAULTS)
    try:
        loaded = json.loads((Path(state_dir) / CONFIG_NAME).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if v is not None and k != "token":      # a token in the file is ignored
                    cfg[k] = v
    except Exception:
        pass
    return cfg


def configured(cfg: dict) -> bool:
    return bool(str(cfg.get("server") or "").strip()) and bool(str(cfg.get("topic") or "").strip())


def auth_header(token: str) -> dict:
    """`Authorization` from an ntfy token; `{}` when unset. Stripped, because a
    pasted token often carries a newline that would malform the header."""
    token = (token or "").strip()
    if not token:
        return {}
    if ":" in token:
        return {"Authorization": "Basic " + base64.b64encode(token.encode()).decode()}
    return {"Authorization": f"Bearer {token}"}


def _log(state_dir: Path, message: str) -> None:
    try:
        path = Path(state_dir) / LOG_NAME
        if path.exists() and path.stat().st_size > _LOG_CAP:
            path.write_text("", encoding="utf-8")
        stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {message}\n")
    except Exception:
        pass


def should_push(key: str, state_dir: Path, window: float, now: float | None = None) -> bool:
    """True at most once per `window` for `key`, across processes and restarts."""
    now = time.time() if now is None else now
    try:
        d = Path(state_dir)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / SENT_NAME, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            fh.seek(0)
            try:
                seen = json.loads(fh.read() or "{}")
                if not isinstance(seen, dict):
                    seen = {}
            except Exception:
                seen = {}
            last = seen.get(key)
            if isinstance(last, (int, float)) and now - last < window:
                return False
            seen = {k: v for k, v in seen.items()
                    if isinstance(v, (int, float)) and now - v < window}
            seen[key] = now
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(seen))
        return True
    except Exception:
        return True          # a broken record must not cost the page


def forget(key: str, state_dir: Path) -> None:
    try:
        with open(Path(state_dir) / SENT_NAME, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            fh.seek(0)
            seen = json.loads(fh.read() or "{}")
            if isinstance(seen, dict) and seen.pop(key, None) is not None:
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps(seen))
    except Exception:
        pass


def build_request(cfg: dict, title: str, body: str, token: str = "") -> urllib.request.Request:
    """One JSON publish to the server root. JSON rather than `Title:` headers because
    http.client refuses a non-latin-1 header value, and an alert title can hold one."""
    payload = {
        "topic": str(cfg["topic"]).strip(),
        "title": f"Lloyd: {title}"[:250],
        "message": (body or title)[:MAX_MESSAGE_CHARS],
        "priority": int(cfg.get("priority") or 5),
        "tags": list(cfg.get("tags") or []),
    }
    if cfg.get("click"):
        payload["click"] = str(cfg["click"])
    headers = {"Content-Type": "application/json", **auth_header(token)}
    return urllib.request.Request(
        str(cfg["server"]).strip().rstrip("/") + "/",
        data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")


def publish(cfg: dict, title: str, body: str, token: str = "") -> tuple[bool, str]:
    """POST once. Never raises; returns (ok, detail)."""
    try:
        req = build_request(cfg, title, body, token)
        with urllib.request.urlopen(req, timeout=float(cfg.get("timeout") or 5.0)) as resp:
            status = resp.status
        return (200 <= status < 300), f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def dispatch(level: str, title: str, body: str, state_dir: Path) -> bool:
    """The channel `notify.Notifier.alert` calls. True only on a 2xx from the server."""
    try:
        if level != "critical" or not push_enabled():
            return False
        cfg = load_config(state_dir)
        if not configured(cfg):
            return False
        if not should_push(f"push:{title}", state_dir, float(cfg.get("repeat_seconds") or 0)):
            _log(state_dir, f"suppressed repeat: {title}")
            return False
        timeout = float(cfg.get("timeout") or 5.0)
        box: dict = {}

        def _run() -> None:
            box["r"] = publish(cfg, title, body, os.environ.get(TOKEN_ENV, ""))

        t = threading.Thread(target=_run, name="guardian-push", daemon=True)
        t.start()
        t.join(timeout + 1.0)
        ok, detail = box.get("r", (False, f"no answer within {timeout + 1.0:.0f} s"))
        _log(state_dir, f"{'sent' if ok else 'FAILED'} ({detail}): {title}")
        if not ok:
            # A page that never arrived must not spend the hour: the next firing of
            # the same incident retries (the lesson of speak.py's #2256).
            forget(f"push:{title}", state_dir)
        return ok
    except Exception as exc:
        _log(state_dir, f"FAILED ({type(exc).__name__}): {title}")
        return False
