"""Resolve a spoken deadline ("Friday", "next week", "in two weeks", "Dec 12")
to a calendar date, against the instant it was said.

Deterministic on purpose. The capture pass asks the model for the PHRASE it
heard (`due_text`) as well as its own reading of the date; this module turns the
phrase into a date against the message's own timestamp in Alan's zone, so a
capture that runs at 23:00 on Sunday for a message sent Friday morning still
reads "tomorrow" as Saturday. The model's date is used only where this module
cannot parse the phrase (`app.personal_capture`).

Readings, all relative to the anchor's local date `d`:

- today / tonight / this morning|afternoon|evening / end of day / eod → d
- tomorrow → d+1; day after tomorrow → d+2
- <weekday>, this <weekday>, on|by <weekday> → the next such day on or after d
- next <weekday> → as above but strictly after d, and pushed a week when that
  day is still inside d's own Monday-to-Sunday week ("next Friday" said on a
  Tuesday is the Friday of the following week)
- this weekend → the coming Sunday (d itself on a Sunday)
- end of (the) week / eow → the coming Friday (d itself on a Friday)
- next week → Monday of the following week
- end of (the) month / eom → the month's last day; next month → its 1st
- in N day(s)|week(s)|month(s), with N a digit or a word up to twelve
- explicit dates: 2026-12-12, 12/12, 12/12/26, Dec 12, December 12th, 12 Dec —
  a date with no year is the next such date, unless it is at most 30 days in
  the past (then it is that recent date: "the 3rd" said on the 10th is late,
  not eleven months early)
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_WD = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_WD_RE = r"(mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|nesday|rsday|urday|sday)?"
_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
              "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
              "twelve": 12, "couple": 2, "a couple of": 2, "few": 3, "a few": 3}


def _wd_index(token: str) -> int:
    return _WD[token[:3]]


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _year_for(month: int, day: int, d: date) -> date | None:
    for y in (d.year, d.year + 1):
        try:
            cand = date(y, month, day)
        except ValueError:
            continue
        if cand >= d - timedelta(days=30):
            return cand
    return None


def resolve(phrase: str | None, anchor: date) -> date | None:
    """The date `phrase` names, said on local date `anchor`; None if unreadable."""
    if not phrase:
        return None
    s = " ".join(str(phrase).lower().replace(",", " ").split())
    d = anchor

    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    if re.search(r"\bday after tomorrow\b", s):
        return d + timedelta(days=2)
    if re.search(r"\b(tomorrow|tmrw|tmw)\b", s):
        return d + timedelta(days=1)
    if re.search(r"\b(today|tonight|this (morning|afternoon|evening)|end of (the )?day|eod)\b", s):
        return d
    if re.search(r"\bthis weekend\b|\bweekend\b", s):
        return d + timedelta(days=(6 - d.weekday()) % 7)
    if re.search(r"\b(end of (the |this )?week|eow)\b", s):
        return d + timedelta(days=(4 - d.weekday()) % 7)
    if re.search(r"\b(end of (the |this )?month|eom)\b", s):
        return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
    if re.search(r"\bnext month\b", s):
        return _add_months(date(d.year, d.month, 1), 1)

    m = re.search(r"\bin (\d+|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
                  r"twelve|a couple of|a few|couple|few) (day|week|month)s?\b", s)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUM_WORDS[m.group(1)]
        unit = m.group(2)
        if unit == "day":
            return d + timedelta(days=n)
        if unit == "week":
            return d + timedelta(weeks=n)
        return _add_months(d, n)

    m = re.search(r"\bnext " + _WD_RE + r"\b", s)
    if m:
        wd = _wd_index(m.group(1))
        ahead = (wd - d.weekday()) % 7 or 7
        cand = d + timedelta(days=ahead)
        if cand.isocalendar()[:2] == d.isocalendar()[:2]:
            cand += timedelta(days=7)
        return cand
    if re.search(r"\bnext week\b", s):
        return d + timedelta(days=7 - d.weekday())
    m = re.search(r"\b" + _WD_RE + r"\b", s)
    if m:
        wd = _wd_index(m.group(1))
        return d + timedelta(days=(wd - d.weekday()) % 7)

    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", s)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if m.group(3):
            y = int(m.group(3))
            y = y + 2000 if y < 100 else y
            try:
                return date(y, month, day)
            except ValueError:
                return None
        return _year_for(month, day, d)
    mon = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    m = re.search(r"\b" + mon + r" (\d{1,2})(?:st|nd|rd|th)?\b(?: (\d{4}))?", s)
    if m:
        month, day = _MONTHS[m.group(1)[:3]], int(m.group(2))
        if m.group(3):
            try:
                return date(int(m.group(3)), month, day)
            except ValueError:
                return None
        return _year_for(month, day, d)
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)? " + mon + r"(?: (\d{4}))?", s)
    if m:
        month, day = _MONTHS[m.group(2)[:3]], int(m.group(1))
        if m.group(3):
            try:
                return date(int(m.group(3)), month, day)
            except ValueError:
                return None
        return _year_for(month, day, d)
    return None
