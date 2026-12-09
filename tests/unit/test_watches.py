"""Topic watches: the registry (`app/watches.py`), the `watch` worker source and
its tools. No engine, no network, no live vault: the session is a stub that
writes a real transcript file, the vault is a tmp dir behind `vault_write`'s own
handler, and delivery is muted (`LLOYD_DELIVERY=0`) with a tmp journal."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import delivery
from app import paths as app_paths
from app import watches as W

UTC = timezone.utc
T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A scratch registry, sessions dir, vault and delivery journal."""
    from agent_mcp import vault as VT
    from app import atomic_io

    monkeypatch.setattr(app_paths, "WATCHES_DB", tmp_path / "watches" / "watches.db")
    monkeypatch.setattr(W, "_STORE", None)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(app_paths, "SESSIONS_DIR", sessions)
    vault = tmp_path / "vault"
    vault.mkdir()
    audit = vault / "memory" / "audit"
    monkeypatch.setattr(VT, "VAULT", vault)
    monkeypatch.setattr(VT, "AUDIT_LOG_DIR", audit)
    monkeypatch.setattr(VT, "AUDIT_LOG_FILE", audit / "writes.jsonl")
    monkeypatch.setattr(app_paths, "VAULT_ROOT", vault)
    monkeypatch.setattr(atomic_io, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(atomic_io, "SCRATCH_DIR", tmp_path / "locks" / "tmp")
    monkeypatch.setenv(delivery.JOURNAL_ENV, str(tmp_path / "d" / "deliveries.jsonl"))
    monkeypatch.setenv("LLOYD_NEXT_SESSION_NOTES", str(tmp_path / "notes.json"))
    monkeypatch.setenv("LLOYD_DELIVERY", "0")
    monkeypatch.setattr(delivery, "phone_configured", lambda: False)
    monkeypatch.setattr(delivery, "presence", lambda now=None, **k: "desk")
    return SimpleNamespace(tmp=tmp_path, sessions=sessions, vault=vault,
                           store=W.store())


# ── normalisation and parsing ────────────────────────────────────────────────

@pytest.mark.parametrize("a,b", [
    ("https://www.Example.com/a/?utm_source=x#top", "http://example.com/a"),
    ("https://example.com/a?b=2&a=1", "https://example.com/a?a=1&b=2"),
    ("https://example.com/a.", "https://example.com/a"),
])
def test_one_page_spelled_two_ways_is_one_key(a, b):
    assert W.normalize_url(a) == W.normalize_url(b) != ""


def test_non_http_is_no_key():
    assert W.normalize_url("ftp://x.com/a") == ""
    assert W.normalize_url("not a url") == ""


def test_generic_titles_are_not_deduped_on():
    assert W.title_key("Release notes") == ""
    assert W.title_key("NVIDIA releases GR00T N2 foundation model") != ""


@pytest.mark.parametrize("text,expected", [
    ("daily", ("daily", 24)), ("weekly", ("weekly", 168)), ("every 6h", ("every 6h", 6)),
    ("12 hours", ("every 12h", 12)), ("hourly", ("every 1h", 1)), ("24h", ("daily", 24)),
])
def test_cadence(text, expected):
    assert W.parse_cadence(text) == expected


def test_bad_cadence_is_refused():
    with pytest.raises(W.WatchError):
        W.parse_cadence("fortnightly-ish")


def test_until_defaults_spans_dates_and_the_clamp():
    assert W.parse_until(None, now=T0) == T0 + timedelta(days=30)
    assert W.parse_until("2w", now=T0) == T0 + timedelta(days=14)
    assert W.parse_until("in 3 months", now=T0) == T0 + timedelta(days=90)
    assert W.parse_until("2030-01-01", now=T0) == T0 + timedelta(days=180)
    day = W.parse_until("2026-12-20", now=T0, tz=UTC)
    assert day == datetime(2026, 12, 20, 23, 59, tzinfo=UTC)
    with pytest.raises(W.WatchError):
        W.parse_until("2026-01-01", now=T0)


def test_run_at():
    assert W.parse_run_at("6:30") == "06:30"
    assert W.parse_run_at("7pm") == "19:00"
    with pytest.raises(W.WatchError):
        W.parse_run_at("25:00")


# ── the registry ─────────────────────────────────────────────────────────────

def test_create_derives_queries_and_brief_and_refuses_a_duplicate(env):
    w = env.store.create("GR00T N2", now=T0)
    assert w["kind"] == "topic" and w["status"] == "active" and w["notify"] == "note"
    assert w["queries"][0] == '"GR00T N2"' and len(w["queries"]) == 3
    assert "GR00T N2" in w["brief"]
    assert W.parse_iso(w["until"]) == T0 + timedelta(days=30)
    with pytest.raises(W.WatchError, match="already covers"):
        env.store.create("gr00t  n2", now=T0)


def test_page_watch_needs_a_url(env):
    with pytest.raises(W.WatchError):
        env.store.create("NVIDIA blog", kind="page", now=T0)
    w = env.store.create("NVIDIA blog", kind="page", urls=["https://blogs.nvidia.com/"],
                         now=T0)
    assert w["kind"] == "page" and w["urls"] == ["https://blogs.nvidia.com/"]


def test_max_active_is_a_refusal(env, monkeypatch):
    monkeypatch.setitem(W.DEFAULTS, "max_active", 2)
    monkeypatch.setattr(W, "config", lambda: dict(W.DEFAULTS))
    env.store.create("one", now=T0)
    env.store.create("two", now=T0)
    with pytest.raises(W.WatchError, match="max_active"):
        env.store.create("three", now=T0)


def test_extend_revives_an_expired_watch_and_stop_ends_it(env):
    w = env.store.create("Qwen4 Flash", until="2d", now=T0)
    expired = env.store.expire_due(now=T0 + timedelta(days=3))
    assert [x["id"] for x in expired] == [w["id"]]
    assert env.store.get(w["id"])["status"] == "expired"
    with pytest.raises(W.WatchError, match="new `until`"):
        env.store.update(w["id"], status="active", now=T0 + timedelta(days=3))
    back = env.store.update(w["id"], until="30d", now=T0 + timedelta(days=3))
    assert back["status"] == "active" and back["ended_at"] is None
    assert env.store.stop(w["id"])["status"] == "stopped"
    assert env.store.expire_due(now=T0 + timedelta(days=90)) == []


# ── scheduling ───────────────────────────────────────────────────────────────

def test_daily_slot_first_run_at_once_then_at_run_at(env):
    w = env.store.create("JEPA", run_at="06:30", now=T0)
    assert W.is_due(w, now=T0, tz=UTC)                      # never run: at once
    env.store.record_run(w["id"], started_at=T0, status="ok", now=T0)
    w = env.store.get(w["id"])
    assert not W.is_due(w, now=T0 + timedelta(hours=6), tz=UTC)
    nxt = W.next_due_at(w, now=T0, tz=UTC)
    assert nxt == datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    assert W.is_due(w, now=datetime(2026, 12, 10, 6, 31, tzinfo=UTC), tz=UTC)


def test_hourly_cadence_and_run_now(env):
    w = env.store.create("vllm releases", cadence="every 6h", now=T0)
    env.store.record_run(w["id"], started_at=T0, status="ok", now=T0)
    w = env.store.get(w["id"])
    assert not W.is_due(w, now=T0 + timedelta(hours=5), tz=UTC)
    assert W.is_due(w, now=T0 + timedelta(hours=6), tz=UTC)
    w = env.store.request_run(w["id"], now=T0 + timedelta(hours=1))
    assert W.is_due(w, now=T0 + timedelta(hours=1), tz=UTC)


def test_failures_back_off_and_the_third_forfeits_the_cycle(env):
    w = env.store.create("flaky", now=T0)
    env.store.record_run(w["id"], started_at=T0, status="failed", error="x", now=T0)
    w = env.store.get(w["id"])
    assert w["failures"] == 1 and w["last_run_at"] is None
    assert not W.is_due(w, now=T0 + timedelta(minutes=30), tz=UTC)
    assert W.is_due(w, now=T0 + timedelta(minutes=61), tz=UTC)
    for _ in range(2):
        env.store.record_run(w["id"], started_at=T0, status="failed", error="x", now=T0)
    w = env.store.get(w["id"])
    assert w["failures"] == 0 and w["last_run_at"] is not None   # cycle forfeited


def test_expired_watch_is_never_due(env):
    w = env.store.create("short", until="1d", now=T0)
    assert not W.is_due(w, now=T0 + timedelta(days=2), tz=UTC)


# ── grounding and filtering ──────────────────────────────────────────────────

def _transcript(sessions: Path, sid: str, *, spill_text: str = "") -> None:
    spill_dir = sessions / f"{sid}.tool-results"
    spill_dir.mkdir(exist_ok=True)
    spill = spill_dir / "c2.txt"
    spill.write_text(spill_text or json.dumps({
        "final_url": "https://nvidianews.nvidia.com/news/groot-n2",
        "content": "See [the paper](https://arxiv.org/abs/2612.00001) for details."}))
    search = json.dumps({"results": [
        {"rank": 1, "title": "GR00T N2", "url": "https://www.example.com/groot?utm_source=x",
         "snippet": "..."}]})
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "prompt mentions https://planted.example/x"}]},
        {"role": "assistant", "content": [], "tool_calls": [
            {"id": "c1", "function": {"name": "http_search",
                                      "arguments": json.dumps({"query": "GR00T N2"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": search}]},
        {"role": "assistant", "content": [], "tool_calls": [
            {"id": "c2", "function": {"name": "http_fetch",
                                      "arguments": json.dumps({"url": "https://nvidianews.nvidia.com/news/groot-n2"})}}]},
        {"role": "tool", "tool_call_id": "c2",
         "content": [{"type": "text", "text": f"<persisted-output>\nOutput too large. Full output saved to: {spill}\nPreview (2000 chars):\n..."}],
         "stats": {"persisted_path": str(spill)}},
        {"role": "assistant", "content": [], "tool_calls": [
            {"id": "c3", "function": {"name": "http_fetch",
                                      "arguments": json.dumps({"url": "https://gone.example/404"})}}]},
        {"role": "tool", "tool_call_id": "c3",
         "content": [{"type": "text", "text": '{"error": "HTTP 404 https://gone.example/404"}'}],
         "stats": {"is_error": True}},
        {"role": "assistant", "content": [{"type": "text", "text": "I recall https://memory.example/item"}]},
    ]
    (sessions / f"{sid}.json").write_text(json.dumps({"session_id": sid, "messages": msgs}))


def test_grounded_urls_come_only_from_search_and_fetch_results(env):
    _transcript(env.sessions, "s1")
    got = W.grounded_urls("s1", env.sessions)
    assert "example.com/groot" in got                       # search result, normalised
    assert "nvidianews.nvidia.com/news/groot-n2" in got     # fetched url and final_url
    assert "arxiv.org/abs/2612.00001" in got                # a link the fetched page held
    assert "gone.example/404" not in got                    # errored fetch: not seen
    assert "planted.example/x" not in got                   # the prompt is not evidence
    assert "memory.example/item" not in got                 # nor the model's own text


def test_filter_items_keeps_grounded_new_items_and_says_why_it_dropped_the_rest(env):
    grounded = {"example.com/groot", "arxiv.org/abs/2612.00001", "example.com/b"}
    seen = {f"u:{W.normalize_url('https://example.com/b')}"}
    items = [
        {"title": "NVIDIA ships GR00T N2 open weights", "url": "https://example.com/groot"},
        {"title": "Remembered thing", "url": "https://memory.example/item"},
        {"title": "Old news", "url": "https://example.com/b"},
        {"title": "NVIDIA ships GR00T N2 open weights", "url": "https://arxiv.org/abs/2612.00001"},
        {"title": "No link", "url": ""},
    ]
    kept, dropped = W.filter_items(items, seen=seen, grounded=grounded)
    assert [k["url"] for k in kept] == ["https://example.com/groot"]
    assert [d["reason"] for d in dropped] == ["ungrounded", "seen", "duplicate", "no_url"]


def test_an_empty_grounded_set_grounds_nothing(env):
    kept, dropped = W.filter_items([{"title": "x", "url": "https://a.example/1"}],
                                   seen=set(), grounded=set())
    assert kept == [] and dropped[0]["reason"] == "ungrounded"


# ── the source, end to end with a stub session ───────────────────────────────

def _fake_session(env, monkeypatch, structured, *, text=""):
    from workers.sources import watch as S
    calls = []

    async def fake(prompt, **kw):
        calls.append({"prompt": prompt, **kw})
        _transcript(env.sessions, "sess1")
        return {"text": text, "session_id": "sess1", "stop_reason": "stop",
                "num_turns": 5, "structured": structured, "structured_error": ""}

    monkeypatch.setattr(S, "run_prompt_in_session", fake)
    return calls


def _item(item_id=1, payload=None):
    return SimpleNamespace(id=item_id, payload=payload or {}, kind="topic")


def test_a_topic_run_keeps_grounded_items_writes_one_section_and_delivers(env, monkeypatch):
    from workers.sources import watch as S
    w = env.store.create("GR00T N2", notify="desk", now=T0)
    calls = _fake_session(env, monkeypatch, {
        "new_items": [
            {"title": "NVIDIA ships GR00T N2 open weights", "url": "https://example.com/groot",
             "date": "2026-12-08", "source": "NVIDIA", "why_it_matters": "New VLA weights."},
            {"title": "A thing from memory", "url": "https://memory.example/item",
             "date": "", "source": "", "why_it_matters": ""}],
        "summary": "One release.", "searched": ['"GR00T N2"']})
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"], "max_turns": 7})))
    assert out["status"] == "success", out
    assert out["meta"]["n_new"] == 1 and out["meta"]["dropped_reasons"] == {"ungrounded": 1}
    # The turn was a visible session with the declared deny floor and the schema.
    kw = calls[0]
    assert kw["source"] == "watch" and kw["max_turns"] == 7
    assert kw["final_schema"] is S.RESULT_SCHEMA and "vault_write" in kw["extra_disallowed"]
    assert "GR00T N2" in kw["prompt"] and "WATCH_RESULT:" in kw["prompt"]
    # One dated section in the vault note, through vault_write's handler.
    note = env.vault / "knowledge" / "watches" / "gr00t-n2.md"
    text = note.read_text()
    assert text.startswith("---\ntype: notes\n") and text.count("\n## ") == 1
    assert "https://example.com/groot" in text and "memory.example" not in text
    # Seen now holds it, so the same answer next run is dropped as seen.
    assert f"u:example.com/groot" in env.store.seen_keys(w["id"])
    rows = delivery.recent()
    assert rows[0]["title"] == "GR00T N2: 1 new" and rows[0]["urgency"] == "normal"
    assert rows[0]["key"].startswith(f"watch:{w['id']}:")

    # Second run, same answer: nothing new, no second section, no delivery.
    env.store.request_run(w["id"])
    out2 = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    assert out2["meta"]["n_new"] == 0 and out2["meta"]["dropped_reasons"]["seen"] == 1
    assert note.read_text().count("\n## ") == 1
    assert len(delivery.recent()) == 1


def test_the_regex_block_is_the_fallback_and_no_result_is_a_failed_run(env, monkeypatch):
    from workers.sources import watch as S
    w = env.store.create("JEPA", now=T0)
    block = ('done.\nWATCH_RESULT: {"new_items": [], "summary": "quiet week", '
             '"searched": ["JEPA"]}')
    _fake_session(env, monkeypatch, None, text=block)
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    assert out["status"] == "success" and out["meta"]["verdict_source"] == "regex"
    assert not (env.vault / "knowledge" / "watches").exists()

    env.store.request_run(w["id"])
    _fake_session(env, monkeypatch, None, text="I ran out of room")
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    assert out["status"] == "failed"
    assert env.store.get(w["id"])["failures"] == 1


def test_a_stopped_watch_is_skipped(env):
    from workers.sources import watch as S
    w = env.store.create("gone", now=T0)
    env.store.stop(w["id"])
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    assert out["status"] == "skipped"


def test_tick_enqueues_due_watches_once_and_ends_lapsed_ones(env, monkeypatch):
    from workers.queue import WorkQueue
    from workers.sources import watch as S
    q = WorkQueue(env.tmp / "workers.db")
    a = env.store.create("alpha topic", now=W.utcnow())
    b = env.store.create("beta topic", until="1d", now=W.utcnow() - timedelta(days=2))
    assert S._tick(q, {}) == 1
    assert S._tick(q, {}) == 0                              # coalesced on watch:<id>
    assert env.store.get(b["id"])["status"] == "expired"
    rows = delivery.recent()
    assert rows[0]["title"] == "Watch 'beta topic' ended" and rows[0]["urgency"] == "low"
    assert q.has_live(f"watch:{a['id']}")


def test_tick_respects_the_daily_cap(env):
    from workers.queue import WorkQueue
    from workers.sources import watch as S
    q = WorkQueue(env.tmp / "workers.db")
    env.store.create("one topic", now=W.utcnow())
    env.store.create("two topic", now=W.utcnow())
    assert S._tick(q, {"daily_max_runs": 1}) == 1


# ── page watches ─────────────────────────────────────────────────────────────

def test_a_page_watch_runs_a_session_only_when_the_page_changed(env, monkeypatch):
    from app import autonomy_monitor as M
    from workers.sources import watch as S
    page = {"body": "<html><body><p>Version 1.0 released.</p></body></html>"}
    monkeypatch.setattr(M, "fetch_url_sync", lambda url, **k: (True, page["body"]))
    w = env.store.create("vLLM releases page", kind="page",
                         urls=["https://github.com/vllm-project/vllm/releases"], now=T0)
    calls = []

    async def fake(prompt, **kw):
        calls.append(prompt)
        return {"text": "", "session_id": "p1", "stop_reason": "stop", "num_turns": 1,
                "structured": {"meaningful": True, "summary": "1.1 is out.",
                               "highlights": ["Version 1.1 released"]},
                "structured_error": ""}

    monkeypatch.setattr(S, "run_prompt_in_session", fake)
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))   # baseline
    assert out["status"] == "success" and calls == []
    env.store.request_run(w["id"])
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))   # unchanged
    assert "no_change" in out["summary"] and calls == []
    page["body"] = "<html><body><p>Version 1.1 released.</p></body></html>"
    env.store.request_run(w["id"])
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))   # changed
    assert len(calls) == 1 and "1.1" in calls[0]
    assert out["meta"]["meaningful"] is True
    assert delivery.recent()[0]["title"] == "vLLM releases page: page changed"
    note = env.vault / "knowledge" / "watches" / "vllm-releases-page.md"
    assert "Version 1.1 released" in note.read_text()


def test_a_failed_page_session_keeps_the_old_hash_so_the_change_is_seen_again(env, monkeypatch):
    from app import autonomy_monitor as M
    from workers.sources import watch as S
    page = {"body": "alpha"}
    monkeypatch.setattr(M, "fetch_url_sync", lambda url, **k: (True, page["body"]))
    w = env.store.create("plain page", kind="page", urls=["https://example.com/p"], now=T0)
    asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    before = env.store.page_state(w["id"], "https://example.com/p")["hash"]

    async def broken(prompt, **kw):
        return {"text": "", "session_id": "p2", "stop_reason": None, "num_turns": 0,
                "structured": None, "structured_error": "skipped"}

    monkeypatch.setattr(S, "run_prompt_in_session", broken)
    page["body"] = "beta"
    env.store.request_run(w["id"])
    out = asyncio.run(S.execute(_item(payload={"watch_id": w["id"]})))
    assert out["status"] == "failed"
    assert env.store.page_state(w["id"], "https://example.com/p")["hash"] == before


# ── tools and CLI ────────────────────────────────────────────────────────────

def _call(name, args):
    from agent_mcp import watches as T
    res = asyncio.run(T.call_tool(name, args))
    return json.loads(res.content[0].text), res.is_error


def test_tools_create_list_update_report_stop(env):
    from agent_mcp import watches as T
    names = {t.name for t in asyncio.run(T.list_tools())}
    assert names == {"watch_create", "watch_list", "watch_update", "watch_stop",
                     "watch_run_now", "watch_report"}
    out, err = _call("watch_create", {"topic": "Qwen4 Flash", "until": "60d",
                                      "queries": ["Qwen4 Flash", "Qwen4-Flash release"]})
    assert not err and out["created"]["queries"] == ["Qwen4 Flash", "Qwen4-Flash release"]
    wid = out["created"]["id"]
    out, err = _call("watch_create", {"topic": "qwen4 flash"})
    assert err and "already covers" in out["error"]
    out, _ = _call("watch_list", {})
    assert [x["id"] for x in out["watches"]] == [wid]
    out, _ = _call("watch_update", {"id": wid, "notify": "phone", "status": "paused"})
    assert out["updated"]["notify"] == "phone" and out["updated"]["status"] == "paused"
    out, _ = _call("watch_report", {"id": wid})
    assert out["runs"] == []
    out, _ = _call("watch_stop", {"id": wid})
    assert out["stopped"]["status"] == "stopped"
    out, err = _call("watch_run_now", {"id": wid})
    assert err and "not active" in out["error"]


def test_the_surface_and_annotations():
    from agent_mcp import annotations as A
    assert {"watch_list", "watch_report"} <= A.READ_ONLY
    assert {"watch_create", "watch_update", "watch_stop", "watch_run_now"} <= A.CHAT_ONLY
    assert not ({"watch_list", "watch_report"} & A.CHAT_ONLY)


def test_the_source_declares_a_web_only_envelope():
    from app.harness import capabilities as caps
    from workers.sources import SOURCE_REGISTRY
    assert "watch" in SOURCE_REGISTRY
    env_ = caps.envelope_for("watch")
    assert set(env_) == {"http_search", "http_fetch", "Scratchpad", "recall_observation"}
    assert "watch" in caps.UNTRUSTED_INGEST_SOURCES


def test_cli_add_list_run_now_stop(env, capsys):
    assert W.main(["add", "Yann LeCun JEPA", "--query", "JEPA LeCun", "--until", "90d",
                   "--brief", "New JEPA papers or code"]) == 0
    made = json.loads(capsys.readouterr().out)
    assert made["queries"] == ["JEPA LeCun"] and made["cadence"] == "daily"
    assert W.main(["run-now", str(made["id"])]) == 0
    assert json.loads(capsys.readouterr().out)["next_due_at"]
    assert W.main(["list"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert W.main(["stop", "yann-lecun-jepa"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"
    assert W.main(["add", "x", "--cadence", "sometimes"]) == 2
