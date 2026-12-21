"""Event sources and the loop, driven with a fake Thunderbird and a fake deliver.

Shapes are the bridge's own (`listEvents` → `formatEvent`, `getRecentMessages`,
`getUnsubscribeInfo`, `listAccounts` in the installed thunderbird-mcp 0.11.0), so a
field the code reads is a field the extension writes. The two historical failures of
the parked task #68 each have a node: the cancelled recurring meeting (#982) and the
newsletter from a "watched" sender (#1162). Nothing here reaches a real Thunderbird.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import assistant_events as E
from app import assistant_loop as L
from app import reminders as R

# Wed 2026-12-09 10:00 PST
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)

#: The tree whose tests are running: the canary overlay is derived from the
#: registry in this tree's `app/assistant_events.py`, not from the live checkout.
_REPO = Path(__file__).resolve().parents[1]


def _cfg(calendar=None, mail=None):
    return {"timezone": "America/Los_Angeles",
            "events": {"calendar_upcoming": calendar or {},
                       "mail_from_people": mail or {}}}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv(E.DB_ENV, str(tmp_path / "events.sqlite"))
    monkeypatch.setattr(R, "assistant_cfg", lambda: _cfg())


def _set_cfg(monkeypatch, **kw):
    monkeypatch.setattr(R, "assistant_cfg", lambda: _cfg(**kw))


class Fake:
    """`tb_call` stand-in: bridge name → (ok, data) or a callable(args)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, name, args):
        self.calls.append((name, args))
        a = self.answers.get(name, (False, f"unknown tool {name}"))
        return a(args) if callable(a) else a


class Sent:
    def __init__(self):
        self.calls = []

    def __call__(self, title, body, **kw):
        self.calls.append({"title": title, "body": body, **kw})


def _ev(title, start_min, *, dur=30, cal="c1", eid=None, **extra):
    start = NOW + timedelta(minutes=start_min)
    return {"id": eid or f"id-{title}", "calendarId": cal, "calendarName": "Home",
            "title": title, "startDate": start.isoformat().replace("+00:00", "Z"),
            "endDate": (start + timedelta(minutes=dur)).isoformat().replace("+00:00", "Z"),
            "location": "", "description": "", "status": "", "allDay": False,
            "isRecurring": False, "myParticipationStatus": "", **extra}


def _run(coro):
    return asyncio.run(coro)


# ── calendar_upcoming ───────────────────────────────────────────────────

def test_an_event_inside_the_lead_is_announced_once():
    fake = Fake(listEvents=(True, [_ev("Standup", 8), _ev("Lunch", 90)]))
    sent = Sent()
    state = E.EventState()
    rep = _run(E.poll_calendar(now=NOW, call=fake, state=state, deliver_fn=sent))
    assert rep["ok"] and [c["title"] for c in sent.calls] == ["In 8 min: Standup"]
    assert sent.calls[0]["urgency"] == "normal" and sent.calls[0]["source"] == "calendar"
    assert "10:08" in sent.calls[0]["body"]
    _run(E.poll_calendar(now=NOW + timedelta(minutes=1), call=fake, state=state,
                         deliver_fn=sent))
    assert len(sent.calls) == 1


@pytest.mark.parametrize("extra,why", [
    ({"status": "cancelled"}, "cancelled"),
    ({"title": "Canceled: Standup"}, "cancelled-title"),
    ({"myParticipationStatus": "DECLINED"}, "declined"),
    ({"transparency": "transparent"}, "free"),
    ({"recurrenceNotExpanded": True}, "unexpanded-master"),
])
def test_cancelled_declined_free_and_unexpanded_events_are_never_announced(extra, why):
    ev = {**_ev("Standup", 5), **extra}
    assert E.skip_reason(ev, {}) == why
    sent = Sent()
    _run(E.poll_calendar(now=NOW, call=Fake(listEvents=(True, [ev])),
                         state=E.EventState(), deliver_fn=sent))
    assert sent.calls == []


def test_each_instance_of_a_recurring_series_is_its_own_announcement():
    """#982: keyed on the series id alone, one instance could not be told from the next."""
    a = _ev("RSSC", 5, eid="64sjip_R20231014", isRecurring=True,
            recurrenceId="2026-12-09T18:05:00.000Z")
    b = {**a, "recurrenceId": "2027-01-13T18:05:00.000Z"}
    assert E.instance_key(a) != E.instance_key(b)


def test_a_recurring_instance_a_note_says_is_off_is_downgraded_not_announced():
    """#982: a live recurrence beside an overlapping event that says it is cancelled."""
    meeting = _ev("RSSC monthly meeting", 6, isRecurring=True,
                  recurrenceId="2026-12-09T18:06:00.000Z")
    note = _ev("RSSC", 0, dur=120, eid="note",
               description="No meeting this month - we are presenting at the Maker Faire")
    sent = Sent()
    _run(E.poll_calendar(now=NOW, call=Fake(listEvents=(True, [note, meeting])),
                         state=E.EventState(), deliver_fn=sent))
    titles = {c["title"]: c for c in sent.calls}
    held = titles["May be cancelled: RSSC monthly meeting at 10:06"]
    assert held["urgency"] == "low" and "no meeting" in held["body"].lower()
    # the note itself is also an event starting now; it says "no meeting" in its own text
    assert all(c["urgency"] == "low" for c in sent.calls)


def test_calendar_include_and_exclude_lists(monkeypatch):
    ev = _ev("Holiday thing", 5)
    assert E.skip_reason(ev, {"exclude_calendars": ["home"]}) == "calendar-excluded"
    assert E.skip_reason(ev, {"calendars": ["Work"]}) == "calendar-not-included"
    assert E.skip_reason(ev, {"calendars": ["Home"]}) == ""


def test_all_day_events_are_one_low_summary_after_the_morning_hour():
    allday = {**_ev("Mom's birthday", -600), "allDay": True,
              "startDate": "2026-12-09T00:00:00.000Z", "endDate": "2026-12-09T00:00:00.000Z"}
    tomorrow = {**allday, "id": "t", "title": "Tomorrow thing",
                "startDate": "2026-12-10T00:00:00.000Z", "endDate": "2026-12-10T00:00:00.000Z"}

    def events(args):
        return True, [allday, tomorrow]

    sent = Sent()
    state = E.EventState()
    early = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)  # 07:00 PST
    _run(E.poll_calendar(now=early, call=Fake(listEvents=events), state=state, deliver_fn=sent))
    assert sent.calls == []
    _run(E.poll_calendar(now=NOW, call=Fake(listEvents=events), state=state, deliver_fn=sent))
    assert [(c["title"], c["urgency"]) for c in sent.calls] == [("Today: Mom's birthday", "low")]
    _run(E.poll_calendar(now=NOW + timedelta(hours=1), call=Fake(listEvents=events),
                         state=state, deliver_fn=sent))
    assert len(sent.calls) == 1


def test_an_unreachable_calendar_is_reported_once_a_day_after_the_outage_window(monkeypatch):
    _set_cfg(monkeypatch, calendar={"outage_hours": 1})
    fake = Fake(listEvents=(False, "bridge unavailable"))
    sent = Sent()
    state = E.EventState()
    for minutes in (0, 30, 61, 90):
        _run(E.poll_calendar(now=NOW + timedelta(minutes=minutes), call=fake, state=state,
                             deliver_fn=sent))
    assert [(c["title"], c["urgency"]) for c in sent.calls] == [
        ("calendar: cannot reach Thunderbird", "low")]
    # recovery clears the clock
    _run(E.poll_calendar(now=NOW + timedelta(minutes=95), call=Fake(listEvents=(True, [])),
                         state=state, deliver_fn=sent))
    assert state.get("outage:calendar") is None


# ── mail_from_people ────────────────────────────────────────────────────

def _msg(mid, author, *, hours_ago=1, folder="Inbox", read=False, subject="hi"):
    return {"id": mid, "author": author, "subject": subject,
            "date": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
            "folder": folder, "folderPath": f"imap://alan@host/{folder.upper()}",
            "read": read}


ACCOUNTS = (True, [{"id": "a1", "identities": [{"email": "alan@example.com"}]}])


def _mail_fake(recent, unread, unsub=None, raw=None):
    return Fake(
        getRecentMessages=lambda a: (True, unread if a.get("unreadOnly") else recent),
        listAccounts=ACCOUNTS,
        getUnsubscribeInfo=unsub or (lambda a: (True, {"hasUnsubscribe": False})),
        getMessage=raw or (False, "no"),
        searchContacts=(True, [{"emails": ["sam@friends.org"]}]),
    )


def test_unread_mail_from_a_vip_is_announced_once_with_sender_and_subject_only(monkeypatch):
    _set_cfg(monkeypatch, mail={"enabled": True, "vip": ["Sam@Friends.org"]})
    m = _msg("m1", "Sam Friend <sam@friends.org>", subject="dinner Friday?")
    other = _msg("m2", "Someone <x@else.org>")
    fake = _mail_fake([m, other], [m, other])
    sent = Sent()
    state = E.EventState()
    _run(E.poll_mail(now=NOW, call=fake, state=state, deliver_fn=sent))
    assert [(c["title"], c["urgency"]) for c in sent.calls] == [
        ("Mail from Sam Friend: dinner Friday?", "normal")]
    assert sent.calls[0]["key"] == "mail:m1"
    _run(E.poll_mail(now=NOW + timedelta(minutes=5), call=fake, state=state, deliver_fn=sent))
    assert len(sent.calls) == 1


def test_a_newsletter_from_a_watched_sender_is_not_announced(monkeypatch):
    """#1162: a List-Unsubscribe mail from an allow-listed address, and Alan's own
    address on the list, both stay quiet."""
    _set_cfg(monkeypatch, mail={"enabled": True,
                                "vip": ["news@rescue.org", "alan@example.com",
                                        "noreply@friends.org"]})
    blast = _msg("n1", "Rescue <news@rescue.org>", subject="⏰ Day 3 — donate")
    own = _msg("n2", "Alan <alan@example.com>")
    bot = _msg("n3", "Bot <noreply@friends.org>")
    fake = _mail_fake([blast, own, bot], [blast, own, bot],
                      unsub=lambda a: (True, {"hasUnsubscribe": a["messageId"] == "n1"}))
    sent = Sent()
    _run(E.poll_mail(now=NOW, call=fake, state=E.EventState(), deliver_fn=sent))
    assert sent.calls == []


def test_raw_headers_are_the_fallback_list_check_and_unreadable_headers_downgrade(monkeypatch):
    _set_cfg(monkeypatch, mail={"enabled": True, "vip": ["a@x.org", "b@x.org"]})
    a = _msg("a", "A <a@x.org>")
    b = _msg("b", "B <b@x.org>")
    raw_by_id = {"a": "From: a@x.org\r\nList-Id: <club.x.org>\r\n\r\nbody"}

    def raw(args):
        if args["messageId"] in raw_by_id:
            return True, raw_by_id[args["messageId"]]
        return False, "not cached"

    fake = _mail_fake([a, b], [a, b], unsub=(False, "Unknown tool"), raw=raw)
    sent = Sent()
    _run(E.poll_mail(now=NOW, call=fake, state=E.EventState(), deliver_fn=sent))
    assert [(c["title"], c["urgency"]) for c in sent.calls] == [("Mail from B: hi", "low")]
    assert "could not be read" in sent.calls[0]["body"]


def test_a_stale_inbox_cache_is_reported_once_a_day_instead_of_silence(monkeypatch):
    """2026-11-30: INBOX six days stale read as "nothing new"."""
    _set_cfg(monkeypatch, mail={"enabled": True, "stale_hours": 12})
    old_inbox = _msg("o", "x <x@y.org>", hours_ago=6 * 24)
    fresh_sent = _msg("s", "Alan <alan@example.com>", hours_ago=1, folder="Sent")
    fake = _mail_fake([fresh_sent, old_inbox], [])
    sent = Sent()
    state = E.EventState()
    rep = _run(E.poll_mail(now=NOW, call=fake, state=state, deliver_fn=sent))
    assert rep["stale"] is True
    assert len(sent.calls) == 1 and sent.calls[0]["urgency"] == "low"
    assert sent.calls[0]["title"].startswith("Mail cache looks stale since Thu 2026-12-03")
    _run(E.poll_mail(now=NOW + timedelta(hours=3), call=fake, state=state, deliver_fn=sent))
    assert len(sent.calls) == 1
    _run(E.poll_mail(now=NOW + timedelta(days=1), call=fake, state=state, deliver_fn=sent))
    assert len(sent.calls) == 2


def test_a_fresh_inbox_is_not_stale(monkeypatch):
    _set_cfg(monkeypatch, mail={"enabled": True})
    fake = _mail_fake([_msg("f", "x <x@y.org>", hours_ago=2)], [])
    sent = Sent()
    rep = _run(E.poll_mail(now=NOW, call=fake, state=E.EventState(), deliver_fn=sent))
    assert "stale" not in rep and sent.calls == []


def test_vip_bursts_are_capped_with_one_overflow_note(monkeypatch):
    _set_cfg(monkeypatch, mail={"enabled": True, "vip": ["sam@friends.org"],
                                "max_per_poll": 2})
    msgs = [_msg(f"m{i}", "Sam <sam@friends.org>", subject=f"s{i}") for i in range(5)]
    sent = Sent()
    state = E.EventState()
    _run(E.poll_mail(now=NOW, call=_mail_fake(msgs, msgs), state=state, deliver_fn=sent))
    assert [c["urgency"] for c in sent.calls] == ["normal", "normal", "low"]
    assert "3 more" in sent.calls[-1]["title"]
    _run(E.poll_mail(now=NOW + timedelta(minutes=5), call=_mail_fake(msgs, msgs),
                     state=state, deliver_fn=sent))
    assert len(sent.calls) == 3


def test_require_contact_drops_a_vip_not_in_contacts(monkeypatch):
    _set_cfg(monkeypatch, mail={"enabled": True, "vip": ["pat@x.org"],
                                "require_contact": True})
    m = _msg("p", "Pat <pat@x.org>")
    sent = Sent()
    _run(E.poll_mail(now=NOW, call=_mail_fake([m], [m]), state=E.EventState(),
                     deliver_fn=sent))
    assert sent.calls == []


def test_raw_header_parser():
    assert E.raw_headers_say_list("Precedence: bulk\n\nx") == "precedence: bulk"
    assert E.raw_headers_say_list("Auto-Submitted: auto-generated\n\n") == \
        "auto-submitted: auto-generated"
    assert E.raw_headers_say_list("Auto-Submitted: no\nSubject: hi\n\nList-Id: x") == ""


# ── the Thunderbird client and the loop ─────────────────────────────────

def test_tb_call_goes_through_the_aggregators_thunderbird_module(monkeypatch):
    from mcp.types import CallToolResult, TextContent

    from agent_mcp import thunderbird as TB

    seen = []

    async def fake_call_tool(name, args):
        seen.append(name)
        if name == "calendar_events":
            return CallToolResult(content=[TextContent(type="text", text='[{"id": 1}]')])
        return CallToolResult(content=[TextContent(type="text", text='{"error": "nope"}')],
                              isError=True)

    monkeypatch.setattr(TB, "call_tool", fake_call_tool)
    assert _run(E.tb_call("listEvents", {})) == (True, [{"id": 1}])
    assert _run(E.tb_call("getUnsubscribeInfo", {})) == (False, "nope")
    assert seen == ["calendar_events", "email_unsubscribe_info"], (
        "a bridge export that is now mapped must reach the bridge by its Lloyd name")


def test_tb_call_dispatches_a_newly_mapped_export_under_its_lloyd_name(monkeypatch):
    """Clause 3: `tb_call` crosses the map before entering `TB.call_tool`."""
    from mcp.types import CallToolResult, TextContent

    from agent_mcp import thunderbird as TB

    seen = []

    async def fake_call_tool(name, args):
        seen.append(name)
        return CallToolResult(
            content=[TextContent(type="text", text='{"ok": true}')])

    monkeypatch.setattr(TB, "call_tool", fake_call_tool)
    assert _run(E.tb_call("searchByThread", {})) == (True, {"ok": True})
    assert seen == ["email_search_thread"]
    assert not any(name.startswith("tb_") for name in seen)


def test_the_loop_is_off_under_test_and_idempotent(monkeypatch):
    assert L.env_off()

    async def go():
        await L.start()
        running = L.status()["running"]
        await L.stop()
        return running

    assert _run(go()) is False


def test_the_loop_starts_both_tasks_and_a_tick_fires_a_due_reminder(monkeypatch, tmp_path):
    monkeypatch.setenv("LLOYD_ASSISTANT_LOOP", "1")
    monkeypatch.setenv(R.DB_ENV, str(tmp_path / "r.sqlite"))
    fired = []
    monkeypatch.setattr(R, "fire_due", lambda **kw: fired.append(1) or [{"id": 7}])

    async def no_poll(*a, **k):
        return {"delivered": []}

    # Dispatch is the registry lookup `run_source` makes, so the swap is the
    # registry entry: patching `E.poll_calendar` would leave the real poller —
    # and a real Thunderbird bridge — reachable from the loop task.
    monkeypatch.setitem(E.SOURCES, "calendar_upcoming", no_poll)

    async def go():
        await L.start()
        await asyncio.sleep(0.2)
        st = L.status()
        await L.stop()
        return st

    st = _run(go())
    assert st["running"] is True and fired
    assert st["reminders"]["last_fired"] == [{"id": 7}]
    assert st["calendar_upcoming"]["enabled"] is True
    assert st["mail_from_people"]["enabled"] is False
    assert L.status()["running"] is False


# ── the registry is the only list of sources (#5058) ────────────────────

def test_every_registered_source_has_a_poll_function():
    """`assistant_loop.run_source` dispatches out of `ev.SOURCES`, so a source
    added to `DEFAULTS` with nothing registered beside it is one the loop can
    never run. Until #5058 that missing entry was a `KeyError` raised outside any
    `try`, and it killed the one asyncio task that carries every source."""
    assert set(E.DEFAULTS) <= set(E.SOURCES), \
        f"no poll fn for {sorted(set(E.DEFAULTS) - set(E.SOURCES))}"
    assert set(E.SOURCES) <= set(E.DEFAULTS), \
        f"poll fn for an unregistered source: {sorted(set(E.SOURCES) - set(E.DEFAULTS))}"
    # the registry holds the pollers themselves, not wrappers, so a test that
    # swaps one entry swaps what the loop calls
    assert E.SOURCES["calendar_upcoming"] is E.poll_calendar
    assert E.SOURCES["mail_from_people"] is E.poll_mail


def test_the_canary_overlay_switches_the_loop_off(tmp_path):
    """A source the canary does not switch off reads the LIVE calendar and mail
    through Thunderbird from a candidate build — the reason `canary_config`'s
    `event_source_names` exists. Clause 5's check runs across the real process
    boundary: the overlay is written to disk and read back as the YAML the
    candidate's backend is handed as `LLOYD_CONFIG_OVERLAY`, so what is asserted is
    what that process will parse, not a dict this test made.

    The digest belongs to this node because no part of the `assistant` block reaches
    it: `_run_events` awaits `_maybe_digest` on every pass whatever the source names
    are, and its only switch is `personal.digest.enabled`, which `CONFIG` defaults to
    ON. So the registry-derived events block and the reminders line above still left
    one assistant behaviour switched on in a candidate, and the assertion is on the
    YAML that file holds — the same reason the sources' row is.

    `live_root=_REPO` matters: the default is the live checkout, and the registry
    that matters is the one in the tree whose tests these are."""
    import yaml

    from scripts.automod import canary_config as cc

    ov = yaml.safe_load(cc.write_overlay(tmp_path, live_root=_REPO).read_text())
    a = ov["assistant"]
    assert a["reminders"]["enabled"] is False
    events = a["events"]
    assert set(E.DEFAULTS) <= set(events), \
        f"the canary does not switch off {sorted(set(E.DEFAULTS) - set(events))}"
    for name in E.DEFAULTS:
        assert events[name] == {"enabled": False}, name
    assert ov["personal"]["digest"]["enabled"] is False, \
        "a candidate may deliver the once-a-day personal digest"


def test_the_canary_overlay_event_block_is_derived_not_retyped():
    """The two halves of "derived from the registry, not a literal": `build_overlay`
    takes the names as an argument and carries no list of its own, and
    `event_source_names` returns this tree's registry in registry order.

    `canary_config` must not import the application it prepares an environment for
    (the reason it reads the source as text; `gate.py::engine_reachable` is the same
    rule), so this node is also what keeps that text reader honest with the module —
    a `DEFAULTS` it can no longer read raises in `event_source_names` instead of
    quietly returning no names, which would switch a live-reading source ON."""
    from scripts.automod import canary_config as cc

    assert cc.event_source_names(_REPO) == tuple(E.DEFAULTS)
    a = cc.build_overlay({}, event_names=("alpha", "beta"))["assistant"]
    assert a["reminders"]["enabled"] is False
    assert a["events"] == {"alpha": {"enabled": False}, "beta": {"enabled": False}}


def test_the_canary_overlay_adds_personal_as_its_only_new_top_level_key():
    """What the digest's suppression had to cost the overlay: one key. The eight
    blocks the canary already wrote (`server`, `services`, `mcp_servers`, `workers`,
    `autonomy`, `discord`, `knowledge_graph`, `assistant`) are all of it plus
    `personal`, and `assistant` still carries only its two blocks — the digest is not
    an event source, so a `personal` block smuggled in beside `events` would switch
    nothing off: `_maybe_digest` is gated by `CONFIG.personal.digest.enabled` alone.
    Anything else added here is a new side effect in a candidate, and this list is
    where it stops being silent."""
    from scripts.automod import canary_config as cc

    ov = cc.build_overlay({}, event_names=("alpha", "beta"))
    assert set(ov) == {"server", "services", "mcp_servers", "workers", "autonomy",
                       "discord", "knowledge_graph", "assistant", "personal"}
    assert set(ov["assistant"]) == {"reminders", "events"}
    assert ov["personal"] == {"digest": {"enabled": False}}


def test_config_yaml_ships_the_assistant_block_with_its_defaults():
    import yaml
    from pathlib import Path

    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    a = cfg["assistant"]
    assert a["reminders"]["enabled"] is True
    assert a["events"]["calendar_upcoming"]["enabled"] is True
    assert a["events"]["calendar_upcoming"]["lead_minutes"] == 10
    assert a["events"]["mail_from_people"]["enabled"] is False
    assert a["events"]["mail_from_people"]["stale_hours"] == 12
    # every key config.yaml names is one the code has a default for, so none is dead
    for name, block in a["events"].items():
        assert set(block) <= set(E.DEFAULTS[name]), name
    assert E.DEFAULTS["calendar_upcoming"]["lead_minutes"] == 10
    assert E.DEFAULTS["mail_from_people"]["stale_hours"] == 12


def test_the_routes_list_and_cancel(monkeypatch, tmp_path):
    import httpx

    import server

    monkeypatch.setenv(R.DB_ENV, str(tmp_path / "r.sqlite"))
    r = R.add("route me", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())

    async def go():
        transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 9999))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            listed = (await c.get("/api/assistant/reminders")).json()
            cancelled = (await c.post(f"/api/assistant/reminders/{r['id']}/cancel")).json()
            missing = await c.post("/api/assistant/reminders/999999/cancel")
            status = (await c.get("/api/assistant/status")).json()
        return listed, cancelled, missing.status_code, status

    listed, cancelled, missing, status = _run(go())
    assert [x["id"] for x in listed["reminders"]] == [r["id"]]
    assert cancelled["reminder"]["status"] == "cancelled"
    assert missing == 404
    assert status["reminder_counts"]["cancelled"] == 1 and status["running"] is False
