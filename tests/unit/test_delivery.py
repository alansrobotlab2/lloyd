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


#: Every `(urgency, where, phone)` shape `plan()` is pinned to answer above, and
#: the clause-1 matrix: clause 1 says *any* urgency whose plan includes `note`, and
#: `note` is in all eleven of those plans — so eleven deliveries are run, not the
#: three urgencies at one setting. A producer that omits a deadline omits it the
#: same whether the desk spoke alongside it or the phone did, and this is where
#: that "same" is checked rather than assumed.
PLAN_SHAPES = [
    ("low", "desk", True), ("low", "away", True),
    ("normal", "desk", False), ("normal", "unknown", False),
    ("normal", "desk", True), ("normal", "unknown", True),
    ("high", "desk", True), ("high", "away", True),
    ("high", "desk", False), ("normal", "away", True), ("normal", "away", False),
]


@pytest.mark.parametrize("urgency,where,phone", PLAN_SHAPES)
def test_every_plan_that_holds_a_note_stores_it_on_the_declared_ttl(note_store,
                                                                    monkeypatch,
                                                                    urgency, where, phone):
    """Clause 1, first half: the deadline read off the row, for all eleven plans.

    The argument is not the evidence — a producer can pass the declared number and
    the store can still write something else, and a producer can pass nothing and
    have the store apply a different default — so the assertion is the stored pair
    `expires_at - enqueued_at`, against `NEXT_SESSION_NOTE_TTL_SECONDS` (the one
    place the channel's deadline is declared, 24 h), for each plan that holds
    `note`.

    `desk` and `phone` are stubbed because this node is about the note; `plan()`
    and `deliver()`'s channel loop are not, so those run for real. One note is
    stored per case, which the store's five slots always allow.
    """
    from app import next_session_notes as nsn
    monkeypatch.setattr(delivery, "phone_configured", lambda: phone)
    monkeypatch.setattr(delivery, "_send_desk", lambda *a, **k: True)
    monkeypatch.setattr(delivery, "_send_phone", lambda *a, **k: True)

    d = delivery.deliver(f"{urgency} digest", "detail", source="watch",
                         urgency=urgency, key=f"digest-{urgency}", where=where)
    assert "note" in d.planned, (d.planned, urgency, where, phone)
    assert d.sent.get("note") is True, d.note_result

    stored = json.loads(note_store.read_text())["notes"]
    assert [n["source"] for n in stored] == ["delivery:watch"], stored
    age = stored[0]["expires_at"] - stored[0]["enqueued_at"]
    assert age == nsn.NEXT_SESSION_NOTE_TTL_SECONDS, (
        f"{d.planned} stored a {age} s deadline, not the declared "
        f"{nsn.NEXT_SESSION_NOTE_TTL_SECONDS} s — the producer is naming its own "
        "again, or the store's default moved")


def test_delivery_names_no_deadline_of_its_own_in_its_call_to_the_store():
    """Clause 1, second half: the absence, read off the syntax tree.

    A keyword-spelling check (`"ttl_seconds=" not in the function's source`) was
    reviewed once and found weak on both sides: it fires on prose that merely names
    the parameter, and a positional `259200` walks straight past it. So this reads
    the module's AST instead. The three things that would put a deadline back in
    this producer's hands are each named: a keyword argument called `ttl_seconds`,
    a fifth positional (the store's signature is
    `source, summary, content, dedup_key, ttl_seconds, now`, so position five *is*
    the deadline), and a second call site into the store — a private writer is how
    this item started, and no per-function check would have seen it.

    The last two assertions are the acceptance check's own currency, kept verbatim
    so the grep that closes the item and the test that closes it cannot disagree:
    the 72 h literal, and its decimal spelling. AST assertions and a text scan
    together is belt-and-braces on purpose — the tree says what is *passed*, the
    text says what is *written*, and only the text can name a number that is
    computed elsewhere and handed in.
    """
    import ast
    import pathlib

    src = pathlib.Path(inspect.getsourcefile(delivery)).read_text(encoding="utf-8")

    def _name(fn) -> str:
        return fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")

    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call)
             and _name(n.func) == "write_next_session_note"]
    assert len(calls) == 1, (
        f"app/delivery.py reaches the note store at {len(calls)} call sites; one "
        "producer with one inherited deadline is the whole point of #5097")
    call = calls[0]
    assert "ttl_seconds" not in [k.arg for k in call.keywords], (
        f"line {call.lineno}: the producer passes a deadline again, so the "
        "declared number is a default it does not have to obey")
    assert len(call.args) <= 4, (
        f"line {call.lineno}: positional {len(call.args)} in the store's signature "
        "is `ttl_seconds` — a deadline shipped by position is still a private one")
    assert "3 * 24 * 3600" not in src, "the 72 h literal is still in app/delivery.py"
    assert "259200" not in src, "72 h spelled in seconds is still a private TTL"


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
