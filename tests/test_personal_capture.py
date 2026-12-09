"""The post-chat commitments/people pass (`app/personal_capture.py`): grounded
or dropped, dated by the message that said it, deduped, and run over the same
window the fact pass reads. No engine is ever called: the model is injected."""

from __future__ import annotations

import asyncio
import json

import pytest

from app import personal_capture as pc
from app import personal_store as ps


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setenv(ps.DB_ENV, str(tmp_path / "personal.sqlite"))
    pc._done.clear()


def _msg(role, text, ts, **kw):
    return dict({"role": role, "content": [{"type": "text", "text": text}], "timestamp": ts}, **kw)


# Friday 2026-12-04 morning, Pacific (naive, the way session rows are stamped).
WINDOW = [
    _msg("user", "Ugh, I still owe Dani that budget spreadsheet. I'll send Dani the file "
                 "tomorrow, promise.", "2026-12-04T09:15:00"),
    _msg("assistant", "Noted. Anything else?", "2026-12-04T09:15:20"),
    _msg("user", "[INNER VOICE] remind me to renew the domain by Friday", "2026-12-04T09:16:00",
         source="inner_voice_inject"),
    _msg("user", "Lloyd, follow up on the RMA next week. Also my sister Dani's birthday is "
                 "December 12.", "2026-12-04T09:17:00"),
    _msg("assistant", "I'll follow up on the RMA on Monday.", "2026-12-04T09:17:30"),
]


def _proposal():
    return {
        "commitments": [
            {"text": "Send Dani the budget spreadsheet", "owner": "alan", "counterparty": "Dani",
             "due_text": "tomorrow", "due_date": "2026-12-10",          # model miscounted
             "evidence": "I'll send Dani the file tomorrow"},
            {"text": "Follow up on the RMA", "owner": "lloyd", "counterparty": "",
             "due_text": "next week", "due_date": "", "evidence": "follow up on the RMA next week"},
            {"text": "Renew the domain", "owner": "alan", "counterparty": "",
             "due_text": "Friday", "due_date": "",                   # quote from a machine row
             "evidence": "remind me to renew the domain by Friday"},
            {"text": "Buy a new desk", "owner": "alan", "counterparty": "",
             "due_text": "", "due_date": "", "evidence": "I will buy a new desk"},   # invented
        ],
        "people": [
            {"name": "Dani", "relation": "sister", "birthday": "12-12", "note": "",
             "evidence": "my sister Dani's birthday is December 12"},
            {"name": "Sam", "relation": "coworker", "birthday": "", "note": "",
             "evidence": "follow up on the RMA next week"},             # name not in the quote
        ],
    }


def test_select_keeps_only_verbatim_quotes_and_dates_by_the_message():
    rows = pc.window_messages(WINDOW, 0, len(WINDOW))
    assert [r["idx"] for r in rows] == [0, 1, 3, 4], "the inner-voice row is not quotable"
    out = pc.select(_proposal(), rows)
    texts = [c["text"] for c in out["commitments"]]
    assert texts == ["Send Dani the budget spreadsheet", "Follow up on the RMA"]
    first, second = out["commitments"]
    assert (first["due"], first["due_how"]) == ("2026-12-05", "phrase"), \
        "tomorrow from Friday 12-04, not the model's 12-10"
    assert second["due"] == "2026-12-07" and second["owner"] == "lloyd"
    assert [p["name"] for p in out["people"]] == ["Dani"]
    assert out["people"][0]["birthday"] == "12-12"
    whys = sorted((d["kind"], d["text"]) for d in out["dropped"])
    assert ("commitment", "Renew the domain") in whys
    assert ("commitment", "Buy a new desk") in whys
    assert ("person", "Sam") in whys


def test_whitespace_and_curly_quotes_still_ground_but_a_paraphrase_does_not():
    rows = pc.window_messages(WINDOW, 0, len(WINDOW))
    assert pc.ground("I’ll   send Dani the file\ntomorrow", rows)["idx"] == 0
    assert pc.ground("I will send Dani the file tomorrow", rows) is None
    assert pc.ground("Dani", rows) is None, "too short to be evidence"


def test_a_birthday_whose_day_is_not_in_the_quote_is_not_kept():
    rows = pc.window_messages(WINDOW, 0, len(WINDOW))
    out = pc.select({"commitments": [], "people": [
        {"name": "Dani", "relation": "sister", "birthday": "12-13", "note": "",
         "evidence": "my sister Dani's birthday is December 12"}]}, rows)
    assert out["people"][0]["birthday"] is None
    assert any(d["kind"] == "birthday" for d in out["dropped"])


def test_the_models_date_is_used_only_when_the_phrase_does_not_parse_and_is_plausible():
    row = {"at": ps.parse_instant("2026-12-04T09:00:00"), "idx": 0}
    tz = ps.zone()
    assert pc._due_from({"due_text": "after the holidays", "due_date": "2026-12-28"}, row, tz) \
        == ("2026-12-28", "model")
    assert pc._due_from({"due_text": "", "due_date": "2019-01-01"}, row, tz) == (None, "implausible")
    assert pc._due_from({"due_text": "", "due_date": ""}, row, tz) == (None, "none")


def test_capture_window_writes_dedupes_and_journals():
    ps.add_commitment("send Dani the budget spreadsheet", counterparty="Dani")   # already open
    rep = pc.capture_window("20261204_091500_abc123", WINDOW, 0, len(WINDOW),
                            call=lambda transcript: _proposal())
    assert rep["status"] == "ok"
    assert (rep["proposed_c"], rep["written_c"], rep["duplicates"], rep["people"]) == (4, 1, 1, 1)
    rma = [c for c in ps.list_commitments() if "RMA" in c["text"]][0]
    assert rma["source"] == "capture" and rma["source_session"] == "20261204_091500_abc123"
    assert rma["evidence"] == "follow up on the RMA next week"
    assert ps.get_person("Dani")["birthday"] == "12-12"
    rows = [json.loads(ln) for ln in pc.journal_path().read_text().splitlines()]
    assert rows[-1]["written_c"] == 1 and len(rows[-1]["dropped"]) == 3
    again = pc.capture_window("20261204_091500_abc123", WINDOW, 0, len(WINDOW),
                              call=lambda t: pytest.fail("a finished window is not asked twice"))
    assert again["status"] == "already-run"


def test_the_transcript_carries_each_messages_local_time():
    rows = pc.window_messages(WINDOW, 0, len(WINDOW))
    text = pc.render_transcript(rows)
    assert text.splitlines()[0].startswith("[Fri 2026-12-04 09:15] ALAN: Ugh")
    assert "INNER VOICE" not in text


def test_muted_under_test_and_off_by_switch(monkeypatch):
    assert pc.capture_window("s", WINDOW, 0, 5)["status"] == "muted"     # conftest's env
    monkeypatch.setattr(pc, "_cfg", lambda: {"enabled": False})
    assert pc.capture_window("s", WINDOW, 0, 5, call=lambda t: {})["status"] == "disabled"


def test_call_model_sends_the_schema_and_falls_back_to_the_llamacpp_spelling(monkeypatch):
    import urllib.error
    import app.secondary_models as sm
    monkeypatch.setattr(sm, "_endpoint", lambda job: ("http://engine.invalid/v1/chat/completions", "m"))
    sent = []

    def post(url, payload, timeout):
        sent.append(payload)
        if "response_format" in payload:
            raise urllib.error.HTTPError(url, 400, "bad", {}, None)
        return {"choices": [{"message": {"content": json.dumps({"commitments": [], "people": []})}}]}

    assert pc.call_model("ALAN: hi", post=post) == {"commitments": [], "people": []}
    assert sent[0]["response_format"]["json_schema"]["schema"] is pc.SCHEMA
    assert sent[1]["json_schema"] is pc.SCHEMA
    assert pc.call_model("x", post=lambda *a: (_ for _ in ()).throw(OSError("down"))) is None


def test_post_capture_runs_the_pass_over_the_fact_window(tmp_path, monkeypatch):
    """The pass reads exactly `watermark..covered` — the slice the fact pass read —
    and a pass that raises costs neither the facts nor the watermark."""
    from app import post_capture

    sid = "20261204_091500_win001"
    monkeypatch.setattr(post_capture, "SESSIONS_DIR", tmp_path)
    data = {"platform": "mission-control", "created_at": "2026-12-04T09:15:00-08:00",
            "messages": WINDOW + [_msg("user", "thanks, that is all for today", "2026-12-04T09:18:00")]}
    (tmp_path / f"{sid}.json").write_text(json.dumps(data))
    monkeypatch.setattr(post_capture, "_sync_secondary_fact_extraction", lambda t: [])

    async def _mutate(session_id, fn):
        d = json.loads((tmp_path / f"{session_id}.json").read_text())
        fn(d)
        (tmp_path / f"{session_id}.json").write_text(json.dumps(d))
    monkeypatch.setattr(post_capture, "mutate_session", _mutate)

    seen = []

    def _capture(session_id, messages, start, end, created_at=None, call=None):
        seen.append((session_id, start, end, created_at))
        raise RuntimeError("boom")
    monkeypatch.setattr(pc, "capture_window", _capture)

    asyncio.run(post_capture._extract_facts_past_watermark(sid))
    assert seen == [(sid, 0, len(data["messages"]), data["created_at"])]
    stamped = json.loads((tmp_path / f"{sid}.json").read_text())
    assert stamped[post_capture.FACT_WATERMARK_KEY] == len(data["messages"])
