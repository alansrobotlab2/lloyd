"""`app.phone_push`: Alan's iPhone app as the phone channel (APNs)."""

from __future__ import annotations

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import delivery, phone_push as P

TOKEN = "ab" * 32


@pytest.fixture()
def apns(tmp_path, monkeypatch):
    monkeypatch.setenv(delivery.JOURNAL_ENV, str(tmp_path / "d" / "deliveries.jsonl"))
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    kp = tmp_path / "AuthKey_K1.p8"
    kp.write_bytes(pem)
    cfg = {"team_id": "TEAM1", "key_id": "K1", "bundle_id": "com.alan.lloyd", "key_path": str(kp)}
    monkeypatch.setattr(P, "_cfg", lambda: cfg)
    P._jwt_cache.clear()
    return cfg, key


def test_register_validates_and_dedupes(apns):
    with pytest.raises(ValueError):
        P.register("not-hex")
    P.register(TOKEN, name="iPhone", env="sandbox")
    P.register(TOKEN.upper(), name="iPhone 2")
    devs = P.devices()
    assert len(devs) == 1 and devs[0]["name"] == "iPhone 2" and devs[0]["env"] == "production"
    assert P.unregister(TOKEN) and P.devices() == []


def test_provider_token_is_es256_with_kid_and_cached(apns):
    cfg, key = apns
    t1 = P.provider_token(cfg, now=1000.0)
    assert jwt.get_unverified_header(t1)["kid"] == "K1"
    claims = jwt.decode(t1, key.public_key(), algorithms=["ES256"])
    assert claims == {"iss": "TEAM1", "iat": 1000}
    assert P.provider_token(cfg, now=1000.0 + 60) == t1


def test_send_hits_the_right_host_and_headers(apns):
    P.register(TOKEN, env="sandbox")
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(url=url, headers=headers, body=body)
        return 200, ""
    assert P.send("Dentist", "at 3", urgency="high", source="reminder", post=post)
    assert seen["url"] == f"https://api.sandbox.push.apple.com/3/device/{TOKEN}"
    assert seen["headers"]["apns-topic"] == "com.alan.lloyd"
    assert seen["headers"]["apns-push-type"] == "alert"
    assert seen["body"]["aps"]["interruption-level"] == "time-sensitive"
    assert P.devices()[0]["last_ok_at"] > 0


def test_a_dead_token_is_dropped(apns):
    P.register(TOKEN)
    assert not P.send("x", "y", post=lambda *a: (410, '{"reason":"Unregistered"}'))
    assert P.devices() == []


def test_other_errors_are_recorded_not_dropped(apns):
    P.register(TOKEN)
    assert not P.send("x", "y", post=lambda *a: (403, '{"reason":"InvalidProviderToken"}'))
    assert "InvalidProviderToken" in P.devices()[0]["last_error"]


def test_unconfigured_sends_nothing(apns, monkeypatch):
    P.register(TOKEN)
    monkeypatch.setattr(P, "_cfg", lambda: {"team_id": "", "key_id": "", "bundle_id": "",
                                             "key_path": ""})
    assert not P.ready()
    assert not P.send("x", "y", post=lambda *a: pytest.fail("must not post"))


def test_delivery_uses_the_app_before_ntfy(apns, monkeypatch):
    monkeypatch.setenv(delivery.MUTE_ENV, "1")
    P.register(TOKEN)
    calls = []
    monkeypatch.setattr(P, "send", lambda t, b, **kw: calls.append((t, kw)) or True)
    monkeypatch.setattr(delivery, "_send_note", lambda *a, **k: True)
    d = delivery.deliver("Errand blocked", "sign in", source="errand", urgency="high",
                         where="away", key="errand:Errand blocked")
    assert d.planned == ["phone", "note"] and d.sent["phone"] is True
    assert calls == [("Errand blocked", {"urgency": "high", "source": "errand",
                                         "key": "errand:Errand blocked"})]


def test_payload_carries_a_watch_answerable_category():
    p = P.payload("Dentist", "at 3", "normal", "reminder", key="reminder:4:2026-12-10T23:00:00+00:00")
    assert p["aps"]["category"] == "LLOYD_REMINDER"
    assert p["lloyd"]["actions"] == ["snooze_10m", "snooze_1h", "ack"]
    assert P.payload("x", "y", "low", "digest")["aps"]["category"] == "LLOYD_GENERIC"


def test_snooze_from_the_watch_moves_the_reminder(apns):
    from datetime import datetime, timedelta, timezone
    from app import reminders
    r = reminders.add("Call Mom", (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
    res = P.handle_action("snooze_10m", f"reminder:{r['id']}:{r['due_at']}")
    assert res["ok"] and res["reminder"] == r["id"]
    moved = datetime.fromisoformat(res["due_at"])
    assert timedelta(minutes=9) < moved - datetime.now(timezone.utc) < timedelta(minutes=11)
    assert P.actions_path().read_text().count("snooze_10m") == 1
    assert not P.handle_action("explode", "reminder:1:x")["ok"]
