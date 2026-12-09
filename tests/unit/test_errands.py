"""Durable errands: the store, the worker source, the per-errand grant scope,
the chat tools and the Mission Control routes (`app/errands.py`,
`workers/sources/errand.py`, `agent_mcp/errands.py`, `app/routers/errands.py`)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from app import errands as store


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setenv(store.DIR_ENV, str(tmp_path / "errands"))
    monkeypatch.setattr(store, "settings", lambda: dict(store.DEFAULTS))
    return tmp_path


@pytest.fixture
def delivered(monkeypatch):
    sent: list[dict] = []

    async def fake(title, body="", **kw):
        sent.append({"title": title, "body": body, **kw})

    import app.delivery
    monkeypatch.setattr(app.delivery, "deliver_async", fake)
    return sent


# ── the store ────────────────────────────────────────────────────────────

def test_create_list_get_round_trip():
    e = store.create("Upload the RSSC recording", "link in the Zoom mail",
                     created_from="20261209_100000_iv0001")
    assert e["id"] == 1 and e["status"] == "queued" and e["attempts"] == 0
    assert store.get(1)["context"] == "link in the Zoom mail"
    assert [r["id"] for r in store.list_errands("open")] == [1]
    assert store.list_errands("done") == []
    assert store.get(99) is None
    assert [ev["kind"] for ev in store.get(1)["events"]] == ["created"]


def test_goal_is_required_and_open_errands_are_bounded():
    with pytest.raises(store.ErrandError):
        store.create("   ")
    for i in range(store.DEFAULTS["max_open"]):
        store.create(f"errand {i}")
    with pytest.raises(store.ErrandError, match="already open"):
        store.create("one too many")
    store.cancel(1)
    assert store.create("room again")["id"] == store.DEFAULTS["max_open"] + 1


def test_not_before_holds_an_errand_out_of_due():
    now = 1_800_000_000.0
    store.create("later", not_before="+2h", now=now)
    store.create("now", now=now)
    assert [e["goal"] for e in store.due(now)] == ["now"]
    assert [e["goal"] for e in store.due(now + 2 * 3600 + 1)] == ["later", "now"]
    with pytest.raises(store.ErrandError):
        store.parse_not_before("next tuesday-ish")


def test_claim_finish_and_cancel_mid_run_keeps_alans_decision():
    store.create("x")
    claimed = store.claim(1)
    assert claimed["status"] == "running" and claimed["attempts"] == 1
    assert store.claim(1) is None                       # not queued any more
    assert store.finish(1, "blocked", summary="half", blocker="sign in")["blocker"] == "sign in"
    store.resume(1, "signed in")
    store.claim(1)
    store.cancel(1)
    assert store.finish(1, "done", summary="late") is None
    assert store.get(1)["status"] == "cancelled"


def test_requeue_continues_until_the_attempts_cap_then_fails():
    store.create("long one")
    for _ in range(store.DEFAULTS["max_attempts"] - 1):
        store.claim(1)
        assert store.requeue(1, "ran out of iterations")["status"] == "queued"
    store.claim(1)
    e = store.requeue(1, "ran out of iterations")
    assert e["status"] == "failed" and "without new input" in e["result"]
    # Alan's note resets the count: the errand gets a fresh allowance.
    e = store.resume(1, "try the other recording link")
    assert e["status"] == "queued" and e["runs_since_input"] == 0
    assert store.get(1)["pending_note"] == "try the other recording link"


def test_release_does_not_spend_a_run_and_keeps_the_note():
    store.create("x")
    store.claim(1)
    store.finish(1, "blocked", blocker="b")
    store.resume(1, "the note")
    claimed = store.claim(1)
    assert claimed["pending_note"] == "the note" and store.get(1)["pending_note"] == ""
    store.release(1, "landing", note="the note")
    e = store.get(1)
    assert e["status"] == "queued" and e["attempts"] == 1 and e["pending_note"] == "the note"


def test_resume_rules():
    store.create("x")
    store.resume(1, "more info")                         # queued: appended
    store.resume(1, "and more")
    assert store.get(1)["pending_note"] == "more info\n\nand more"
    store.claim(1)
    with pytest.raises(store.ErrandError, match="running"):
        store.resume(1, "too early")
    store.cancel(1)
    with pytest.raises(store.ErrandError, match="cancelled"):
        store.resume(1, "x")
    with pytest.raises(store.ErrandError):
        store.resume(1, "")
    with pytest.raises(store.ErrandError, match="no errand"):
        store.resume(42, "x")


def test_a_blocked_errand_reminds_once_after_the_window():
    t0 = 1_800_000_000.0
    store.create("x", now=t0)
    store.claim(1, now=t0)
    store.finish(1, "blocked", blocker="sign in to YouTube", now=t0)
    assert store.stale_blocked(now=t0 + 3600) == []
    first = store.stale_blocked(now=t0 + 86400 + 1)
    assert [e["id"] for e in first] == [1]
    assert store.stale_blocked(now=t0 + 3 * 86400) == []   # then it waits


def test_an_unreadable_store_is_refused_not_emptied(tmp_path):
    store.create("x")
    store.store_path().write_text("{ not json", encoding="utf-8")
    with pytest.raises(store.ErrandError, match="unreadable"):
        store.list_errands()


# ── one errand, one grant scope ──────────────────────────────────────────

def test_an_errand_borrows_its_own_scope_and_it_is_unattended():
    from app.harness import policy
    from workers import pool

    assert policy.grant_scope_for_source("errand", {"errand_id": 7}) == "worker:errand:7"
    assert policy.grant_scope_for_source("errand", {}) == "worker:errand"
    assert pool.grant_scope_for(SimpleNamespace(source="errand", payload={"errand_id": 7})) \
        == "worker:errand:7"
    # The other mappings are unchanged by the rewrite.
    assert policy.grant_scope_for_source("scheduled-task", {"task_id": 39}) == "autonomy-task:39"
    assert policy.grant_scope_for_source("autocode", {}) == "worker:autocode"
    assert policy.is_interactive_scope("worker:errand:7") is False
    assert store.scope_for(7) == "worker:errand:7"


def test_a_grant_to_one_errand_pays_for_that_errand_only(tmp_path):
    from app.harness import policy

    now = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.timezone.utc)
    st = policy.GrantStore(tmp_path / "grants.db")
    tool = "email_send" if "email_send" in policy.TIER2_TOOLS else sorted(policy.TIER2_TOOLS)[0]
    assert policy.effective_tier(tool, {}) >= 2
    st.mint(scope="worker:errand:7", tool_pattern=tool, issued_by="alan",
            expires_at=now + dt.timedelta(days=1), quota=5, now=now)
    mine = policy.check_grants(st, scope="worker:errand:7", tool_name=tool, now=now)
    other = policy.check_grants(st, scope="worker:errand:8", tool_name=tool, now=now)
    source_wide = policy.check_grants(st, scope="worker:errand", tool_name=tool, now=now)
    assert mine.allowed is True
    assert other.allowed is False and "worker:errand:8" in other.reason
    assert source_wide.allowed is False
    # And an errand may never mint its own way out.
    assert policy.check_grants(st, scope="worker:errand:7", tool_name="grant_create",
                               now=now).allowed is False


def test_the_aggregator_derives_the_same_errand_scope(monkeypatch, tmp_path):
    import sqlite3

    from agent_mcp import egress

    path = tmp_path / "workers.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE queue (id INTEGER PRIMARY KEY, payload_json TEXT)")
    conn.execute("INSERT INTO queue VALUES (51, ?)", (json.dumps({"errand_id": 7}),))
    conn.commit()
    conn.close()
    monkeypatch.setenv("LLOYD_EGRESS_DB", str(path))
    ctx = egress.scope_context("item:errand:51")
    assert ctx["worker_source"] == "errand" and ctx["scope"] == "worker:errand:7"
    assert egress.scope_context("item:errand:52")["scope"] == "worker:errand"
    assert egress._errand_payload("autocode", "51") == {}


# ── the worker source ────────────────────────────────────────────────────

def test_verdict_prefers_the_finalizer_and_falls_back_to_the_block():
    from workers.sources import errand as src

    text = ("worked on it\nERRAND: done\nSUMMARY: uploaded\nBLOCKER: none\n"
            "ARTIFACTS: https://youtu.be/abc | /tmp/x.mp4\n")
    v = src.parse_verdict(text)
    assert v == {"status": "done", "summary": "uploaded", "blocker": "",
                 "artifacts": ["https://youtu.be/abc", "/tmp/x.mp4"], "source": "regex"}
    s = src.parse_verdict(text, {"status": "blocked", "summary": "s",
                                 "blocker": "sign in", "artifacts": []})
    assert s["status"] == "blocked" and s["source"] == "structured"
    # An off-vocabulary object falls back to the text.
    assert src.parse_verdict(text, {"status": "maybe"})["source"] == "regex"
    assert src.parse_verdict("no block here") is None
    assert src.parse_verdict("ERRAND: kinda\nSUMMARY: ?") is None


def test_a_grant_refusal_becomes_a_precise_blocked():
    from workers.sources import errand as src

    v = src.apply_refusals({"status": "failed", "summary": "could not send",
                            "blocker": "", "artifacts": [], "source": "regex"},
                           7, ["email_send"])
    assert v["status"] == "blocked"
    assert "email_send" in v["blocker"] and "scope='worker:errand:7'" in v["blocker"]
    assert src.apply_refusals(None, 7, ["email_send"])["status"] == "blocked"
    done = {"status": "done", "summary": "", "blocker": "", "artifacts": []}
    assert src.apply_refusals(done, 7, ["email_send"]) is done
    named = {"status": "blocked", "summary": "", "blocker": "approve email_send", "artifacts": []}
    assert src.apply_refusals(named, 7, ["email_send"]) is named
    assert src.apply_refusals(None, 7, []) is None


def test_grant_refusals_reads_this_sessions_rows_only(monkeypatch, tmp_path):
    from app.harness import denial_journal
    from workers.sources import errand as src

    path = tmp_path / "denials.jsonl"
    monkeypatch.setenv(denial_journal.JOURNAL_ENV, str(path))
    denial_journal.record(guard="grant", where="hook", session_id="s1", tool="email_send",
                          reason="grant: no grant", path=path)
    denial_journal.record(guard="grant", where="hook", session_id="s2", tool="calendar_create",
                          reason="grant: no grant", path=path)
    denial_journal.record(guard="safety", where="hook", session_id="s1", tool="Bash",
                          reason="harness safety: blocked 'x'", path=path)
    assert src.grant_refusals("s1", since=0) == ["email_send"]
    assert src.grant_refusals("", since=0) == []


def test_prompts_first_resume_and_continue():
    from workers.sources import errand as src

    first = src.build_prompt({"id": 3, "goal": "G", "context": "C", "created_from": "iv1"})
    assert "Goal: G" in first and "TodoWrite" in first and "worker:errand:3" in first
    assert "ERRAND: done | blocked | failed" in first
    resumed = src.build_prompt({"id": 3, "goal": "G", "briefed": True}, note="signed in")
    assert "signed in" in resumed and "Goal:" not in resumed
    cont = src.build_prompt({"id": 3, "goal": "G", "briefed": True, "attempts": 2},
                            why="it ran out of iterations")
    assert "ran out of iterations" in cont


class _Runs:
    """`run_prompt_in_session`, scripted: one canned reply per call, calls recorded."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def __call__(self, prompt, **kw):
        self.calls.append({"prompt": prompt, **kw})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return {"session_id": kw.get("session_id"), "errors": [], "num_turns": 5,
                "structured_error": "", **reply}


@pytest.fixture
def source(monkeypatch, delivered):
    from workers.sources import errand as src

    minted: list[str] = []

    def mint(**kw):
        minted.append(f"20261209_120000_errand_{len(minted)}")
        return minted[-1]

    monkeypatch.setattr(src, "new_source_session", mint)
    monkeypatch.setattr(src, "grant_refusals", lambda sid, since: [])
    import workers.sources as ws
    monkeypatch.setattr(ws, "get_sources_config", lambda: {"errand": {"max_turns": 200}})
    return SimpleNamespace(src=src, minted=minted, delivered=delivered, mp=monkeypatch)


def _item(errand_id):
    return SimpleNamespace(source="errand", kind="errand", id=1, payload={"errand_id": errand_id})


def test_blocked_then_resumed_runs_continue_in_the_same_session(source):
    src = source.src
    runs = _Runs(
        {"text": "x", "stop_reason": "stop",
         "structured": {"status": "blocked", "summary": "found the link",
                        "blocker": "Sign in to YouTube Studio in the browser tab",
                        "artifacts": []}},
        {"text": "ERRAND: done\nSUMMARY: uploaded and replied\nBLOCKER: none\n"
                 "ARTIFACTS: https://youtu.be/abc", "stop_reason": "stop", "structured": None},
    )
    source.mp.setattr(src, "run_prompt_in_session", runs)
    store.create("RSSC November upload", "Zoom mail from Nov 16")

    out = asyncio.run(src.execute(_item(1)))
    e = store.get(1)
    assert out["status"] == "success" and e["status"] == "blocked"
    assert e["blocker"].startswith("Sign in to YouTube")
    assert source.minted == [e["session_id"]] and e["briefed"] is True
    assert runs.calls[0]["session_id"] == e["session_id"]
    assert runs.calls[0]["final_schema"] is src.VERDICT_SCHEMA
    assert set(src.ERRAND_TOOLS) <= set(runs.calls[0]["extra_disallowed"])
    assert source.delivered[-1]["urgency"] == "high"
    assert "needs you" in source.delivered[-1]["title"]

    store.resume(1, "I'm signed in")
    asyncio.run(src.execute(_item(1)))
    e = store.get(1)
    assert e["status"] == "done" and e["artifacts"] == ["https://youtu.be/abc"]
    assert len(source.minted) == 1                       # no second session
    assert runs.calls[1]["session_id"] == runs.calls[0]["session_id"]
    assert "I'm signed in" in runs.calls[1]["prompt"] and "Goal:" not in runs.calls[1]["prompt"]
    assert source.delivered[-1]["title"].startswith("Errand done")
    assert source.delivered[-1]["urgency"] == "normal"


def test_a_run_cut_off_by_max_turns_is_continued_then_capped(source):
    src = source.src
    replies = [{"text": "", "stop_reason": "max_turns", "structured": None}] * 3
    runs = _Runs(*replies)
    source.mp.setattr(src, "run_prompt_in_session", runs)
    store.create("long")
    for _ in range(2):
        asyncio.run(src.execute(_item(1)))
        assert store.get(1)["status"] == "queued"
    assert "ran out of iterations" in runs.calls[1]["prompt"]
    out = asyncio.run(src.execute(_item(1)))
    assert out["status"] == "failed" and store.get(1)["status"] == "failed"
    assert source.delivered[-1]["title"].startswith("Errand failed")


def test_an_empty_engine_reply_is_spaced_not_hammered(source):
    src = source.src
    source.mp.setattr(src, "run_prompt_in_session",
                      _Runs({"text": "", "stop_reason": None, "structured": None}))
    store.create("x")
    asyncio.run(src.execute(_item(1)))
    e = store.get(1)
    assert e["status"] == "queued" and e["not_before"]
    assert store.due() == []


def test_a_landing_drain_releases_without_spending_the_run(source):
    src = source.src
    from workers.sources._common import DrainActive
    source.mp.setattr(src, "run_prompt_in_session", _Runs(DrainActive("landing")))
    store.create("x")
    out = asyncio.run(src.execute(_item(1)))
    e = store.get(1)
    assert out["status"] == "skipped" and e["status"] == "queued" and e["attempts"] == 0
    assert e["briefed"] is False                         # the goal was never posted


def test_a_turn_timeout_requeues_into_the_same_session(source):
    src = source.src
    from workers.sources._common import TurnTimeout
    runs = _Runs(TurnTimeout("too long", session_id="x"),
                 {"text": "ERRAND: done\nSUMMARY: ok", "stop_reason": "stop", "structured": None})
    source.mp.setattr(src, "run_prompt_in_session", runs)
    store.create("x")
    asyncio.run(src.execute(_item(1)))
    assert store.get(1)["status"] == "queued" and store.get(1)["briefed"] is True
    asyncio.run(src.execute(_item(1)))
    assert store.get(1)["status"] == "done"
    assert "wall clock" in runs.calls[1]["prompt"]


def test_a_cancelled_errand_is_skipped_and_a_mid_run_cancel_stands(source):
    src = source.src
    store.create("x")
    store.cancel(1)
    assert asyncio.run(src.execute(_item(1)))["status"] == "skipped"

    async def run_and_cancel(prompt, **kw):
        store.cancel(2)
        return {"text": "ERRAND: done\nSUMMARY: s", "stop_reason": "stop", "structured": None,
                "session_id": kw["session_id"]}

    source.mp.setattr(src, "run_prompt_in_session", run_and_cancel)
    store.create("y")
    out = asyncio.run(src.execute(_item(2)))
    assert out["status"] == "skipped" and store.get(2)["status"] == "cancelled"


def test_a_refused_tool_ends_blocked_naming_it(source):
    src = source.src
    source.mp.setattr(src, "grant_refusals", lambda sid, since: ["email_send"])
    source.mp.setattr(src, "run_prompt_in_session",
                      _Runs({"text": "I could not send it.", "stop_reason": "stop",
                             "structured": None}))
    store.create("reply-all")
    asyncio.run(src.execute(_item(1)))
    e = store.get(1)
    assert e["status"] == "blocked" and "email_send" in e["blocker"]
    assert "worker:errand:1" in e["blocker"]


def test_enqueue_if_due_queues_due_errands_and_reminds_stale_ones(source):
    src = source.src
    enqueued = []
    queue = SimpleNamespace(enqueue=lambda **kw: enqueued.append(kw) or len(enqueued),
                            has_live=lambda key: False)
    store.create("now")
    store.create("later", not_before="+1d")
    store.create("stuck")
    store.claim(3)
    store.finish(3, "blocked", blocker="decide which video")
    data = json.loads(store.store_path().read_text())
    data["errands"]["3"]["blocked_at"] = "2020-01-01T00:00:00+00:00"
    store.store_path().write_text(json.dumps(data))
    asyncio.run(src.enqueue_if_due(queue, {"priority": 25}))
    assert [(k["payload"], k["dedup_key"], k["priority"]) for k in enqueued] == [
        ({"errand_id": 1}, "errand:1", 25)]
    assert [d["title"].startswith("Still waiting") for d in source.delivered] == [True]
    asyncio.run(src.enqueue_if_due(queue, {}))
    assert len(source.delivered) == 1                    # one reminder, then it waits


def test_the_source_is_registered_with_a_config_block():
    from app.config import CONFIG
    from workers.sources import SOURCE_REGISTRY

    assert "errand" in SOURCE_REGISTRY
    block = CONFIG["workers"]["sources"]["errand"]
    assert block["enabled"] is True and block["max_inflight"] == 1
    assert block["max_turns"] <= CONFIG["agent"]["max_turns_ceiling_worker"]
    from workers.sources._common import turn_timeout_for
    assert turn_timeout_for("errand") == block["max_duration_seconds"] - 60


# ── the chat tools ───────────────────────────────────────────────────────

def _call(name, args, session="20261209_100000_iv0001"):
    from agent_mcp import _task_registry, errands as tools

    token = _task_registry.current_session_id.set(session)
    try:
        res = asyncio.run(tools.call_tool(name, args))
    finally:
        _task_registry.current_session_id.reset(token)
    return json.loads(res.content[0].text), res.is_error


def test_chat_tools_start_list_status_resume_cancel():
    out, err = _call("errand_start", {"goal": "Upload the recording", "context": "link"})
    assert not err and out["started"] and out["id"] == 1
    assert store.get(1)["created_from"] == "20261209_100000_iv0001"
    out, _ = _call("errand_list", {"status": "open"})
    assert [e["id"] for e in out["errands"]] == [1]
    out, _ = _call("errand_status", {"id": 1})
    assert out["scope"] == "worker:errand:1" and "events" in out
    out, err = _call("errand_resume", {"id": 1, "note": "use the second link"})
    assert not err and out["resumed"]
    out, err = _call("errand_cancel", {"id": 1})
    assert not err and out["was"] == "queued" and out["turn_stopped"] is False
    out, err = _call("errand_cancel", {"id": 1})
    assert err and "already cancelled" in out["error"]
    out, err = _call("errand_status", {"id": 9})
    assert err


def test_chat_tools_are_chat_only_and_the_reads_are_read_only():
    from agent_mcp import annotations as A, errands as tools

    names = {t.name for t in asyncio.run(tools.list_tools())}
    assert names == set(tools.TOOL_NAMES)
    assert names <= A.hidden_on_surface(A.SURFACE_WORKER)
    assert not names & A.hidden_on_surface(A.SURFACE_CHAT)
    assert {"errand_list", "errand_status"} <= A.READ_ONLY
    assert not {"errand_start", "errand_resume", "errand_cancel"} & A.READ_ONLY
    from agent_mcp import main
    assert tools in main.MODULES


# ── the routes ───────────────────────────────────────────────────────────

def test_mission_control_routes():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routers import errands as routes

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    store.create("x")
    assert [e["id"] for e in client.get("/api/errands?status=open").json()["errands"]] == [1]
    assert client.get("/api/errands/1").json()["scope"] == "worker:errand:1"
    assert client.get("/api/errands/2").status_code == 404
    store.claim(1)
    store.finish(1, "blocked", blocker="b")
    r = client.post("/api/errands/1/resume", json={"note": "done it"})
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert client.post("/api/errands/1/resume", json={}).status_code == 409
    r = client.post("/api/errands/1/cancel")
    assert r.status_code == 200 and r.json()["was"] == "queued"
    assert client.post("/api/errands/1/cancel").status_code == 409


def test_a_running_errand_whose_run_vanished_is_continued(source):
    src = source.src
    store.create("x")
    store.create("y")
    store.claim(1)
    store.claim(2)
    live = {"errand:2"}
    queue = SimpleNamespace(enqueue=lambda **kw: 1, has_live=lambda key: key in live)
    asyncio.run(src.enqueue_if_due(queue, {}))
    assert store.get(1)["status"] == "queued"          # orphaned by a restart
    assert store.get(2)["status"] == "running"         # still has its row
