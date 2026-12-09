"""Reply feedback: Alan's thumbs on one assistant reply, and the signals report.

The store (`usage.db` `reply_feedback`, `app.usage_store`), the route that is its
one writer (`/api/sessions/{id}/feedback`, `app/routers/sessions.py`), and
`eval/assistant_signals.py`, which reads it with the other weekly signals over
Alan's chat sessions only — plus the fitness entry `reply_approval`, whose value
must be no-value, never 0, when nothing was rated.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import usage_store
from app.routers import sessions as R

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

import assistant_signals as S  # noqa: E402

SID = "20261209_101010_iv1a2b"


def _msg(mid, role, text, **kw):
    return {"id": mid, "role": role, "content": [{"type": "text", "text": text}], **kw}


@pytest.fixture
def sessions_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "SESSIONS_DIR", tmp_path)
    (tmp_path / f"{SID}.json").write_text(json.dumps({
        "session_id": SID, "platform": "browser", "title": "Robot hands highlights",
        "messages": [
            _msg("u1", "user", "pull the transcript", turn_id="t1",
                 timestamp="2026-12-09T10:10:10"),
            _msg("msg_c1_tc", "assistant", "", turn_id="t1",
                 tool_calls=[{"id": "c1", "function": {"name": "Read", "arguments": "{}"}}]),
            _msg("a1", "assistant", "Highlights: 16 DoF.", turn_id="t1"),
        ]}))
    return tmp_path


@pytest.fixture
def client(sessions_dir):
    app = FastAPI()
    app.include_router(R.router)
    with TestClient(app) as c:
        yield c


# ── the store ────────────────────────────────────────────────────────────────

def test_a_second_thumb_replaces_the_first_and_none_clears_it():
    row = usage_store.set_reply_feedback(SID, "a1", "up", turn_id="t1", message_index=2)
    assert (row["rating"], row["turn_id"], row["message_index"]) == ("up", "t1", 2)
    row = usage_store.set_reply_feedback(SID, "a1", "down", note="  missed the cost  ")
    assert (row["rating"], row["note"], row["turn_id"]) == ("down", "missed the cost", "t1")
    assert list(usage_store.reply_feedback_for_session(SID)) == ["a1"]
    assert usage_store.set_reply_feedback(SID, "a1", None) is None
    assert usage_store.reply_feedback_for_session(SID) == {}
    with pytest.raises(ValueError):
        usage_store.set_reply_feedback(SID, "a1", "meh")


def test_the_read_only_reader_never_creates_the_table(tmp_path):
    db = tmp_path / "usage.db"
    import sqlite3
    sqlite3.connect(db).execute("CREATE TABLE usage (ts TEXT)").connection.commit()
    assert usage_store.read_reply_feedback_readonly(db) == []
    names = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master")}
    assert "reply_feedback" not in names
    assert usage_store.read_inner_voice_actions_readonly(db) == []


# ── the route ────────────────────────────────────────────────────────────────

def test_the_route_keys_a_thumb_to_the_saved_reply_and_its_turn(client):
    r = client.post(f"/api/sessions/{SID}/feedback",
                    json={"message_id": "a1", "rating": "down", "note": "wrong numbers"})
    assert r.status_code == 200, r.text
    fb = r.json()["feedback"]
    assert (fb["rating"], fb["turn_id"], fb["message_index"], fb["note"]) == (
        "down", "t1", 2, "wrong numbers")
    listed = client.get(f"/api/sessions/{SID}/feedback").json()["feedback"]
    assert listed["a1"]["rating"] == "down"
    assert client.post(f"/api/sessions/{SID}/feedback",
                       json={"message_id": "a1", "rating": None}).json()["feedback"] is None


def test_the_route_refuses_what_would_join_to_nothing(client):
    post = lambda body, sid=SID: client.post(f"/api/sessions/{sid}/feedback", json=body)  # noqa: E731
    assert post({"message_id": "live-123", "rating": "up"}).status_code == 409   # not saved yet
    assert post({"message_id": "msg_c1_tc", "rating": "up"}).status_code == 409  # a tool-call row
    assert post({"message_id": "u1", "rating": "up"}).status_code == 409         # Alan's own turn
    assert post({"message_id": "a1", "rating": "meh"}).status_code == 400
    assert post({"rating": "up"}).status_code == 400
    assert post({"message_id": "a1", "rating": "up"}, sid="nope_session").status_code == 404
    assert post({"message_id": "a1", "rating": "up"}, sid="..%2Fx").status_code in (400, 404)


# ── the signals report ───────────────────────────────────────────────────────

def test_same_task_reads_urls_first_then_words():
    yt = "pull the youtube transcript and give me the highlights https://www.youtube.com/watch?v="
    assert not S.same_task({"first": yt + "AAA", "title": "x"}, {"first": yt + "BBB", "title": "x"})[0]
    assert S.same_task({"first": yt + "AAA"}, {"first": "again " + yt + "AAA"})[0]
    assert S.same_task({"title": "RSSC November YouTube Upload", "first": "skill?"},
                       {"title": "Posting November RSSC Video to YouTube", "first": "lets post"})[0]
    assert not S.same_task({"title": "Calendar check", "first": "am I free"},
                           {"title": "Raven repo setup", "first": "clone this"})[0]


def test_reopened_looks_back_three_days_only():
    t = lambda d: datetime(2026, 12, d, 9)  # noqa: E731
    s = lambda i, d: {"id": i, "start": t(d), "title": "RSSC November upload", "first": "x"}  # noqa: E731
    pairs = S.reopened([s("a", 1), s("b", 3), s("c", 8)])
    assert [(p["session"], p["reopens"]) for p in pairs] == [("b", "a")]


def test_the_report_counts_only_human_sessions_and_human_turns(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()

    def write(name, platform, rows):
        (sessions / f"{name}.json").write_text(json.dumps(
            {"platform": platform, "title": name, "messages": rows}))
    human = [_msg("u1", "user", "find the zoom link", timestamp="2026-12-08T09:00:00"),
             _msg("u2", "user", "[INNER VOICE] stop", source="inner_voice_inject",
                  timestamp="2026-12-08T09:01:00"),
             _msg("u3", "user", "thanks", timestamp="2026-12-08T09:05:00"),
             _msg("a1", "assistant", "done")]
    write("20261208_090000_iv0001", "mission-control", human)
    write("20261208_090000_autonomy_ab12", "worker", human)     # a machine run
    write("20261208_090000_bench_cd34", "mission-control", human)  # four-part id
    write("20261208_090001_iv0002", "worker", human)            # worker platform
    write("20261101_090000_iv0003", "browser",                   # before the window
          [_msg("o1", "user", "old", timestamp="2026-11-01T09:00:00")])
    db = tmp_path / "usage.db"
    monkeypatch.setattr(usage_store, "DB_PATH", db)
    usage_store.record_usage(session_id="20261208_090000_iv0001", model="m",
                             input_tokens=1, output_tokens=1, stop_reason="cancelled")
    usage_store.record_usage(session_id="20261208_090000_autonomy_ab12", model="m",
                             input_tokens=1, output_tokens=1, stop_reason="cancelled")
    usage_store.record_inner_voice_observation("20261208_090000_iv0001", "t", 1,
                                               "tool_call", "inject")
    usage_store.set_reply_feedback("20261208_090000_iv0001", "a1", "up")
    usage_store.set_reply_feedback("20261208_090000_autonomy_ab12", "a1", "down")

    report = S.collect("2026-12-01", sessions_dir=sessions, db_path=db)
    t = report["totals"]
    assert (t["sessions"], t["user_turns"], t["iv_injects"], t["thumbs_up"], t["thumbs_down"]) == (
        1, 2, 1, 1, 0)
    assert t["cancelled_turns"] == 1
    assert t["iv_injects_per_user_turn"] == 0.5
    assert report["reply_approval"] == {"rated": 1, "up": 1, "down": 0, "rate": 1.0}


def test_nothing_rated_is_no_value_in_the_fitness_reader_never_zero(tmp_path):
    from scripts.automod import fitness as F
    bench = next(b for b in F.load_manifest() if b.name == "reply_approval")
    assert bench.engine is False and bench.read["n"] == "reply_approval.rated"
    empty = S.build_report([], [], [], [], since="2026-12-01")
    assert empty["reply_approval"]["rate"] is None
    assert F.read_value(bench, empty)["status"] == "no-value"
    rated = S.build_report([{"id": "s", "start": datetime(2026, 12, 8), "title": "",
                             "first": "", "user_turns": []}], [], [],
                           [{"session_id": "s", "rating": "up", "updated_at": "2026-12-08T10:00:00"},
                            {"session_id": "s", "rating": "down", "updated_at": "2026-12-08T10:00:00"}],
                           since="2026-12-01")
    got = F.read_value(bench, rated)
    assert (got["value"], got["n"], got["k"]) == (0.5, 2, 1)


def test_the_report_cli_writes_its_out_file(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "collect", lambda since, include_gz=False: S.build_report(
        [], [], [], [], since=since))
    out = tmp_path / "sig.json"
    assert S.main(["--since", "2026-12-01", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["reply_approval"]["rated"] == 0
