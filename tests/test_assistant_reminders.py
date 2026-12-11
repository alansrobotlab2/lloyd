"""Reminders: parsing, the store, firing, recurrence, and the MCP surface.

Every test points the store at its own file (`LLOYD_REMINDERS_DB`) and passes a
fixed `now`, so nothing here depends on the wall clock or the live data root.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import reminders as R

LA = ZoneInfo("America/Los_Angeles")
# Wed 2026-12-09 10:00 PST
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
CHAT = "20261209_100000_iv1a2b"
WORKER = "20261209_100000_errand_ab12"


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setenv(R.DB_ENV, str(tmp_path / "reminders.sqlite"))
    monkeypatch.setattr(R, "assistant_cfg", lambda: {"timezone": "America/Los_Angeles",
                                                     "reminders": {"late_after_minutes": 10}})
    return tmp_path


class _Sent:
    def __init__(self):
        self.calls = []

    def __call__(self, title, body, **kw):
        self.calls.append({"title": title, "body": body, **kw})

        class D:
            planned = ["desk", "note"]
            sent = {"desk": False, "note": True}
            suppressed = False
        return D()


# ── parsing ─────────────────────────────────────────────────────────────

def test_a_naive_time_is_alans_local_wall_time():
    dt = R.parse_due("2026-12-11T15:00", now=NOW)
    assert dt == datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc)  # 15:00 PST


def test_an_offset_or_z_time_is_taken_as_given():
    assert R.parse_due("2026-12-11T15:00Z", now=NOW) == datetime(2026, 12, 11, 15, 0,
                                                                 tzinfo=timezone.utc)
    assert R.parse_due("2026-12-11T15:00-05:00", now=NOW) == datetime(
        2026, 12, 11, 20, 0, tzinfo=timezone.utc)


def test_a_past_time_is_refused_with_the_current_time_in_the_message():
    with pytest.raises(R.ReminderError) as e:
        R.parse_due("2026-12-09T09:00", now=NOW)
    assert "in the past" in str(e.value)
    assert "2026-12-09 10:00 PST" in str(e.value)


@pytest.mark.parametrize("bad", ["Friday at 3", "in 20 minutes", "tomorrow", "", "25:00"])
def test_an_unparseable_time_is_refused_and_says_to_resolve_it(bad):
    with pytest.raises(R.ReminderError) as e:
        R.parse_due(bad, now=NOW)
    assert "ISO-8601" in str(e.value) or "required" in str(e.value)


def test_a_date_without_a_time_is_refused():
    with pytest.raises(R.ReminderError, match="no time of day"):
        R.parse_due("2026-12-11", now=NOW)


def test_a_time_years_away_is_refused_as_a_likely_typo():
    with pytest.raises(R.ReminderError, match="check the year"):
        R.parse_due("2062-12-11T15:00", now=NOW)


# ── recurrence ──────────────────────────────────────────────────────────

def test_a_daily_reminder_keeps_its_wall_time_across_dst():
    anchor = R.parse_due("2027-03-12T09:00", now=NOW)  # Fri, PST
    nxt = R.next_occurrence(anchor, "daily", anchor + timedelta(days=2), LA)  # past Sun DST
    assert nxt.astimezone(LA).strftime("%Y-%m-%d %H:%M %Z") == "2027-03-15 09:00 PDT"


def test_weekdays_skip_the_weekend():
    anchor = R.parse_due("2026-12-11T08:00", now=NOW)  # Friday
    nxt = R.next_occurrence(anchor, "weekdays", anchor, LA)
    assert nxt.astimezone(LA).strftime("%a %H:%M") == "Mon 08:00"


def test_monthly_clamps_to_the_month_end_and_returns_to_the_anchor_day():
    anchor = R.parse_due("2027-01-31T12:00", now=NOW)
    feb = R.next_occurrence(anchor, "monthly", anchor, LA)
    assert feb.astimezone(LA).date().isoformat() == "2027-02-28"
    mar = R.next_occurrence(anchor, "monthly", feb, LA)
    assert mar.astimezone(LA).date().isoformat() == "2027-03-31"


def test_none_has_no_next_occurrence():
    anchor = R.parse_due("2026-12-11T08:00", now=NOW)
    assert R.next_occurrence(anchor, "none", anchor, LA) is None


# ── the store ───────────────────────────────────────────────────────────

def test_add_list_cancel_round_trip():
    r = R.add("call the dentist", "2026-12-11T15:00", now=NOW, created_from=CHAT)
    assert r["status"] == "pending" and r["due_local"] == "Fri 2026-12-11 15:00 PST"
    assert r["due_at"] == "2026-12-11T23:00:00+00:00"
    assert [x["id"] for x in R.list_reminders()] == [r["id"]]
    c = R.cancel(r["id"], now=NOW)
    assert c["status"] == "cancelled"
    assert R.cancel(r["id"], now=NOW)["status"] == "cancelled"  # idempotent
    assert R.list_reminders() == []
    assert [x["id"] for x in R.list_reminders("cancelled")] == [r["id"]]


def test_bad_fields_are_refused():
    with pytest.raises(R.ReminderError, match="text is required"):
        R.add("  ", "2026-12-11T15:00", now=NOW)
    with pytest.raises(R.ReminderError, match="recurrence"):
        R.add("x", "2026-12-11T15:00", recurrence="hourly", now=NOW)
    with pytest.raises(R.ReminderError, match="urgency"):
        R.add("x", "2026-12-11T15:00", urgency="urgent", now=NOW)
    with pytest.raises(R.ReminderError, match="status"):
        R.list_reminders("bogus")


def test_a_background_session_is_capped_and_may_touch_only_its_own():
    for i in range(R.BACKGROUND_PENDING_CAP):
        R.add(f"follow up {i}", "2026-12-11T15:00", now=NOW, created_from=WORKER)
    with pytest.raises(R.ReminderError, match="cap"):
        R.add("one more", "2026-12-11T15:00", now=NOW, created_from=WORKER)
    alans = R.add("Alan's own", "2026-12-11T15:00", now=NOW, created_from=CHAT)
    with pytest.raises(R.ReminderError, match="only its own"):
        R.cancel(alans["id"], actor=WORKER, now=NOW)
    with pytest.raises(R.ReminderError, match="only its own"):
        R.snooze(alans["id"], "2026-12-12T15:00", actor=WORKER, now=NOW)
    # a chat session (and the operator, actor="") may
    assert R.cancel(alans["id"], actor=CHAT, now=NOW)["status"] == "cancelled"


def test_a_chat_session_is_not_capped():
    for i in range(R.BACKGROUND_PENDING_CAP + 2):
        R.add(f"r{i}", "2026-12-11T15:00", now=NOW, created_from=CHAT)


# ── firing ──────────────────────────────────────────────────────────────

def test_a_due_reminder_fires_once_with_its_key_and_urgency():
    r = R.add("stretch", "2026-12-09T10:05", urgency="high", now=NOW)
    sent = _Sent()
    assert R.fire_due(now=NOW, deliver_fn=sent) == []  # not yet due
    at = NOW + timedelta(minutes=5, seconds=10)
    fired = R.fire_due(now=at, deliver_fn=sent)
    assert [f["id"] for f in fired] == [r["id"]] and not fired[0]["late"]
    (call,) = sent.calls
    assert call["source"] == "reminder" and call["urgency"] == "high"
    assert call["key"] == f"reminder:{r['id']}:{r['due_at']}"
    assert call["title"] == "Reminder: stretch"
    assert R.fire_due(now=at + timedelta(minutes=1), deliver_fn=sent) == []
    row = R.get(r["id"])
    assert row["status"] == "delivered" and row["fire_count"] == 1
    assert row["last_delivery"]["sent"] == {"desk": False, "note": True}


def test_a_reminder_that_came_due_while_down_fires_on_the_first_tick_marked_late():
    r = R.add("take the bread out", "2026-12-09T10:05", now=NOW)
    sent = _Sent()
    boot = NOW + timedelta(hours=2)
    fired = R.fire_due(now=boot, deliver_fn=sent)
    assert fired[0]["id"] == r["id"] and fired[0]["late"] is True
    assert sent.calls[0]["title"].endswith("(late)")
    assert "late" in sent.calls[0]["body"]


def test_a_recurring_reminder_fires_once_for_missed_occurrences_and_moves_past_now():
    r = R.add("drink water", "2026-12-09T10:05", recurrence="daily", now=NOW)
    sent = _Sent()
    boot = NOW + timedelta(days=3, hours=1)  # missed three
    R.fire_due(now=boot, deliver_fn=sent)
    assert len(sent.calls) == 1
    row = R.get(r["id"])
    assert row["status"] == "pending" and row["fire_count"] == 1
    assert row["due_local"] == "Sun 2026-12-13 10:05 PST"


def test_snooze_rearms_a_delivered_reminder_and_cancel_stops_a_recurring_one():
    r = R.add("stretch", "2026-12-09T10:05", now=NOW)
    R.fire_due(now=NOW + timedelta(minutes=6), deliver_fn=_Sent())
    s = R.snooze(r["id"], "2026-12-09T10:30", now=NOW + timedelta(minutes=6))
    assert s["status"] == "pending" and s["snooze_count"] == 1
    sent = _Sent()
    R.fire_due(now=NOW + timedelta(minutes=31), deliver_fn=sent)
    assert len(sent.calls) == 1 and R.get(r["id"])["status"] == "delivered"

    d = R.add("daily", "2026-12-09T10:05", recurrence="daily", now=NOW)
    R.cancel(d["id"], now=NOW)
    assert R.fire_due(now=NOW + timedelta(days=2), deliver_fn=_Sent()) == []
    with pytest.raises(R.ReminderError, match="cancelled"):
        R.snooze(d["id"], "2026-12-12T10:00", now=NOW)


def test_one_failing_delivery_does_not_stop_the_rest():
    a = R.add("a", "2026-12-09T10:01", now=NOW)
    b = R.add("b", "2026-12-09T10:02", now=NOW)
    calls = []

    def flaky(title, body, **kw):
        calls.append(title)
        if title.endswith(": a"):
            raise RuntimeError("boom")
        return None

    fired = R.fire_due(now=NOW + timedelta(minutes=5), deliver_fn=flaky)
    assert {f["id"] for f in fired} == {a["id"], b["id"]}
    assert "error" in next(f for f in fired if f["id"] == a["id"])
    assert R.get(a["id"])["status"] == "pending"   # retried next tick
    assert R.get(b["id"])["status"] == "delivered"


def test_fire_due_goes_through_app_delivery_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("LLOYD_DELIVERY_JOURNAL", str(tmp_path / "deliveries.jsonl"))
    r = R.add("real path", "2026-12-09T10:01", urgency="low", now=NOW)
    R.fire_due(now=NOW + timedelta(minutes=2))
    rows = [json.loads(x) for x in (tmp_path / "deliveries.jsonl").read_text().splitlines()]
    assert rows[-1]["source"] == "reminder" and rows[-1]["planned"] == ["note"]
    assert rows[-1]["key"] == f"reminder:{r['id']}:{r['due_at']}"


# ── the MCP module ──────────────────────────────────────────────────────

def _call(name, args, session=CHAT):
    from agent_mcp import _task_registry
    from agent_mcp import reminders as M

    async def go():
        tok = _task_registry.current_session_id.set(session)
        try:
            res = await M.call_tool(name, args)
        finally:
            _task_registry.current_session_id.reset(tok)
        return res
    res = asyncio.run(go())
    return json.loads(res.content[0].text), res.is_error


def test_the_tools_are_classified_and_described():
    from agent_mcp import annotations as A
    from agent_mcp import reminders as M

    names = {t.name for t in asyncio.run(M.list_tools())}
    assert names == {"reminder_set", "reminder_list", "reminder_cancel", "reminder_snooze"}
    assert "reminder_list" in A.READ_ONLY
    assert {"reminder_cancel", "reminder_snooze"} <= A.IDEMPOTENT
    assert A.side_effecting("reminder_set")
    assert not A.hidden_on_surface("worker") & names and not A.hidden_on_surface("chat") & names
    set_desc = next(t for t in asyncio.run(M.list_tools()) if t.name == "reminder_set").description
    assert "<now>" in set_desc and "America/Los_Angeles" in set_desc


def test_the_tools_set_list_snooze_cancel_through_the_store(monkeypatch):
    monkeypatch.setattr(R, "_now", lambda now=None: NOW if now is None else now)
    out, err = _call("reminder_set", {"text": "call mum", "due": "2026-12-11T15:00"})
    assert not err and out["reminder"]["due_local"] == "Fri 2026-12-11 15:00 PST"
    rid = out["reminder"]["id"]
    assert R.get(rid)["created_from"] == CHAT
    out, err = _call("reminder_list", {})
    assert [r["id"] for r in out["reminders"]] == [rid]
    out, err = _call("reminder_snooze", {"id": rid, "until": "2026-12-11T16:00"})
    assert out["reminder"]["due_local"] == "Fri 2026-12-11 16:00 PST"
    out, err = _call("reminder_cancel", {"id": rid})
    assert out["reminder"]["status"] == "cancelled"


def test_a_past_due_from_the_tool_is_an_error_result(monkeypatch):
    monkeypatch.setattr(R, "_now", lambda now=None: NOW if now is None else now)
    out, err = _call("reminder_set", {"text": "x", "due": "2026-12-01T09:00"})
    assert err and "in the past" in out["error"]


def test_a_task_child_is_bounded_like_a_background_session():
    child = "task:abc123"
    for i in range(R.BACKGROUND_PENDING_CAP):
        R.add(f"c{i}", "2026-12-11T15:00", now=NOW, created_from=child)
    with pytest.raises(R.ReminderError, match="cap"):
        R.add("over", "2026-12-11T15:00", now=NOW, created_from=child)


def test_the_digest_runs_once_a_day_after_seven_thirty(monkeypatch):
    """`assistant_loop._maybe_digest`: nothing before 07:30 local, one attempt
    after, and none again the same day (a restart is caught by delivery's key)."""
    import asyncio
    from datetime import datetime, timezone
    from app import assistant_loop as L
    from app import personal_surface as PS
    calls = []
    monkeypatch.setattr(PS, "deliver_digest", lambda now: calls.append(now) or {"status": "sent"})
    L._digest_day[0] = ""
    early = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)    # 07:00 PST
    late = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)     # 08:00 PST
    assert asyncio.run(L._maybe_digest(early)) is None and calls == []
    assert asyncio.run(L._maybe_digest(late)) == {"status": "sent"} and len(calls) == 1
    assert asyncio.run(L._maybe_digest(late)) is None and len(calls) == 1


# ── the events loop's one shared task (#5058) ───────────────────────────
#
# Every event source runs on ONE asyncio task, so a fault that escapes it stops
# all the sources and the daily digest at once, while `/api/assistant/status`
# goes on answering `running: true` on the strength of the reminders task. These
# three nodes are why the source list lives in `app/assistant_events.py` alone.

def test_every_registered_source_has_a_status_row_before_any_loop_runs(monkeypatch):
    """`_status` used to list the sources by hand, so the third one had no row and
    died with `KeyError` on its first tick while the health route — the loop's only
    view, and the reason `status()` seeds from the registry — still said running."""
    from app import assistant_events as ev
    from app import assistant_loop as L

    monkeypatch.setattr(L, "_status", {})
    st = L.status()
    assert st["running"] is False and st["env_off"] is True
    for name in ev.DEFAULTS:
        row = st[name]
        assert row["enabled"] is False, name
        assert row["last_run"] is None and row["last_report"] is None, name
        assert row["errors"] == 0, name

    # and the row exists for a source no literal names yet
    monkeypatch.setitem(ev.DEFAULTS, "message_count",
                        {"enabled": True, "poll_seconds": 300})
    assert "message_count" in L.status()


def test_run_source_with_an_unregistered_name_returns_none_and_records_it(monkeypatch):
    """`run_source` promises "Never raises" and used to raise `KeyError` out of a
    dispatch map lookup sitting outside the `try`, so any future caller — a worker
    job, an API poke — inherited the crash with it."""
    import asyncio

    from app import assistant_loop as L

    monkeypatch.setattr(L, "_status", {})
    assert asyncio.run(L.run_source("message_count")) is None
    row = L.status()["message_count"]
    assert row["errors"] == 1
    assert row["last_error"].startswith("KeyError:") and "message_count" in row["last_error"]


def test_a_source_that_fails_every_poll_leaves_the_other_sources_polling(monkeypatch):
    """One third source that raises on every poll, and the two that were already
    polling must not notice: the task stays alive across several ticks, the healthy
    source's `last_run` keeps advancing, the digest still runs, and every fault
    lands in the failing source's own status row."""
    import asyncio

    from app import assistant_events as ev
    from app import assistant_loop as L

    polls = {"calendar_upcoming": 0, "message_count": 0}
    digests = {"n": 0}

    async def good(**kw):
        polls["calendar_upcoming"] += 1
        return {"source": "calendar_upcoming", "delivered": []}

    async def broken(**kw):
        polls["message_count"] += 1
        raise RuntimeError("bridge down")

    async def fake_digest():
        digests["n"] += 1
        return None

    def cfg(name):
        # Only the two sources this node controls are on, so nothing here can
        # reach a real Thunderbird through the third of them.
        return {"enabled": name in polls, "poll_seconds": 0.001}

    monkeypatch.setitem(ev.DEFAULTS, "message_count",
                        {"enabled": True, "poll_seconds": 300})
    monkeypatch.setitem(ev.SOURCES, "message_count", broken)
    monkeypatch.setitem(ev.SOURCES, "calendar_upcoming", good)
    monkeypatch.setattr(ev, "source_cfg", cfg)
    monkeypatch.setattr(L, "_maybe_digest", fake_digest)
    monkeypatch.setattr(L, "_status", {})
    monkeypatch.setattr(L, "POLL_FLOOR_S", 0.0)     # a tick per wake, not per 15 s
    monkeypatch.setattr(L, "EVENTS_WAKE_S", 0.01)

    async def go():
        task = asyncio.create_task(L._run_events())
        await asyncio.sleep(0.25)
        alive = not task.done()
        exc = None if alive else task.exception()
        st = L.status()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return alive, exc, st

    alive, exc, st = asyncio.run(go())
    assert alive is True, f"the shared events task died: {exc!r}"
    assert polls["message_count"] >= 2 and polls["calendar_upcoming"] >= 2, polls
    assert st["message_count"]["errors"] >= 2, st["message_count"]
    assert st["message_count"]["last_error"].startswith("RuntimeError:")
    assert st["message_count"]["last_report"] is None
    # `last_run` is written before the pass is attempted, so a source that never
    # got as far as the poll fn has one too: the healthy source is proved by the
    # report it returned.
    assert st["calendar_upcoming"]["last_report"] is not None
    assert st["calendar_upcoming"]["errors"] == 0, st["calendar_upcoming"]
    assert digests["n"] >= 2, "the digest rides the same task and must survive it"


# ── the digest's own status row (#5084) ─────────────────────────────────
#
# `_maybe_digest` runs on the events task and never raises, so the only trace a bad
# morning leaves is its status row — and until #5084 that row did not exist until the
# digest had SUCCEEDED once (`_status.setdefault("digest", {})["last"] = ...` inside
# the `try`), while its `except` only logged. Every other failure path in the loop —
# `reminders_tick` and `run_source` — writes `errors += 1` and a `last_error` naming
# the type, so a digest that threw every morning read as a digest with nothing to say
# on `/api/assistant/status`, the loop's only health view.
#
# A node below that drives `_run_events` also has to supply the MORNING, because
# `_run_events` calls `_maybe_digest()` with no clock argument and `_maybe_digest`
# returns before attempting when `(local.hour, local.minute) < DIGEST_AT`. The two
# helpers here are how a node does that without learning the hour from the machine.

def _local_time(hour: int, minute: int = 0) -> datetime:
    """One wall-clock instant on 2026-12-10, built in the digest's own zone.

    `_maybe_digest` converts whatever it is handed with `.astimezone(zone())`, so an
    instant constructed in `zone()` is that hour in the zone the config names and this
    file depends on neither the machine's timezone nor `personal.timezone`."""
    from app.personal_store import zone

    return datetime(2026, 12, 10, hour, minute, tzinfo=zone())


class _FixedClock:
    """A stand-in for `app.assistant_loop`'s module `datetime`, pinned to one instant.

    `_run_events` calls `_maybe_digest()` with no argument — that is what production
    does — so a node that drives the loop and then reads the digest's row has to put
    the morning where the code can read it. `assistant_loop` reads the clock at
    exactly two sites, `_iso_now` and `_maybe_digest`, both through
    `datetime.now(timezone.utc)`, so replacing the module's `datetime` with this one
    covers the whole surface."""

    def __init__(self, instant: datetime):
        self._instant = instant

    def now(self, tz=None):
        return self._instant if tz is None else self._instant.astimezone(tz)


def test_the_digest_has_a_status_row_before_any_loop_runs(monkeypatch):
    """Seeded like a registry source, not created by the first success: the health
    route has to be able to show a row that is quiet-but-never-yet-run, and a reader
    cannot tell "no row because nothing has happened" from "no row because the only
    writer of it never got past its first line"."""
    from app import assistant_loop as L

    monkeypatch.setattr(L, "_status", {})
    row = L.status()["digest"]
    assert row == {"last": None, "errors": 0}, row


def test_a_raising_digest_records_the_error_and_names_the_exception(monkeypatch):
    """The digest body raises (here: the personal store is unreadable), the pass still
    returns None because `_maybe_digest`'s contract is never to raise, and the fault
    lands in the digest's own row in the shape `run_source` writes: an `errors` count
    and a `last_error` naming the exception type. `last` stays None — a failed pass
    produced no result. The day latch is set before the attempt, so the fault is not
    retried until the next day's pass, which counts its own error."""
    from app import assistant_loop as L
    from app import personal_surface as PS

    monkeypatch.setattr(L, "_status", {})
    monkeypatch.setattr(L, "_digest_day", [""])

    def boom(now):
        raise RuntimeError("personal store gone")

    monkeypatch.setattr(PS, "deliver_digest", boom)
    late = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)      # 08:00 PST
    next_day = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)  # 08:00 PST next day

    assert asyncio.run(L._maybe_digest(late)) is None
    row = L.status()["digest"]
    assert row["errors"] == 1, row
    assert row["last_error"].startswith("RuntimeError:"), row
    assert "personal store gone" in row["last_error"], row
    assert row["last"] is None, "a failed pass records no result"

    assert asyncio.run(L._maybe_digest(next_day)) is None
    assert L.status()["digest"]["errors"] == 2, "a faulted day must not latch the digest off"


def test_a_raising_digest_leaves_the_events_task_alive_and_attempting(monkeypatch):
    """The shared task carries every source and the digest, so a digest fault that
    escaped `_maybe_digest` would take the calendar and mail polls down with it while
    `running` stayed true on the strength of the reminders task. With the sources off
    and the store raising on every attempt: the task survives the pass, `_run_events`
    calls `_maybe_digest` again on later wakes, and the row carries the named fault.
    The loop's clock is pinned to one morning, so the attempt that produces that row
    happens whatever hour the suite runs at."""
    from app import assistant_events as ev
    from app import assistant_loop as L
    from app import personal_surface as PS

    monkeypatch.setattr(L, "_status", {})
    monkeypatch.setattr(L, "_digest_day", [""])
    monkeypatch.setattr(ev, "source_cfg",
                        lambda name: {"enabled": False, "poll_seconds": 0.001})
    monkeypatch.setattr(L, "POLL_FLOOR_S", 0.0)     # a tick per wake, not per 15 s
    monkeypatch.setattr(L, "EVENTS_WAKE_S", 0.01)

    # The scenario's own morning. `_run_events` hands `_maybe_digest` no clock, so
    # before #5095 this node took its morning from the machine: run before
    # `DIGEST_AT` (07:30) local — the gate's base probe ran at 00:51 — the hour gate
    # returned before the attempt, the row stayed `{'errors': 0, 'last': None}`, and
    # the node below this line went red on a tree no diff had touched.
    morning = _local_time(9)
    assert (morning.hour, morning.minute) >= L.DIGEST_AT, (
        f"the pinned morning must be at or after DIGEST_AT {L.DIGEST_AT}, "
        f"got {morning.strftime('%H:%M')}")
    monkeypatch.setattr(L, "datetime", _FixedClock(morning))

    def boom(now):
        raise RuntimeError("personal store gone")

    monkeypatch.setattr(PS, "deliver_digest", boom)

    entries = {"n": 0}
    real = L._maybe_digest

    async def counting(now=None):
        entries["n"] += 1
        return await real(now)

    monkeypatch.setattr(L, "_maybe_digest", counting)

    async def go():
        task = asyncio.create_task(L._run_events())
        await asyncio.sleep(0.25)
        alive = not task.done()
        exc = None if alive else task.exception()
        st = L.status()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return alive, exc, st

    alive, exc, st = asyncio.run(go())
    assert alive is True, f"the shared events task died on a digest fault: {exc!r}"
    assert entries["n"] >= 2, "the loop must keep attempting the digest after a raising pass"
    assert st["digest"]["errors"] >= 1, st["digest"]
    assert st["digest"]["last_error"].startswith("RuntimeError:"), st["digest"]


@pytest.mark.parametrize("hour,attempted", [(3, False), (9, True)])
def test_the_loop_drives_the_digest_gate_off_the_clock_it_reads(monkeypatch, hour, attempted):
    """Both sides of `DIGEST_AT`, driven through `_run_events` rather than by calling
    `_maybe_digest` directly (the direct call is `test_the_digest_runs_once_a_day_after_seven_thirty`).
    The loop hands `_maybe_digest` no clock, so the pinned instant IS the morning: at
    03:00 the pass is never attempted and the row keeps its seeded zeros, at 09:00 it
    is attempted once and the fault lands there — and the loop calls the digest on
    every wake either way, which is what makes the attempt, not the calling, the part
    the clock decides."""
    from app import assistant_events as ev
    from app import assistant_loop as L
    from app import personal_surface as PS

    monkeypatch.setattr(L, "_status", {})
    monkeypatch.setattr(L, "_digest_day", [""])
    monkeypatch.setattr(ev, "source_cfg",
                        lambda name: {"enabled": False, "poll_seconds": 0.001})
    monkeypatch.setattr(L, "POLL_FLOOR_S", 0.0)
    monkeypatch.setattr(L, "EVENTS_WAKE_S", 0.01)
    monkeypatch.setattr(L, "datetime", _FixedClock(_local_time(hour)))

    def boom(now):
        raise RuntimeError("personal store gone")

    monkeypatch.setattr(PS, "deliver_digest", boom)

    attempts = {"n": 0}
    real = L._maybe_digest

    async def counting(now=None):
        attempts["n"] += 1
        return await real(now)

    monkeypatch.setattr(L, "_maybe_digest", counting)

    async def go():
        task = asyncio.create_task(L._run_events())
        await asyncio.sleep(0.25)
        st = L.status()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return st

    st = asyncio.run(go())
    assert attempts["n"] >= 2, "the loop calls the digest on every wake, gate or no gate"
    assert st["digest"]["errors"] == (1 if attempted else 0), (
        f"a pinned local hour of {hour:02d} must "
        f"{'attempt' if attempted else 'not attempt'} the digest", st["digest"])


def test_a_loop_driven_digest_assertion_pins_the_clock():
    """This file's header claims nothing in it depends on the wall clock, and the gate
    runs the suite at whatever hour the round lands — #5095's base probe ran at 00:51,
    where the node reading the digest row went red on a tree no diff had touched and
    read green again hours later with nothing changed in between. A node that drives
    `_run_events` and then asserts on `st["digest"]` can only be trusted if it owns the
    clock that decides the attempt: either it replaces `_maybe_digest` with its own
    stub, so the real hour gate is never reached, or it pins the module clock the loop
    reads (`_FixedClock`). The file's own rule, written where the next node is held to
    it."""
    import ast
    from pathlib import Path

    guard = test_a_loop_driven_digest_assertion_pins_the_clock.__name__
    src = Path(__file__).read_text()
    offenders = []
    for node in ast.parse(src).body:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
            continue
        if node.name == guard:
            continue                      # this node names the markers; it is no subject
        body = ast.get_source_segment(src, node) or ""
        if ("_run_events" not in body or '"digest"]' not in body
                or "= L._maybe_digest" not in body):
            continue
        if 'L, "datetime"' not in body:
            offenders.append(node.name)
    assert offenders == [], (
        "these nodes assert on the digest row of a loop-driven pass that runs the real "
        "`_maybe_digest`, which decides whether to attempt anything from the clock it "
        "reads: pin `assistant_loop.datetime` (see `_FixedClock`) or stub "
        f"`_maybe_digest` outright, or the node is green at 09:00 and red at 03:00 for "
        f"a reason no diff caused: {offenders}")


def test_start_spawns_exactly_the_reminders_and_events_tasks(monkeypatch):
    """Two tasks and only two: the digest rides `_run_events`, which is what makes a
    fault in it cost the digest its own pass and nothing else. A third task of its own
    is the shape #5058 moved it out of, so this node names the two that exist rather
    than leaving the absence to be inferred from a count."""
    from app import assistant_events as ev
    from app import assistant_loop as L

    monkeypatch.setenv("LLOYD_ASSISTANT_LOOP", "1")
    monkeypatch.setattr(L, "_tasks", [])
    monkeypatch.setattr(R, "fire_due", lambda **kw: [])
    monkeypatch.setattr(ev, "source_cfg",
                        lambda name: {"enabled": False, "poll_seconds": 0.001})

    async def no_digest(now=None):
        return None

    monkeypatch.setattr(L, "_maybe_digest", no_digest)

    async def go():
        await L.start()
        n = len(L._tasks)
        names = sorted(t.get_name() for t in L._tasks)
        await asyncio.sleep(0.05)
        alive = sum(1 for t in L._tasks if not t.done())
        await L.stop()
        return n, names, alive

    assert asyncio.run(go()) == (2, ["lloyd-assistant-events",
                                     "lloyd-assistant-reminders"], 2)
