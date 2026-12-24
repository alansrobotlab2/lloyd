"""What an item still owes after the loop is done with it — settled by Lloyd.

Until 2026-09-27 this was the `needs-human` tag. A landing that met every
clause but left a post-landing check, a path the loop may not write, or a spent
attempt closed (or parked) carrying the tag, and nothing ever came back for it:
257 items piled up. A hand sweep that day measured every one — 95 were already
done, 30 moot, 20 waiting on a date, 68 policy calls, 63 leftover work, and 10
needed Alan's hands (sudo, secrets, deletions) — and Alan ruled that nothing
parks on him any more: "lloyd can approve his own choices now."

So the tag is gone as a destination. Each thing owed is an entry in the item's
`owed` list, and `workers/sources/owed_check.py` settles it in a visible
session: evidence (settled), a date (recheck), a ruling Lloyd makes under the
delegation, a follow-up item, another implement attempt, or a close. The one
class no software can act on — something only Alan's hands can do on the host —
moves to `owed_outside`, which Mission Control lists; it is never a tag and
never blocks the board. Since #3809 an UNDISCHARGED row there is read back as an
owed entry too, so an `outside` ruling keeps a debt in the queue instead of
removing it from every reader: `done` on the row is the one field that clears it,
from the queue and from Mission Control's list at the same time.

Every writer here goes through `backlog.update_frontmatter` (or the item
writers beside it), so the unparsed-YAML guard and the activity log hold.
"""

from __future__ import annotations

import os
import re
import string
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OWED_KEY = "owed"
SETTLED_KEY = "owed_settled"
OUTSIDE_KEY = "owed_outside"

# Where an owed entry came from. Only for the reader and the prompt: every
# kind is settled the same way.
KINDS = ("check", "path", "decide")

# What the owed-check session may answer for one entry.
OUTCOMES = ("settled", "recheck", "ruling", "work", "reopen", "close", "outside")

# A recheck is never further out than this: a date past it is clamped, so an
# entry cannot be parked for good by a model writing 2027.
MAX_RECHECK_DAYS = 30

# An entry rechecked this many times is ruled on at the next pass, not
# rescheduled again: the session is told so, and `recheck` is refused.
MAX_RECHECKS = 4

# The marker a ruling uses to name the measurement it must be re-opened on (#4343).
# A ruling that reads "RE-ARM only on a measured fire: …" is a CONDITIONAL close, and
# a conditional close with nothing watching the condition is a permanent one: #4185's
# ruling carried exactly that sentence at 2026-11-19T09:26:30Z, the child it filed
# (#4337) was created with no owed row of any kind, and `grep -l 'RE-ARM'
# ~/obsidian/backlog/*.md` today finds the words in no open item. One literal, matched
# case-insensitively, and nothing else fires this.
REARM_MARKER = "RE-ARM"
# How far out the scheduled re-check sits. The condition is a measurement over run
# records, which accrue on the nightly cadence: an hour is too soon to have seen a
# fire, and a month is too late to be a check. `recheck_date` clamps whatever this
# resolves to into (now + 1h, now + MAX_RECHECK_DAYS] either way.
REARM_RECHECK_DAYS = 7
_REARM_AT = re.compile(REARM_MARKER, re.IGNORECASE)


def rearm_condition(ruling: str) -> str:
    """The clause a ruling names as its re-arm condition, or "" when it names none.

    Everything after the marker, with the punctuation and the connective off the front:
    #4185's ruling reads "… RE-ARM only on a measured fire: ≥1 `BENCH ASSERTION DROP`
    …", and the measurement is the part from "a measured fire" onward. The condition is
    never paraphrased — the marker is the whole contract, and a condition the tool had
    to rewrite would be a second claim to check instead of the ruling's own words.
    """
    text = str(ruling or "")
    found = _REARM_AT.search(text)
    if not found:
        return ""
    tail = re.sub(r"^[\s:;,.\u2013\u2014-]+", "", text[found.end():])
    tail = re.sub(r"^(?:only\s+)?(?:on|when|if|once)\s+", "", tail, flags=re.IGNORECASE)
    return " ".join(tail.split())

# The origin an entry carries when it was never written into `owed`: derived at
# read time from the item's `human_clauses`. It is what lets a ruling tell a
# stranded clause from one the landing route recorded (#2055).
STRANDED_ORIGIN = "human_clauses"

# The origin an entry carries when it was synthesised at read time from the item's
# own `owed_outside` row (#3809). Like `STRANDED_ORIGIN` it marks a read-time
# derivation rather than a record, and every writer that could materialise an
# entry into `owed` has to skip both — a derivation that becomes front matter by
# side effect is the failure #2055 named.
OUTSIDE_ORIGIN = "owed_outside"

# How far out an `owed_outside` row is held after a pass that read it and did not
# discharge it. A day, not `recheck_date`'s one-hour floor: the human half of an
# `outside` ruling is a thing a person does between sittings, and #538 is exactly
# the cost of re-ruling one clause every tick — six filings in 28 minutes, stopped
# by dfe056f6 ("a clause ruled outside is one entry, not one per tick").
OUTSIDE_RECHECK_HOURS = 24

# How far out a row that HAS been discharged is re-read (#3931). A separate floor
# from the one above, because the two read different things: an UNDISCHARGED row is
# a live ask a person may act on between sittings, so a day is the #538 bound; a
# DISCHARGED row is a claim that the action happened, and the only thing that can
# falsify it is time — #3119's swap held for 9 days (664,788,992 B on
# 2026-10-30T04:18:50Z, 1,073,299,456 B on 2026-11-08) before its hand action was
# live again. Weekly, then, and never per tick: 5 items entered this queue the day
# it landed, and a pass over each of them every hour would be #538 in new dress.
DISCHARGE_RECHECK_DAYS = 7

# How many items whose ONLY entries are derived one owed-check run may claim.
# The scan on 2026-10-02 found 454 `status: done` items in #1999's state — 72 of
# them closed on or after 2026-09-27, when the "nothing parks on Alan" route
# landed in aa68ea74 — and `owing_items` sorts oldest-first and returns all of
# them. An unbounded derivation therefore hands the next tick 454 items and every
# genuinely recorded entry behind them waits behind historical debt (#2055).
MAX_STRANDED_PER_RUN = 5

# A clause's own leading enumerator, the shape `backlog._CLAUSE_LINE` strips.
_CLAUSE_NUMBER = re.compile(r"^\d{1,2}[.)]\s+(.*\S)$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    from app.backlog_move import now_stamp
    return now_stamp()


def _text(value: Any, limit: int = 600) -> str:
    return " ".join(str(value or "").split())[:limit]


# The bound on a settled record's `evidence` and `ruling` (#1955). It was a
# literal 500 at both call sites, cut with a bare slice: measured 2026-10-01,
# 494 of 576 `owed_settled` fields on the board were exactly 500 chars, none
# marked, and #1644's 951-char ruling lost its clause (c), the reopen bound.
# 1200 holds the longest ruling observed with room; the cap stays as a guard
# against a runaway answer. `workers.sources.owed_check.parse_answer` must not
# cut below it, or the effective bound is silently the lower one.
SETTLED_TEXT_LIMIT = 1200
TRUNCATION_MARKER = " … [truncated]"
_SENTENCE_END = re.compile(r"[.!?](?=\s)")


def _bounded(value: Any, limit: int = SETTLED_TEXT_LIMIT) -> tuple[str, bool]:
    """`value` flattened to one line and, when it exceeds `limit`, cut at the
    last sentence end (else the last whitespace) with `TRUNCATION_MARKER`
    appended. Returns (text, was_cut): a cut is always visible on the board."""
    flat = " ".join(str(value or "").split())
    if len(flat) <= limit:
        return flat, False
    head = flat[:limit]
    ends = [m.end() for m in _SENTENCE_END.finditer(flat[:limit + 1])]
    if ends:
        head = head[:ends[-1]]
    elif not flat[limit].isspace() and " " in head:
        head = head[:head.rindex(" ")]
    return head.rstrip() + TRUNCATION_MARKER, True


def _recorded(fm: dict) -> list[dict]:
    """The entries the item itself carries in `owed`, each normalised to a dict.
    Tolerates the plain-string shape a hand edit would write.

    This is the writer's view: `add_owed` and `apply_verdict` must materialise
    only what is on the record, never a read-time derivation, or a derivation
    would become front matter by side effect of some unrelated write."""
    out: list[dict] = []
    for raw in (fm.get(OWED_KEY) or []):
        if isinstance(raw, dict) and _text(raw.get("what")):
            out.append({"what": _text(raw.get("what")),
                        "kind": raw.get("kind") if raw.get("kind") in KINDS else "check",
                        "since": str(raw.get("since") or ""),
                        "recheck_after": str(raw.get("recheck_after") or ""),
                        "rechecks": int(raw.get("rechecks") or 0),
                        # Why the last answer was not applied (a refused `reopen`).
                        "note": _text(raw.get("note"), 300)})
        elif isinstance(raw, str) and _text(raw):
            out.append({"what": _text(raw), "kind": "check", "since": "",
                        "recheck_after": "", "rechecks": 0})
    return out


def _since(fm: dict) -> str:
    """When a derived clause started being owed: the day the item stopped having
    an owner, which for a closed item is `completed:`, falling back through the
    last touch and the filing date so the entry never claims a date it cannot
    name."""
    for key in ("completed", "updated", "created"):
        value = str(fm.get(key) or "").strip()
        if value:
            return value
    return ""


def _clause_key(value: Any) -> str:
    """A clause's text for the derived-entry dedupe: `_text`, less a leading `N.`.

    `clean_clauses` strips a self-numbered list's enumerators since 109be9ea (#3002),
    so a `human_clauses` row stored `1. Do X` derives as `Do X` — while every ruling
    recorded before that commit kept `1. Do X` in `owed_settled`/`owed_outside`. Exact
    text stopped matching, and on 2026-10-21 537 closed items were stranded again with
    clauses already ruled on; 155 had been re-ruled by owed-check two to seven times.
    Both sides go through this key so a ruling matches its clause whichever side of
    that commit it was written on."""
    what = _text(value)
    m = _CLAUSE_NUMBER.match(what)
    return m.group(1) if m else what


def _open_item(fm: dict) -> bool:
    """Whether the item is still open, as one measurement rather than two.

    `derived_entries` reads a clause only for a CLOSED item and `outside_entries`
    only for an OPEN one, so both edges of that boundary have to come from here: a
    clause that read as derived and synthesised at once would be ruled on twice per
    pass, which is #538 again in a new coat."""
    from app.backlog_status import CLOSED_STATUSES
    return str(fm.get("status") or "").strip().lower() not in CLOSED_STATUSES


def _outside_row(rows: list, what: Any) -> dict | None:
    """The `owed_outside` row whose text is `what`, or None.

    Matched by `_clause_key`, not exact text, for the same reason `derived_entries`
    dedupes by it: #3002 stripped the `N.` enumerator off a stored clause, so a
    ruling and its clause can differ by nothing else. The caller mutates the row it
    gets back — `apply_verdict`'s `outside` list holds these same dicts, so a
    mutation is what the final `update_frontmatter` writes."""
    key = _clause_key(_text(what))
    for row in rows:
        if isinstance(row, dict) and _clause_key(_text(row.get("what"))) == key:
            return row
    return None


def outside_recheck_date(after: Any = "", now: datetime | None = None,
                         *, floor_hours: float | None = None) -> str:
    """The date an `owed_outside` row is next measured at, floored at
    `OUTSIDE_RECHECK_HOURS` and still clamped to `MAX_RECHECK_DAYS`.

    The floor is the #538 bound and it is why the date lives on the row: a
    synthesised entry cannot be bounded by `derived_entries`' dedupe against
    `owed_outside`, because the entry IS the row that dedupe would compare against.
    A session naming a shorter wait is raised to the floor; none of the 6 rows on
    the board on 2026-11-05 carried a recheck field at all.

    `floor_hours` is how a caller raises that bound for a DIFFERENT read without
    moving it for anyone else: a discharged row being re-verified (#3931) passes
    `DISCHARGE_RECHECK_DAYS * 24`, because what is being re-read there is a claim
    that a human action happened, not an ask waiting on one. Every existing call
    site leaves it None and gets the 24-hour floor unchanged.
    """
    from datetime import timedelta
    now = now or _now()
    floor = now + timedelta(hours=(OUTSIDE_RECHECK_HOURS
                                   if floor_hours is None else floor_hours))
    at = floor
    value = str(after or "").strip()
    if value:
        try:
            at = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
        except ValueError:
            at = floor
        at = max(at, floor)
    return min(at, now + timedelta(days=MAX_RECHECK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")


def outside_entries(fm: dict) -> list[dict]:
    """One `decide` entry per `owed_outside` row an OPEN item has not discharged.

    The hole (#3809, measured 2026-11-05T19:1xZ at HEAD 01821481): ruling a clause
    `outside` MOVES it out of `owed`, and that is the very thing that made the item
    invisible — `_recorded` reads `owed` alone and `derived_entries` returns [] for
    a non-closed status, so `entries_of` came back empty and `owing_items`'
    `if not entries: continue` skipped the item. Six open items carried such a row
    with `entries_of(fm) == []` and none of them was among the 157 items
    `owing_items(stranded_cap=None)` returned; four had been discharged by hand at
    2026-10-30T03:01:07Z and could not be reached again at all, and marking a row
    `done` took it off `outside_list` while its item stayed `draft`. The one debt
    with a human in the loop was the one no pass could re-measure. `hand_runs`
    (#3017) was built open-items-only and deliberately unemptyable by an outcome
    vocabulary for exactly this reason; this is that treatment for `outside`.

    OPEN items only: for a closed one the row is already a settled ruling, and
    `derived_entries`' dedupe against it is what keeps a ruled clause out of the
    queue every tick — `tests/test_owed_check.py`'s #538 pin asserts a CLOSED item
    with an outside row is not owing, and synthesising here would break it.

    Dedupe is against the item's recorded entries as well as within the rows, so a
    clause that is both recorded in `owed` and ruled outside (a reopen that
    re-filed it) is selected once, not twice.

    It is deliberately NOT bounded by `stranded_cap`: `MAX_STRANDED_PER_RUN` bounds
    a historical back-fill of clauses no pass has ever seen, and letting it decide
    which of Alan's named open debts gets measured would send the rest quiet by the
    same route this fixes.
    """
    if not _open_item(fm):
        return []
    have = {_clause_key(e["what"]) for e in _recorded(fm)}
    since = _since(fm)
    out: list[dict] = []
    for row in (fm.get(OUTSIDE_KEY) or []):
        if not isinstance(row, dict) or row.get("done"):
            continue
        what = _text(row.get("what"))
        key = _clause_key(what)
        if not what or key in have:
            continue
        have.add(key)
        out.append({"what": what, "kind": "decide",
                    "since": str(row.get("since") or since),
                    "recheck_after": str(row.get("recheck_after") or ""),
                    "rechecks": int(row.get("rechecks") or 0),
                    "origin": OUTSIDE_ORIGIN})
    return out


def discharge_revisit_entries(fm: dict) -> list[dict]:
    """One `check` entry for an OPEN item whose ONLY debt is discharged rows (#3931).

    The hole: `done` on an `owed_outside` row is the one field that clears the debt
    from `owing_items` and `outside_list` together, and it also cleared the item from
    every reader's sight for good — `outside_entries` skips a row carrying `done`
    and `owing_items` then drops the item on an empty entry list. Measured
    2026-11-08T08:47Z at HEAD 1202adc5 over 3858 items: exactly 5 OPEN items
    (#3119, #3359, #3446, #3466, #3477, all `status: draft`) had `entries_of(fm) ==
    []` with every row discharged, four by hand at 2026-10-30T03:01:07Z. A discharge
    was the end of the record, so nothing could verify one, close the item on one,
    or notice one had been retracted — and #3119's demand had genuinely returned 9
    days after its own discharge was written.

    Bounded three ways, because this is a queue that must not become a loop:

    * **only when the rows are the whole debt** — no recorded `owed` entry, no
      undischarged row (`outside_entries` answers that), no `hand_run` block. An
      item with another debt is already selected for it; a second entry beside
      a `decide` would be the same clause ruled twice in one pass.
    * **one entry per item**, from the first row: `defer` and `apply_verdict` date
      the row an entry names, so the entry's bound and the row's bound are the same
      object. A second discharged row waits its turn behind the first.
    * **at most every `DISCHARGE_RECHECK_DAYS` days**, on the row's own
      `recheck_after` — which none of the 5 live rows has, so the first read is due
      (`_due` on an empty date is True, the behaviour #3809 pinned).

    `kind: check`, not `decide`: `_holds_a_slot` holds an OPEN item out of every
    pool only while a `decide` entry is due, and a verification is not a held slot —
    these 5 items are `draft` and triage still reads them.

    OPEN items only, for the same reason and with the same pin as `outside_entries`:
    a CLOSED item's discharged row is a settled ruling, and deriving from it is the
    #538 re-ruling loop.
    """
    if not _open_item(fm) or fm.get(HAND_RUN_KEY) or _recorded(fm):
        return []
    if outside_entries(fm):
        return []
    rows = [r for r in (fm.get(OUTSIDE_KEY) or []) if isinstance(r, dict)]
    if not rows or not all(r.get("done") for r in rows):
        return []
    what = _text(rows[0].get("what"))
    if not what:
        return []
    return [{"what": what, "kind": "check",
             "since": str(rows[0].get("since") or _since(fm)),
             "recheck_after": str(rows[0].get("recheck_after") or ""),
             "rechecks": int(rows[0].get("rechecks") or 0),
             "origin": OUTSIDE_ORIGIN}]


def _is_discharge_revisit(entry: dict) -> bool:
    """Whether an entry was synthesised from a DISCHARGED row (#3931).

    Both derivations from a row carry `origin == OUTSIDE_ORIGIN`, so the kind is
    what tells them apart: `decide` rules on a live ask on the 24-hour #538 floor,
    `check` re-verifies a discharge on the 7-day one. Every writer that dates a row
    reads this, which is why the two floors cannot drift onto each other's rows."""
    return (entry.get("origin") == OUTSIDE_ORIGIN
            and entry.get("kind") == "check")


def _outside_floor_hours(entry: dict) -> float | None:
    """The recheck floor that bounds one synthesised entry's next read."""
    return DISCHARGE_RECHECK_DAYS * 24 if _is_discharge_revisit(entry) else None


def derived_entries(fm: dict) -> list[dict]:
    """`human_clauses` strings that appear in none of `owed`, `owed_settled` and
    `owed_outside`.

    Only a CLOSED item is derived from (`_open_item`); the open half of that
    boundary is `outside_entries`, which is the only other thing an open item can
    owe without a recorded entry. An open item's `human_clauses` are its round's
    contract: `split_post_landing_clauses` shows the landing route owes only the
    POST-LANDING half of them and grades the landing-time half through the review
    rung, so deriving an open item's clauses would hand the owed job clauses its own
    round is still working, and it could `reopen` or duplicate a round in flight. The
    hole is a close that skipped the route, so the derivation stops there.

    The hole (#2055): the conversion of `human_clauses` into owed entries
    (`add_owed(human_clauses_of(...))`) is called only from the landing writers in
    `scripts/automod/backlog.py`. An item closed any other way keeps its clauses
    in front matter and gets no `owed:` key, and `owing_items` read `owed` alone —
    so #1999, closed on 2026-10-01 by a hand sweep with three clauses and no
    landing section, was invisible to the job whose whole job is ruling on clauses
    a diff cannot settle. Deriving at read time needs no migration and no write:
    the clause is on the record already, the reader just was not looking there.

    Dedupe is by the flattened text `_text` of each side — the same normalisation
    `owed` entries already pass through on the way in and out, so a clause the
    landing route did record matches its own recorded copy exactly and yields
    nothing here. `owed_settled` counts as recorded: a clause that has already
    been ruled on is not stranded, whatever its text went on to become.
    """
    from scripts.automod import backlog as B
    if _open_item(fm):
        return []
    clauses = B.human_clauses_of(None, fm)
    if not clauses:
        return []
    seen = {_clause_key(e.get("what")) for e in _recorded(fm)}
    seen |= {_clause_key(r.get("what")) for r in (fm.get(SETTLED_KEY) or []) if isinstance(r, dict)}
    # `owed_outside` is a ruling too. Left out, a derived clause ruled `outside`
    # was derived again on the next tick, ruled again and announced again: #538
    # was filed on Alan's list six times in 28 minutes on 2026-10-02, a toast and
    # a spoken alert each, until a seventh session happened to answer `settled`.
    seen |= {_clause_key(r.get("what")) for r in (fm.get(OUTSIDE_KEY) or []) if isinstance(r, dict)}
    seen.discard("")
    since = _since(fm)
    out: list[dict] = []
    for clause in clauses:
        what = _text(clause)
        # The same shape measurement `clean_clauses` applies (#3897), asked here
        # and not merely inherited from `human_clauses_of`: this function is the
        # other door an owed entry comes through, and a `what` nobody can rule on
        # must not reach the job through either.
        if (not what or not B.names_a_demand(what)
                or _clause_key(what) in seen):
            continue
        seen.add(_clause_key(what))
        out.append({"what": what, "kind": "check", "since": since,
                    "recheck_after": "", "rechecks": 0, "origin": STRANDED_ORIGIN})
    return out


def entries_of(fm: dict, *, derived: bool = True) -> list[dict]:
    """The item's owed entries: what `owed` records, plus three read-time
    derivations — since #2055 one due `check` entry per `human_clauses` string
    recorded in neither `owed` nor `owed_settled` (CLOSED items), since #3809
    one due `decide` entry per `owed_outside` row an OPEN item has not discharged,
    and since #3931 one due `check` entry for an OPEN item whose ONLY debt is rows
    it HAS discharged. `derived=False` is the writer's view (`_recorded` only), which
    is what keeps any of the three from becoming front matter as a side effect."""
    out = _recorded(fm)
    if derived:
        out.extend(derived_entries(fm))
        out.extend(outside_entries(fm))
        if not out:
            out.extend(discharge_revisit_entries(fm))
    return out


def add_owed(path: Path, whats: list[str], *, kind: str = "check", activity: str = "",
             recheck_after: str = "") -> bool:
    """Append entries (deduped by text) to the item's `owed` list.

    #3897: an entry is debt somebody has to settle, so a `what` that is not a
    demand is refused here as well as by the clause readers — `_text` alone let
    #3504's `human_clauses` fragments `1.` and `1]}],` be booked, and each cost
    an owed-check turn to re-discharge. `B.names_a_demand` is the ONE shape
    measurement; `clean_clauses` and `derived_entries` read the same one.

    `recheck_after` (#4343) puts the new row on a schedule instead of leaving it
    due now: a measurement that must not be looked at until its window has
    filled is otherwise re-read on the next tick and reported as "no fires".
    An empty value is the old behaviour exactly — `_compact` drops the key, so
    every row written before this parameter existed is byte-identical.
    """
    from scripts.automod import backlog as B
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    # The writer's view: a read-time derivation must never be materialised into
    # `owed` as a side effect of an unrelated append (#2055).
    have = _recorded(fm)
    seen = {e["what"] for e in have}
    stamp = _stamp()
    new: list[dict] = []
    for w in whats:
        what = _text(w)
        if what and B.names_a_demand(what) and what not in seen:
            seen.add(what)
            new.append({"what": what, "kind": kind if kind in KINDS else "check",
                        "since": stamp, "recheck_after": recheck_after})
    if not new:
        return False
    return B.update_frontmatter(path, {OWED_KEY: [_compact(e) for e in have]
                                       + [_compact(e) for e in new]},
                                activity=activity or ("owed: " + "; ".join(e["what"] for e in new))[:600])


#: The one shape a `kind: path` owed entry is written in. `backlog.human_paths_owed`
#: renders ``apply `<path>`: <reason>`` and BOTH producers route through it — the
#: landing sweep's `add_owed(..., kind="path")` and `backlog.record_human_paths` —
#: so the backticked token is the path the debt is about, and an entry that names no
#: path (a hand-written one, or the `apply \`None\`` shape #1909 fixed) is left alone.
_PATH_ENTRY = re.compile(r"^apply\s+`(?P<path>[^`]+)`\s*:", re.IGNORECASE)

#: `git log -1 --format=%cI` for one path: the sha, and its committer time in strict
#: ISO 8601 with a zone. Git renders that zone TWO ways for the same instant — `Z`
#: when the commit's stored offset is +0000 (`GIT_COMMITTER_DATE=…+00:00`, and any
#: commit made in a UTC-shelled process) and `±HH:MM` when it came from a named zone
#: (`2026-11-30T11:58:57-08:00` is how #4730's land prints out of `~/obsidian`). A
#: reader that accepted only one form would silently never fire on the other half of
#: history, so both are matched and normalised here.
_HEAD_COMMIT = re.compile(r"^(?P<sha>[0-9a-f]{7,40})\|(?P<when>\d{4}-\d{2}-\d{2}"
                          r"[T ]\d{2}:\d{2}:\d{2}(?:Z|[+\-]\d{2}:?\d{2}))$")


def path_entry_path(entry: dict) -> str:
    """The path a `kind: path` owed entry names, or "" when it names none.

    Only a `kind: path` row is read at all: a `check` or `decide` entry can quote a
    filename in its prose and mean something else by it, and this measurement is what
    decides whether a debt gets written off."""
    from scripts.automod import backlog as B
    if str(entry.get("kind") or "") != "path":
        return ""
    m = _PATH_ENTRY.match(_text(entry.get("what")))
    return B.usable_path(m.group("path")) if m else ""


def _board_instant(value: Any) -> datetime | None:
    """A board stamp as an aware UTC instant, reading a naive stamp as UTC exactly
    as `_due` and `recheck_date` do — the store's stamps are naive UTC (#1517), and
    a reader that guessed a local zone would move an entry's due date by hours."""
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _head_commit(root: Path, rel: str) -> tuple[str, datetime] | None:
    """The newest commit touching `rel` under `root` and its committer time, or None
    when git has never seen that path (or `root` is not a tree at all)."""
    try:
        p = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%H|%cI", "--", rel],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    m = _HEAD_COMMIT.match((p.stdout or "").strip())
    if p.returncode != 0 or not m:
        return None
    when = m.group("when").replace("T", " ").replace("Z", "+00:00")
    try:
        return m.group("sha"), datetime.fromisoformat(when)
    except ValueError:
        return None


def _path_is_clean(root: Path, rel: str) -> bool:
    """Whether the working tree holds `rel` exactly as HEAD holds it."""
    try:
        p = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", rel],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return p.returncode == 0 and not (p.stdout or "").strip()


def path_entry_falsified_by_head(entry: dict, *, roots: list[Path] | None = None) -> dict:
    """Proof that git has falsified a `kind: path` owed entry, or `{}`.

    The debt reads ``apply `<path>`: committed in the working tree only … HEAD is
    still <sha>`` — a claim about the tree, booked by a finalizer that could not
    commit. #4730's was written at 19:22:39Z and became false at 19:58:57Z, when the
    land that turn had asked for finally committed (`31b9e4c57`); nothing re-read git
    afterwards, so the owed job was still told to make a commit that had happened.
    This is the re-reading the standing ruling asks for — read git, not the
    transport, and never inherit a landed-state sentence.

    Returns `{path, sha, committed, root}` when ALL of these hold, and `{}` otherwise
    (fail owed: an entry nobody can disprove stays a debt):

      * the entry is `kind: path` and names a path (`path_entry_path`);
      * git knows a commit that touched that path, in the vault or in the Lloyd
        checkout — the roots a `human_paths` report can name;
      * that commit post-dates the entry's own `since`. A commit older than the debt
        is the commit the debt was written about, not one that discharged it; an
        entry with no `since` cannot be placed against history, so it stays owed;
      * the path is clean in that tree. A dirty path is the entry's own claim still
        being true: bytes are sitting in the working tree that HEAD does not hold.
    """
    rel = path_entry_path(entry)
    if not rel:
        return {}
    since = _board_instant(entry.get("since"))
    if since is None:
        return {}
    from app import paths
    for root in (roots if roots is not None else [paths.VAULT_ROOT, paths.LLOYD_HOME]):
        hit = _head_commit(Path(root), rel)
        if hit is None or hit[1] < since:
            continue
        if not _path_is_clean(Path(root), rel):
            continue
        return {"path": rel, "sha": hit[0],
                "committed": hit[1].astimezone(timezone.utc).isoformat(),
                "root": str(root)}
    return {}


def settle_committed_path_entries(path: Path, *, roots: list[Path] | None = None) -> list[dict]:
    """Write off a `kind: path` owed entry that HEAD has since falsified; return what
    was retracted.

    Moving it, not filtering it: the entry is a sentence about the tree, and an entry
    that merely stopped being *offered* would leave the item asserting in front matter
    that its bytes were never committed — the shape #4730 is cited for. It goes to
    `owed_settled` with the commit that disproved it as the evidence, the same
    `{what, outcome, at, evidence}` row shape `apply_verdict`'s `settled` arm writes,
    so the owed board and the item's own history agree.

    Recorded entries only (`_recorded`), never a read-time derivation: #2055's rule
    that a derivation must not become front matter as a side effect of a write. An
    entry the owed pass has already answered is gone from `owed` before this runs, so
    a settle is never double-booked; an answer of `recheck` on a claim git has
    falsified is discarded on purpose — a date cannot be owed on a commit that
    exists.
    """
    from scripts.automod import backlog as B
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    have = _recorded(fm)
    keep: list[dict] = []
    retracted: list[dict] = []
    for e in have:
        proof = path_entry_falsified_by_head(e, roots=roots)
        if not proof:
            keep.append(e)
            continue
        why, cut = _bounded(
            f"git falsifies the entry's claim: HEAD holds `{proof['path']}` at "
            f"{proof['sha'][:12]}, committed {proof['committed']}, after this entry was "
            f"booked at {e.get('since')}; `git -C {proof['root']} status --porcelain -- "
            f"{proof['path']}` is empty")
        record = {"what": e["what"], "outcome": "settled", "at": _stamp(), "evidence": why}
        if cut:
            record["artifact"] = str(path)
        retracted.append(record)
    if not retracted:
        return []
    settled = [dict(r) for r in (fm.get(SETTLED_KEY) or []) if isinstance(r, dict)]
    settled.extend(_compact(r) for r in retracted)
    B.update_frontmatter(
        path, {OWED_KEY: [_compact(e) for e in keep], SETTLED_KEY: settled},
        activity=("owed-check: retracted "
                  + str(len(retracted)) + " kind:path owed entr"
                  + ("y" if len(retracted) == 1 else "ies")
                  + " that a later commit falsified: "
                  + "; ".join(f"{r['what']} -> "
                              + str(_text(r["evidence"], 160)) for r in retracted))[:600])
    return retracted


def _compact(e: dict) -> dict:
    return {k: v for k, v in e.items() if v not in ("", None, 0)}


def _due(entry: dict, now: datetime) -> bool:
    when = entry.get("recheck_after") or ""
    if not when:
        return True
    try:
        at = datetime.fromisoformat(when.replace("Z", "+00:00"))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at <= now


@dataclass
class Owing:
    item: Any
    fm: dict
    entries: list[dict]
    due: list[int]          # indexes into `entries`


def _holds_a_slot(owing: Owing) -> bool:
    """An open item with a `decide` entry due: nothing moves it but this job."""
    return (str(owing.fm.get("status") or "") != "done"
            and any(owing.entries[i].get("kind") == "decide" for i in owing.due))


def owing_items(boards: tuple[str, ...] | None = None, *, now: datetime | None = None,
                due_only: bool = True, backlog_dir: Path | None = None,
                stranded_cap: int | None = MAX_STRANDED_PER_RUN) -> list[Owing]:
    """Items (open or closed) with owed entries: an open item waiting on a
    decision first, then oldest owed first.

    A due `decide` entry on an open item is a board slot held until this job
    answers it — the item is out of every pool while it waits. Oldest-first
    alone put those behind every post-landing check on a closed item: on
    2026-10-05 the 16 open items owed a decision sat at positions 121-145 of
    150, with one session at a time and the round hold in front of that, so a
    reopen the loop could have used that hour was days away. The set is bounded
    by the open board, so it cannot starve the checks behind it.

    An item with nothing but derived entries is a STRANDED one, and at most
    `stranded_cap` of them are returned (#2055 clause 4): the 454 on the board on
    2026-10-02 cannot be claimed in one run, and the bound is applied AFTER the
    oldest-first sort so which ones get ruled on first is the wait they have
    actually done, not the board's directory order. An item with at least one
    recorded entry is never held back by it — the bound is on the historical
    back-fill, not on anything a route filed on purpose. An item whose only entries
    are synthesised from its `owed_outside` rows (#3809) is not held back either:
    those are live rulings naming a named human action, not clauses no pass has ever
    seen, and letting the cap decide which of them gets measured would send the rest
    quiet by the very route #3809 is about. `stranded_cap=None` asks
    for the whole population, which is what a caller that is COUNTING rather than
    claiming wants.
    """
    from scripts.automod import backlog as B
    now = now or _now()
    out: list[Owing] = []
    for item in B.all_items(boards if boards is not None else B.DEFAULT_BOARDS, backlog_dir=backlog_dir):
        # Front matter only, through the shared parse memo. This loop used to
        # `read_text` every item on the board — all 83 MB of it — and parse it
        # again, a second full walk after `all_items`/`load_item` had already
        # done exactly that; `outside_list` below did it a third time. The memo
        # returns {} for a file it cannot read, which falls out at `if not
        # entries` just as the `except OSError: continue` used to.
        fm = B.front_matter_of(item.path)
        entries = entries_of(fm)
        if not entries:
            continue
        due = [i for i, e in enumerate(entries) if _due(e, now)]
        if due_only and not due:
            continue
        out.append(Owing(item=item, fm=fm, entries=entries, due=due))
    out.sort(key=lambda o: (not _holds_a_slot(o),
                            min((o.entries[i]["since"] for i in o.due), default="~") or "~",
                            o.item.id))
    if stranded_cap is not None:
        kept: list[Owing] = []
        stranded = 0
        for o in out:
            if all(e.get("origin") == STRANDED_ORIGIN for e in o.entries):
                if stranded >= stranded_cap:
                    continue
                stranded += 1
            kept.append(o)
        out = kept
    return out


def recheck_date(value: str, now: datetime | None = None) -> str:
    """An ISO date the session named, clamped to (now, now + MAX_RECHECK_DAYS]."""
    from datetime import timedelta
    now = now or _now()
    try:
        at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
    except ValueError:
        at = now + timedelta(days=1)
    at = max(at, now + timedelta(hours=1))
    at = min(at, now + timedelta(days=MAX_RECHECK_DAYS))
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


# ── The pending hand-run (#3017) ────────────────────────────────────────────
#
# A decision can be RULED and still not EXECUTED, and until now the loop had no
# state for that. PS-3 (#2765 authorized 2026-10-15, ruled every-pair by #2986
# 2026-10-18) is the case: seven entity pairs sit in
# `skills/autonomy-data-pipeline/SKILL.md`'s `RULED`, the write is a by-hand
# `--apply` against `~/lloyd-data` that no round and no autonomy task may make,
# and eight carrier items went `draft → done` with the apply still unrun, because
# the moment an open item's last owed entry is settled the sweep at the bottom of
# `apply_verdict` closes it. #3011's own closure is the proof: at
# 2026-10-19T09:06:29Z owed-check answered its single apply-debt entry with
# `ruling: see entry 1 — one entry only` and closed the item in the same write.
# A debt with no command and no receipt is settled by a two-word ruling.
#
# So a hand-run is a block on the item, and the block carries its own proof of
# being outstanding: `receipt` is a command that FAILS while the run has not
# happened and passes afterwards. The item cannot close while it fails, and
# `hand_runs()` puts it on the board readout an attended session reads, without
# the owed-check job deciding anything.

#: The front-matter key holding the block: {set, cmd, receipt, since}.
HAND_RUN_KEY = "hand_run"

# A receipt is a shell command, and running it is the point: it is the only way
# "ruled but unexecuted" stops being a sentence in a body and becomes a reading.
# That makes item front matter an execution surface, and item front matter is
# written by loop sessions. Until 2026-11-10 the receipt ran as plain
# `/bin/bash -c` in the backend process, on the 60 s autocode poll, outside the
# tool sandbox, `check_bash_command` and the denial journal: whatever text a
# session left under `hand_run.receipt` on a confirmed item, the backend ran with
# its own privileges. So the bounds are now:
#
# * it runs only for an item that carries the block;
# * it runs inside the same read-only bubblewrap the bench sessions get
#   (`agent_mcp._tool_sandbox.bwrap_argv`: `/` read-only, no network, no host
#   sockets, no credentials), with the data root overlaid on a throwaway tmpfs.
#   The overlay is what lets a receipt be the probe it is meant to be — every live
#   receipt reads a SQLite store, and SQLite writes its `-shm` file even to read —
#   while a write, a delete, or a `curl` to the backend changes nothing;
# * a hard timeout, so one wedged probe cannot hang `board_health`;
# * it FAILS CLOSED — a receipt that cannot be run, a sandbox that cannot be
#   built, or a missing receipt reads as non-zero, which holds the item open
#   rather than close a debt nobody executed. The failure mode this exists to
#   kill is a false `done`, never a false hold;
# * a reading is reused for `RECEIPT_CACHE_SECONDS`, because the status machine
#   asks on every poll from several readers and a hand-run is minutes, not
#   seconds, from being done.
RECEIPT_TIMEOUT_SECONDS = 10
RECEIPT_CACHE_SECONDS = 120.0
#: Overrides `RECEIPT_CACHE_SECONDS`; the test suite sets it to 0, because a test
#: that changes a store and asks again inside one window is asking a new question.
RECEIPT_CACHE_ENV = "LLOYD_RECEIPT_CACHE_SECONDS"
_receipt_cache: dict[str, tuple[float, tuple[bool, str]]] = {}
_receipt_cache_lock = threading.Lock()


def clear_receipt_cache() -> None:
    with _receipt_cache_lock:
        _receipt_cache.clear()


def _receipt_argv(receipt: str) -> tuple[list[str] | None, str]:
    """The sandboxed argv for one receipt, or `(None, why)` when no sandbox can
    be built — which the caller reads as a failing receipt, never as a reason to
    run it bare."""
    from agent_mcp import _tool_sandbox as T
    ok, why = T.sandbox_available()
    if not ok:
        return None, f"not run: the read-only sandbox is unavailable ({_text(why, 120)})"
    argv = T.bwrap_argv(receipt, str(_live_root()))
    # The root the receipt itself will resolve, read now (it follows
    # `LLOYD_DATA`), so a receipt sees the store its own process would open.
    overlay: list[str] = []
    try:
        from app.data_root import resolve_data_root_for_tree
        data = str(resolve_data_root_for_tree(_live_root()).resolve())
        if os.path.isdir(data):
            overlay = ["--overlay-src", data, "--tmp-overlay", data]
    except Exception:  # noqa: BLE001 — no data root to overlay is a read-only one
        overlay = []
    # Before the `/dev/null` masks (host sockets, credentials): bwrap applies
    # mounts in order, so an overlay placed after them would uncover a socket
    # or a secret that lives under the data root.
    i = next((k for k, a in enumerate(argv)
              if a == "--ro-bind-try" or (a == "--ro-bind" and argv[k + 1] == "/dev/null")),
             argv.index("--unshare-all"))
    return argv[:i] + overlay + argv[i:], ""


def _live_root() -> Path:
    """The checkout this module runs from: the receipt's working directory."""
    return Path(__file__).resolve().parent.parent.parent


#: The keys of one `hand_runs()` row, in the order the writer emits them.
#: `tests/test_api_contracts.py` pins the Mission Control client's
#: `BacklogOwed.hand_runs` against this tuple, and `tests/test_owed_check.py` pins
#: the rows against it too: the payload and the TypeScript declaration are checked
#: against one measurement, so the two sides of that seam cannot drift apart.
HAND_RUN_FIELDS = ("item_id", "name", "set", "cmd", "since")


def hand_run_of(fm: dict) -> dict:
    """The item's `hand_run:` block normalised, or `{}` when it carries none.

    `{set, cmd, receipt, since}`: `set` the pair set the run applies, spelled
    `"source -> target"` — the spelling `SD-STRANDED SETCHECK` prints, so the
    Step 2.5 filing branch compares strings; `cmd` the one command the run is;
    `receipt` the command that exits non-zero until it has been run; `since` when
    the debt started. A block with no `cmd` is nothing to run and so nothing to
    hold on; a block WITH a cmd and no receipt is kept, and `hand_run_pending`
    treats its missing receipt as failing — that shape ("a hand-run debt with no
    command and no receipt") is precisely what eight closed carriers settled with
    a ruling, so it must hold, not release.
    """
    raw = fm.get(HAND_RUN_KEY)
    if not isinstance(raw, dict):
        return {}
    cmd = _text(raw.get("cmd"), 500)
    if not cmd:
        return {}
    pairs = raw.get("set")
    pairs = pairs if isinstance(pairs, (list, tuple, set, dict)) else []
    return {"set": [t for t in (_text(p, 200) for p in pairs) if t],
            "cmd": cmd,
            "receipt": " ".join(str(raw.get("receipt") or "").split()),
            "since": str(raw.get("since") or "").strip()}


def _receipt_passes(receipt: str) -> tuple[bool, str]:
    """Run one receipt command: (passed, reading). Fails closed on every route
    that is not an exit code of exactly 0, and never raises — a pending
    hand-run is a state of the item, not an error of the reader."""
    if not receipt:
        return False, "names no receipt command"
    now = time.monotonic()
    try:
        window = float(os.environ.get(RECEIPT_CACHE_ENV, RECEIPT_CACHE_SECONDS))
    except ValueError:
        window = RECEIPT_CACHE_SECONDS
    with _receipt_cache_lock:
        hit = _receipt_cache.get(receipt)
        if hit and now - hit[0] < window:
            return hit[1]
    result = _run_receipt(receipt)
    with _receipt_cache_lock:
        _receipt_cache[receipt] = (time.monotonic(), result)
    return result


def _run_receipt(receipt: str) -> tuple[bool, str]:
    try:
        argv, why = _receipt_argv(receipt)
    except Exception as exc:  # noqa: BLE001 — fail closed, never raise
        return False, f"not run: could not build the sandbox ({_text(exc, 120)})"
    if argv is None:
        return False, why
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=RECEIPT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {RECEIPT_TIMEOUT_SECONDS}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not be run ({_text(exc, 120)})"
    out = _text((r.stdout or "") + (r.stderr or ""), 160)
    if r.returncode == 0:
        return True, out
    return False, f"exited {r.returncode}" + (f": {out}" if out else "")


def hand_run_pending(fm: dict) -> tuple[dict, str]:
    """The one measurement every closer reads: `({}, "")` when the item's
    hand-run is absent or its receipt passes, else `(block, why-still-open)`.

    Deliberately silent about the item's status — a closed item is `close_item`'s
    and `hand_runs`' business, not this predicate's — so every reader asks the
    same question and cannot disagree about the answer.

    FOUR write paths reach `done` / `"closed": true"` on a met landing, and all
    four ask here (#3461). The "both closers" wording that stood in this
    docstring from #3017 to #3461 is what hid the last two: a reader who believes
    there are two stops looking at two. In `git grep -n hand_run_pending
    scripts/automod/` order — that command, not this list, is the enumeration a
    reader can check, and a closer absent from it is the bug #3461 is about:

      * `owed.close_item` — the owed-check job's close (#3017);
      * `backlog._close_settled_items`' `if close:` hold, the landing sweep
        ("#3017: THE SECOND CLOSER");
      * the umbrella member-fold inside that same sweep, which before #3461
        closed a MEMBER on the UMBRELLA's landing and sha and read no guard at
        all — while `ready_confirmed` skips grouped items before its own hold;
      * `backlog.desired_statuses`' met-landing branch (#1210), which writes the
        `status_moved … done` row straight onto the board — the route that
        false-closed #3320 three seconds after the sweep refused it (#3461).

    A FIFTH reaches `done` by another road and asked here only since #4284:
    `backlog.record_verdict`'s RETIRING branch, which takes an item to `done` on a
    `stale`/`already_done` triage with no landing and no sha behind it. It was the
    closest possible miss — one branch in one function, the only closer that never
    asked — and its cost is the highest of the five, because `hand_runs` reads open
    items only: retiring a carrier there un-publishes its run with nothing left to
    relaunch it, which is why `retiring_close_held` below is the one place a waiver
    counts.

    Three more readers hold or report something that is not a close:
    `ready_confirmed` refuses the OFFER of a round (#3289), `apply_verdict`
    refuses a settle-shaped answer, and `hand_runs` is the readout all of them
    leave the debt visible in.
    """
    block = hand_run_of(fm)
    if not block:
        return {}, ""
    ok, reading = _receipt_passes(block["receipt"])
    return ({}, "") if ok else (block, reading)


#: The front-matter key that exempts a RETIRING close from the pending-hand-run hold.
#: Alan wrote this shape by hand on #4066 (`~/obsidian/backlog/4066-*.md`, the block
#: beside its `hand_run:`) on 2026-11-18, twelve days before any code read it:
#: `git grep -n hand_run_waived` over the repo was empty until #4284. So the shape is
#: his, and the reader only has to keep the one part of it that carries a reason.
HAND_RUN_WAIVED = "hand_run_waived"


def hand_run_waived(fm: dict) -> str:
    """The item's waived-why, or "" when it carries no usable waiver (#4284).

    Only a NON-EMPTY `waived_why` waives anything. #4066's block pairs a `waived:`
    timestamp with a `waived_why` that states the ruling; a block that carried only
    `waived:` would make the exemption a bare boolean anyone can type, and a close
    that deletes the only readout of an unexecuted run is exactly the thing that
    needs a stated reason. So a missing, empty, or whitespace-only `waived_why`
    answers "" and the hold stands.
    """
    raw = fm.get(HAND_RUN_WAIVED)
    if not isinstance(raw, dict):
        return ""
    return _text(raw.get("waived_why"), 600)


def retiring_close_held(fm: dict) -> tuple[dict, str]:
    """(block, why) when a RETIRING (`stale`/`already_done`) close must be refused.

    The composition the retiring closer makes, spelled out once: the same measurement
    every other closer asks, minus the case a person has waived in writing. A red
    receipt is what holds it — a discharged one answers `({}, "")` here exactly as it
    does everywhere else, so a carrier whose run has been executed is never stuck
    open by this.

    `backlog.record_verdict` inlines the two calls rather than calling this, so that
    `git grep -n hand_run_pending scripts/automod/` lists the retiring closer's own
    body and a reader can enumerate the closers from the grep. The pair here and the
    pair there are the same two functions for that reason: a third condition belongs
    in `hand_run_pending` or `hand_run_waived`, where both get it, never in one of
    the two compositions.
    """
    block, why = hand_run_pending(fm)
    return ({}, "") if not block or hand_run_waived(fm) else (block, why)


def _hold_note(block: dict, why: str) -> str:
    """The line an entry or an activity log carries when a receipt holds it:
    names the receipt command and what running it said, so a reader of the item
    can tell a held close from one nobody attempted.

    #3320: the reading must survive the line. Measured 2026-10-25, the live
    #3320 receipt is 260 chars, and the old 300-char bound cut the note off
    mid-command (`…sys.exit(0 if n >= 314 els`), dropping its own
    `exited 1: ARCHIVED=0 …` — a held close that recorded the command but not
    the reading, which is the state this line exists to distinguish. The
    receipt part is now capped at 400 and `why` is bounded by
    `_receipt_passes` at ~170, so the 650 bound can only ever cut the tail of
    a pathological receipt, never the reading; and the receipt is quoted
    verbatim instead of `repr`'d, so a receipt containing a single quote
    still appears in the log as its own text."""
    return _text(
        f"pending hand-run unexecuted — receipt "
        f"'{_text(block['receipt'], 400)}' {why}", 650)


#: The same line under a public name (#4284): the retiring closers in `backlog.py`
#: write it into an item's activity log and into their `backlog_triage` row, and a
#: reader comparing a held close across the two surfaces has to be reading one
#: builder's output on both.
hold_note = _hold_note


# ── The carrier guard (#4242) ───────────────────────────────────────────────
#
# A close moves ONE item's status, but a human-only step lives on that item's front
# matter, so closing the last open item that names a step deletes the only place the
# step was written down. #3812 did exactly that at 2026-11-09T07:29: it went
# `draft → done: closed by owed-check: every owed entry is settled` through #1909's
# empty-list branch while its person-only step lived ONLY in `human_clauses` (:111 —
# the item had no `owed_outside:` row at all) and no other open item named it. After
# the close, no open backlog file named the step anywhere. `close_item`'s four
# existing refusals (unparsed front matter, already `done`, a pending hand-run
# #3017, #3931's lost discharge) all read THIS item's file; none could see that one.
#
# Scope, stated because it is RULED, not owed. This is owed-check's route to `done`,
# and the question this note used to forward — whether to widen the guard to the other
# routes to `done` — was answered on #4242, 2026-11-19: widening refused. The other
# routes reach `done` with no carrier guard BY DECISION, not by a scope slip waiting
# for a reader to notice it. The routes, named by symbol because the line numbers under
# them move (`backlog.py`, this commit):
#
#   * the landing sweep's `_close_settled_items` `if close:` hold — :5395;
#   * the member-fold in that same sweep — :5458;
#   * `desired_statuses`' met-landing branch — :6361;
#   * `record_verdict`'s RETIRING branch, which reaches `done` on a `stale`/
#     `already_done` triage with no landing and no sha behind it at all — :8175.
#
# The first three are the met-landing routes `hand_run_pending`'s docstring enumerates
# beside this one; the retiring branch is a fourth road, and the only thing it asks of
# a human run is the hand-run predicate plus #4066's written waiver, which #4284 put
# there route by route. Reading the first three as the whole set is the #3461 mistake
# this file has now made twice — a reader who believes there are three stops at three.
#
# Both sides of the ruling were measured over the November board, and the gain is zero.
# The hole this guard exists for — an UNDISCHARGED `owed_outside` row orphaned by a
# non-owed closer — is 0 of the 4,157 done items scanned. The cost is not zero: of 498
# Nov-done items carrying at least one human-only step, 448 closed on the three
# unguarded met-landing routes (50 came through owed-check), and 296 of those 448 named
# a step no OPEN item names today, so a widened guard would have held 296 met-landing
# closes in one month. And a held met-landing does not rest; it goes back to work:
# `desired_statuses` answers it `out[iid] = ("draft", …)` at :6363, reached from the
# `hand_run_pending` call at :6361, which returns the item to the pool the dispatcher
# serves. That is what made it a capability removed, not a caution added — and it is
# also why #3017 is not the precedent to copy: that widening followed a death measured
# on the sweep's OWN route (#2998), while #3812 and #4008/#4009 are owed-check's route
# alone.
#
# Three pieces of evidence would re-open it, and all three are rows rather than
# opinion: one `owed_check` row with a non-empty `result.carrier_guard` counted over
# `promotions.jsonl` AND its monthly rotations (`_ledger_rows_merged`, :2711, is the
# reader that sees rolled-off rows — the live file alone under-counts, and the key is
# written EMPTY on an ordinary pass, so a non-empty list is a refusal and never an
# absence); or a rotation surfaced by `ledger_rows_merged` whose refused step is also
# reachable by a met landing, which is one refusal hiding from that count; or any
# measured close on one of the four routes above orphaning an undischarged
# `owed_outside` row — the #3812 shape arriving somewhere other than here. The
# owed-check job owns that measurement, not a round. And any future widening is filed
# PER CLOSER as a bounded item, the way #4284 was filed for the retiring route's
# missing hand-run reader: whether the CARRIER guard belongs on that retiring branch
# too is its own question on its own merits, never a bulk change to all four at once.

CARRIER_GUARD_PREFIX = "owed-check close refused: carrier guard"


def human_steps_of(fm: dict) -> list[str]:
    """Every step on this item that only a person's hands can do, as one list.

    Two surfaces, because the incident's step lived on the one a guard keyed on
    `owed_outside` alone would have missed: `human_clauses` (#2055's stranded
    clauses, and #3812's only record of its merge) and an `owed_outside` row that has
    NOT been discharged. A row carrying `done` is a step somebody already ran —
    #3931's revisit route exists to re-verify that claim, not to hold the item open
    — so it is not a step to carry, which is what keeps the discharged-row closes
    #3931 measured running.

    The text is `human_clauses_of`'s cleaned form, so a YAML payload fragment that is
    not a clause (`1.`, `1]}],` — #3504) cannot hold an item open."""
    from scripts.automod import backlog as B
    rows = [r for r in (fm.get(OUTSIDE_KEY) or []) if isinstance(r, dict) and not r.get("done")]
    out: list[str] = []
    seen: set[str] = set()
    for what in list(B.human_clauses_of(None, fm)) + [_text(r.get("what")) for r in rows]:
        key = _clause_key(what)
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _cites_item(text: str, item_id: int) -> bool:
    """Whether `text` names item `item_id` as `#<id>`.

    Bounded on both sides: `#4008` must not match inside `#40081`, and a bare `4008`
    in prose is a number, not a citation."""
    return re.search(rf"(?<![0-9])#{int(item_id)}(?![0-9])", text or "") is not None


def _item_id_of_path(path: Path | None) -> int | None:
    """The id an item file's name carries, by `load_item`'s own pattern
    (`scripts/automod/backlog.py`, `load_item`), so the guard needs no second parse."""
    if path is None:
        return None
    # `path.name`, not the whole path: `load_item` matches the item file's NAME, and
    # matching the full path instead found no id at all — which silently UN-skipped
    # the closing item in the scan, so it was its own carrier and the guard never
    # fired. A guard that reads its own id off a string form has to read the same
    # string its caller does.
    m = re.match(r"^(\d+)[-_]", Path(path).name)
    return int(m.group(1)) if m else None


def carrier_guard_note(steps: list[str], item_id: int | None) -> str:
    """The line a refused close leaves on the item, remedy included.

    The guard cannot tell a step a person actually ran from one a ruling made moot:
    after a ruling both sit in `owed_settled`, and only an `owed_outside` row gets
    `done` written (the write at `apply_verdict`'s `settled` branch). So it WILL
    refuse closes it should honour, and the remedy has to be part of the sentence:
    filing the carrier item (this module's `follow_up` route, or a person doing it)
    is what changes the guard's answer.

    What the sentence does NOT do is promise "the next pass may close", which is what
    SM_20261119_001957 wrote here; the review found that promise unpinned, and measuring
    it 2026-11-19 on a one-item probe board found it false for the incident's own shape.
    After a refusal `owing_items` offers the refused item again only on the
    `owed_outside` shape, and only once the synthesised entry's `recheck_after` (+1 day)
    arrives; on the `human_clauses` shape — #3812's, the one with no `owed_outside:` row
    at all — the `owed` list is now empty and `derived_entries` synthesises nothing
    because `_open_item` answers [] for the CLOSED item the caller just marked done, so
    the queue never offers it again. The refusal is therefore a HOLD for a person or a
    carrier item, not a deferral the job will revisit, and the note says who acts.

    The step text is capped at 150 and the measured worst case is 597 chars, because the
    remedy is the part a reader acts on and it must not fall off the 600 bound every
    other activity line this module writes shares."""
    more = "" if len(steps) < 2 else f" (+{len(steps) - 1} more)"
    who = f"#{item_id}" if item_id is not None else "This item"
    return _text(
        f"{CARRIER_GUARD_PREFIX}: {who} is the last open carrier of a human-only "
        f"step: {_text(steps[0], 150)}{more}. No other open backlog item carries that "
        "step or names this one, so closing here leaves the step with no open item to "
        "wait on. Remedy: file the carrier item that owns it (owed-check's `follow_up` "
        f"route, or a person can); with an open carrier on the board, closing {who} is "
        f"allowed again. Nothing here re-owes {who}: a person may have to close it.", 600)


#: The outcomes that discharge an owed entry: what #3017's hand-block treats as
#: settling one. `recheck`, `work`, `reopen` and `outside` leave the debt live.
DISCHARGING_OUTCOMES = ("settled", "ruling", "close")


def discharged_step_keys(fm: dict) -> set[str]:
    """`_clause_key`s of the steps this item's own `owed_settled` list discharges.

    Latest record per key wins, so a step settled and later answered `work` is live
    again. A record needs its evidence or ruling to count: a discharge is a measurement
    or a decision, and a bare word is neither."""
    latest: dict[str, dict] = {}
    for r in fm.get(SETTLED_KEY) or []:
        if isinstance(r, dict):
            key = _clause_key(_text(r.get("what")))
            if key:
                latest[key] = r
    return {k for k, r in latest.items()
            if r.get("outcome") in DISCHARGING_OUTCOMES
            and (_text(r.get("evidence")) or _text(r.get("ruling")))}


def uncarried_human_steps(fm: dict, *, path: Path | None = None,
                          boards: tuple[str, ...] | None = None) -> list[str]:
    """The human-only steps on this item that NO OTHER OPEN backlog item carries.

    Empty means a close orphans nothing: the item has no human-only step, or some
    open item still names each one. Non-empty means closing here would leave the
    named step with no open item to wait on — the #3812 shape.

    A step counts as carried by EITHER arm, because #4008's ruling makes both
    legitimate and they do not overlap:

      * another open item carries a step whose `_clause_key` is equal — the match
        that survives 109be9ea stripping `N.` enumerators off stored clauses
        (#3002), which is why exact text stopped matching at all;
      * another open item NAMES the closing item. #4009's title is literally
        "Blocks #4008 — PERSON-ONLY: run the 12-pair SUFFIX_SAFE apply of §4", and
        its own clause text ("Person runs §4 Step 1: copy … semantic-verdicts
        .jsonl …") is NOT text-equal to #4008's, so arm 1 alone would have refused
        the very close #4008's ruling says is legitimate.

    It reads backlog files and nothing else — `B.all_items`, `B.front_matter_of`,
    no ledger, no `workers.db`, no `kg.sqlite` — so the decision comes from the same
    board a human reads and can never be served a store a sweep has not written. The
    scan covers the whole board rather than the closing item's own `board:` value on
    purpose: a false refusal is the only harm this guard can do (the triage measured
    2297 of 4131 `done` items carrying `human_clauses:`), and a carrier is a carrier
    whatever board it sits on.

    `path` supplies the closing item's id for arm 2; without one arm 2 is inert and
    the guard degrades to arm 1, never the other way round.

    A step THIS item's owed-check already discharged (`discharged_step_keys`: its
    latest `owed_settled` record is `settled`, `ruling` or `close`, with evidence) is
    not a step to carry: the measurement or the decision it waited for is on record.
    Without that, the guard refused the very close owed-check ruled after settling
    the step, and nothing retried it — #4652, #4712, #4745, #4892, #4914, #4988 and
    #5329 sat open on 2026-12-23 with every step settled. #3812's shape is untouched:
    its step was never an owed entry, so nothing discharged it."""
    from scripts.automod import backlog as B
    fm = fm or {}
    done = discharged_step_keys(fm)
    steps = [s for s in human_steps_of(fm) if _clause_key(s) not in done]
    if not steps:
        return []
    item_id = _item_id_of_path(path)
    uncarried = list(steps)
    for other in B.all_items(boards):
        if not _open_item({"status": other.status}):
            continue
        if item_id is not None and other.id == item_id:
            continue
        if item_id is not None and (_cites_item(other.name, item_id)
                                    or _cites_item(other.body, item_id)):
            return []
        carried = {_clause_key(w) for w in human_steps_of(B.front_matter_of(other.path))}
        remaining = [s for s in uncarried if _clause_key(s) not in carried]
        if len(remaining) != len(uncarried):
            uncarried = remaining
            if not uncarried:
                return []
    return uncarried


def close_item(path: Path, why: str, *, require_rows_discharged: bool = False,
               refusal: dict | None = None) -> bool:
    """Close an open item on Lloyd's own ruling. The status move goes through
    the shared recorder, so `completed` and the activity line are the ones
    every other closer writes.

    `require_rows_discharged` is #3931's write-time guard, set only by a close
    ruled over a discharge-revisit entry: every `owed_outside` row must STILL carry
    `done` in the front matter re-read here, or the close is refused. The read that
    offered the entry and this write are not the same instant — a discharge can be
    taken back between them (a hand re-rule, or #3119's demand simply returning) —
    and closing on a discharge that no longer stands is a false `done`, the one
    failure mode this module refuses in every direction. Rows gone entirely fail the
    same way: no row, no discharge to close on.

    A pending hand-run (#3017) refuses the close: the receipt command exits
    non-zero, the status is left exactly as it was, and the refusal is written to
    the item's activity log naming the failing receipt, so a reader of the item
    can tell "held" from "nobody tried".

    The carrier guard (#4242) refuses it a fifth way, and it is the only refusal
    that reads another item: `uncarried_human_steps` names this item's human-only
    steps, and if some OTHER open item does not carry each one the close is held —
    closing the last open carrier of a person-only step deletes the only place the
    step was written down, which is how #3812's merge went unwritten on 2026-11-09.
    The refusal is on the item's activity log with its remedy, and when the caller
    passes a `refusal` dict it also learns WHY the close was refused: the steps land
    under `carrier_guard` there, which is the only route by which
    `apply_verdict`'s result — and so the fleet row — can tell this refusal from a
    hand-run hold. Both #1909's empty-list branch and the explicit `close` outcome
    pass it, so one measurement decides both.

    It sits AFTER #3931's lost-discharge test on purpose: an undischarged
    `owed_outside` row is both a lost discharge and an uncarried step, and the
    reader of that item needs to be told the discharge went away, which is the
    narrower and more actionable of the two readings.

    The replace goes through the store's one write path (`backlog._write_item`:
    cross-process lock, re-read inside it, temp-then-`os.replace`), because this
    closer runs in the owed-check job while the autocode source and the board are
    writing the same item file — a fourth bare `write_text` here would put back
    exactly the lost update #3036 is about."""
    from app.backlog_move import record_status_move
    from scripts.automod import backlog as B
    text = path.read_text(encoding="utf-8")
    fm, body = B._split_frontmatter(text)
    if B._unparsed_guard(path, text, fm, "owed.close_item"):
        return False
    if str(fm.get("status") or "") in ("done",):
        return False
    block, receipt_why = hand_run_pending(fm)
    if block:
        B.update_frontmatter(path, {}, activity=_hold_note(block, receipt_why))
        return False
    if require_rows_discharged:
        rows = [r for r in (fm.get(OUTSIDE_KEY) or []) if isinstance(r, dict)]
        lost = [_text(r.get("what"), 200) for r in rows if not r.get("done")]
        if lost or not rows:
            B.update_frontmatter(
                path, {},
                activity=("owed-check close refused: an owed_outside row lost its "
                          "discharge since the read"
                          + (f": {lost[0]}" if lost else " — the rows are gone"))[:600])
            return False
    uncarried = uncarried_human_steps(fm, path=path)
    if uncarried:
        if refusal is not None:
            refusal["carrier_guard"] = uncarried
        B.update_frontmatter(
            path, {},
            activity=carrier_guard_note(uncarried, _item_id_of_path(path)))
        return False
    if not record_status_move(fm, "done", f"closed by owed-check: {why}"[:600],
                              remove_tags=(B.NEEDS_HUMAN_TAG,)):
        return False
    fm["closed_by"] = "owed-check"
    # False only when the file on disk turned out to be the one shape no writer
    # may dump over — front matter that will not parse — and then nothing moved.
    return B._write_item(path, fm, body)


def retry_carrier_refused_closes(ledger: Path,
                                 boards: tuple[str, ...] | None = None, *,
                                 dry_run: bool = False) -> list[dict]:
    """Retry each owed-check close the carrier guard refused, once the guard would
    allow it.

    The refusal note promises "with an open carrier on the board, closing is allowed
    again", but nothing came back to close: on the `human_clauses` shape the `owed`
    list is empty after the pass, so `owing_items` never offers the item again. An
    item qualifies when its latest `owed_check` row carries a non-empty
    `result.carrier_guard`, its `owed` list is empty (nothing left for owed-check to
    ask), and `uncarried_human_steps` now answers empty. The close goes through
    `close_item`, so every other refusal (a pending hand-run, unparsed front matter)
    still applies. `boards` None is the loop's own boards (`backlog.DEFAULT_BOARDS`).
    """
    from scripts.automod import backlog as B
    boards = B.DEFAULT_BOARDS if boards is None else boards
    latest: dict[int, dict] = {}
    for d in B._ledger_events(ledger, "owed_check", merged=True):
        latest[int(d["item_id"])] = d
    out: list[dict] = []
    for item in B.open_items(boards):
        row = latest.get(item.id)
        res = (row or {}).get("result")
        if not isinstance(res, dict) or not res.get("carrier_guard"):
            continue
        fm = B.front_matter_of(item.path)
        if fm.get("owed"):
            continue
        if uncarried_human_steps(fm, path=item.path):
            continue
        why = (f"owed-check's close of {row.get('created_at') or '?'} "
               f"(session {row.get('session_id') or '?'}) was refused by the carrier guard; "
               f"every human-only step on the item is now discharged or carried, so it is "
               f"retried — {_text(row.get('summary'), 300)}")
        entry = {"item_id": item.id, "refused_at": row.get("created_at"), "why": why}
        if not dry_run:
            entry["closed"] = close_item(item.path, why)
        out.append(entry)
    return out


# The cheap first test, NOT the guard: the words one incident produced (#1772 on
# 2026-09-28, `9b22b6c2` "a placeholder follow-up is never filed"), kept because
# it is free and already right about those words. A denylist cannot close this
# property — #1932 arrived 2026-09-30 named `ignore` with the body `ignore`, and
# no list of stand-in words ever finishes, because the corpus is whatever the
# model next types into an optional field. What closes it is shape, below.
_PLACEHOLDER_NAMES = frozenset({"placeholder", "todo", "tbd", "follow-up", "follow up",
                                "untitled", "none", "n/a", "name"})

# What ends the leading token of a name: a colon, or a dash set off by spaces.
# The leads that mean "no follow-up". Narrower than `_PLACEHOLDER_NAMES` on
# purpose: "Follow-up: fix the cursor" leads with a word from that set and is work.
_NO_FOLLOW_UP_LEADS = frozenset({"none", "n/a", "nothing"})
_LEAD_SEPARATOR = re.compile(r"\s*:\s+|\s+[-–—]\s+")
# What a stand-in lead looks like when the model skips the separator (#4343).
# `_LEAD_SEPARATOR` demands whitespace on BOTH sides of a dash, so
# "(none) no escalation work filed" — the name owed-check filed #4337 from on
# 2026-11-19, and the sixth item of this exact shape after #1754, #1998, #2002,
# #2020 and #2826, all five of which were later closed as junk — has neither a
# colon nor a set-off dash, and the parenthesis survives `_bare`'s edge strip
# only for a WHOLE name, so the lead arm saw "(none) no escalation work filed"
# as one unbroken phrase and filed it. The hole is the missing separator, not
# the bracket: the bare `none no escalation work filed` passed too. Refusing any
# name whose first word is a stand-in would file nothing whenever a real
# instruction happens to begin with "None of the three callers pass session_id"
# — a name the suite already demands file — so the second half must also declare
# that nothing is left: a continuation that opens with a negation, or carrying
# the continuation itself declares that nothing is left — it opens with a
# negation. Shape, not vocabulary, and one direction only: it can refuse a junk
# name, never re-file one.
_NO_NOTHING_LEFT = re.compile(r"^(?:no|none|nothing|n/?a)\b")

# A body shorter than this with no sentence terminator in it is a token standing
# in for an instruction, not one. The margin is measured, not guessed. The job's
# own prompt (`workers/sources/owed_check.py:117-119`) asks for a body that "says
# what to change, why, and how to check it (at most six checkable clauses)", and
# the whole live population was replayed through this predicate on 2026-10-01: of
# the 142 backlog files carrying a `Filed by owed-check from #N's owed entry:`
# trailer, each replayed with its own title and the body as the model wrote it
# (trailer and `# title` heading stripped), 140 are kept and exactly 2 are
# refused — `#1772 Placeholder` (16 characters) and `#1932 ignore` (6) — while the
# shortest KEPT body is 53 characters (`#1915`, which also carries a full stop, so
# both halves of the conjunction pass it). The rule stays a conjunction because
# that is what buys the margin in both directions: a length-only floor set high
# enough to catch a lazy one-liner would have eaten #1915's 53-character real
# follow-up, and a terminator-only rule would refuse any real instruction the
# model happens to write as a bare clause.
MIN_INSTRUCTION_CHARS = 40
_SENTENCE_TERMINATORS = ".!?"
# Surrounding punctuation is decoration on an answer, so the same-token test
# strips it before comparing: `" IGNORE "` and `"Ignore."` are the same word.
_EDGE_PUNCT = string.punctuation + "\u2014\u2013\u2026\u2018\u2019\u201c\u201d"


def _bare(value: Any) -> str:
    """A name or body reduced to its answer: lower-cased, whitespace collapsed,
    stripped of the punctuation wrapped around it."""
    return " ".join(str(value or "").split()).lower().strip(_EDGE_PUNCT)


def is_real_follow_up(follow: dict) -> bool:
    """A follow-up worth filing: an instruction, not a stand-in token.

    The schema's `follow_up` object invites the model to fill it even for a
    ruling that needs none; on 2026-09-28 that filed #1772, named "Placeholder"
    with the body "Placeholder body", and on 2026-09-30 it filed #1932 named
    "ignore". Three tests, cheapest first, and the last two are structural:

    1. the denylist above — right about the words it names, open-ended as a
       mechanism, which is why #1933 stopped relying on it;
    2. the same-token test — name and body that reduce (`_bare`) to the SAME
       SINGLE WORD mean the model answered one blank twice. "ignore" / "Ignore."
       is that case, and it is refused here rather than by test 3: the body
       carries a full stop, so its shape looks like a sentence and only its
       equality with the name gives it away;
    3. the fragment test — a body under MIN_INSTRUCTION_CHARS with no sentence
       terminator anywhere in it ("nothing to do", "placeholder body") is a
       fragment. Its subject is the shape of a non-sentence and nothing else: a
       short body that does carry a terminator ("Do it.") passes this test on its
       own, and neither test consults a vocabulary, so "Ignore the 3 stale rows."
       files without anyone adding "ignore" to a list.
    """
    name = _text(follow.get("name")).strip().strip(".").lower()
    body = str(follow.get("body") or "").strip().lower()
    if not name or name in _PLACEHOLDER_NAMES or "placeholder" in name:
        return False
    # A name that LEADS with a stand-in token and then explains itself — "None —
    # ruling closes the entry" (#1998, #2002, #2020, all 2026-10-01) — is the
    # model saying there is no follow-up, in the blank where one goes.
    if _bare(_LEAD_SEPARATOR.split(name, maxsplit=1)[0]) in _NO_FOLLOW_UP_LEADS:
        return False
    # …and the same shape with the separator omitted, which the arm above cannot
    # see (#4343). Only when the continuation also says nothing is left, so a real
    # instruction that merely starts with the word still files.
    lead, _, rest = name.strip().partition(" ")
    if _bare(lead) in _NO_FOLLOW_UP_LEADS and _NO_NOTHING_LEFT.match(rest.strip()):
        return False
    if not body or body.startswith("placeholder") or body in _PLACEHOLDER_NAMES:
        return False
    bare_name = _bare(name)
    if bare_name and " " not in bare_name and bare_name == _bare(body):
        return False
    if len(body) < MIN_INSTRUCTION_CHARS and not any(c in body for c in _SENTENCE_TERMINATORS):
        return False
    return True


# ── A ruling that disowns the follow-up filed beside it (#4619) ─────────────
#
# `is_real_follow_up` and `backlog.is_derived_name` both read the CHILD — its name
# and its body — and both stay right about what they read. Neither can see the
# answer owed-check wrote on #4333 at 2026-11-26T19:53:55 (`20261126_195355_owedcheck_b0c5`):
# a ruling that opens "No follow_up filed: baseline_problem already refuses any N
# mismatch …" with a `follow_up` object naming a real imperative sentence and a
# real spec. Every shape test passes legitimately — the child IS well formed — and
# the answer still contradicts itself: #4333 settled carrying `follow_up: 4618` two
# lines under a ruling that says nothing is being filed. #4618 then bought a sweep
# (2026-11-27T04:12:42, `worth=low size=small`, parked) and an autotriage close
# (04:30:36, `stale`) against a decision its own parent record had already refused.
#
# The vocabulary is the corpus's, not invented. Replayed over the front matter of
# all 4,436 parseable `~/obsidian/backlog/*.md` on 2026-11-26: 2,133 `owed_settled`
# records carry a `ruling`, 49 of them contain one of these phrasings, and 21 of
# those 49 place it at the head of a sentence. The arms below are the whole observed
# set — `no new item filed`, `no follow-up filed`, `no follow_up filed`, `no item
# filed`, `no follow-up is filed`, `no item is filed`, `no follow_up is filed`,
# `no new item needed`, `no new item is filed`, `nothing further to file`, `no new
# item is needed`, `no new item is warranted`, `no follow-up needed` — because a
# check keyed to the one snake_case literal the witness happens to use covers 27 of
# the 188 matches the same scan found across the whole board.
_DISOWN_PHRASE = re.compile(
    r"no[\s_]+(?:new[\s_]+)?(?:follow[\s_\-]*up|item)[\s_]+(?:is[\s_]+)?"
    r"(?:filed|needed|warranted)"
    r"|nothing[\s_]+further[\s_]+(?:to[\s_]+file|filed)",
    re.IGNORECASE)

# What a sentence of a ruling actually starts with: the position of the first
# non-decoration character at the top of the text or after a terminator. Decoration
# is what the model wraps a verdict in — quotes, markdown emphasis, a `>` or a list
# marker — and `_DISOWN_PHRASE` anchored without it would miss `"No item filed"`
# and `**No new item filed**`. A colon is deliberately NOT a break: a ruling that
# reaches the phrase after one ("The verdict stands: no item filed, but add X") is
# quoting or hedging, not leading with the verdict, and its child still files.
_HEAD_DECORATION = r"\"'`*_#>\[\-\u2013\u2014\t \r\n"
_SENTENCE_HEAD = re.compile(r"^[" + _HEAD_DECORATION + r"]*"
                            r"|(?<=[.!?\n])[" + _HEAD_DECORATION + r"]*")


def ruling_disowns_follow_up(ruling: str) -> str:
    """The disownment a ruling states AS ITS VERDICT, or "" when it states none.

    Truthy means the answer refused a follow-up in its own words, so nothing should
    be filed for it. Returns the phrase it matched (normalised, lower-cased) rather
    than a bare bool so the caller can name the disownment in the note it writes.

    Only a sentence-INITIAL phrase counts, which is the whole of the design. A
    ruling is free to refer to an earlier pass's decision — "the 09-30 pass wrote no
    item filed and was wrong; add the guard anyway" names a real next step while
    containing the words — and a substring test would file nothing for it. Measured
    on the same replay as the counts above: of the 49 rulings that contain such a
    phrasing, 28 place it somewhere other than a sentence head, so anchoring is what
    keeps 28 of 49 filings alive that an unanchored check would have refused.

    The converse limit is stated rather than papered over: a ruling that LEADS with
    a disownment and then names a step anyway is refused here too. That shape
    contradicts itself in the same record, and the recorded corpus holds 21 of them,
    exactly one of which also filed a child — #4333's, which is the junk #4619. A
    forward-looking arm ("instead", "however", "but") would be the open-ended
    denylist `is_real_follow_up`'s own docstring refuses to write.
    """
    text = str(ruling or "")
    if not text.strip():
        return ""
    heads = {m.end() for m in _SENTENCE_HEAD.finditer(text)}
    found = _DISOWN_PHRASE.search(text)
    while found:
        if found.start() in heads:
            return " ".join(found.group(0).split()).lower()
        found = _DISOWN_PHRASE.search(text, found.start() + 1)
    return ""


# ── The child copy of an owed line (#2013) ──────────────────────────────────
#
# A filed follow-up quotes the parent's owed line in its trailer. Copied
# verbatim it carried the parent's `file:line` range with no root and no pin,
# and the child is what a later round opens: measured 2026-10-01, 62 of 192
# children held such a citation and #1932's child pointed `SKILL.md:240-245`
# at a paragraph that had moved to `:300-317`. The copy drops the range, keeps
# the path, says which tree the path resolves in, and names the revision it
# was read at. The parent's own entry is never rewritten.

#: label -> tree. None means "the live vault and this checkout", resolved on
#: first use; a test repoints it at temp dirs.
CITE_ROOTS: dict[str, Path] | None = None
UNPINNED = "cited at an unpinned revision"
_CITED_PATH = re.compile(
    r"(?<![\w/.~-])(?P<path>~?[\w./-]*\w\.[A-Za-z][A-Za-z0-9]{0,5}):\d+(?:-\d+)?(?![\w])")


def _cite_roots() -> dict[str, Path]:
    if CITE_ROOTS is not None:
        return CITE_ROOTS
    from app import paths
    return {"vault": paths.VAULT_ROOT, "repo": paths.LLOYD_HOME}


def _cite_label(token: str) -> str:
    """Which tree resolves `token`: `<name>-relative`, or `root unresolved`
    when none does — never a guessed root."""
    roots = _cite_roots()
    expanded = Path(token).expanduser()
    for name, root in roots.items():
        try:
            if expanded.is_absolute():
                if expanded.is_file() and expanded.resolve().is_relative_to(root.resolve()):
                    return f"{name}-relative"
            elif (root / token).is_file():
                return f"{name}-relative"
        except OSError:
            continue
    return "root unresolved"


def _cite_revision() -> str:
    """The short HEAD of each cite root that is a git checkout, e.g.
    `repo a03a7300, vault 29302c7f`; empty when none can be read."""
    parts = []
    for name, root in _cite_roots().items():
        try:
            r = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                               capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            parts.append(f"{name} {r.stdout.strip()}")
    return ", ".join(parts)


def cite_for_child(what: str, revision: str | None = None) -> str:
    """The owed line as a filed child may quote it: every `path:start-end`
    loses its range and gains a root label, and the whole carries a revision
    marker (`UNPINNED` when no revision is known)."""
    def _sub(m: re.Match) -> str:
        token = m.group("path")
        return f"{token} ({_cite_label(token)})"
    reduced = _CITED_PATH.sub(_sub, what)
    if revision is None:
        try:
            revision = _cite_revision()
        except Exception:  # noqa: BLE001 — a pin is a courtesy, never a failed filing
            revision = ""
    return f"{reduced} [{'cited at ' + revision if revision else UNPINNED}]"


#: An `amend_clause.text` that says there is no amendment. Two of the first seven
#: `clause_amended` rows were this: #2620 clause 2 became the literal text
#: `not amended — see ruling`, #3688 clause 5 became `not amended — clause 5 is
#: checkable as written… (amend_clause: null)`, and both items closed `done` on a
#: next review that graded the annotation (or, in #3688's grader's words, "the
#: clause text handed to me is the reopen annotation, not a check"). The model
#: meant "reopen, clause unchanged"; the field took its sentence as the clause.
_DECLINES_AMENDMENT_RE = re.compile(
    r"^\W*(not\s+amended|no\s+amendment|unamended|unchanged|none|n/?a|null|"
    r"keep(?:s|ing)?\s+(?:it|the\s+clause)|as\s+written|no\s+change)\b"
    r"|amend_clause\s*[:=]\s*(?:null|none)",
    re.IGNORECASE)


def declines_amendment(text) -> bool:
    """True when an `amend_clause.text` says there is no amendment to make."""
    return bool(_DECLINES_AMENDMENT_RE.search(" ".join(str(text or "").split())))


def amend_item_clause(path: Path, clause, text: str, why: str, *, item_id: int,
                      session_id: str = "") -> str:
    """Rewrite one acceptance clause on an owed-check ruling. Returns the old text.

    A review disagreement is one clause refused on two consecutive reviews, and
    until 2026-10-05 its status line read "a human decides". What the human then
    did, every time, was read the grader's own finding and either grant another
    attempt or reword the clause the grader had already called wrong as written:
    #2228's clause 5 named `backlog/data/gate.json`, which is #1883's pinned
    witness, and both reviews said the dated path the round used instead was "the
    right call" while refusing the clause "as literally written". Reopening
    without rewording sends the next round into the same refusal, so the ruling
    carries the new text.

    Not `backlog.amend_clause`: that one is the implementer's, mid-round, and is
    ratified by the review rung against a clause it graded `unsatisfiable`. This
    is the decider's, between rounds; its record is the ledger row and the item's activity line, old
    text included. Raises ValueError for an index off the list, empty text, or text over CLAUSE_MAX_CHARS
    (B.clause_within_cap refuses by name as backlog.amend_clause does, #5120); the caller keeps it owed."""
    from scripts.automod import backlog as B, state as S
    raw = path.read_text(encoding="utf-8")
    fm, _ = B._split_frontmatter(raw)
    if B._unparsed_guard(path, raw, fm, "owed.amend_item_clause"):
        raise ValueError(f"item #{item_id} front matter parsed to no keys")
    verdict = B.confirmed_verdicts(B.LEDGER_DEFAULT()).get(int(item_id)) or {}
    clauses = B.acceptance_clauses_of(verdict, fm)
    # The list `acceptance_clauses_of` read its clauses out of, UNCLEANED: that reader
    # fits every row to CLAUSE_MAX_CHARS, so an item stored with a clause above the cap
    # comes back shortened, and this call rewrites the row it was asked about (#5120).
    clause_source = fm.get("acceptance_clauses") or verdict.get("acceptance_clauses") or []
    try:
        idx = int(clause)
    except (TypeError, ValueError):
        raise ValueError(f"clause must be an integer, got {clause!r}")
    if not 1 <= idx <= len(clauses):
        raise ValueError(f"clause {idx} is off the list (item #{item_id} has {len(clauses)})")
    text = B.clause_within_cap(" ".join(str(text or "").split()), idx)
    if not text:
        raise ValueError("the amended clause text is empty")
    if declines_amendment(text):
        raise ValueError(f"the amended text says there is no amendment ({_text(text, 80)!r}); "
                         f"a reopen that keeps the clause carries no amend_clause")
    if not B.names_a_demand(text):
        raise ValueError(f"the amended text is not a clause ({_text(text, 80)!r})")
    old = clauses[idx - 1]
    if " ".join(old.split()) == text:
        raise ValueError("the amended text is the clause as it stands")
    kept = amendment_coverage(old, text)
    if kept < MIN_AMEND_COVERAGE:
        # Review finding 10: #5096's clause 1 (the attempt-refund behaviour) became a
        # doc-citation clause and the item then landed `met` on the new one. An
        # amendment rewords what was asked; a text that keeps under a quarter of the
        # old clause's words asks something else, and that is a new item.
        raise ValueError(f"the amended text keeps {kept:.0%} of clause {idx}'s words (under "
                         f"{MIN_AMEND_COVERAGE:.0%}): that replaces the clause rather than "
                         f"rewording it — file the new demand as `work`")
    clauses[idx - 1] = text
    # `store_contract` is the one place the character mark is spelled, and this write
    # goes through it too: a clause this call never asked about but the read path
    # shortened has to leave its figure on the row, or the item reads as uncut.
    mark: dict = {}
    B.store_contract(mark, clauses, clause_source)
    patch = {"acceptance_clauses": clauses,
             **({B.CLAUSE_CHARS_DROPPED_KEY: mark[B.CLAUSE_CHARS_DROPPED_KEY]}
                if B.CLAUSE_CHARS_DROPPED_KEY in mark else {})}
    B.update_frontmatter(path, patch,
                         activity=(f"owed-check ({session_id or 'session'}) amended clause {idx}: "
                                   f"{_text(why, 300)} — was: {_text(old, 400)}")[:1200])
    S.append_event({"event": "clause_amended", "by": "owed-check", "item_id": int(item_id),
                    "clause": idx, "old": old[:600], "new": text[:600],
                    "reason": _text(why, 400), "session_id": session_id},
                   path=B.LEDGER_DEFAULT())
    return old


def _reopen_refusal(item_id: int) -> str:
    """Why a `reopen` cannot be granted, or "" when it can.

    A reopen is another implement attempt, so it needs either an attempt on
    record (`B.reopen_item`) or a ledger that would keep the item in `up_next`.
    An item triage ruled out of the loop has neither, and a status written
    against the ledger lasts until the next reconcile. Fail-open: a ledger that
    cannot be read leaves the old behaviour."""
    from scripts.automod import backlog as B
    try:
        ledger = B.LEDGER_DEFAULT()
        if int(item_id) in {int(d["item_id"]) for d in B._ledger_events(ledger, "backlog_implement")}:
            return ""
        ruling = B.promotion_ruling(int(item_id), ledger=ledger)
    except Exception:  # noqa: BLE001
        return ""
    if ruling["move"]:
        return ""
    return (f"no implement attempt on record and {ruling['message']} — a round cannot take it: "
            "measure or run it in this session and rule, or file it as `work`")


def answer_collisions(answers: list[dict]) -> set[int]:
    """Every entry number that more than one answer names.

    The numbers a pass may name at all (`parse_answer` drops anything that is not
    a due entry's number), so this is a set of `n`s and not a re-validation.
    `apply_verdict` refuses to rule on any of them (#3917)."""
    seen: dict[int, int] = {}
    for a in answers:
        if str(a.get("n", "")).isdigit():
            n = int(a["n"])
            seen[n] = seen.get(n, 0) + 1
    return {n for n, count in seen.items() if count > 1}


def settle_clauses_under_discharge(path: Path, evidence: str) -> list[str]:
    """Record a just-closed item's still-stranded `human_clauses` as settled, under
    the discharge that closed it (#4368 clause 5). Returns the clauses it booked.

    The hole this closes: a discharge writes fields on the `owed_outside` ROW
    (`done`, `discharge`, `recheck_after` — the `settled` branch of
    `apply_verdict`'s `owed_outside` arm) and a close on the revisit entry writes the
    status. Neither one says anything about the item's `human_clauses`, so on the next
    pass `derived_entries` — which closes a CLOSED item's clauses against the TEXT of
    what is recorded in `owed`, `owed_settled` and `owed_outside` and finds prose in one
    row's `discharge` nowhere in that comparison — re-derived every one of them and the
    pass re-filed them as fresh asks. #4009 is that shape exactly: closed
    2026-11-19T01:09Z on one discharged row whose note covers §4 steps 1-4, and owed-check
    20261119_032459 put four new `owed_outside` rows on Mission Control's list for
    clauses that item had finished, each one naming itself as re-filed from H1-H4.

    The settle happens at the CLOSE, and only under a close that rode on a discharge
    (`_is_discharge_revisit`), which is what keeps #2055 shut: an item closed some other
    way still derives its unrecorded clauses, because nothing here booked them. It reads
    the front matter the caller just wrote rather than the caller's stale copy, and asks
    `derived_entries` — the ONE measurement of what is stranded — so this cannot record a
    different set of clauses than the next pass would have re-filed.

    `evidence` names the discharge, so each settled line carries the reason it is not
    owed: the row's own text plus what proved it. A clause that is genuinely still owed
    (not in `derived_entries` because something already records it) is never touched.
    """
    from scripts.automod import backlog as B
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    stranded = [_text(e.get("what")) for e in derived_entries(fm)]
    if not stranded:
        return []
    have = [dict(r) for r in (fm.get(SETTLED_KEY) or []) if isinstance(r, dict)]
    stamp = _stamp()
    why, cut = _bounded(evidence)
    for what in stranded:
        record = {"what": what, "outcome": "settled", "at": stamp, "evidence": why}
        if cut:
            record["artifact"] = str(path)
        have.append(_compact(record))
    B.update_frontmatter(path, {SETTLED_KEY: have},
                         activity=(f"owed-check: closed on a discharge that covers "
                                   f"{len(stranded)} human_clause(s) with no entry of "
                                   f"their own, settled here under that discharge: "
                                   f"{'; '.join(stranded)}")[:600])
    return stranded


def apply_verdict(path: Path, entries: list[dict], answers: list[dict], *, item_id: int,
                  session_id: str = "", spawn_cap: int = 3, now: datetime | None = None,
                  revision: str | None = None, generation_cap: int = 0,
                  dedupe: bool = False, refile_guard: bool = False,
                  max_reopens: int = 0, stall_backoff: bool = False) -> dict:
    """Write one owed-check answer onto the item. Returns what was done.

    `answers` is the parsed list: {"n", "outcome", "evidence", "ruling",
    "recheck_after", "follow_up": {"name", "body"}, "outside"}. An entry with
    no answer stays owed, and so does one TWO answers name: neither is applied and
    the entry gets a note saying which `n` collided (#3917 — a dict comprehension
    keyed on `n` used to keep the last one silently, which is how #3908 was
    reopened on the strength of a ruling whose `amend_clause` never reached the
    item). Item-level moves (`reopen`, `close`) run after the entries are recorded,
    at most one of them, `reopen` winning. `amended` in the result is the clauses
    `amend_item_clause` actually rewrote: the ledger's `summary` prose is checkable
    against it and against the `clause_amended` event, never against itself.

    The inflow bounds (2026-12-24, review finding 1; the account is in
    `architecture/automod.md` §3.2k "owed-check's inflow"): `spawn_cap` counts the
    follow-ups ALREADY on this item's `owed_settled` as well as this pass's, as the
    cap always said it did; with `generation_cap` N > 0 an item N owed-check filings
    deep files no child of its own; `dedupe` routes a filing through the write-time
    dedupe `backlog_write_task` uses. A follow-up any of the three withholds is
    appended to a carrier (`follow_up_carrier`) and the entry settles, rather than
    re-firing a pass a day. `refile_guard`, `max_reopens` and `stall_backoff`
    are findings 5, 10 and 6; each is off at this signature and on from the worker.
    """
    from scripts.automod import backlog as B
    now = now or _now()
    answers = collapse_duplicate_answers(answers)
    collide = answer_collisions(answers)
    by_n = {int(a["n"]): a for a in answers
            if str(a.get("n", "")).isdigit() and int(a["n"]) not in collide}
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    settled = list(fm.get(SETTLED_KEY) or [])
    outside = list(fm.get(OUTSIDE_KEY) or [])
    keep: list[dict] = []
    notes: list[str] = []
    filed: list[int] = []
    # 2026-12-24: the follow-ups this item filed on EARLIER passes. `filed` alone is
    # local to one call, so a cap of 1 "per item" was 1 per pass: 80 of 235 landed
    # items got a follow-up, some several, and 157 of 324 filings in 30 days were
    # children of an owed-check filing.
    prior_filed = [int(r["follow_up"]) for r in settled
                   if isinstance(r, dict) and str(r.get("follow_up") or "").isdigit()]
    appended: list[int] = []
    settled_before = len(settled)
    # Entries this pass ruled `outside` or discharged: progress `stall_backoff`
    # cannot see in `settled`, since neither writes there.
    moved_n: list[int] = []
    # Entries this pass held for a reason other than a dated `recheck` answer: what
    # `stall_backoff` reads to tell a pass that moved nothing from one that waited.
    held_n: list[int] = []
    # What this pass did NOT file, by reason, on the ledger row (scorecard row 19
    # counts refusals here because the derived-name filter keeps them off the board).
    withheld: dict[str, int] = {}
    # #4619: the (owed row, disowning phrase) pairs a refused filing would have put on
    # its child. Scheduled on the PARENT, and only after the `updates` write below,
    # because that write replaces the whole `owed` list with `keep` — an `add_owed` run
    # inside this loop would be overwritten by it and leave nothing on disk.
    pending_rearm: list[tuple[str, str]] = []
    amended: list[int] = []
    item_move = ""
    move_why = ""
    # Set only when the close being ruled rides on a discharge (#3931): the write
    # then re-reads the rows and refuses if any has lost its `done` since the read.
    close_needs_rows = False
    # The close that rode on it, remembered so the clauses the discharge answered can
    # be settled AFTER the status move lands (#4368 clause 5). None otherwise.
    discharge_close: dict | None = None
    # #4242: filled by `close_item` when the carrier guard is what refused this
    # pass's close, so the step it held is knowable by the caller instead of only
    # readable off the item. Both close sites below pass it; at most one runs.
    close_refusal: dict = {}
    stamp = _stamp()
    is_open = str(fm.get("status") or "") != "done"
    # One receipt read for the whole pass, on the item as it stands now: an
    # outstanding hand-run makes every settle-shaped answer on this item a
    # no-op on the debt (#3017). A closed item is not held — `close_item` is
    # already a no-op there, and running a probe for it would be pure cost.
    hand_block, hand_why = hand_run_pending(fm) if is_open else ({}, "")

    def _still_owed(entry: dict, **kw) -> None:
        """Leave one entry owed, on the surface it came from.

        `keep` is written into `owed`, so an entry that exists only because
        `outside_entries` synthesised it from an `owed_outside` row must never be
        appended there — #2055's rule, and `defer` has the same guard. Its date goes
        on the row it came from, which is what bounds how often it is ruled on
        (#538). `apply_verdict`'s five hold sites and `defer` all route through here
        so one rule governs all of them."""
        if entry.get("origin") == OUTSIDE_ORIGIN:
            row = _outside_row(outside, entry.get("what"))
            if row is not None:
                row["recheck_after"] = outside_recheck_date(
                    kw.get("recheck_after"), now, floor_hours=_outside_floor_hours(entry))
                if kw.get("note"):
                    row["note"] = _text(kw["note"], 300)
            return
        keep.append(_compact({**entry, **kw}))

    for n, e in enumerate(entries, 1):
        if n in collide:
            # An ambiguous answer: this pass cannot say which of its two answers
            # for entry `n` it meant, and either reading is a coin flip written
            # onto the board. #3908's reopen at 2026-11-08T00:09:39Z was that coin
            # flip — the amend-bearing answer lost to a filler, and the item was
            # re-offered to a second round on the strength of a ruling its own
            # clause says cannot be graded. Counted as NO recheck: `MAX_RECHECKS`
            # bounds a stubborn entry, and this is a fault in the answer format,
            # not in the entry. The date only bounds the re-fire (#538).
            _still_owed(e, recheck_after=recheck_date("", now),
                        note=f"answers collide on n={n}, still owed")
            held_n.append(n)
            notes.append(f"#{n} answers collide on n={n}, still owed")
            continue
        a = by_n.get(n)
        if a is None:
            # Unanswered this pass. Dated so the next tick does not ask again at
            # once; not counted, since the entry was never ruled on.
            _still_owed(e, recheck_after=recheck_date("", now))
            held_n.append(n)
            continue
        out = a["outcome"]
        evidence, cut = _bounded(a.get("evidence"))
        if out == "recheck" and e.get("rechecks", 0) >= MAX_RECHECKS:
            out = "ruling"
            a = {**a, "ruling": a.get("ruling") or
                 f"rechecked {MAX_RECHECKS} times without an answer; closed as unobservable: "
                 f"{evidence or 'no evidence arrived'}"}
        if out == "recheck":
            when = recheck_date(a.get("recheck_after") or "", now)
            _still_owed(e, recheck_after=when, rechecks=e.get("rechecks", 0) + 1)
            notes.append(f"#{n} recheck after {when[:10]}: {evidence}")
            continue
        if out == "reopen" and not is_open:
            # Review finding 9 (#5246, 2026-12-16): a `reopen` on a CLOSED item fell
            # through to the settle below — the entry was discharged and nothing was
            # reopened or filed. A reopen carrying a fileable follow-up is that
            # follow-up (`work`); without one the entry stays owed, counted, with a
            # note that names the refusal, and at the cap it is ruled on.
            if is_real_follow_up(a.get("follow_up") or {}):
                out = "work"
                notes.append(f"#{n} `reopen` on a closed item taken as `work`: its follow-up "
                             f"carries the attempt")
            elif e.get("rechecks", 0) >= MAX_RECHECKS:
                out = "ruling"
                a = {**a, "ruling": f"a reopen was asked on a closed item {MAX_RECHECKS} times; "
                                    f"a closed item is not reopened from here, so this is "
                                    f"ruled: {a.get('ruling') or evidence or 'no reason given'}"}
            else:
                why_not = ("`reopen` asked on a closed item, which this job does not reopen: "
                           "answer `work` with a follow_up that carries the attempt, or rule")
                _still_owed(e, recheck_after=recheck_date("", now),
                            rechecks=e.get("rechecks", 0) + 1, note=why_not)
                held_n.append(n)
                notes.append(f"#{n} reopen refused, still owed: {why_not}")
                continue
        if out == "reopen" and is_open:
            refusal = _reopen_refusal(item_id)
            if not refusal and max_reopens > 0:
                # Review finding 10: reopens were granted whenever an attempt was on
                # record (four on one item seen). Counted off this item's own settled
                # records, the same store the answers are written to.
                done_reopens = sum(1 for r in settled
                                   if isinstance(r, dict) and r.get("outcome") == "reopen")
                if done_reopens >= max_reopens:
                    refusal = (f"owed-check has reopened this item {done_reopens} times "
                               f"(max_reopens {max_reopens}): close it or rule")
            if refusal and e.get("rechecks", 0) >= MAX_RECHECKS:
                out = "ruling"
                a = {**a, "ruling": f"a reopen was asked for {MAX_RECHECKS} times and the ledger "
                                    f"cannot grant it ({refusal}); closed as not reopenable: "
                                    f"{a.get('ruling') or evidence or 'no reason given'}"}
            elif refusal:
                # The entry stays owed. Settling it and writing `up_next` left
                # #2041 with nothing owed and a status the reconciler undid two
                # minutes later (2026-10-02): no owner at all. Counted as a
                # recheck, so `MAX_RECHECKS` bounds a pass that keeps asking.
                _still_owed(e, recheck_after=recheck_date("", now),
                            rechecks=e.get("rechecks", 0) + 1, note=_text(refusal, 300))
                held_n.append(n)
                notes.append(f"#{n} reopen refused, still owed: {refusal}"[:300])
                continue
        amend = a.get("amend_clause") if isinstance(a.get("amend_clause"), dict) else {}
        if declines_amendment(amend.get("text")):
            # "not amended — …" in the text field means reopen with the clause as
            # written; booking that sentence as the clause is what closed #2620 and
            # #3688 on a contract that was not one.
            amend = {}
        if out == "reopen" and is_open and str(amend.get("text") or "").strip():
            # Before the reopen is recorded: a reopen whose clause could not be
            # reworded would send the next round into the refusal it is leaving.
            try:
                amend_item_clause(path, amend.get("clause"), amend.get("text"),
                                  a.get("ruling") or evidence, item_id=item_id,
                                  session_id=session_id)
                amended.append(int(amend.get("clause")))
                notes.append(f"#{n} clause {amend.get('clause')} amended")
            except ValueError as exc:
                _still_owed(e, recheck_after=recheck_date("", now),
                            rechecks=e.get("rechecks", 0) + 1,
                            note=_text(f"amendment refused: {exc}", 300))
                held_n.append(n)
                notes.append(f"#{n} amendment refused, still owed: {exc}"[:300])
                continue
        if refile_guard and out == "work" and names_a_human_only_step(e, a):
            # Review finding 5 (#5351's chain, 2026-12-22..23: #5379, #5388, #5389,
            # #5390, #5394, #5396). A `human-only:` step that names a real guard
            # (`backlog.is_human_only` asks `spec.classify`: a path outside the repo
            # and the vault, here `~/lloyd-data/`) is one no gated round can take.
            # Filed as `work`, triage parks the child on the same guard, its landing
            # owes the same clause, and the next pass files it again. It goes to the
            # one list a person reads instead, once, restated in place thereafter.
            out = "outside"
            withheld["human_only"] = withheld.get("human_only", 0) + 1
            a = {**a, "outside": a.get("outside") or _text(
                (a.get("follow_up") or {}).get("body") or evidence or e["what"], 400)}
            notes.append(f"#{n} `work` on a human-only step no round can take: ruled outside")
        if out == "outside":
            # One entry per clause: a second `outside` ruling on the same clause
            # restates the ask in place and keeps the date it has waited since.
            ask = {"what": e["what"], "needs": _text(a.get("outside") or evidence, 400),
                   "since": stamp}
            if e.get("origin") == OUTSIDE_ORIGIN:
                # The row is being re-ruled, so it needs the same bound a pass that
                # only looked at it leaves (#538): without it the item is due again
                # on the next tick and every ruling after the first is a re-ruling.
                ask["recheck_after"] = outside_recheck_date("", now)
            # Matched WITHOUT the `done` filter (#3809 clause 5): the old filter
            # meant a clause whose row already carried `done` fell through to
            # `outside.append(ask)`, giving one clause two rows — the discharged one
            # hidden from `outside_list`, and a fresh one beside it that nothing
            # discharges in place.
            # Now the ruling restates the row and records the discharge it takes
            # back, because a retraction written where humans read the alarm is the
            # only record this clause has.
            same = [i for i, o in enumerate(outside) if isinstance(o, dict)
                    and _clause_key(_text(o.get("what"))) == _clause_key(_text(e["what"]))]
            if same:
                prior = outside[same[0]]
                ask["since"] = str(prior.get("since") or stamp)
                if prior.get("done"):
                    ask["discharged_before"] = str(prior.get("done"))
                    if prior.get("discharge"):
                        ask["discharge_before"] = _text(prior.get("discharge"), 300)
                outside = [o for i, o in enumerate(outside) if i not in same[1:]]
                outside[same[0]] = ask
            else:
                outside.append(ask)
            notes.append(f"#{n} needs Alan's hands: {_text(a.get('outside') or evidence, 200)}")
            moved_n.append(n)
            continue
        if hand_block and out in ("settled", "ruling", "close"):
            # #3017: a ruling cannot settle a hand-run that has not been run. The
            # entry stays in `owed` — NOT `owed_settled`, because settling it is
            # what closed the eight carriers: #3011 answered its one apply-debt
            # with `ruling: see entry 1 — one entry only` at 2026-10-19T09:06:29Z
            # and the sweep below closed the item in the same write. It gets a date
            # so the item is not re-offered every tick, and no recheck is counted:
            # the pass answered, the WRITE did not, and MAX_RECHECKS bounds a
            # stubborn entry, not an un-performed command. `work` and `reopen` are
            # deliberately not held — each moves the debt somewhere visible (a
            # filed child item, a fresh attempt) instead of settling it here, and
            # `close_item` still refuses the close whatever empties the list.
            _still_owed(e, recheck_after=recheck_date("", now),
                        note=_hold_note(hand_block, hand_why))
            held_n.append(n)
            notes.append(f"#{n} held, still owed: {_hold_note(hand_block, hand_why)}")
            continue
        if e.get("origin") == OUTSIDE_ORIGIN:
            # #3809: this debt is a ROW, not an entry, and `settled` is the one
            # answer that ends it. `done` plus the evidence goes on the row — the
            # single field that clears it from `owing_items` and `outside_list`
            # together. Appending to `owed_settled` would settle an entry that was
            # never in `owed`, and the prose line that has stood in for a discharge
            # on 12 backlog items (`owed_outside discharged by hand:
            # 2026-10-30T03:01:07Z …`) is parsed by nothing, which is why four of
            # them stayed `draft` and unreachable for six days. Every other answer
            # leaves Alan's half outstanding, so the row keeps its slot and takes the
            # date the next pass honours.
            row = _outside_row(outside, e["what"])
            if row is None:
                row = {"what": e["what"], "since": stamp}
                outside.append(row)
            if out == "settled":
                row["done"] = stamp
                row["discharge"] = (evidence or _text(a.get("ruling"), 300)
                                    or "no evidence given")
                # A discharge verified NOW is next worth verifying a week then
                # (#3931) — the discharge floor, whatever kind of entry carried the
                # answer, because from this write on the row IS a discharged row.
                # Without the stamp at all `recheck_after` stays empty, the revisit
                # arm reads it as due at once, and a settled discharge is measured
                # every tick — #538's shape again, one field over.
                row["recheck_after"] = outside_recheck_date(
                    "", now, floor_hours=DISCHARGE_RECHECK_DAYS * 24)
                notes.append(f"#{n} outside debt discharged: {_text(row['discharge'], 160)}")
                moved_n.append(n)
                continue
            row["recheck_after"] = outside_recheck_date(
                "", now, floor_hours=_outside_floor_hours(e))
        record = {"what": e["what"], "outcome": out, "at": stamp}
        if evidence:
            record["evidence"] = evidence
        if out in ("ruling", "work", "reopen", "close") and _text(a.get("ruling")):
            record["ruling"], ruling_cut = _bounded(a.get("ruling"))
            cut = cut or ruling_cut
        if cut:
            # A cut field names where the whole text lives: the artifact the
            # session gave, else the session that wrote it.
            artifact = _text(a.get("artifact"), 300) or session_id
            if artifact:
                record["artifact"] = artifact
        follow = a.get("follow_up") or {}
        # A follow-up that only witnesses, records or pins the parent's own claim
        # is not filed (2026-11-22): it is a debt of THIS item and stays on its
        # `owed` list, where `MAX_RECHECKS` turns a stubborn one into a ruling.
        # Filed, each became a board item with its own triage, round, review and
        # — usually — its own witness follow-up. See `backlog._DERIVED_NAME`.
        derived = (is_real_follow_up(follow)
                   and B.is_derived_name(_text(follow.get("name"), 140)))
        if derived:
            withheld["derived"] = withheld.get("derived", 0) + 1
            notes.append(f"#{n} follow-up not filed: it only witnesses or records "
                         f"this item's own claim, so the debt stays here")
        # #4619: `record["ruling"]` is in scope here and the gate never read it. An
        # answer whose ruling OPENS with its own verdict that nothing is being filed
        # is refused the child even when the optional `follow_up` object is well
        # formed — the shape gates read only the child, and the record that settles is
        # the one that contradicts itself. `work` keeps its hold in the `elif` below
        # either way, so this arm drops no debt: an unfiled `work` still goes back owed.
        disowning = (ruling_disowns_follow_up(record.get("ruling") or "")
                     if out in ("work", "ruling") else "")
        would_file = (out in ("work", "ruling") and is_real_follow_up(follow)
                      and not derived)
        if would_file and disowning:
            notes.append(f"#{n} follow-up not filed: the ruling states {disowning} as its "
                         f"own verdict, so the child this answer named contradicts it")
            # …and a re-arm condition the same ruling named must not go with the child
            # that was never created (#4185's permanent prose, one route over). It goes
            # onto THIS item, after the `owed` write — see `pending_rearm`.
            condition = rearm_condition(record.get("ruling") or "")
            if condition:
                pending_rearm.append((_text(
                    f"Record whether the {REARM_MARKER} condition this item's own ruling "
                    f"named has fired, and reopen this when it has: {condition}", 500),
                    disowning))
        # 2026-12-24 (review finding 1): where a fileable follow-up goes — a new
        # child, or appended to a carrier when the per-item cap, the generation cap
        # or the write-time dedupe says the board already holds its place. The
        # entry settles either way; only a follow-up that cannot be written
        # anywhere falls back to filing.
        route, carrier, route_why = ("file", None, "")
        if would_file and not disowning:
            route, carrier, route_why = follow_up_route(
                path, fm, item_id, follow, prior_filed + filed, spawn_cap=spawn_cap,
                generation_cap=generation_cap, dedupe=dedupe)
            if route != "file":
                withheld[route] = withheld.get(route, 0) + 1
            if route == "covered":
                record["covered_by"] = carrier
                notes.append(f"#{n} follow-up not filed: {route_why}")
            elif route in ("carry", "merge"):
                if append_follow_up(carrier, follow, parent=item_id, what=e["what"],
                                    why=route_why, revision=revision):
                    record["appended_to"] = carrier
                    appended.append(carrier)
                    notes.append(f"#{n} follow-up appended to #{carrier}: {route_why}")
                    condition = rearm_condition(record.get("ruling") or "")
                    carrier_path = B._item_path(carrier)
                    if condition and carrier_path is not None:
                        from datetime import timedelta
                        add_owed(carrier_path,
                                 [_text(f"Record whether the {REARM_MARKER} condition #{item_id}'s "
                                        f"ruling named has fired, and reopen this when it has: "
                                        f"{condition}", 500)],
                                 kind="check",
                                 recheck_after=recheck_date(
                                     (now + timedelta(days=REARM_RECHECK_DAYS)).isoformat(), now),
                                 activity=f"owed-check: the ruling on #{item_id} named a re-arm "
                                          f"condition; scheduled on its carrier #{carrier}")
                else:
                    route = "file" if route == "merge" else "hold"
                    route_why = f"the carrier #{carrier} could not be written ({route_why})"
        if would_file and not disowning and route == "file":
            new = B.new_item(_text(follow.get("name"), 140),
                             f"{str(follow.get('body') or '').strip()}\n\n"
                             f"Filed by owed-check from #{item_id}'s owed entry: "
                             f"{cite_for_child(e['what'], revision)}",
                             status="draft", tags=[B.OWED_SPAWN_TAG])
            filed.append(new.id)
            record["follow_up"] = new.id
            # The lineage as a key, so the generation cap does not have to parse the
            # trailer above back out of prose.
            B.update_frontmatter(new.path, {OWED_PARENT_KEY: int(item_id)})
            # A ruling that names the measurement it must be re-opened on is a
            # conditional close, and the child exists precisely to carry it
            # forward — so the condition goes onto the child as a SCHEDULED owed
            # row (#4343). Left as prose inside a `ruling:` string it schedules
            # nothing: the parent goes `done`, owed-check never revisits a `done`
            # item, and `derived_entries` counts `owed_settled` as recorded, so no
            # reader was ever going to look at those words again. That is how
            # #4185's "RE-ARM only on a measured fire: …" at 2026-11-19T09:26:30Z
            # became permanent: its child #4337 was created with no owed row, and
            # `grep -l 'RE-ARM' ~/obsidian/backlog/*.md` now finds the condition in
            # no open item.
            condition = rearm_condition(record.get("ruling") or "")
            if condition:
                from datetime import timedelta
                scheduled = add_owed(
                    new.path,
                    [_text(f"Record whether the {REARM_MARKER} condition the parent's "
                           f"ruling named has fired, and reopen this when it has: "
                           f"{condition}", 500)],
                    kind="check",
                    recheck_after=recheck_date(
                        (now + timedelta(days=REARM_RECHECK_DAYS)).isoformat(), now),
                    activity=f"owed-check: the ruling on #{item_id} named a re-arm "
                             f"condition; scheduled as a re-check on #{new.id}")
                notes.append(
                    f"#{n} re-arm condition scheduled on #{new.id}" if scheduled
                    else f"#{n} named a re-arm condition that is not a demand: refused, "
                         f"the ruling stands unre-armed")
        elif out == "work" and route not in ("carry", "merge", "covered"):
            # No follow-up could be filed (cap reached, none named, a placeholder,
            # or this item's spawn cap is spent): still owed. Dated and counted
            # like every other hold: bare, the entry was due again on the next
            # tick, and 53 of 549 owed-check sessions in the week to 2026-11-09
            # were this answer repeated (#3688 took six between 08:15 and 10:16 on
            # 11-07). Counted AND bounded here, exactly as `recheck` is bounded
            # above: the sentence that stood here — "counted, `MAX_RECHECKS` turns
            # a stubborn `work` into a ruling" — described an arm no commit ever
            # added. `git grep -nw rechecks` read the cap only in the `recheck`
            # arm and the refused-`reopen` arm, so the counter climbed with
            # nothing reading it: on 2026-12-13, 36 board files carried a live
            # `work named no fileable follow-up` entry, 10 of them at `rechecks`
            # 5-14 — past the cap and still owed — 18 due again on 2026-12-14, and
            # all 36 `status: done`, which `owing_items` queues anyway. #4756 fired
            # five passes running (12-06…12-11) before the model ruled on its own.
            # At the cap the debt is retired as a `ruling` and falls through to the
            # settle below, so a debt that only a data slice could clear reaches a
            # ruling instead of re-firing daily (#5177).
            if e.get("rechecks", 0) >= MAX_RECHECKS:
                own = _text(record.get("ruling") or evidence, 400)
                out = "ruling"
                record["outcome"] = out
                # The entry's own `what` leads, so the quote survives even a
                # sentence-end cut, and the text says plainly that nothing
                # discharged it: a reader must be able to tell this retirement
                # from a settled debt.
                record["ruling"], cap_cut = _bounded(
                    f"Owed: {_text(e.get('what'), 300)} — no fileable follow-up "
                    f"arrived in {MAX_RECHECKS} owed-check passes, so this debt is "
                    f"retired as a ruling, not discharged: nothing was measured, "
                    f"filed or written that settles it."
                    + (f" The pass said: {own}" if own else ""))
                if cap_cut and not record.get("artifact"):
                    record["artifact"] = _text(a.get("artifact"), 300) or session_id
            else:
                # The note names the refusal (review finding 6): the generic "work
                # named no fileable follow-up" left the next session nothing to change,
                # so it gave the same answer up to four more times.
                why_unfiled = unfiled_work_reason(follow, derived=derived,
                                                  disowning=disowning, route_why=route_why)
                _still_owed(e, recheck_after=recheck_date("", now),
                            rechecks=e.get("rechecks", 0) + 1,
                            note=f"work named no fileable follow-up: {why_unfiled}"[:300])
                held_n.append(n)
                notes.append(f"#{n} work owed but not filed this pass: {why_unfiled}"[:300])
                continue
        if out == "reopen":
            item_move, move_why = "reopen", record.get("ruling") or evidence
        elif out == "close" and item_move != "reopen":
            item_move, move_why = "close", record.get("ruling") or evidence
            if _is_discharge_revisit(e):
                close_needs_rows = True
                # Remembered for the write after the close LANDS (#4368 clause 5): a
                # close refused by the carrier guard or a pending hand-run settles
                # nothing, because the discharge did not close the item.
                rows = [r for r in outside if isinstance(r, dict) and r.get("done")]
                # `discharge` is what `apply_verdict`'s own `settled` arm writes;
                # `done_note` is what a hand discharge leaves behind, and #4009's row
                # is that second shape. Reading only the first would book the four
                # clauses under an empty why.
                discharge_close = ("; ".join(
                    f"{_text(r.get('what'))} — discharged: "
                    f"{_text(r.get('discharge') or r.get('done_note'))}"
                    for r in rows) or _text(move_why))[:600]
        settled.append(record)
        notes.append(f"#{n} {out}: " + (record.get("ruling") or evidence)[:200]
                     + (f" -> #{record['follow_up']}" if record.get("follow_up") else ""))
    # `entries` was read before the session that answered it — up to
    # `max_duration_seconds` ago — and `keep` is built from it alone. Anything a
    # producer recorded on the item in between (a landing's post-landing check,
    # a promotion ruling's `decide`) is in `fm`, read above, and in neither
    # list; writing `keep` as the whole of `owed` deleted it with no trace
    # (2026-11-22). Text is the identity `add_owed` dedupes on, so it is the
    # one used here.
    asked = {e.get("what") for e in entries}
    late = [e for e in _recorded(fm) if e.get("what") not in asked]
    if late:
        keep.extend(late)
        notes.append(f"{len(late)} entr{'y' if len(late) == 1 else 'ies'} recorded during "
                     f"this pass kept as owed")
    updates = {OWED_KEY: keep or None, SETTLED_KEY: settled or None, OUTSIDE_KEY: outside or None}
    # Review finding 6: 262 of 798 passes ended with every entry still owed, and each
    # was due again the next day. A pass that moved nothing and held something backs
    # the item off — 2, 4, then `STALL_BACKOFF_MAX_DAYS` days — and any pass that
    # moves an entry resets it. A dated `recheck` answer is neither: it waits on its
    # own date and leaves the count alone.
    progressed = bool(len(settled) > settled_before or moved_n or filed or appended)
    if stall_backoff and progressed and fm.get(STALL_KEY):
        updates[STALL_KEY] = None
    elif stall_backoff and not progressed and held_n:
        stalls = int(fm.get(STALL_KEY) or 0) + 1
        updates[STALL_KEY] = stalls
        backoff = stall_backoff_date(stalls, now)
        held_what = {entries[i - 1].get("what") for i in held_n}
        for k in keep:
            if k.get("what") in held_what and str(k.get("recheck_after") or "") < backoff:
                k["recheck_after"] = backoff
        notes.append(f"nothing moved this pass ({stalls} in a row): held entries wait "
                     f"until {backoff[:10]}")
    from app.backlog_tags import normalize_tags
    legacy = B.NEEDS_HUMAN_TAG in normalize_tags(fm.get("tags"))
    B.update_frontmatter(path, updates,
                         activity=(f"owed-check ({session_id or 'session'}): " + "; ".join(notes))[:1500],
                         # Only when the legacy tag is there: a removal with
                         # nothing to remove would write `tags: []`.
                         remove_tags=(B.NEEDS_HUMAN_TAG,) if legacy else ())
    # #4619: a filing refused by its own ruling has no child to carry a RE-ARM
    # condition, so the condition becomes a scheduled owed row HERE. After the write
    # above, deliberately: that write replaces `owed` with `keep`, so the same
    # `add_owed` call made inside the loop would be erased by it and the condition
    # would go back to being prose in a settled `ruling:` string — #4185's failure,
    # which is what the block at the filing site exists to prevent. An item that
    # closes with this row on it is still visited: `owing_items` reads closed items
    # too, and a row is what makes it due.
    if pending_rearm:
        from datetime import timedelta
        scheduled = add_owed(
            path, [w for w, _ in pending_rearm], kind="check",
            recheck_after=recheck_date(
                (now + timedelta(days=REARM_RECHECK_DAYS)).isoformat(), now),
            activity="owed-check: a ruling disowned its own follow-up ("
                     + "; ".join(sorted({p for _, p in pending_rearm}))
                     + "); the RE-ARM condition it named is scheduled on this item "
                       "instead of on a child that was never filed")
        notes.append(f"#{item_id} re-arm condition from a disowning ruling scheduled on "
                     f"this item" if scheduled else
                     f"#{item_id} named a re-arm condition that is not a demand: refused, "
                     f"the ruling stands unre-armed")
    moved = ""
    if item_move == "reopen" and is_open:
        try:
            B.reopen_item(item_id, f"owed-check: {move_why or 'another attempt granted'}"[:400])
            moved = "reopened"
        except ValueError as exc:
            # Never attempted: nothing to reopen. Back into the implement pool
            # instead — `_reopen_refusal` already established the ledger keeps it there.
            moved = "up_next" if B.set_status(item_id, "up_next", f"owed-check: {move_why}"[:300]) \
                else f"reopen refused: {exc}"[:200]
    elif item_move == "close" and is_open:
        moved = "closed" if close_item(path, move_why,
                                       require_rows_discharged=close_needs_rows,
                                       refusal=close_refusal) else ""
    elif is_open and settled and not keep and not outside:
        # #1909: the sweep that empties the list is the sweep that closes. An open
        # item with nothing owed was a hole, not a neutral state — #1751 sat in it
        # until a hand sweep on 2026-09-30 found its entries already settled, and
        # a `decide` entry on a draft (what a `human-only:` guard leaves behind)
        # ruled settled left the same hole. The job visits only items that owe
        # something, so nothing else was ever going to look at it again, and the
        # draft it stayed in is re-offered to triage for ever.
        #
        # `not keep` alone would not do: an entry ruled `outside` leaves `keep`
        # empty and is still a debt, and one sent for recheck or left as unfiled
        # `work` stays in `keep`. This is the only place the emptiness is acted on,
        # so it is stated once, at the write.
        last = settled[-1]
        moved = "closed" if close_item(
            path, "every owed entry is settled — the last "
                  f"({last['outcome']}) at {str(last['at'])[:10]}: "
                  f"{last.get('evidence') or last.get('ruling') or 'no detail given'}"[:400],
            # #4242: this is the branch #3812 closed through — `draft → done: closed
            # by owed-check` with its person-only step in `human_clauses` and no open
            # successor — so the carrier guard has to be on it exactly as much as on
            # the explicit `close` outcome. A guard on one of two routes to the same
            # status is not a guard.
            refusal=close_refusal) else ""
    # #4368 clause 5: a discharge that CLOSED the item is the reason the item's
    # `human_clauses` are no longer owed, and that reason has to be on the record or the
    # next pass re-derives them and re-files them as fresh asks (#4009's four §4 rows).
    # Both conditions matter: `discharge_close` is set only by a close that rode on a
    # discharge, so an item closed any other way still derives its clauses and #2055's
    # hole stays shut, and `moved == "closed"` means the status move actually landed, so
    # a close the carrier guard or a pending hand-run refused settles nothing.
    clauses_settled: list[str] = []
    if moved == "closed" and discharge_close is not None:
        clauses_settled = settle_clauses_under_discharge(path, discharge_close)
        if clauses_settled:
            notes.append(f"#{item_id} settled {len(clauses_settled)} human_clause(s) "
                         "under the discharge that closed this item, instead of "
                         "re-filing them")
    elif refile_guard and moved == "closed" and [x for x in filed + appended
                                                  if x != int(item_id)]:
        # Review finding 5's second half: the pass that closes an item by filing
        # its work is the reason that item's `human_clauses` are no longer its own
        # debt. Unbooked, the closed item derives them on the next pass and files a
        # second child for the same work (#5351 → #5388/#5389/#5390, 8 minutes
        # apart). Booked here, under the carrier's id, the same way a discharge is.
        carried_by = [x for x in filed + appended if x != int(item_id)][-1]
        clauses_settled = settle_clauses_under_discharge(
            path, f"carried by #{carried_by}, the follow-up the pass that closed this "
                  f"item filed or appended its work to")
        if clauses_settled:
            notes.append(f"#{item_id} settled {len(clauses_settled)} human_clause(s) as "
                         f"carried by #{carried_by}")
    # `carrier_guard` is the steps this pass REFUSED to orphan. Empty on every
    # ordinary pass, which is what makes it countable: the item's owed-after-landing
    # check asks how many closes a week of passes refused, and a key that only
    # appeared on a refusal could not answer "zero".
    return {"remaining": len(keep), "settled": len(settled), "outside": len(outside),
            "filed": filed, "appended": appended, "withheld": withheld,
            "moved": moved, "notes": notes,
            "amended": amended,
            "clauses_settled": clauses_settled,
            "carrier_guard": close_refusal.get("carrier_guard") or []}


def outside_list(boards: tuple[str, ...] | None = None, *, backlog_dir: Path | None = None) -> list[dict]:
    """Everything on the board that only Alan's hands can do, for Mission Control."""
    from scripts.automod import backlog as B
    out: list[dict] = []
    for item in B.all_items(boards if boards is not None else B.DEFAULT_BOARDS, backlog_dir=backlog_dir):
        # Third full board walk per cycle before #3860 — see `owing_items`.
        fm = B.front_matter_of(item.path)
        for o in (fm.get(OUTSIDE_KEY) or []):
            if isinstance(o, dict) and not o.get("done"):
                out.append({"item_id": item.id, "name": item.name,
                            "what": _text(o.get("what"), 300), "needs": _text(o.get("needs"), 300),
                            "since": str(o.get("since") or "")})
    return out


def hand_runs(boards: tuple[str, ...] | None = None, *, backlog_dir: Path | None = None) -> list[dict]:
    """Every OPEN item whose `hand_run:` receipt still fails, for Mission
    Control — the pending one-command run, visible without the owed-check job
    ruling on it (#3017).

    Beside `outside_list`, and deliberately not inside it: `outside` is "only
    Alan's hands can do this" and a later ruling may mark one `done`
    (`apply_verdict`'s `outside` branch writes it, `outside_list` skips rows
    carrying `done`), which is how a hand-run debt got settled by a two-word
    answer before. This list is decided by a command's exit code and nothing
    else — no outcome vocabulary can empty it — and unlike `outside_list` it
    reads open items only, because a CLOSED item holding an unexecuted run is
    the exact state this exists to make impossible. The `set` field is the
    pair set the run applies in `"source -> target"` spelling, which is what
    lets `skills/autonomy-data-pipeline/SKILL.md`'s Step 2.5 filing branch match
    a run's printed set against a pending run and log
    `no-filing pending-hand-run-<id>` instead of filing a ninth carrier.
    """
    from app.backlog_status import CLOSED_STATUSES
    from scripts.automod import backlog as B
    out: list[dict] = []
    for item in B.all_items(boards if boards is not None else B.DEFAULT_BOARDS, backlog_dir=backlog_dir):
        if str(item.status or "").strip().lower() in CLOSED_STATUSES:
            continue
        try:
            fm, _ = B._split_frontmatter(item.path.read_text(encoding="utf-8"))
        except OSError:
            continue
        block, _why = hand_run_pending(fm)
        if block:
            out.append({"item_id": item.id, "name": item.name, "set": block["set"],
                        "cmd": block["cmd"], "since": block["since"]})
    return out


def defer(path: Path, entries: list[dict], due: list[int], *, hours: float = 24,
          why: str = "") -> bool:
    """Push due entries back without spending a recheck — for a pass that got
    no answer (the session failed), which says nothing about the entry.

    An entry synthesised from an `owed_outside` row (#3809) has nowhere to be pushed
    in `owed`: writing it there is the read-time-derivation-becomes-front-matter side
    effect #2055 names, and the reason `add_owed` dedupes against `_recorded` rather
    than `entries_of`. Its date goes on the ROW instead, floored at
    `OUTSIDE_RECHECK_HOURS` whatever `hours` says — the #538 bound is not a caller's
    knob to turn, and a sub-hour hold is the tick-per-ruling shape that produced six
    filings in 28 minutes. An entry synthesised from a DISCHARGED row (#3931) is held
    to `DISCHARGE_RECHECK_DAYS` by the same route: neither bound is a caller's."""
    from datetime import timedelta
    from scripts.automod import backlog as B
    now = _now()
    when = (now + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    synth = [e for i, e in enumerate(entries)
             if e.get("origin") == OUTSIDE_ORIGIN and i in due]
    kept = [_compact({**e, "recheck_after": when}) if i in due else _compact(e)
            for i, e in enumerate(entries)
            if e.get("origin") != OUTSIDE_ORIGIN]
    # Review finding 11: `entries` is the pre-session read, and writing `kept` as the
    # whole of `owed` erased anything a producer recorded during the session (a
    # landing's post-landing check, a promotion ruling's `decide`). `apply_verdict`
    # got this merge on 2026-11-22; the no-answer path is the same write.
    kept.extend(_compact(e) for e in late_entries(path, entries))
    if not synth:
        return B.update_frontmatter(
            path, {OWED_KEY: kept or None},
            activity=f"owed-check deferred {len(due)} entr(ies) to {when[:16]}: {why}"[:600])
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    rows = list(fm.get(OUTSIDE_KEY) or [])
    for e in synth:
        row = _outside_row(rows, e.get("what"))
        if row is not None:
            # A revisit entry is held to the discharge floor (#3931), an undischarge
            # row to the #538 day; `hours` is never either one's knob.
            row["recheck_after"] = outside_recheck_date(
                when, now, floor_hours=_outside_floor_hours(e))
    return B.update_frontmatter(
        path, {OWED_KEY: kept or None, OUTSIDE_KEY: rows},
        activity=(f"owed-check deferred {len(due)} entr(ies) to {when[:16]}: {why}"
                  f" [{len(synth)} held on their owed_outside row]"[:600]))


# ── owed-check's inflow and waste (2026-12-24, review of 2026-12-23) ─────────
#
# At the foot so no line above moves. `architecture/automod.md` §3.2k, "owed-check's
# inflow", is the account; the numbers are from the live ledger and archives.

#: The child's front-matter pointer to the item whose owed entry filed it. The
#: body trailer ("Filed by owed-check from #N's owed entry") says the same thing in
#: prose and is what children filed before this key existed are read by.
OWED_PARENT_KEY = "owed_parent"
_OWED_TRAILER = re.compile(r"Filed by owed-check from #(\d+)'s owed entry")
#: Consecutive passes that moved nothing on this item (`stall_backoff`).
STALL_KEY = "owed_stalls"
STALL_BACKOFF_MAX_DAYS = 8
#: The share of an old clause's words an amendment must keep (`amend_item_clause`).
#: Calibrated on the 31 `clause_amended` rows all-time: #5096's wholesale swap kept
#: 0 %, #5013's three rotations of the pinned file 21-32 %, every other rewording
#: 41 % or more.
MIN_AMEND_COVERAGE = 0.25
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{2,}")
_AMEND_STOP = frozenset("the and that this with for from are its not but was has have will "
                        "must when than then into each any all one".split())


def amendment_coverage(old: str, new: str) -> float:
    """The share of `old`'s content words that `new` still carries, 0..1."""
    def words(text: str) -> set[str]:
        return {w.lower().strip(".,:;") for w in _WORD.findall(str(text or ""))} - _AMEND_STOP
    before = words(old)
    if len(before) < 4:
        # Too few words to measure a share of: a two-word clause reworded is not
        # evidence of a swap, and the guard is for the swap.
        return 1.0
    return len(before & words(new)) / len(before)


def collapse_duplicate_answers(answers: list[dict]) -> list[dict]:
    """Answers that name the same entry and say the same thing, kept once.

    Review finding 6: 57 passes had colliding answers, and every one of the 61
    colliding entries carried the same outcome twice, so `answer_collisions` held
    entries the session had answered unambiguously. The same thing means the same
    outcome, the same `amend_clause` and the same follow-up name — the fields a
    write acts on; #3908's two reopens differed in `amend_clause`, and those still
    collide. Of a duplicate pair the fuller answer (longer evidence plus ruling) is
    kept, in the first one's place."""
    out: list[dict] = []
    where: dict[tuple, int] = {}
    for a in answers:
        if not str(a.get("n", "")).isdigit():
            out.append(a)
            continue
        amend = a.get("amend_clause") if isinstance(a.get("amend_clause"), dict) else {}
        follow = a.get("follow_up") if isinstance(a.get("follow_up"), dict) else {}
        key = (int(a["n"]), str(a.get("outcome") or ""),
               (str(amend.get("clause") or ""), _text(amend.get("text"), 2000)),
               _bare(follow.get("name")))
        if key not in where:
            where[key] = len(out)
            out.append(a)
            continue
        prior = out[where[key]]
        size = len(str(a.get("evidence") or "")) + len(str(a.get("ruling") or ""))
        if size > len(str(prior.get("evidence") or "")) + len(str(prior.get("ruling") or "")):
            out[where[key]] = a
    return out


def names_a_human_only_step(entry: dict, answer: dict) -> bool:
    """Whether a `work` answer is about a step no gated round can take: the entry,
    the follow-up's name, or a line of its body opens with a `human-only:` marker
    that either names a real guard (`backlog.is_human_only`, which asks
    `spec.classify`) or names a path under the live runtime data root.

    The second arm is #5351's. `is_human_only` deliberately does not count
    `~/lloyd-data/` as a guard (#3027: no gate rail refuses those bytes), and that
    is right for parking; but a round works in a worktree with its own data root and
    cannot unlink a file in the live one either, so `work` filed for it is parked by
    the same contract on every generation — six children in two days."""
    from scripts.automod import backlog as B
    follow = answer.get("follow_up") if isinstance(answer.get("follow_up"), dict) else {}
    heads = [_text(entry.get("what"), 2000), _text(follow.get("name"), 300)]
    heads += [ln.strip() for ln in str(follow.get("body") or "").splitlines() if ln.strip()]
    try:
        for h in heads:
            if not h or B._human_only_head(h) is None:
                continue
            low = h.lower()[:600]
            if B.is_human_only(h) or any(root in low for root in B._RUNTIME_DATA_ROOTS):
                return True
        return False
    except Exception:  # noqa: BLE001 — fail open: the answer is applied as written
        return False


def owed_parent_of(fm: dict, body: str) -> int | None:
    """The item whose owed entry filed this one, or None for an item owed-check
    did not file."""
    from scripts.automod import backlog as B
    raw = fm.get(OWED_PARENT_KEY)
    if str(raw or "").strip().isdigit():
        return int(raw)
    from app.backlog_tags import normalize_tags
    if B.OWED_SPAWN_TAG not in normalize_tags(fm.get("tags")):
        return None
    m = _OWED_TRAILER.search(body or "")
    return int(m.group(1)) if m else None


def owed_lineage(item_id: int, fm: dict | None = None, body: str | None = None,
                 *, max_depth: int = 32) -> list[int]:
    """`[item, parent, grandparent, …, root]` along owed-check filings.

    `len - 1` is the item's generation. An item tagged `spawned-by-owed` whose
    parent cannot be read is still generation 1 at least — the tag is the fact,
    the pointer only says where the root is — so that case returns `[item, item]`
    and the item is its own root. Cycles and missing files stop the walk."""
    from scripts.automod import backlog as B
    from app.backlog_tags import normalize_tags
    chain = [int(item_id)]
    if fm is None:
        path = B._item_path(int(item_id))
        if path is None:
            return chain
        fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
    tagged = B.OWED_SPAWN_TAG in normalize_tags(fm.get("tags"))
    while len(chain) <= max_depth:
        parent = owed_parent_of(fm, body or "")
        if parent is None or parent in chain:
            break
        chain.append(parent)
        path = B._item_path(parent)
        if path is None:
            break
        try:
            fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
        except OSError:
            break
    if tagged and len(chain) == 1:
        chain.append(int(item_id))
    return chain


def follow_up_route(path: Path, fm: dict, item_id: int, follow: dict, already: list[int], *,
                    spawn_cap: int, generation_cap: int = 0,
                    dedupe: bool = False) -> tuple[str, int | None, str]:
    """Where one fileable follow-up goes: `(route, item, why)`.

    `file` — a new child. `carry` — appended to `item`, because this item may file
    no more: it is `generation_cap` owed filings deep (its root carries it), or it
    has filed `spawn_cap` follow-ups already (the newest still open of them carries
    it, else the root). `merge` — the write-time dedupe found an OPEN item that
    already covers it. `covered` — the dedupe found a CLOSED item that does, and
    nothing is written (`backlog_write_task` refuses the same create)."""
    from scripts.automod import backlog as B
    from app.backlog_status import CLOSED_STATUSES
    lineage: list[int] | None = None
    if generation_cap > 0:
        body = B._split_frontmatter(path.read_text(encoding="utf-8"))[1]
        lineage = owed_lineage(item_id, fm, body)
        if len(lineage) - 1 >= generation_cap:
            return ("carry", lineage[-1],
                    f"#{item_id} is itself {len(lineage) - 1} owed-check filing(s) deep "
                    f"(generation_cap {generation_cap}), so its root carries the work")
    if len(already) >= max(0, int(spawn_cap)):
        for fid in reversed(already):
            child = B.item_by_id(fid)
            if child is not None and str(child.status).lower() not in CLOSED_STATUSES:
                return ("carry", int(fid),
                        f"#{item_id} has filed {len(already)} follow-up(s) (spawn_cap "
                        f"{spawn_cap}); its open follow-up #{fid} carries this one")
        if lineage is None:
            body = B._split_frontmatter(path.read_text(encoding="utf-8"))[1]
            lineage = owed_lineage(item_id, fm, body)
        return ("carry", lineage[-1],
                f"#{item_id} has filed {len(already)} follow-up(s) (spawn_cap {spawn_cap}) "
                f"and none is open; recorded on #{lineage[-1]}")
    if dedupe:
        kind, row = dedupe_follow_up(_text(follow.get("name"), 140),
                                     str(follow.get("body") or ""), exclude={int(item_id)})
        if kind == "merge":
            return ("merge", int(row["id"]),
                    f"open item #{row['id']} already covers it (write-time dedupe rule "
                    f"{row.get('rule')}, lexical {row.get('lexical')})")
        if kind == "covered":
            return ("covered", int(row["id"]),
                    f"closed item #{row['id']} already covers it (write-time dedupe rule "
                    f"{row.get('rule')}, closed as {row.get('verdict') or 'unrecorded'})")
    return ("file", None, "")


def dedupe_follow_up(name: str, body: str, *,
                     exclude: set[int] | frozenset[int] = frozenset()) -> tuple[str, dict | None]:
    """The write-time dedupe `backlog_write_task` runs for a spawn-tagged write
    (`agent_mcp/backlog.py::_dedupe`), asked of an owed-check filing: `("merge",
    open_row)`, `("covered", closed_row)` or `("", None)`. The same config block
    (`backlog.dedupe`), the same two rules, the same decision log. Fail-open: a
    dedupe that cannot run files the child, as the tool does."""
    try:
        from agent_mcp import backlog_similar as SIM
        from scripts.automod import backlog as B
        cfg = SIM.dedupe_config()
        if not cfg.get("enabled", True) or not cfg.get("merge", True):
            return "", None
        similar = SIM.similar_items(name, body, None, backlog_dir=B.BACKLOG_DIR, cfg=cfg,
                                    exclude=set(exclude))
        target = SIM.merge_target(similar, cfg=cfg)
        closed = SIM.closed_match(similar, cfg=cfg) if target is None else None
        SIM.log_decision({"action": ("merged" if target else "refused_closed" if closed
                                     else "created"), "by": "owed-check",
                          "into": (target or closed or {}).get("id"),
                          "name": name[:120], "spawn_write": True, "top": similar[:3]})
        if target is not None:
            return "merge", target
        if closed is not None:
            return "covered", {**closed, **SIM.closure_of(B.BACKLOG_DIR, int(closed["id"]))}
        return "", None
    except Exception:  # noqa: BLE001
        return "", None


def append_follow_up(carrier: int, follow: dict, *, parent: int, what: str, why: str,
                     revision: str | None = None) -> bool:
    """Append one follow-up to `carrier`'s body as a section, with an activity line.

    The write `_merge_into` makes for a merged finding, from this module: under the
    item's commit lock, refusing a front matter that did not parse. False when the
    carrier is missing or cannot be written."""
    from scripts.automod import backlog as B
    path = B._item_path(int(carrier))
    if path is None:
        return False
    name = _text(follow.get("name"), 140)
    section = (f"\n\n## Owed work carried here — {B.now_stamp()[:10]}\n\n"
               f"_From #{parent}'s owed entry ({cite_for_child(what, revision)}), named "
               f"\"{name}\"; appended rather than filed: {_text(why, 300)}._\n\n"
               f"{str(follow.get('body') or '').strip()}")
    with B.commit_lock(path) as lock:
        text = path.read_text(encoding="utf-8")
        fm, body = B._split_frontmatter(text)
        if B._unparsed_guard(path, text, fm, "owed.append_follow_up"):
            return False
        stamp = B.now_stamp()
        fm["activity_log"] = list(fm.get("activity_log") or []) + [
            f"**{stamp}** — owed-check carried #{parent}'s follow-up '{name[:80]}' here: "
            f"{_text(why, 200)}"]
        fm["updated"] = stamp
        return bool(B.BW.write_item(path, fm, body.rstrip() + section + "\n", lock=lock))


def unfiled_work_reason(follow: dict, *, derived: bool, disowning: str,
                        route_why: str = "") -> str:
    """Why a `work` answer filed nothing, in words the next session can act on."""
    if route_why:
        return route_why
    if not _text((follow or {}).get("name")):
        return "no follow_up was given: name the change and say how to check it"
    if not is_real_follow_up(follow or {}):
        return "the follow_up is a stand-in, not an instruction (a placeholder name or a fragment body)"
    if derived:
        return ("its name only witnesses or records this item's own claim, which is this "
                "item's debt: measure it now and settle, or rule")
    if disowning:
        return f"the ruling itself says {disowning}"
    return "no reason recorded"


def stall_backoff_date(stalls: int, now: datetime | None = None) -> str:
    """When an item that moved nothing `stalls` passes running is next due:
    2, 4, … days, at most `STALL_BACKOFF_MAX_DAYS`."""
    from datetime import timedelta
    now = now or _now()
    days = min(2 ** max(1, int(stalls)), STALL_BACKOFF_MAX_DAYS)
    return (now + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def late_entries(path: Path, entries: list[dict]) -> list[dict]:
    """The entries recorded on the item since `entries` was read: on disk now and
    not among what was asked."""
    from scripts.automod import backlog as B
    try:
        fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return []
    asked = {e.get("what") for e in entries}
    return [e for e in _recorded(fm) if e.get("what") not in asked]
