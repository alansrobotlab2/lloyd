"""`app.delivery`: the one path that reaches Alan unprompted."""

from __future__ import annotations

import json

import pytest

from app import delivery


@pytest.fixture(autouse=True)
def _journal(tmp_path, monkeypatch):
    monkeypatch.setenv(delivery.JOURNAL_ENV, str(tmp_path / "d" / "deliveries.jsonl"))
    monkeypatch.setattr(delivery, "phone_configured", lambda: False)
    return tmp_path


@pytest.mark.parametrize("urgency,where,phone,expected", [
    ("low", "desk", True, ["note"]),
    ("low", "away", True, ["note"]),
    ("normal", "desk", False, ["desk", "note"]),
    ("normal", "unknown", False, ["desk", "note"]),
    # phone/watch set up: it is the primary channel wherever Alan is
    ("normal", "desk", True, ["phone", "note"]),
    ("normal", "unknown", True, ["phone", "note"]),
    ("high", "desk", True, ["phone", "desk", "note"]),
    ("high", "away", True, ["phone", "note"]),
    ("high", "desk", False, ["desk", "note"]),
    ("normal", "away", True, ["phone", "note"]),
    ("normal", "away", False, ["note"]),
])
def test_plan(urgency, where, phone, expected):
    assert delivery.plan(urgency, where, phone) == expected


def test_muted_sends_only_the_note_and_journals(monkeypatch):
    calls = []
    monkeypatch.setattr(delivery, "_send_desk", lambda *a, **k: calls.append("desk") or True)
    monkeypatch.setattr(delivery, "_send_note", lambda *a, **k: calls.append("note") or True)
    d = delivery.deliver("Dentist at 3", "leave by 2:30", source="reminder", where="desk")
    assert d.muted and calls == ["note"]
    assert d.sent == {"desk": False, "note": True}
    rows = delivery.recent()
    assert rows[0]["title"] == "Dentist at 3" and rows[0]["presence"] == "desk"


def test_repeat_key_is_suppressed(monkeypatch):
    monkeypatch.setattr(delivery, "_send_note", lambda *a, **k: True)
    a = delivery.deliver("x", source="t", key="k1", now=1000.0, where="desk")
    b = delivery.deliver("x", source="t", key="k1", now=1500.0, where="desk")
    c = delivery.deliver("x", source="t", key="k1", now=1000.0 + 3601, where="desk")
    assert not a.suppressed and b.suppressed and not c.suppressed
    assert b.sent == {}


def test_unmuted_desk_channel_is_called(monkeypatch):
    monkeypatch.setenv(delivery.MUTE_ENV, "1")
    seen = {}
    monkeypatch.setattr(delivery, "_send_desk",
                        lambda t, b, u, speak: seen.update(t=t, speak=speak) or True)
    monkeypatch.setattr(delivery, "_send_note", lambda *a, **k: True)
    d = delivery.deliver("Call Mom", source="reminder", where="unknown")
    assert d.reached and seen == {"t": "Call Mom", "speak": True}


def test_a_raising_channel_never_raises(monkeypatch):
    monkeypatch.setenv(delivery.MUTE_ENV, "1")

    def boom(*a, **k):
        raise RuntimeError("no bus")
    monkeypatch.setattr(delivery, "_send_desk", boom)
    monkeypatch.setattr(delivery, "_send_note", lambda *a, **k: True)
    d = delivery.deliver("t", source="s", where="desk")
    assert d.sent == {"desk": False, "note": True}


def test_presence(tmp_path):
    assert delivery.presence(now=100.0, locked=True, last_activity=99.0) == "away"
    assert delivery.presence(now=100.0, locked=False, last_activity=99.0) == "desk"
    assert delivery.presence(now=10_000.0, locked=False, last_activity=1.0) == "unknown"
    (tmp_path / "20261209_101010_iv1a2b.json").write_text("{}")
    (tmp_path / "20261209_101010_autocode_1a2b.json").write_text("{}")
    assert delivery.last_chat_activity(tmp_path) > 0


def test_note_reaches_the_next_session_store():
    d = delivery.deliver("Watch: GR00T N2", "2 new items", source="watch", where="away")
    assert d.sent.get("note") is True
    from app.next_session_notes import peek_next_session_notes
    notes = peek_next_session_notes()
    assert any(n.summary == "Watch: GR00T N2" for n in notes)
    assert json.loads(delivery.journal_path().read_text().splitlines()[-1])["source"] == "watch"
