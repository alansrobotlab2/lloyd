"""Surfacing the personal store: the `<open_loops>` prefetch leg, the daily
digest, the MCP tools, the Thunderbird birthday import (fake bridge), and the
dated `<facts>` lines."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import personal_store as ps
from app import personal_surface as surf
from app import prefetch

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=LA)        # Wednesday morning
CHAT = "20261209_100000_ivab12"
WORKER = "20261209_100000_autocode_ab12"


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setenv(ps.DB_ENV, str(tmp_path / "personal.sqlite"))
    from app import paths
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(paths, "SESSIONS_DIR", sessions)
    (sessions / f"{CHAT}.json").write_text(json.dumps({"platform": "mission-control"}))
    (sessions / "20261209_100001_ivwork.json").write_text(json.dumps({"platform": "worker"}))
    surf.reset_shown()
    yield
    surf.reset_shown()


def _seed():
    ps.add_commitment("send Dani the file", counterparty="Dani", due="2026-12-05")      # overdue
    ps.add_commitment("follow up on the RMA", owner="lloyd", due="2026-12-14")         # due
    ps.add_commitment("renew the domain", due="2026-12-10T09:00")                      # due
    ps.add_commitment("file taxes", due="2027-04-15")                                  # too far
    ps.add_commitment("someday tidy the garage")                                       # undated
    ps.upsert_person("Dani Reyes", relation="sister", birthday="1990-12-12")


# ── <open_loops> ────────────────────────────────────────────────────────────

def test_the_block_is_three_lines_overdue_first_and_keeps_a_birthday_slot():
    _seed()
    block = surf.open_loops_block(CHAT, NOW)
    lines = [ln for ln in block.splitlines() if ln.startswith("- ")]
    assert block.startswith("<open_loops>\n") and block.endswith("</open_loops>")
    assert len(lines) == 3
    assert lines[0].startswith("- overdue since Sat 12-05: send Dani the file (Alan → Dani)")
    assert lines[1].startswith("- due Thu 12-10 09:00: renew the domain")
    assert lines[2] == "- birthday Sat 12-12: Dani Reyes (sister), turns 36"
    assert "taxes" not in block and "garage" not in block


def test_each_item_is_shown_once_per_session_and_stamped():
    _seed()
    first = surf.open_loops_block(CHAT, NOW)
    second = surf.open_loops_block(CHAT, NOW)
    assert "RMA" not in first and "RMA" in second, "the next turn gets what did not fit"
    assert surf.open_loops_block(CHAT, NOW) == ""
    stamped = [c for c in ps.list_commitments() if c["last_surfaced_at"]]
    assert {c["text"] for c in stamped} == {"send Dani the file", "renew the domain",
                                           "follow up on the RMA"}


def test_machine_sessions_and_absent_stores_get_nothing(tmp_path, monkeypatch):
    assert surf.open_loops_block(CHAT, NOW) == ""
    assert not ps.exists(), "a read path never creates the store"
    _seed()
    assert surf.open_loops_block(WORKER, NOW) == ""                  # four-part id, no read
    assert surf.open_loops_block("20261209_100001_ivwork", NOW) == ""   # platform: worker
    assert surf.open_loops_block(None, NOW) == ""
    monkeypatch.setattr(surf, "_loops_cfg", lambda: {"enabled": False})
    assert surf.open_loops_block(CHAT, NOW) == ""


def test_prefetch_splices_the_leg_into_a_human_turn(monkeypatch):
    _seed()
    real_pick = surf.pick_open_loops
    monkeypatch.setattr(surf, "pick_open_loops",
                        lambda sid, now=None, **kw: real_pick(sid, NOW, **kw))
    for name in ("_search_skills_for_turn",):
        monkeypatch.setattr(prefetch, name, lambda *a, **k: [])
    monkeypatch.setattr(prefetch, "_search_facts", lambda q: [])
    monkeypatch.setattr(prefetch, "_search_vault_lex_and_stash", lambda *a, **k: [])
    monkeypatch.setattr(prefetch, "_search_vault_hybrid_and_stash", lambda *a, **k: [])
    monkeypatch.setattr(prefetch, "_search_recent_sessions", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_backlog_refs", lambda t: [])
    monkeypatch.setattr(prefetch, "_format_ide_state", lambda: "")
    msg = "what should I get done this afternoon, roughly"
    out = prefetch._prefetch_run(msg, [], [], None, False, session_id=CHAT)
    assert "send Dani the file" in out and "</open_loops>\n</context>" in out
    assert out.endswith(msg)
    assert prefetch.injected_section_sizes(out).get("open_loops")
    assert any(c["last_surfaced_at"] for c in ps.list_commitments()), "a spliced block is marked"
    assert "<open_loops>" not in prefetch._prefetch_run(msg, [], [], None, False,
                                                        session_id=WORKER)


def test_a_slow_leg_is_dropped_at_the_wall(monkeypatch):
    monkeypatch.setattr(prefetch, "PREFETCH_BUDGET_MS", 60)
    _seed()
    real_pick = surf.pick_open_loops
    monkeypatch.setattr(surf, "pick_open_loops",
                        lambda sid, now=None, **kw: time.sleep(0.4) or real_pick(sid, NOW, **kw))
    t0 = time.monotonic()
    fut = prefetch._open_loops_submit(CHAT)
    out = prefetch._splice_open_loops("<context>\n<facts>\n</facts>\n</context>", fut, t0, CHAT)
    assert time.monotonic() - t0 < 0.3
    assert "<open_loops>" not in out
    fut.result(timeout=2)
    assert not any(c["last_surfaced_at"] for c in ps.list_commitments()), \
        "a leg dropped at the wall has shown nothing"
    assert surf.open_loops_block(CHAT, NOW), "so the next turn still gets it"


def test_the_leg_on_a_synthetic_store_costs_milliseconds():
    """The measured cost the report quotes: 40 open commitments, 200 people."""
    for i in range(40):
        ps.add_commitment(f"task number {i} for the synthetic store", due=f"2026-12-{(i % 20) + 1:02d}",
                          dedupe=False)
    for i in range(200):
        ps.upsert_person(f"Person {i}", birthday=f"{(i % 12) + 1:02d}-{(i % 28) + 1:02d}")
    timings = []
    for _ in range(20):
        surf.reset_shown()
        t0 = time.perf_counter()
        assert surf.open_loops_block(CHAT, NOW, mark=False)
        timings.append((time.perf_counter() - t0) * 1000)
    timings.sort()
    assert timings[len(timings) // 2] < 50, timings


# ── the digest ──────────────────────────────────────────────────────────────

def test_daily_digest_names_today_overdue_birthdays_and_routines():
    assert surf.daily_digest(NOW) is None                    # no store
    _seed()
    ps.add_routine("DPRG meeting", weekdays="wed")
    ps.add_routine("dog bath", interval_days=14, anchor_date="2026-12-02")
    title, body = surf.daily_digest(NOW)
    assert title == "Today (Wed 12-09): 1 due (1 overdue), 1 routine, 1 birthday"
    assert "Overdue:\n- send Dani the file → Dani (due Sat 12-05, #1)" in body
    assert "Routines today:\n- DPRG meeting" in body and "dog bath" not in body
    assert "Birthdays this week:\n- Dani Reyes: Sat 12-12, turns 36" in body
    t2, b2 = surf.daily_digest(datetime(2026, 12, 10, 8, 0, tzinfo=LA))
    assert "Due today:\n- renew the domain (due Thu 12-10 09:00, #3)" in b2


def test_deliver_digest_goes_through_delivery_once_a_day(monkeypatch, tmp_path):
    from app import delivery
    monkeypatch.setenv(delivery.JOURNAL_ENV, str(tmp_path / "deliveries.jsonl"))
    _seed()
    first = surf.deliver_digest(NOW)
    assert first["status"] == "delivered"
    again = surf.deliver_digest(NOW)
    assert again["status"] == "suppressed"
    row = json.loads((tmp_path / "deliveries.jsonl").read_text().splitlines()[0])
    assert (row["source"], row["urgency"], row["key"]) == ("personal-digest", "low", "digest:2026-12-09")
    assert row["planned"] == ["note"]
    assert surf.deliver_digest(NOW, dry_run=True)["status"] == "dry-run"


# ── the tools ───────────────────────────────────────────────────────────────

def test_tools_round_trip_and_are_classified():
    from agent_mcp import annotations as A
    from agent_mcp import personal as P

    names = {t.name for t in asyncio.run(P.list_tools())}
    assert names == {"commitment_add", "commitment_list", "commitment_update", "commitment_done",
                     "person_get", "person_upsert", "routine_add", "routine_list"}
    assert names <= A.CHAT_ONLY
    assert {n for n in names if n in A.READ_ONLY} == {"commitment_list", "person_get", "routine_list"}

    def call(tool, **args):
        res = asyncio.run(P.call_tool(tool, args))
        return json.loads(res.content[0].text), res.is_error

    out, err = call("commitment_add", text="renew the domain", due="2026-12-11",
                    evidence="remind me to renew the domain")
    assert not err and out["commitment"]["due"] == "Fri 12-11"
    cid = out["commitment"]["id"]
    dup, _ = call("commitment_add", text="Renew the domain")
    assert dup["note"].startswith("already open")
    listed, _ = call("commitment_list", due_within_days=30)
    assert [c["id"] for c in listed["commitments"]] == [cid]
    out, _ = call("commitment_update", id=cid, due="")
    assert "due" not in out["commitment"]
    out, _ = call("commitment_done", id=cid)
    assert out["commitment"]["status"] == "done"
    bad, err = call("commitment_done", id=999)
    assert err and "999" in bad["error"]
    bad, err = call("commitment_add", text="x", due="whenever")
    assert err and "unreadable" in bad["error"]
    p, _ = call("person_upsert", name="Dani Reyes", birthday="12-12", note="sister", aliases=["Dani"])
    assert p["person"]["birthday"] == "12-12"
    got, _ = call("person_get", name="dani")
    assert got["person"]["name"] == "Dani Reyes"
    r, _ = call("routine_add", text="DPRG meeting", weekdays="tue")
    rl, _ = call("routine_list")
    assert rl["routines"][0]["text"] == "DPRG meeting" and "due_today" in rl["routines"][0]


# ── birthdays from Thunderbird (fake bridge) ────────────────────────────────

def _fake_bridge(pages: dict):
    calls = []

    async def call(name, args):
        assert name == "searchContacts", "only the read is ever called"
        calls.append(args["query"])
        return {"content": json.dumps(pages.get(args["query"], [])), "is_error": False}
    return call, calls


def test_birthday_import_sweeps_a_cut_list_dedupes_and_never_overwrites():
    a = {"id": "u1", "displayName": "Reyes, Dani", "firstName": "Dani", "lastName": "Reyes",
         "birthday": "1990-12-12"}
    b = {"id": "u2", "displayName": "Sam Park", "firstName": "", "lastName": "", "birthday": "--03-07"}
    c = {"id": "u3", "displayName": "Nobody", "birthday": ""}
    d = {"id": "u4", "displayName": "Kim Lee", "firstName": "Kim", "lastName": "Lee",
         "birthday": "--05-01"}
    pages = {"": {"contacts": [a, c], "hasMore": True}, "a": [a, b], "s": {"contacts": [b], "hasMore": True},
             "k": [d]}
    ps.upsert_person("Kim Lee", birthday="05-02")                      # Alan typed a different day
    call, calls = _fake_bridge(pages)
    from app.personal_birthdays import import_birthdays

    dry = asyncio.run(import_birthdays(call))
    assert calls[0] == "" and len(calls) == 1 + 36
    assert dry["contacts"] == 4 and dry["with_birthday"] == 3
    assert dry["truncated_queries"] == ["s"]
    assert dry["conflicts"] == [{"name": "Kim Lee", "store": "05-02", "thunderbird": "05-01"}]
    assert dry["created"] == 2 and ps.get_person("Sam Park") is None, "dry run writes nothing"

    call, _ = _fake_bridge(pages)
    applied = asyncio.run(import_birthdays(call, apply=True))
    assert applied["created"] == 2
    dani = ps.get_person("Dani Reyes")
    assert dani["birthday"] == "1990-12-12" and "Reyes, Dani" in dani["aliases"]
    assert ps.get_person("Sam Park")["birthday"] == "03-07"
    assert ps.get_person("Kim Lee")["birthday"] == "05-02"
    call, _ = _fake_bridge(pages)
    assert asyncio.run(import_birthdays(call, apply=True))["unchanged"] == 2


def test_birthday_import_reports_a_bridge_error():
    async def call(name, args):
        return {"content": json.dumps({"error": "Thunderbird not running"}), "is_error": False}
    from app.personal_birthdays import import_birthdays
    with pytest.raises(RuntimeError, match="not running"):
        asyncio.run(import_birthdays(call))


# ── dated <facts> lines ─────────────────────────────────────────────────────

def test_fact_date_prefers_event_then_valid_then_source_then_created():
    fd = prefetch.fact_date
    base = {"created_at": "2026-09-23T04:25:53+00:00"}
    assert fd(dict(base, event_date="2026-10-11", valid_at="2026-03-20")) == "2026-10-11"
    assert fd(dict(base, valid_at="2026-03-20")) == "2026-03-20"
    assert fd(dict(base, source_doc="memory/2026-11-30.md")) == "2026-11-30"
    assert fd(dict(base, source_doc="sessions/20261130_101500_abc")) == "2026-11-30"
    assert fd(dict(base, source_doc="knowledge/tools/isaaclab/prs.md")) == "2026-09-22", \
        "created_at is read in Alan's zone: 04:25 UTC is the evening before"
    assert fd({"event_date": None, "source_doc": "knowledge/x.md"}) == ""


def test_the_facts_leg_renders_dates_and_undated_facts_render_as_before(monkeypatch):
    facts = [{"fact": "DMR is a benchmark", "confidence": 0.9, "event_date": "2026-06-06"},
             {"fact": "DMR came from MemGPT", "confidence": 0.8}]
    monkeypatch.setattr(prefetch, "_extract_entities_from_query", lambda q: [("DMR", 1.0)])
    monkeypatch.setattr(prefetch, "_get_facts_sync", lambda e: {"facts": facts})
    lines = prefetch._search_facts("tell me about DMR", rank="confidence")
    assert lines == ["- [DMR] DMR is a benchmark (2026-06-06, conf 0.9)",
                     "- [DMR] DMR came from MemGPT (confidence: 0.8)"]
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "prefetch", {"facts": {"dates": False}})
    assert prefetch._search_facts("tell me about DMR", rank="confidence")[0] == \
        "- [DMR] DMR is a benchmark (confidence: 0.9)"
