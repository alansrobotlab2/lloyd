"""`app.delivery`: the one path that reaches Alan unprompted."""

from __future__ import annotations

import datetime
import inspect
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


# ── what the note channel owes the journal (#5097) ───────────────────────────
#
# `_send_note` used to hand the store a deadline of its own (72 h, inside a
# five-note store) and then discard whatever the store answered, so
# `deliveries.jsonl` read `note: true` for a write that had just displaced
# tonight's brief, and for one the #1149 guard would have refused at any door this
# producer never passes through. Each node below pins one thing the journal has to
# keep saying instead.

#: A title the store's guard refuses: `Fri Sept 19` is a Saturday in 2026, which is
#: the year the fixture pins so the pair cannot quietly become true in January.
BAD_DATE_TITLE = "Watch: awards brief — nominations close Fri Sept 19"


@pytest.fixture
def note_store(tmp_path, monkeypatch):
    """The note channel as a file this test owns, and the guard's clock fixed.

    The store is otherwise shared across the suite's scratch data root, and three
    of these four nodes count notes in it or count them out: an unread seed from
    another module would turn an eviction assertion into a coin toss.
    """
    from app import next_session_notes as nsn
    path = tmp_path / "next-session-notes.json"
    monkeypatch.setenv(nsn.STORE_PATH_ENV, str(path))
    monkeypatch.setattr("app.date_fidelity._today", lambda: datetime.date(2026, 9, 16))
    return path


def test_a_delivered_note_expires_on_the_stores_ttl_and_ships_no_private_one(note_store):
    """Clause 1: `expires_at - enqueued_at`, read off the row the store wrote.

    The argument is not the evidence — a producer could pass the declared number
    and the store could still store something else — so the assertion is against
    the stored pair, for each urgency whose plan holds `note`: `low` is the
    note-only tier and `high` the one that also speaks, and `where="away"` with no
    phone is the plan that reaches a note for all three.

    The second half is the absence, in the same currency the acceptance check is
    written in: no TTL reaches the call, and the 72 h literal is gone from the
    module that carried it.
    """
    from app import next_session_notes as nsn
    for urgency in ("low", "normal", "high"):
        d = delivery.deliver(f"{urgency} digest", "detail", source="watch",
                             urgency=urgency, key=f"digest-{urgency}", where="away")
        assert d.sent.get("note") is True, urgency

    stored = json.loads(note_store.read_text())["notes"]
    assert len(stored) == 3, stored
    for n in stored:
        age = n["expires_at"] - n["enqueued_at"]
        assert age == nsn.NEXT_SESSION_NOTE_TTL_SECONDS, (
            f"{n['source']} was stored with a {age} s deadline, not the declared "
            f"{nsn.NEXT_SESSION_NOTE_TTL_SECONDS} s")

    # `ttl_seconds=`, the call form and not the word: prose in the function may
    # explain the absence, only the call can reintroduce it.
    assert "ttl_seconds=" not in inspect.getsource(delivery._send_note), (
        "the producer names a deadline again, so the declared number is a default "
        "it does not have to obey")
    assert "3 * 24 * 3600" not in inspect.getsource(delivery), (
        "the 72 h literal is still in app/delivery.py")


def test_a_note_that_evicted_an_unread_one_journals_the_evicted_source(note_store):
    """Clause 4, first shape: the casualty of this write is named in this row.

    Five notes are the whole store, so a sixth write provably takes the oldest —
    and the row for that write has to say which one it took. The seeds go in
    through the store's own writer with `enqueued_at` backdated onto the real
    clock, because what is pinned here is the accounting that reaches the journal,
    not a hand-written file. (`now` moves only the age the cap sorts on; the
    store's own expiry stays on the live clock, so no seed is dropped as expired
    before the delivery gets its turn at it.)
    """
    import time as _time
    from app import next_session_notes as nsn
    real = _time.time()
    for i in range(nsn.NEXT_SESSION_NOTE_CAP):
        nsn.write_next_session_note(source=f"nightly:brief{i}", summary=f"seed {i}",
                                    now=real - 5000 + i)

    d = delivery.deliver("Watch: GR00T N2", "2 new items", source="watch",
                         key="watch-1", where="away")
    assert d.sent["note"] is True
    assert "nightly:brief0" in d.note_result["dropped"], d.note_result

    row = json.loads(delivery.journal_path().read_text().splitlines()[-1])
    assert row["note_result"]["dropped"] == ["nightly:brief0"], row


def test_a_note_the_cap_evicted_inside_its_own_write_is_not_journaled_as_delivered(note_store):
    """Clause 4, second shape: evicted by its own write is a failed delivery.

    A delivery stamped behind five newer notes is the oldest thing in a full store,
    so the cap loop pops the note it was handed a moment earlier: nothing was
    stored and no turn will ever read it. `sent: {note: true}` for that is the
    exact lie #5097 was filed for — the producer that cannot see its own eviction
    keeps believing it delivered.
    """
    import time as _time
    from app import next_session_notes as nsn
    for i in range(nsn.NEXT_SESSION_NOTE_CAP):
        nsn.write_next_session_note(source=f"nightly:brief{i}", summary=f"seed {i}",
                                    now=_time.time() + 1000 + i)

    d = delivery.deliver("Watch: GR00T N2", "2 new items", source="watch",
                         key="watch-1", where="away")
    assert d.sent["note"] is False, d.note_result
    assert not d.reached, "a note nobody will ever read still counted as reaching Alan"
    assert d.note_result["queued"] == 0
    assert "delivery:watch" in d.note_result["dropped"]

    row = json.loads(delivery.journal_path().read_text().splitlines()[-1])
    assert row["sent"]["note"] is False and row["note_result"]["queued"] == 0, row


def test_a_note_the_store_refused_is_not_journaled_as_delivered(note_store):
    """Clause 4, third shape, and clause 2's guard reached from this producer.

    The title trips the #1149 matcher, and since the guard moved the refusal is
    the store's own: no HTTP door ever saw this text, which is why the door check
    was never a check on this channel. Nothing is stored, nothing is reached, and
    the row says all three.
    """
    from app import next_session_notes as nsn
    d = delivery.deliver(BAD_DATE_TITLE, "nominations close Fri Sept 19",
                         source="watch", key="watch-bad", where="away")
    assert d.sent["note"] is False
    assert not d.reached
    assert "Fri Sept 19" in d.note_result["refused"], d.note_result
    assert nsn.peek_next_session_notes() == [], "a refused note was stored anyway"

    row = json.loads(delivery.journal_path().read_text().splitlines()[-1])
    assert row["sent"] == {"note": False}, row
    assert "Fri Sept 19" in row["note_result"]["refused"], row
