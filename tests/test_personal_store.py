"""The personal store (`app/personal_store.py`) and the deadline resolver
(`app/personal_dates.py`): one writer, UTC instants, Alan's-zone days."""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import personal_store as ps
from app.personal_dates import resolve

LA = ZoneInfo("America/Los_Angeles")


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    path = tmp_path / "personal.sqlite"
    monkeypatch.setenv(ps.DB_ENV, str(path))
    return path


def test_the_store_lives_under_the_data_root_and_is_created_on_first_write(tmp_path, monkeypatch):
    from app import paths
    monkeypatch.delenv(ps.DB_ENV)
    assert ps.db_path() == paths.PERSONAL_DB
    assert str(paths.PERSONAL_DB).startswith(str(paths.DATA_ROOT))
    monkeypatch.setenv(ps.DB_ENV, str(tmp_path / "x" / "p.sqlite"))
    assert not ps.exists()
    ps.add_commitment("renew the domain")
    assert ps.exists()


def test_date_only_due_is_the_end_of_alans_day_and_a_naive_time_is_his_zone():
    due, has_time = ps.normalize_due("2026-12-11")
    assert has_time is False
    assert datetime.fromisoformat(due).astimezone(LA) == datetime(2026, 12, 11, 23, 59, 59, tzinfo=LA)
    due, has_time = ps.normalize_due("2026-12-11T15:00")
    assert has_time is True
    assert datetime.fromisoformat(due) == datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc)
    assert ps.normalize_due("") == (None, False)
    with pytest.raises(ValueError):
        ps.normalize_due("next friday-ish")


def test_add_list_update_done_round_trip():
    c = ps.add_commitment("Send Dani the file", owner="alan", counterparty="Dani",
                          due="2026-12-11", source="chat", evidence="I'll send Dani the file Friday")
    assert c["status"] == "open" and c["due_has_time"] is False and c["source"] == "chat"
    ps.add_commitment("follow up on the RMA", owner="lloyd", due="2026-12-15")
    ps.add_commitment("think about a new desk")                    # undated
    rows = ps.list_commitments()
    assert [r["text"] for r in rows] == ["Send Dani the file", "follow up on the RMA",
                                         "think about a new desk"]
    assert [r["owner"] for r in ps.list_commitments(owner="lloyd")] == ["lloyd"]
    upd = ps.update_commitment(c["id"], due="2026-12-12", counterparty="Dani R")
    assert upd["counterparty"] == "Dani R" and upd["due_at"] > c["due_at"]
    done = ps.complete_commitment(c["id"])
    assert done["status"] == "done"
    assert c["id"] not in [r["id"] for r in ps.list_commitments()]
    assert ps.complete_commitment(upd["id"], dropped=True)["status"] == "dropped"
    with pytest.raises(KeyError):
        ps.update_commitment(9999, status="done")
    with pytest.raises(ValueError):
        ps.add_commitment("x", owner="bob")


def test_an_open_restatement_is_a_duplicate_and_writes_nothing():
    first = ps.add_commitment("send Dani the quarterly file", counterparty="Dani")
    again = ps.add_commitment("Send the quarterly file to Dani", counterparty="Dani")
    assert again["duplicate_of"] == first["id"]
    other = ps.add_commitment("send the quarterly file", counterparty="Sam")
    assert not other.get("duplicate_of"), "a different counterparty is a different promise"
    ps.complete_commitment(first["id"])
    assert not ps.add_commitment("send Dani the quarterly file", counterparty="Dani").get("duplicate_of")


def test_birthdays_normalise_and_find_the_next_occurrence():
    assert ps.normalize_birthday("--03-07") == "03-07"
    assert ps.normalize_birthday("1986-3-7") == "1986-03-07"
    assert ps.normalize_birthday("02-29") == "02-29"
    for bad in ("13-01", "02-30", "March 7"):
        with pytest.raises(ValueError):
            ps.normalize_birthday(bad)
    assert ps.next_birthday("1986-12-12", date(2026, 12, 9)) == (date(2026, 12, 12), 40)
    assert ps.next_birthday("12-01", date(2026, 12, 9)) == (date(2027, 12, 1), None)
    assert ps.next_birthday("02-29", date(2027, 2, 1)) == (date(2027, 2, 28), None)


def test_people_upsert_merges_and_capture_never_overwrites_what_alan_typed():
    ps.upsert_person("Dani Reyes", relation="sister", birthday="12-12", aliases=["Dani"])
    p = ps.upsert_person("dani reyes", relation="friend", birthday="01-01", overwrite=False,
                         append_note="moving to Austin", source="capture")
    assert p["relation"] == "sister" and p["birthday"] == "12-12"
    assert p["notes"] == "moving to Austin"
    assert ps.get_person("Dani")["name"] == "Dani Reyes"        # alias, then first name
    p = ps.upsert_person("Dani Reyes", birthday="1990-12-12", last_contact="2026-12-01")
    assert p["birthday"] == "1990-12-12" and p["last_contact_at"].startswith("2026-12-02")
    ups = ps.upcoming_birthdays(date(2026, 12, 9), 7)
    assert [(u["name"], u["days_until"], u["turns"]) for u in ups] == [("Dani Reyes", 3, 36)]


def test_routines_compute_what_falls_on_a_day():
    tue = ps.add_routine("DPRG meeting", cadence="Tuesdays", weekdays="Tuesday")
    bath = ps.add_routine("dog bath", cadence="every other week", interval_days=14,
                          anchor_date="2026-12-05")
    rent = ps.add_routine("pay rent", month_day=1)
    vague = ps.add_routine("call mom sometimes")
    assert tue["weekdays"] == "tue"
    on = lambda d: {r["text"] for r in ps.list_routines() if ps.routine_due_on(r, d)}  # noqa: E731
    assert on(date(2026, 12, 8)) == {"DPRG meeting"}
    assert on(date(2026, 12, 19)) == {"dog bath"}
    assert on(date(2027, 1, 1)) == {"pay rent"}
    assert on(date(2026, 12, 12)) == set()
    assert vague["interval_days"] is None and not bath["weekdays"] and rent["month_day"] == 1
    with pytest.raises(ValueError):
        ps.add_routine("x", weekdays="funday")


# ── the resolver ────────────────────────────────────────────────────────────

TUE = date(2026, 12, 8)   # a Tuesday


@pytest.mark.parametrize("phrase,want", [
    ("today", TUE), ("tonight", TUE), ("tomorrow", date(2026, 12, 9)),
    ("day after tomorrow", date(2026, 12, 10)),
    ("Friday", date(2026, 12, 11)), ("by Fri", date(2026, 12, 11)),
    ("this friday", date(2026, 12, 11)), ("tuesday", TUE),
    ("next Friday", date(2026, 12, 18)), ("next Monday", date(2026, 12, 14)),
    ("next week", date(2026, 12, 14)), ("end of the week", date(2026, 12, 11)),
    ("this weekend", date(2026, 12, 13)), ("end of month", date(2026, 12, 31)),
    ("next month", date(2027, 1, 1)), ("in two weeks", date(2026, 12, 22)),
    ("in 3 days", date(2026, 12, 11)), ("in a month", date(2027, 1, 8)),
    ("Dec 12", date(2026, 12, 12)), ("December 12th", date(2026, 12, 12)),
    ("12 Jan", date(2027, 1, 12)), ("12/3", date(2026, 12, 3)),
    ("1/5/27", date(2027, 1, 5)), ("by 2026-12-20", date(2026, 12, 20)),
    ("someday", None), ("", None),
])
def test_resolve_reads_the_phrase_against_the_day_it_was_said(phrase, want):
    assert resolve(phrase, TUE) == want
