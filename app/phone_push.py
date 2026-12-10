"""Phone delivery through Alan's own iPhone app: device registry + APNs sender.

iOS wakes an app only through Apple Push (APNs); a self-hosted server cannot
hold a socket open to a phone in a pocket (`architecture/infrastructure.md`,
"The phone"). So the app registers its APNs device token with the backend
(`POST /api/devices/register`), and `app.delivery`'s phone channel calls
`send()` here, which signs a provider JWT with Alan's APNs key and POSTs one
notification per registered device. ntfy stays as the fallback channel when
no app device is registered or APNs is not configured.

Configuration, `assistant.phone.apns` in config.yaml (all four needed):

* `team_id`, `key_id` — from the Apple developer account's APNs key;
* `bundle_id` — the app's bundle id (the `apns-topic`);
* `key_path` — the `AuthKey_<key_id>.p8` file. It is a secret: keep it outside
  the tree (e.g. `~/.config/lloyd/apns/`), mode 0600; config may point at it
  through a `${VAR}` placeholder from `.env`.

A device carries its own `env` (`sandbox` for an Xcode/dev build, `production`
for TestFlight/App Store), because the two APNs hosts do not share tokens.

HTTP/2 is mandatory for APNs and the venv has no `h2`, so the POST goes through
the system `curl --http2` (nghttp2) rather than adding a dependency. A 410 or a
`BadDeviceToken`/`Unregistered` reason drops that device from the registry.

The registry (`devices.json` beside the delivery journal) has one writer: this
module, under a file lock.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

HOSTS = {"production": "https://api.push.apple.com",
         "sandbox": "https://api.sandbox.push.apple.com"}
_TOKEN_TTL_S = 50 * 60          # Apple: refresh no more than every 20 min, no less than every 60
_jwt_cache: dict[str, Any] = {}
MAX_DEVICES = 8


def registry_path() -> Path:
    from app.delivery import journal_path
    return journal_path().parent / "devices.json"


def _cfg() -> dict:
    from app.config import CONFIG
    return dict((((CONFIG.get("assistant") or {}).get("phone") or {}).get("apns")) or {})


def configured(cfg: dict | None = None) -> bool:
    cfg = _cfg() if cfg is None else cfg
    key = str(cfg.get("key_path") or "").strip()
    return all(str(cfg.get(k) or "").strip() for k in ("team_id", "key_id", "bundle_id")) \
        and bool(key) and Path(os.path.expanduser(key)).is_file()


# ── registry ────────────────────────────────────────────────────────────

def _locked_rw(mutate):
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            data = json.loads(fh.read() or "{}")
        except ValueError:
            data = {}
        devices = data.get("devices") if isinstance(data.get("devices"), list) else []
        out = mutate(devices)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"devices": devices}, indent=1))
        return out


def devices() -> list[dict]:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
        return [d for d in data.get("devices", []) if isinstance(d, dict)]
    except (OSError, ValueError):
        return []


def register(token: str, *, name: str = "", env: str = "production",
             bundle_id: str = "", now: float | None = None) -> dict:
    token = "".join(str(token or "").split()).lower()
    if not token or not all(c in "0123456789abcdef" for c in token) or len(token) < 32:
        raise ValueError("token must be the APNs device token as hex")
    env = env if env in HOSTS else "production"
    now = time.time() if now is None else now
    row = {"token": token, "name": str(name or "")[:80], "env": env,
           "bundle_id": str(bundle_id or "")[:200], "registered_at": now,
           "last_ok_at": 0.0, "last_error": ""}

    def mutate(devs: list) -> dict:
        devs[:] = [d for d in devs if d.get("token") != token]
        devs.insert(0, row)
        del devs[MAX_DEVICES:]
        return row
    return _locked_rw(mutate)


def unregister(token: str) -> bool:
    token = "".join(str(token or "").split()).lower()

    def mutate(devs: list) -> bool:
        before = len(devs)
        devs[:] = [d for d in devs if d.get("token") != token]
        return len(devs) != before
    return _locked_rw(mutate)


def _note_result(token: str, ok: bool, err: str, now: float) -> None:
    def mutate(devs: list) -> None:
        for d in devs:
            if d.get("token") == token:
                if ok:
                    d["last_ok_at"], d["last_error"] = now, ""
                else:
                    d["last_error"] = err[:200]
    _locked_rw(mutate)


# ── APNs ────────────────────────────────────────────────────────────────

def provider_token(cfg: dict, now: float | None = None) -> str:
    """ES256 JWT for APNs, cached ~50 min."""
    import jwt
    now = time.time() if now is None else now
    key = (cfg["team_id"], cfg["key_id"])
    hit = _jwt_cache.get("tok")
    if hit and hit[0] == key and now - hit[1] < _TOKEN_TTL_S:
        return hit[2]
    pem = Path(os.path.expanduser(str(cfg["key_path"]))).read_text(encoding="utf-8")
    tok = jwt.encode({"iss": cfg["team_id"], "iat": int(now)}, pem, algorithm="ES256",
                     headers={"kid": cfg["key_id"]})
    _jwt_cache["tok"] = (key, now, tok)
    return tok


#: Notification categories the app registers (UNNotificationCategory), so a
#: notification can be answered from the lock screen or the Watch. The action
#: identifiers are what `POST /api/devices/action` accepts (`handle_action`).
CATEGORIES = {
    "reminder": ("LLOYD_REMINDER", ["snooze_10m", "snooze_1h", "ack"]),
    "errand": ("LLOYD_ERRAND", ["open", "ack"]),
    "watch": ("LLOYD_TOPIC_WATCH", ["open", "ack"]),   # topic watches, not the Apple Watch
}
DEFAULT_CATEGORY = ("LLOYD_GENERIC", ["ack"])


def payload(title: str, body: str, urgency: str, source: str, key: str = "") -> dict:
    category, actions = CATEGORIES.get(source, DEFAULT_CATEGORY)
    return {"aps": {"alert": {"title": title[:120], "body": (body or title)[:1500]},
                    "sound": "default",
                    "interruption-level": "time-sensitive" if urgency == "high" else "active",
                    "thread-id": f"lloyd-{source}",
                    "category": category},
            "lloyd": {"source": source, "urgency": urgency, "key": key, "actions": actions}}


def _curl(url: str, headers: dict, body: dict, timeout: float) -> tuple[int, str]:
    cmd = ["curl", "--http2", "-sS", "-o", "-", "-w", "\n%{http_code}",
           "--max-time", str(int(timeout)), "-X", "POST", url, "--data-binary", "@-"]
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    r = subprocess.run(cmd, input=json.dumps(body).encode(), capture_output=True,
                       timeout=timeout + 2)
    out = r.stdout.decode("utf-8", "replace").rsplit("\n", 1)
    code = int(out[-1]) if out and out[-1].strip().isdigit() else 0
    return code, (out[0] if len(out) > 1 else r.stderr.decode("utf-8", "replace"))[:300]


def send(title: str, body: str, *, urgency: str = "normal", source: str = "lloyd",
         key: str = "", post=None, cfg: dict | None = None, now: float | None = None,
         timeout: float = 8.0) -> bool:
    """Push to every registered device. True if at least one accepted it. Never raises."""
    try:
        cfg = _cfg() if cfg is None else cfg
        devs = devices()
        if not devs or not configured(cfg):
            return False
        now = time.time() if now is None else now
        jwt_tok = provider_token(cfg, now)
        msg = payload(title, body, urgency, source, key)
        any_ok = False
        for d in devs:
            url = f"{HOSTS[d.get('env', 'production')]}/3/device/{d['token']}"
            headers = {"authorization": f"bearer {jwt_tok}",
                       "apns-topic": d.get("bundle_id") or cfg["bundle_id"],
                       "apns-push-type": "alert",
                       "apns-priority": "10" if urgency != "low" else "5",
                       "content-type": "application/json"}
            try:
                code, text = (post or _curl)(url, headers, msg, timeout)
            except Exception as exc:  # noqa: BLE001
                code, text = 0, f"{type(exc).__name__}: {exc}"
            if code == 200:
                any_ok = True
                _note_result(d["token"], True, "", now)
            elif code == 410 or "BadDeviceToken" in text or "Unregistered" in text:
                unregister(d["token"])
            else:
                _note_result(d["token"], False, f"{code} {text}", now)
        return any_ok
    except Exception:  # noqa: BLE001 — a failed page must never break a delivery
        return False


def ready() -> bool:
    """APNs configured AND at least one device registered."""
    try:
        return configured() and bool(devices())
    except Exception:
        return False


# ── answers from the phone or the Watch ─────────────────────────────────

def actions_path() -> Path:
    return registry_path().parent / "phone-actions.jsonl"


def handle_action(action: str, key: str, *, now: float | None = None) -> dict:
    """Apply a notification action Alan tapped. Journaled; never raises.

    `snooze_10m` / `snooze_1h` on a `reminder:<id>:<due>` key move that reminder;
    `ack` and `open` are recorded (the app opens Mission Control itself)."""
    now = time.time() if now is None else now
    out: dict[str, Any] = {"action": action, "key": key, "ok": False}
    try:
        if action in ("snooze_10m", "snooze_1h") and key.startswith("reminder:"):
            from datetime import datetime, timedelta, timezone
            from app import reminders
            rid = int(key.split(":")[1])
            until = datetime.fromtimestamp(now, timezone.utc) + timedelta(
                minutes=10 if action == "snooze_10m" else 60)
            row = reminders.snooze(rid, until.isoformat())
            out.update(ok=True, reminder=rid, due_at=row.get("due_at"))
        elif action in ("ack", "open"):
            out["ok"] = True
        else:
            out["error"] = "unknown action for this notification"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    try:
        p = actions_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now, **out}) + "\n")
    except OSError:
        pass
    return out
