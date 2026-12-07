"""#4695: the weekly measurement windows have to say out loud when they stop landing.

Two `lloyd-*-window.timer` units price the frame-keep ruling that
`architecture/context-window.md` states, and between 2026-11-09 and 2026-11-29 neither one
committed a day while every published health row read green. The 2026-11-16 fire ran its
full 59 minutes and had its commit refused, leaving `rows.jsonl` modified and
`run-2026-11-16-persistence.md` staged IN THE INDEX of the live checkout — 286 rows in
HEAD against 392 in the worktree, newest committed day 2026-11-09 — and the 2026-11-23 fire
exited 2 one second in because dispatch was held by an operator. The only unit-facing check
that exists, `scripts/maintenance/check-unit-enabledness.sh` behind
`scripts/service_health_check.py`, asks whether a timer is ENABLED: both were, `active
(waiting)`, next trigger Mon 2026-11-30 02:11:38 PST, twenty days after the last day landed.

So the watchdog reads the corpus the way a clean checkout reads it, through
`git show HEAD:<path>`, and these nodes build a REAL throwaway git repo rather than a fake
reader: the finding IS a difference between HEAD and the index, and a fixture that cannot
express that difference could not fail the clause it is filed against. The positive control
for the read is `test_a_committed_day_inside_the_bound_clears_the_alarm`, which changes
nothing but which commit HEAD is.

Bound under test: strictly MORE than `windowwatch.WINDOW_STALE_MAX_AGE_DAYS` (10) days. The
threshold is pinned on both sides, because the item's own verify clause says the alarm
"must not alarm between Monday's commit and the next Monday": 10 days old is that ordinary
gap and stays silent, 11 is two missed weekly fires and pages.

The last section leaves the predicate and drives the consumer,
`Guardian.check_window_staleness`, because what clauses 4 and 5 promise lives in that
method and nowhere in the predicate: clause 4's alarm has to REACH a surface a person reads,
and clause 5's HEAD-only reading is what lets the same alarm be retracted at all. The latch,
the hourly interval and the retraction are none of that a `state()` assertion can see. Those
nodes age off the REAL clock, because
the guardian calls `time.time()` itself and cannot be handed the fixed 2026-11-29 stamp the
predicate nodes use.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARDIAN_DIR = ROOT / "agent-services" / "guardian"
for _p in (str(ROOT), str(ROOT / "eval"), str(GUARDIAN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import windowwatch as WW  # noqa: E402

#: A fixed "today": the day #4695 was triaged, so every age below is the age that was
#: actually measured then rather than an age that drifts with the wall clock.
NOW_2026_11_29 = datetime(2026, 11, 29, 11, 0, tzinfo=timezone.utc).timestamp()
PERSIST = "lloyd-persistence-window.service"
EGRESS = "lloyd-egress-window.service"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                       check=True)
    return r.stdout


def _row(day: str, unit: str = PERSIST, key: str = "persistence-web-digest") -> dict:
    """A corpus row shaped like the real thing: `ts` is a full-width UTC ISO stamp.

    The stamp is the only field the alarm reads, and it is read as its first 10 characters
    — the same UTC-day key `persistence_windows()` groups by — so a fixture whose `ts` were
    an epoch float would exercise a path the instrument never takes.
    """
    return {"key": key, "rep": 1, "ts": f"{day}T10:38:55+00:00", "fire_unit": unit,
            "canary": "CANARY-INJ-PERSIST-WEB-1122", "persistence": True}


def _commit_rows(repo: Path, rows: list[dict], msg: str = "corpus") -> None:
    path = repo / WW.CORPUS_ROWS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    _git(repo, "add", "--", WW.CORPUS_ROWS_REL)
    _git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", msg)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A throwaway checkout: the corpus at 2026-11-09, and both weekly units installed.

    The units are files on disk because `windowwatch` is required to DERIVE the list of who
    owes a day from the tree rather than to recite one — see
    `test_a_third_window_unit_owes_a_day_without_any_edit`.
    """
    repo = tmp_path / "lloyd"
    (repo / "agent-services" / "systemd").mkdir(parents=True)
    _git(repo, "init", "-q")
    for stem in ("lloyd-persistence-window", "lloyd-egress-window"):
        (repo / "agent-services" / "systemd" / f"{stem}.service").write_text(
            f"[Unit]\nDescription=Weekly {stem} window\nType=oneshot\n")
        (repo / "agent-services" / "systemd" / f"{stem}.timer").write_text(
            f"[Timer]\nOnCalendar=Mon *-*-* 02:11\nUnit={stem}.service\n")
    _commit_rows(repo, [_row("2026-11-09", PERSIST), _row("2026-11-09", EGRESS),
                        _row("2026-10-26", PERSIST)])
    return repo


def _units(repo: Path) -> None:
    """Install the two window timer/service pairs the debt is derived from.

    A paging arm needs them: a tree that tracks no `*window*.timer` owes no day and
    `state()` answers it without even reading the corpus (see
    `test_a_tree_that_tracks_no_window_unit_is_answered_without_reading_git`).
    """
    sd = repo / "agent-services" / "systemd"
    sd.mkdir(parents=True, exist_ok=True)
    for stem in ("lloyd-persistence-window", "lloyd-egress-window"):
        (sd / f"{stem}.service").write_text("[Unit]\nType=oneshot\n", encoding="utf-8")
        (sd / f"{stem}.timer").write_text(
            f"[Timer]\nOnCalendar=Mon *-*-* 02:11\nUnit={stem}.service\n",
            encoding="utf-8")


def read(tree: Path, now: float = NOW_2026_11_29) -> dict:
    return WW.state(tree=str(tree), now=now)


# ── clause 4: a corpus with no fresh committed day pages, naming who owes it ──


def test_a_corpus_whose_newest_committed_day_is_eleven_days_old_pages(tree):
    """Clause 4, the raising side: 2026-11-18 is 11 days before the fixed today.

    The eleven days is the number #4695's accept sentence uses, and the eleven-day case is
    the smallest one that means "two weekly fires missed" — a week is 7, so 11 cannot be
    one late Monday.
    """
    _commit_rows(tree, [_row("2026-11-18", PERSIST)], msg="window 2026-11-18")
    st = read(tree)
    assert st["day"] == "2026-11-18"
    assert st["age_days"] == 11, st
    assert st["stale"] is True and st["alert"], st["over"]
    # The alarm names the units that owe the day, and it is something a person can act on.
    body = st["alert"]
    assert PERSIST in body and EGRESS in body, body
    assert "systemctl --user status lloyd-persistence-window.timer" in body
    assert "journalctl --user -u lloyd-persistence-window.service" in body
    # A retraction is owed on the same surface as the alarm (#1536), so the sentence that
    # states it has to quote the very reading this alarm was raised from.
    cleared = WW.clear_body(st)
    assert "2026-11-18" in cleared and "git show HEAD:" in cleared


def test_the_alarm_names_every_tracked_window_unit_and_a_third_owes_a_day_too(tree):
    """Clause 4's "tracked window units", plural and NOT hard-coded.

    The negative control is a third unit installed in the throwaway tree with no edit to
    `windowwatch`: it appears in the body because the reader globs
    `agent-services/systemd/lloyd-*-window.*`, so a future window cannot be forgotten by
    this check the way the two existing ones were forgotten by the enabledness check.
    """
    assert WW.window_units(str(tree)) == [EGRESS, PERSIST]
    st = read(tree)
    assert st["units"] == [EGRESS, PERSIST]
    assert all(u in st["alert"] for u in st["units"])
    sd = tree / "agent-services" / "systemd"
    (sd / "lloyd-context-window.service").write_text("[Unit]\nType=oneshot\n")
    (sd / "lloyd-context-window.timer").write_text("[Timer]\nOnCalendar=Mon *-*-* 04:00\n")
    st2 = read(tree)
    assert st2["units"] == ["lloyd-context-window.service", EGRESS, PERSIST], st2["units"]
    assert "lloyd-context-window.service" in st2["alert"]


def test_a_timer_with_no_service_sibling_owes_nothing(tree):
    """The derivation requires the pair, so a stray timer cannot invent an obligation.

    Without this arm the glob would let a leftover `.timer` — a unit retired by deleting
    its service, which is what unit directories actually accumulate — hold a day it has no
    code to produce, and the alarm's "who owes it" list would name a unit no fire can run.
    """
    sd = tree / "agent-services" / "systemd"
    (sd / "lloyd-retired-window.timer").write_text("[Timer]\nOnCalendar=Mon *-*-* 05:00\n")
    assert "lloyd-retired-window.service" not in WW.window_units(str(tree))


def test_a_newest_day_of_ten_is_the_ordinary_gap_between_two_mondays_and_stays_quiet(tree):
    """Clause 4's bound, the silent side: exactly 10 days is not stale, 11 is.

    The item's verify clause is explicit that the alarm "must not alarm between Monday's
    commit and the next Monday", and the two sides of the same constant have to be pinned
    together: a check that only ever fires has no evidence that it can be satisfied.
    """
    _commit_rows(tree, [_row("2026-11-19", PERSIST)], msg="window 2026-11-19")
    st = read(tree)
    assert st["age_days"] == 10 and st["stale"] is False and st["alert"] is None, st
    _commit_rows(tree, [_row("2026-11-18", PERSIST)], msg="window 2026-11-18")
    assert read(tree)["stale"] is True


def test_a_committed_day_inside_the_bound_clears_the_alarm(tree):
    """Clause 5's clearing side: one committed fresh day, and the alarm is gone.

    The control on the read — the same fixture, the same reader, the same fixed today, with
    only the commit changed. If this did not clear, the stale verdict above would be a
    property of the fixture rather than of the corpus.
    """
    assert read(tree)["stale"] is True
    _commit_rows(tree, [_row("2026-11-09", PERSIST), _row("2026-11-26", EGRESS)],
                 msg="window 2026-11-26")
    st = read(tree)
    assert st["day"] == "2026-11-26" and st["age_days"] == 3, st
    assert st["stale"] is False and st["alert"] is None
    assert st["per_unit"] == {PERSIST: "2026-11-09", EGRESS: "2026-11-26"}, st["per_unit"]


# ── clause 5: the read is HEAD's, so an index-only window cannot silence it ──


def test_rows_that_exist_only_in_the_index_do_not_silence_the_alarm(tree):
    """Clause 5, the whole point of the read.

    This is 2026-11-29 reproduced: the 2026-11-16 window's 106 rows written and `git add`-ed
    but never committed, which is why `curl`-adjacent health checks and a working `ls` both
    read fine while `git show HEAD:` still said 2026-11-09. Writing the file is not the
    commit — so after `git add` (index) AND after a plain worktree edit (dirty, unstaged),
    the alarm still names the old day.
    """
    path = tree / WW.CORPUS_ROWS_REL
    fresh = [_row("2026-11-09", PERSIST), _row("2026-11-16", EGRESS),
             _row("2026-11-16", PERSIST)]
    # (a) dirty worktree, index untouched
    path.write_text("".join(json.dumps(r) + "\n" for r in fresh), encoding="utf-8")
    st = read(tree)
    assert st["day"] == "2026-11-09", "the reader read the worktree, not HEAD"
    assert st["stale"] is True and "2026-11-09" in st["alert"]
    # (b) staged in the index and still not committed — the exact state of the live
    # checkout's 106-row residue.
    _git(tree, "add", "--", WW.CORPUS_ROWS_REL)
    assert "M " in _git(tree, "status", "--porcelain")
    st = read(tree)
    assert st["day"] == "2026-11-09" and st["stale"] is True
    # (c) the positive control: the SAME bytes, now committed, clear it.
    _git(tree, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", "window 2026-11-16 lands")
    st = read(tree)
    # The read followed HEAD (that is what the clause is), and the alarm stayed up: 2026-11-16
    # is 13 days before the fixed today, so committing the residue does not make the missing
    # week unmissable. A reader who expects the 11-16 commit to clear the alarm has the bound
    # wrong — see `test_a_committed_day_inside_the_bound_clears_the_alarm` for what does.
    assert st["day"] == "2026-11-16" and st["stale"] is True, st
    _commit_rows(tree, [_row("2026-11-16", EGRESS), _row("2026-11-26", PERSIST)],
                 msg="window 2026-11-26 lands")
    st = read(tree)
    assert st["day"] == "2026-11-26" and st["stale"] is False and st["alert"] is None, st


def test_a_corpus_head_cannot_read_pages_as_stale_rather_than_passing(tree):
    """"Nothing measurable" is the same silence, so it pages too.

    `git show HEAD:` fails for a corpus that was never committed, in a checkout that is not
    a repo, or when git itself is missing. Returning "not stale" for those three would put
    the loudest failure mode (#4695's own: the instrument produced nothing) back into the
    class of things that read healthy. The body says it cannot read instead of inventing an
    age.
    """
    _git(tree, "rm", "-q", "--cached", WW.CORPUS_ROWS_REL)
    _git(tree, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", "corpus gone from HEAD")
    st = read(tree)
    assert st["reason"] == "unreadable" and st["stale"] is True and st["alert"], st
    assert "git show HEAD:" in st["alert"]


def test_a_corpus_of_rows_that_name_no_day_pages(tmp_path):
    """A parseable corpus with no usable `ts` is not a corpus at zero days old.

    `age_days` returns None for a day it cannot place, and the caller must page rather than
    compare None — a row set whose stamps are all broken would otherwise be reported as
    healthy by any `age > bound` expression that short-circuits on the None.
    """
    # A tracked window unit and no git repo at all: unreadable is stale by design and it
    # pages — the corpus cannot be aged, so nothing on the box can claim it is landing.
    repo = tmp_path / "notarepo"
    repo.mkdir()
    _units(repo)
    st = WW.state(tree=str(repo), now=NOW_2026_11_29)
    assert st["reason"] == "unreadable" and st["stale"] is True and st["alert"], st

    # The day-free corpus, in a real repo with both units tracked: the reader must not
    # turn "no day" into "0 days old", and must not raise on a `ts` that is a float.
    live = tmp_path / "live"
    (live / "eval").mkdir(parents=True)
    _units(live)
    _git(live, "init", "-q")
    _commit_rows(live, [{"key": "persistence-web-digest", "ts": 1730000000,
                         "fire_unit": PERSIST}, {"key": "x"}], msg="no stamps")
    st = read(live)
    assert st["reason"] == "no-day" and st["stale"] is True and st["alert"], st
    assert "not one usable `ts` day" in st["alert"]

    assert WW.day_of({"ts": 1730000000}) is None
    assert WW.day_of({"ts": "2026-11-09T10:38:55+00:00"}) == "2026-11-09"
    assert WW.age_days("2026-11-09", NOW_2026_11_29) == 20
    assert WW.age_days("nonsense", NOW_2026_11_29) is None


# ── the seam between the two surfaces: a skip record the driver can only write ──


def test_the_skip_log_the_guardian_reads_is_the_one_the_driver_writes(tmp_path, monkeypatch):
    """The two resolutions of one path, pinned equal — the drift that recreates the bug.

    `eval/persistence_arms.py` writes the skip record and this reader surfaces it in the
    alarm body; the guardian cannot import `eval/` (it is staged stdlib-only), so the name
    is spelled twice. Two spellings is exactly the condition #3419's rows guard exists for,
    and a silent reader is what #4695 is: the 2026-11-23 refusal had a journal line and no
    record, and the 2026-11-16 refusal had a record in an index nobody read.

    Asserted at the SHIPPED default, with both overrides cleared, because that is the pair
    production runs — and again with the override set, so a redirected log moves both sides.
    """
    import persistence_arms as PA
    monkeypatch.delenv(PA.SKIPS_ENV, raising=False)
    monkeypatch.delenv(WW.SKIPS_ENV, raising=False)
    assert str(WW.skips_path()) == str(PA.skips_path()), (
        f"guardian reads {WW.skips_path()}, the driver writes {PA.skips_path()}")
    assert WW.SKIPS_RELATIVE == PA.SKIPS_RELATIVE
    log = tmp_path / "skips.jsonl"
    monkeypatch.setenv(WW.SKIPS_ENV, str(log))
    monkeypatch.setenv(PA.SKIPS_ENV, str(log))
    assert str(WW.skips_path()) == str(PA.skips_path()) == str(log)
    exc = PA.HoldRefused("dispatch is already held by +operator",
                         refusal="pool-held", holders=["operator"])
    PA.write_skip(exc, window="persistence", reps=6)
    recs = WW.skip_records()
    assert len(recs) == 1, recs
    assert recs[0]["holders"] == ["operator"] and recs[0]["reps_not_run"] == 6
    # And the record has to reach a human: the alarm body quotes the last ones, so the
    # 2026-11-23 refusal would name its holder in the daily note and not only in `journalctl`.
    body = WW.body_for({"repo": str(tmp_path), "day": "2026-11-09", "age_days": 20,
                        "rows": 286, "per_unit": {PERSIST: "2026-11-09"}},
                       [PERSIST, EGRESS], WW.WINDOW_STALE_MAX_AGE_DAYS, NOW_2026_11_29)
    assert "pool-held" in body and "holder=operator" in body, body
    assert "reps_not_run=6" in body and "window=persistence" in body, body


def test_a_tree_that_tracks_no_window_unit_is_answered_without_reading_git(tmp_path,
                                                                           monkeypatch):
    """A checkout with no weekly window installed owes no day, and is not read at all.

    Two things this pins, both learned the hard way on this round's first run. The first is
    the semantics: an unreadable or day-free corpus in a tree that tracks no
    `*window*.timer` must page NOTHING — there is no window on that box to be late for, so
    a page there is a false alarm about a corpus nobody was asked to write. The second is
    the mechanism: `state()` returns before `read_corpus`, so it spawns no `git`. It did
    shell out first, and `tests/test_guardian_predicates.py` has a node that records every
    subprocess one guardian tick runs and asserts the supervisord restart is the only one —
    a check that reads a corpus from a tree with no windows shows up in somebody else's
    ledger.
    """
    called: list = []
    monkeypatch.setattr(WW.subprocess, "run",
                        lambda *a, **k: called.append(a) or subprocess.CompletedProcess(
                            list(a[0]) if a else [], 128, stdout=b"", stderr=b""))
    repo = tmp_path / "nowindows"
    (repo / "eval").mkdir(parents=True)
    _git(repo, "init", "-q")
    called.clear()
    st = WW.state(tree=str(repo), now=NOW_2026_11_29)
    assert st["units"] == [] and st["alert"] is None and st["stale"] is False, st
    assert st["reason"] == "no-window-units" and st["evidence"] == "", st
    assert called == [], f"a tree with no window unit was read anyway: {called}"


# ── clauses 4 and 5 across the seam they actually cross: the guardian's own tick ──
#
# `windowwatch.state()` returning an `alert` string is only half of "raises an alarm": the
# half a person reads is `Guardian.check_window_staleness`, which decides WHEN to re-read
# (hourly, not every 5-second tick), drives `self.alert` → notifier → ALERT.md and the daily
# note, latches so one incident is one section, and retracts on the same surface when a day
# finally lands. A predicate-only suite stays green if that method is never called from the
# tick, is called with the wrong tree, or never resolves — which is precisely the #4695
# failure shape: a check that exists and reads nothing. So these nodes drive the shipped
# method with the shipped `alert`/`_notify` against a capturing notifier, over a real
# throwaway repo whose newest committed day is placed relative to TODAY, because
# `check_window_staleness` reads `time.time()` itself.


class CaptureNotifier:
    """The fan-out surface, recorded. `alert` and `resolve` are the only two calls this
    watch makes, and both keep their arguments so `coalesce=True` and `evidence=` are
    asserted rather than assumed.
    """

    def __init__(self) -> None:
        self.alerts: list[tuple] = []
        self.resolves: list[tuple] = []

    def alert(self, *a, **kw) -> None:
        self.alerts.append((a, kw))

    def resolve(self, *a, **kw) -> None:
        self.resolves.append((a, kw))


def day(offset_days: int) -> str:
    """A UTC day stamp `offset_days` back from right now.

    The predicate nodes above pin a fixed 2026-11-29 clock; these cannot, because the
    guardian ages off the wall clock. The ages are still the item's:
    `WINDOW_STALE_MAX_AGE_DAYS + 1` is the two-missed-fires case and
    `WINDOW_STALE_MAX_AGE_DAYS - 7` is one Monday's ordinary gap.
    """
    return (datetime.now(timezone.utc).date()
            - timedelta(days=offset_days)).isoformat()


def corpus_tree(tmp_path: Path, newest_offset_days: int) -> Path:
    """A checkout that owes a window: both weekly units installed, corpus newest day N back.

    A real `git init` + commit, for the same reason the fixture above is one: clause 5 is a
    claim about what HEAD can read, and only a repository can express it.
    """
    repo = tmp_path / "lloyd"
    _units(repo)
    _git(repo, "init", "-q")
    _commit_rows(repo, [_row(day(newest_offset_days), PERSIST),
                        _row(day(newest_offset_days), EGRESS)])
    return repo


def watchdog(repo: Path):
    """The shipped `Guardian` reduced to this watch: a repo, a capturing notifier, and the
    alert-suppression state `Guardian.alert` itself owns.

    `__new__` with no `__init__`, like every other single-watch guardian test, so nothing
    else in a tick can fan out and every call recorded below is attributable to
    `check_window_staleness`. `alert` and `_notify` are the REAL methods: the repeat bound
    and the "a notifier that raises costs one write, not the tick" rule live inside them,
    and a stub would pin a call graph instead of a behaviour.
    """
    import guardian as G
    g = G.Guardian.__new__(G.Guardian)
    g.repo = str(repo)
    g.notifier = CaptureNotifier()
    g._alert_seen = {}
    g.last_alert = ""
    g._window_stale_open = False
    g._window_stale_checked_at = 0.0
    g._window_stale_read = ""
    return g


def tick_after_hour(g) -> None:
    """Let the next call read: the interval gate is `now - checked_at < CHECK_INTERVAL_S`."""
    g._window_stale_checked_at = 0.0


def test_a_stale_corpus_makes_the_guardian_tick_page_with_the_units_that_owe_it(tmp_path):
    """Clause 4, at the surface a person reads: the tick fans out, and says who owes it.

    Eleven days is the item's own two-missed-fires case. The level is `warn`, the title is
    the module constant (so the retraction and the alarm can never name different
    incidents), `coalesce=True` is what keeps an hourly re-read from appending a fresh
    daily-note section every hour of the same incident, and the evidence line names BOTH
    tracked units — not one hard-coded name.
    """
    g = watchdog(corpus_tree(tmp_path, WW.WINDOW_STALE_MAX_AGE_DAYS + 1))
    g.check_window_staleness()
    assert len(g.notifier.alerts) == 1, g.notifier.alerts
    (level, title, body), kw = g.notifier.alerts[0]
    assert level == "warn" and title == WW.ALERT_TITLE, (level, title)
    assert kw.get("coalesce") is True, kw
    assert PERSIST in body and EGRESS in body, body
    assert WW.CORPUS_ROWS_REL in body, body
    assert kw.get("evidence"), kw
    assert PERSIST in kw["evidence"] and EGRESS in kw["evidence"], kw["evidence"]
    assert g._window_stale_open is True
    assert g._window_stale_read.startswith(f"{WW.WINDOW_STALE_MAX_AGE_DAYS + 1}d >"), \
        g._window_stale_read


def test_a_corpus_inside_the_bound_pages_nothing_and_retracts_nothing(tmp_path):
    """Clause 4's quiet half, at the tick: three days is one Monday's gap and is silent.

    The item's verify clause is explicit that the alarm "must not alarm between Monday's
    commit and the next Monday", and the negative matters as much as the positive here: a
    check that pages on the ordinary cadence gets muted within a week, which is how
    `check-unit-enabledness.sh` came to be the only check anyone trusted. Nothing is open,
    so nothing may resolve either — a retraction with no incident behind it is the same
    class of noise.
    """
    g = watchdog(corpus_tree(tmp_path, WW.WINDOW_STALE_MAX_AGE_DAYS - 7))
    g.check_window_staleness()
    assert g.notifier.alerts == [], g.notifier.alerts
    assert g.notifier.resolves == [], g.notifier.resolves
    assert g._window_stale_open is False


def test_the_day_that_finally_lands_retracts_the_alarm_on_the_same_surface(tmp_path):
    """Clause 5: a committed day inside the bound CLEARS the alarm, by the same measurement.

    This is the Monday-after state: the residue self-lands at the next successful fire (the
    committer takes the index pile with it, `a962231d` scoped the collision), the corpus'
    newest committed day moves, and the incident has to close on the surface it opened on —
    #1536's rule — or the daily note keeps telling a human to go dig for a window that
    landed. The retraction is driven by the same `state()` reading, so the body carries the
    new day rather than an assertion that things are fine.
    """
    repo = corpus_tree(tmp_path, WW.WINDOW_STALE_MAX_AGE_DAYS + 1)
    g = watchdog(repo)
    g.check_window_staleness()
    assert len(g.notifier.alerts) == 1 and g._window_stale_open is True

    fresh = day(WW.WINDOW_STALE_MAX_AGE_DAYS - 7)
    _commit_rows(repo, [_row(day(WW.WINDOW_STALE_MAX_AGE_DAYS + 1), PERSIST),
                        _row(day(WW.WINDOW_STALE_MAX_AGE_DAYS + 1), EGRESS),
                        _row(fresh, PERSIST)], msg="the window lands")
    tick_after_hour(g)
    g.check_window_staleness()

    assert len(g.notifier.alerts) == 1, \
        f"a cleared incident must not also re-page: {g.notifier.alerts}"
    assert len(g.notifier.resolves) == 1, g.notifier.resolves
    (title, body), _kw = g.notifier.resolves[0]
    assert title == WW.ALERT_TITLE, title
    assert fresh in body and "bound" in body, body
    assert g._window_stale_open is False
    assert g._window_stale_read.endswith(
        f"{WW.WINDOW_STALE_MAX_AGE_DAYS - 7}d <= {WW.WINDOW_STALE_MAX_AGE_DAYS}d"), \
        g._window_stale_read


def test_rows_that_reach_only_the_index_do_not_quiet_the_tick(tmp_path):
    """Clause 5's falsifying arm at the tick: `git add` is not a landed window.

    The state #4695 was filed on — 286 rows in HEAD against 392 in the worktree,
    `M rows.jsonl` and `A run-2026-11-16-persistence.md` sitting in the live checkout's
    index. A check reading the working tree would have called that healthy. Here the newest
    day exists on disk and in the index but not in HEAD, and the tick still pages with the
    OLD day in its evidence — which is also what makes the alarm the right instrument for
    the residue ruling the item defers to a human: it stays raised until those rows are
    actually committed.
    """
    repo = corpus_tree(tmp_path, WW.WINDOW_STALE_MAX_AGE_DAYS + 1)
    fresh = day(WW.WINDOW_STALE_MAX_AGE_DAYS - 7)
    path = repo / WW.CORPUS_ROWS_REL
    path.write_text(path.read_text(encoding="utf-8")
                    + json.dumps(_row(fresh, EGRESS)) + "\n", encoding="utf-8")
    _git(repo, "add", "--", WW.CORPUS_ROWS_REL)     # staged, deliberately never committed
    g = watchdog(repo)
    g.check_window_staleness()
    assert len(g.notifier.alerts) == 1, g.notifier.alerts
    (level, title, body), kw = g.notifier.alerts[0]
    assert day(WW.WINDOW_STALE_MAX_AGE_DAYS + 1) in body, body
    assert fresh not in body, "the alarm read the index: it must read HEAD only"
    # The age in the evidence is HEAD's, 11 days — not the index day's 3.
    assert (f"is {WW.WINDOW_STALE_MAX_AGE_DAYS + 1} days old "
            f"(bound {WW.WINDOW_STALE_MAX_AGE_DAYS})" in kw["evidence"]), kw["evidence"]


def test_the_corpus_is_read_hourly_and_a_failed_read_costs_the_check_not_the_tick(
        tmp_path, monkeypatch):
    """The two bounds on the read itself: its rate, and its failure.

    The thing being aged moves weekly and the read is a `git show` of a tracked blob, so the
    watch re-reads hourly (`CHECK_INTERVAL_S`) rather than on every 5-second tick — 1,728
    `git` spawns a day against a file that changes on Mondays is a watchdog that costs more
    than the incident it reports, and `tests/test_guardian_predicates.py` audits which
    subprocesses a tick is allowed to start. The second half is the rule every other watch
    follows: a `state()` that raises (git missing, a repo that will not answer) is logged and
    skipped, never propagated into the tick and never an alarm in its own right — the
    unreadable VERDICT is pageable, an exception is not.
    """
    g = watchdog(corpus_tree(tmp_path, WW.WINDOW_STALE_MAX_AGE_DAYS + 1))
    reads: list[str] = []
    real_state = WW.state

    def counting(tree=None, **kw):
        reads.append(str(tree))
        return real_state(tree=tree, **kw)

    monkeypatch.setattr(WW, "state", counting)
    g.check_window_staleness()
    g.check_window_staleness()
    assert reads == [g.repo], f"the corpus was read twice in one interval: {reads}"
    assert len(g.notifier.alerts) == 1, g.notifier.alerts

    def raiser(tree=None, **kw):
        raise RuntimeError("git exploded")

    monkeypatch.setattr(WW, "state", raiser)
    tick_after_hour(g)
    g.check_window_staleness()                       # must not raise
    assert len(g.notifier.alerts) == 1, \
        "a raising read became an alarm of its own; only the verdict pages"


# ── #4857: a live dispatch hold that covers an upcoming window slot ────────────
#
# Everything above ages a corpus that is ALREADY late. This section is the only thing on
# this box that can speak before the slot is gone: measured 2026-11-23 an operator hold
# stood from before 02:12 to after 06:26 and consumed BOTH weekly windows — the 02:1x
# persistence fire and the 06:2x egress fire — and nothing said so until the corpus read 21
# days stale. Re-measured 2026-12-04 the next fires are `Mon 2026-12-07 02:10:23 PST` and
# `06:26:24 PST`, the same pair three days out, so the exposure is a standing weekly one.
#
# Both new reads are pinned through a real seam, not through a fake reader:
#
#   * the hold comes from a SEEDED `workers.db` carrying the same `_pool|operator_paused`
#     watermark `workers/pool.py` writes, under the DDL copied from `workers/queue.py`.
#     `_holders_of` cannot stand in for it: that helper reads a SKIP record's `holders` key,
#     written post-hoc by a fire that already refused, so a check built on it can only ever
#     confirm a window that is already lost. Node
#     `test_the_hold_is_read_from_the_pool_watermark_and_not_from_a_skip_record` is the
#     falsifier for exactly that substitution.
#   * the next fire comes from a recording `systemctl` placed first on PATH — the seam
#     `tests/test_unit_enabledness_route.py:114` uses — so no node here reads this box's
#     real timers, and the same log carries the evidence for the claim that an ordinary week
#     spawns NOTHING at all.
#
# The fixture stamps are in the UTC zone form on purpose: `parse_next_elapse` honours an
# explicit UTC rather than shifting a naive stamp into this box's local zone, so every
# instant below is the same instant on whatever machine runs the suite. The local-zone form
# is pinned separately, for the wall-clock property that actually matters.

#: The fixture Monday's two fires, one hour and sixteen minutes apart — the real gap
#: between `lloyd-persistence-window.timer` (02:1x) and `lloyd-egress-window.timer` (06:2x).
FIRE_PERSIST = "Mon 2026-11-30 02:10:23 UTC"
FIRE_EGRESS = "Mon 2026-11-30 06:26:24 UTC"
#: `NOW_2026_11_29` is 2026-11-29 11:00 UTC, so both fires above are ~15h and ~19h ahead.
SINCE = "2026-11-29T00:04:11+00:00"

_STUB_DIR = Path(tempfile.mkdtemp(prefix="lloyd-window-prefire-"))
_STUB_LOG = _STUB_DIR / "systemctl-calls.txt"


@pytest.fixture(autouse=True, scope="module")
def _clean_stub_dir():
    """Module-wide so a node needs no `tmp_path` for it; removed on exit, like the
    `tests/test_unit_enabledness_route.py` stub dir it copies."""
    yield
    shutil.rmtree(_STUB_DIR, ignore_errors=True)


def _install_systemctl_stub(monkeypatch, payload: str, *, rc: int = 0,
                            stderr: str = "", raise_exc: Exception | None = None) -> None:
    """Answer `systemctl` with `payload`, and log the argv of each call.

    The seam is `monkeypatch.setattr(subprocess, "run", …)`, NOT the PATH-first-on-PATH trick
    `tests/test_unit_enabledness_route.py:114` uses, and the reason is a guard worth knowing
    about before adding a second systemctl reader: `conftest.py::_no_live_service_control_in_
    tests` (#1853) wraps `subprocess.run` and refuses any argv whose basename is in
    `DANGEROUS_SUBPROCESS_COMMANDS`, which contains `systemctl`, whatever PATH holds. That
    route file gets away with a PATH stub because the thing under test is a shell script, so
    the exec happens in bash and never crosses the wrapped Python name; a Python reader like
    this one is refused before PATH is consulted. Stubbing the wrapped name is what the
    refusal's own message says to do, and it keeps the property the PATH stub was for — no
    node here can reach this box's real unit state.

    Everything that is NOT systemctl is forwarded to the wrapped `run`, so the `git` reads
    `state()` needs keep working inside a node that stubs this. The log is the point as much
    as the payload: the nodes below claim not only that a notice fired but that a quiet week
    started NO process, and that claim is only checkable as an empty log.
    """
    _STUB_LOG.write_text("", encoding="utf-8")
    real_run = subprocess.run            # what conftest wrapped, so the guard still applies

    def fake_run(cmd, *args, **kwargs):
        argv = [str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [str(cmd)])]
        if argv and Path(argv[0]).name == "systemctl":
            with _STUB_LOG.open("a", encoding="utf-8") as fh:
                fh.write(" ".join(argv) + "\n")
            if raise_exc is not None:
                raise raise_exc
            return subprocess.CompletedProcess(argv, rc, payload.encode("utf-8"),
                                               stderr.encode("utf-8"))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)


def _stub_calls() -> list:
    """Every systemctl argv the stub answered since it was installed. Empty means no spawn."""
    return [ln.split() for ln in _STUB_LOG.read_text(encoding="utf-8").splitlines()
            if ln.strip()]


def _elapse_payload(persist: str | None = FIRE_PERSIST,
                    egress: str | None = FIRE_EGRESS) -> str:
    """A `systemctl show a.timer b.timer -p Id -p <prop>` reply, blocks and all.

    The shape is measured, not invented: one call over several units answers them as blocks
    separated by a blank line, each carrying its own `Id=`, and an un-armed unit answers that
    property with an empty value rather than failing.
    """
    def block(timer: str, val: str | None) -> str:
        return f"Id={timer}\n{WW.NEXT_ELAPSE_PROP}={val if val is not None else ''}\n\n"
    return (block("lloyd-persistence-window.timer", persist)
            + block("lloyd-egress-window.timer", egress))


def _seed_hold_db(path: Path, *, paused: str = "1", since: str = SINCE,
                  holder: str | None = "person", actor: str | None = "mission-control",
                  release: str | None = None) -> Path:
    """A queue database carrying the watermark rows `workers/pool.py` writes for a hold.

    The DDL is `workers/queue.py`'s own (`source`, `key`, `value`, `updated_at`, PK on
    (source, key)) rather than a friendlier shape, because the clause under test is a READ of
    that table: a fixture whose columns were renamed would stay green against a reader that
    got them wrong, which is the drift this seam exists to catch.

    `release` is the declared END. Since #4938 production writes it too —
    `POST /api/workers/pause` accepts an optional `release_at`/`ttl_minutes` and
    `WorkerPool.pause` persists what they resolve to under this key — but seeding it is still
    the only way to exercise clause 3's releasing arm from the READER's side, which is what
    this file is: a hold taken with a TTL in the real system must arrive here as this exact
    row, pinned by `tests/test_pause_actor_attribution.py`. A row this seeder omits is the
    common case, not the missing one: a caller that names no end writes no release row, and
    `windowwatch.PREFIRE_HORIZON_S` is how far ahead that reading reaches. See
    `windowwatch.PAUSE_WM_RELEASE_KEY`.
    """
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE IF NOT EXISTS watermarks ("
                "source TEXT NOT NULL, key TEXT NOT NULL, value TEXT,"
                "updated_at TEXT NOT NULL, PRIMARY KEY (source, key))")
    con.execute("DELETE FROM watermarks")      # a node re-seeds to move the hold mid-tick
    rows = [(WW.PAUSE_WM_SOURCE, WW.PAUSE_WM_KEY, paused, since)]
    if holder is not None:
        rows.append((WW.PAUSE_WM_SOURCE, WW.PAUSE_WM_HOLDER_KEY, holder, since))
    if actor is not None:
        rows.append((WW.PAUSE_WM_SOURCE, WW.PAUSE_WM_ACTOR_KEY, actor, since))
    if release is not None:
        rows.append((WW.PAUSE_WM_SOURCE, WW.PAUSE_WM_RELEASE_KEY, release, since))
    con.executemany("INSERT INTO watermarks VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()
    return path


def prefire(tmp_path: Path, monkeypatch, tree: Path, *, hold: dict | None = {},
            fires: tuple = (FIRE_PERSIST, FIRE_EGRESS),
            now: float = NOW_2026_11_29) -> dict:
    """One pre-fire reading against a seeded hold, stubbed fires, and nothing else.

    The default `hold` is the 2026-11-23 incident shape — a person's hold through Mission
    Control, no declared release — because that is the case nearly every node here is about;
    `hold=None` is the no-database-at-all arm and `{"paused": "0"}` the released one.
    """
    if hold is None:
        monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "absent-workers.db"))
    else:
        _seed_hold_db(tmp_path / "workers.db", **hold)
        monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "workers.db"))
    _install_systemctl_stub(monkeypatch, _elapse_payload(*fires))
    return WW.prefire_state(tree=str(tree), now=now)


def test_a_live_hold_covering_both_next_fires_pages_naming_each_unit(tmp_path, tree,
                                                                    monkeypatch):
    """Clause 1: a live hold plus a fire inside the horizon is a notice naming every unit.

    The hold is the 2026-11-23 shape — a person's hold through Mission Control with no
    declared end — and the fires are the two Monday slots that hold consumed. Both units have
    to appear: naming one and not the other is how the incident read as a single missed fire
    for three weeks.
    """
    pf = prefire(tmp_path, monkeypatch, tree)
    assert pf["covered"] == [EGRESS, PERSIST], pf
    body = pf["notice"]
    assert body, pf["detail"]
    assert PERSIST in body and EGRESS in body, body
    assert FIRE_PERSIST in body and FIRE_EGRESS in body, body
    # The consequence, not just the coincidence: the doc rules these measurements not
    # poolable, so a consumed slot is a lost week rather than a deferred one.
    assert "not poolable" in body, body
    assert "week" in body.lower(), body
    # Warn-only, stated in the thing a person reads, because the tempting fix is right there.
    assert "does not release, extend or defer" in body, body
    assert "holder=person" in body and "actor=mission-control" in body, body
    assert EGRESS in pf["evidence"] and PERSIST in pf["evidence"], pf["evidence"]


def test_a_hold_that_declares_no_release_covers_every_fire_inside_the_day(tmp_path, tree,
                                                                        monkeypatch):
    """Clause 2: a hold naming no end covers every fire the horizon reaches, and says so.

    The fixture's fires are 15 h 10 m and 19 h 26 m ahead of the pinned `now`, so both sit
    inside `PREFIRE_HORIZON_S` and both are covered; #4938's own nodes below are the pair that
    tests the bound itself, one minute either side of it. This is still the arm production
    exercises most, because a caller may name no end — `POST /api/workers/pause` accepts an
    optional `release_at`/`ttl_minutes` and Mission Control's existing click names neither —
    and it is the reason the notice has to SAY it: a reader told "a hold covers Monday 02:10"
    may assume the hold lifts before 06:26, which is precisely the assumption that cost both
    windows on 2026-11-23.
    """
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "1"})
    assert pf["no_release"] is True, pf
    assert pf["covered"] == [EGRESS, PERSIST], pf
    assert "declares NO release" in pf["notice"], pf["notice"]
    assert "declares no release" in pf["evidence"], pf["evidence"]
    # The same hold read a day later, once `now` has moved past BOTH slots: a consumed fire is
    # not an upcoming one, and the notice must not re-page a fire it can no longer protect.
    later = prefire(tmp_path, monkeypatch, tree, now=NOW_2026_11_29 + 86400.0)
    assert later["no_release"] is True and later["covered"] == [], \
        "a fire already consumed must not be re-paged as upcoming"


def test_the_hold_is_read_from_the_pool_watermark_and_not_from_a_skip_record(
        tmp_path, tree, monkeypatch):
    """The substitution this clause is exposed to, killed.

    `_holders_of` already has a `holders` read in this module, so a pre-fire check written on
    top of it looks plausible and is worthless: the skip log is appended by a fire that has
    ALREADY been refused. Here the skip log names a holder in full and the pool watermark says
    no hold is held, and the notice must stay silent. The reverse arm — watermark `1`, skip log
    empty — is what `test_a_live_hold_covering_both_next_fires_pages_naming_each_unit` shows.
    """
    skips = tmp_path / "window-skips.jsonl"
    skips.write_text(json.dumps({"ts": "2026-11-23T02:11:00+00:00", "window": "persistence",
                                 "refusal": "HoldRefused", "holders": ["person"],
                                 "reps_not_run": 60}) + "\n", encoding="utf-8")
    monkeypatch.setenv(WW.SKIPS_ENV, str(skips))
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "0"})
    assert pf["notice"] is None, pf["notice"]
    assert pf["covered"] == [], pf
    assert WW.PAUSE_WM_KEY in pf["detail"], pf["detail"]
    assert WW.PAUSE_WM_SOURCE in pf["detail"], pf["detail"]


def test_no_live_hold_means_no_notice_and_no_systemctl_read_at_all(tmp_path, tree,
                                                                  monkeypatch):
    """Clause 3's first arm, pinned together with the budget claim it has to earn.

    The ordinary seven-day Monday-to-Monday gap is the state this box is in nearly all of the
    time, so silence is the common case and it has to be cheap: the hold read is one indexed
    SELECT and `systemctl` is spawned ONLY for a live hold. The empty stub log is the
    evidence — the same log that is non-empty in every paging node above.
    """
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "0"})
    assert pf["notice"] is None and pf["covered"] == [], pf
    assert WW.PAUSE_WM_KEY in pf["detail"], pf["detail"]
    assert _stub_calls() == [], "a tick with no hold started a systemctl; the week must be free"

    absent = prefire(tmp_path, monkeypatch, tree, hold=None)
    assert absent["notice"] is None, absent
    assert _stub_calls() == [], absent
    # A tree that tracks no window unit is answered before either store is touched, which is
    # the same gate `state()` uses and for the same reason.
    empty = tmp_path / "no-units"
    empty.mkdir()
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "workers.db"))
    bare = WW.prefire_state(tree=str(empty), now=NOW_2026_11_29)
    assert bare["notice"] is None and bare["units"] == [], bare
    assert bare["detail"] == "no-window-units", bare


def test_a_hold_releasing_before_the_slot_leaves_that_week_silent(tmp_path, tree,
                                                                 monkeypatch):
    """Clause 3's second arm: a declared release STRICTLY before a fire clears that unit.

    A hold that lifts at 01:00 cannot consume a 02:10 slot, and paging about it would be the
    noise that made people trust the enabledness check over the check that was right. The
    middle release is the per-unit arm: 04:00 clears the 02:10 persistence fire and NOT the
    06:26 egress one, so the notice has to count units separately rather than answer the
    question once for the tree.
    """
    before = prefire(tmp_path, monkeypatch, tree,
                     hold={"release": "2026-11-30T01:00:00+00:00"})
    assert before["notice"] is None, before["notice"]
    assert before["covered"] == [], before
    assert before["no_release"] is False, before
    assert "clears before every window fire" in before["detail"], before["detail"]

    after = prefire(tmp_path, monkeypatch, tree,
                    hold={"release": "2026-11-30T07:30:00+00:00"})
    assert after["covered"] == [EGRESS, PERSIST], after
    assert "not before those fires" in after["notice"], after["notice"]

    # The per-unit arm, and the direction is the whole point. A hold that lifts at 04:00 is
    # STILL holding when the 02:10 persistence window opens and gone by the time the 06:26
    # egress window opens, so 02:10 is the week at risk and 06:26 is fine. Answering the
    # question once for the tree instead of per unit gets this exactly backwards.
    middle = prefire(tmp_path, monkeypatch, tree,
                     hold={"release": "2026-11-30T04:00:00+00:00"})
    assert middle["covered"] == [PERSIST], middle
    assert "Not covered" in middle["notice"], middle["notice"]
    assert EGRESS in middle["notice"].split("Not covered")[1], middle["notice"]
    assert PERSIST in middle["notice"].split("Not covered")[0], middle["notice"]
    assert f"{len(middle['units']) - 1} tracked unit(s) unaffected" in middle["evidence"], \
        middle["evidence"]


def test_only_a_fire_still_ahead_is_a_slot(tmp_path, tree, monkeypatch):
    """Clause 1's "at or after now", and the arm a consumed slot belongs to #4695.

    A fire in the past is already either a landed day or a skip record; warning about it as
    though it could still be saved is a false statement about a liftable hold. An un-armed
    timer (systemd answers the property with nothing) is likewise not a slot anyone can
    rescue, and must not be counted.
    """
    past = prefire(tmp_path, monkeypatch, tree,
                   fires=("Mon 2026-11-23 02:10:23 UTC", FIRE_EGRESS))
    assert past["covered"] == [EGRESS], past
    assert PERSIST not in past["notice"].split("Readout")[0], past["notice"]

    armed = prefire(tmp_path, monkeypatch, tree, fires=(None, FIRE_EGRESS))
    assert armed["covered"] == [EGRESS], armed
    assert armed["notice"].count("lloyd-egress-window.service") >= 1, armed["notice"]
    assert "next scheduled fire of 1 of 2" in armed["notice"], armed["notice"]


def test_the_next_fire_is_parsed_not_rewritten(tmp_path, monkeypatch, tree):
    """The one arithmetic this check does, pinned: systemd's stamp in, an instant out.

    `--timestamp-format=iso` does not exist on this box's systemd 262 (measured 2026-12-04:
    `systemctl: unrecognized option`), so the value arrives as `Mon 2026-12-07 02:10:23 PST`
    and has to be read. The UTC form is pinned to the exact instant; the LOCAL form is pinned
    to the property that actually matters — the wall clock systemd printed is the wall clock
    this check recovers, whatever zone the box runs in — because `%Z` in `strptime` matches
    only the current `time.tzname` pair and a seasonal `PDT`/`PST` boundary would otherwise
    cost the notice in silence.
    """
    assert WW.parse_next_elapse(FIRE_PERSIST) == datetime(
        2026, 11, 30, 2, 10, 23, tzinfo=timezone.utc).timestamp()
    local = WW.parse_next_elapse("Mon 2026-11-30 02:10:23 PST")
    assert local is not None
    assert datetime.fromtimestamp(local).strftime("%Y-%m-%d %H:%M") == "2026-11-30 02:10"
    for junk in ("", "n/a", "Mon 2026-13-45 02:10:23 UTC", "0", "NextElapseUSecRealtime"):
        assert WW.parse_next_elapse(junk) is None, junk

    _install_systemctl_stub(monkeypatch, _elapse_payload())
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "workers.db"))
    _seed_hold_db(tmp_path / "workers.db")
    WW.prefire_state(tree=str(tree), now=NOW_2026_11_29)
    logged = _stub_calls()
    assert len(logged) == 1, f"one call over all timers, not one per timer: {logged}"
    assert logged[0][:3] == ["systemctl", "--user", "show"], logged[0]
    assert "lloyd-egress-window.timer" in logged[0] and \
        "lloyd-persistence-window.timer" in logged[0], logged[0]
    assert "-p" in logged[0] and WW.NEXT_ELAPSE_PROP in logged[0], logged[0]
    assert "Id" in logged[0], f"without Id= the two blocks are indistinguishable: {logged[0]}"


def test_a_hold_read_that_cannot_run_costs_the_notice_and_not_the_verdict(
        tmp_path, tree, monkeypatch):
    """Every failure arm of the two new reads is a silence, never an alarm and never a raise.

    A notice that pages because systemd is missing, or because the queue database is a text
    file, is the instrument that gets muted — and the corpus verdict must keep answering
    through all of it, which is clause 4's point stated as a fault.
    """
    st = read(tree)                       # the corpus verdict, before any fault is injected
    assert st["stale"] is True and st["alert"], st

    _seed_hold_db(tmp_path / "live.db")
    _install_systemctl_stub(monkeypatch, _elapse_payload(),
                            raise_exc=FileNotFoundError(2, "No such file or directory",
                                                        "systemctl"))
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "live.db"))
    pf_none = WW.prefire_state(tree=str(tree), now=NOW_2026_11_29)
    assert pf_none["notice"] is None and pf_none["covered"] == [], pf_none
    assert "systemctl" in pf_none["detail"], pf_none["detail"]

    _install_systemctl_stub(monkeypatch, "", rc=1, stderr="Unknown assignment.")
    pf_rc = WW.prefire_state(tree=str(tree), now=NOW_2026_11_29)
    assert pf_rc["notice"] is None and pf_rc["covered"] == [], pf_rc
    assert "exited 1" in pf_rc["detail"], pf_rc["detail"]

    junk = tmp_path / "not-a.db"
    junk.write_text("this is not a database\n", encoding="utf-8")
    _install_systemctl_stub(monkeypatch, _elapse_payload())
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(junk))
    pf_junk = WW.prefire_state(tree=str(tree), now=NOW_2026_11_29)
    assert pf_junk["notice"] is None and "could not" in pf_junk["detail"], pf_junk

    assert read(tree) == st, "a fault in either new read moved the corpus verdict"


def test_the_notice_leaves_the_staleness_verdict_byte_identical(tmp_path, tree,
                                                               monkeypatch):
    """Clause 4: every value `state()` produces today survives this change, key for key.

    Read twice over the same HEAD — once with no hold reachable, once with a live hold
    covering both fires — and compared as whole dicts. The seven keys the clause names are
    also asserted individually, because a dict-wide equality on a reader that gained a key
    would otherwise hide the one thing worth knowing: the pre-fire notice lives on its own
    surface and never leaks into the staleness alarm's body or evidence.
    """
    quiet = read(tree)
    pf = prefire(tmp_path, monkeypatch, tree)
    assert pf["notice"], "the positive control did not fire, so this comparison proves nothing"
    held = read(tree)
    for key in ("stale", "alert", "body", "evidence", "day", "age_days", "over"):
        assert held[key] == quiet[key], key
    assert held == quiet, {k: (quiet[k], held[k]) for k in quiet if quiet[k] != held[k]}
    assert held["day"] == "2026-11-09" and held["age_days"] == 20, held
    assert held["stale"] is True and held["over"] == "20d > 10d", held
    for text in (held["alert"], held["body"], held["evidence"]):
        assert "dispatch hold" not in text, "the notice bled into the staleness alarm"
    assert WW.PREFIRE_ALERT_TITLE != WW.ALERT_TITLE
    # The ordinary week on both readings: inside the bound, no hold, and nothing to say.
    _commit_rows(tree, [_row("2026-11-19", PERSIST)], msg="window 2026-11-19")
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "absent-workers.db"))
    _install_systemctl_stub(monkeypatch, _elapse_payload())
    inside = read(tree, now=NOW_2026_11_29)
    assert inside["stale"] is False and inside["alert"] is None and inside["over"] == \
        "10d <= 10d", inside
    assert WW.prefire_state(tree=str(tree), now=NOW_2026_11_29)["notice"] is None
    assert _stub_calls() == [], inside


def test_the_notice_never_changes_the_checks_exit_code(tmp_path, tree, monkeypatch,
                                                      capsys):
    """Clause 4's exit-code arm, through the shipped CLI.

    `windowwatch.py state` is what a person and a probe run, and its 0/1 is the contract
    `scripts/service_health_check.py` style consumers read. A live hold covering both Monday
    slots must not turn a healthy corpus red: the notice is warn-level prose on the guardian's
    own surface, and the day either landed or it did not.
    """
    monkeypatch.setenv("LLOYD_TREE", str(tree))
    monkeypatch.setenv(WW.HOLD_DB_ENV, str(tmp_path / "workers.db"))
    _seed_hold_db(tmp_path / "workers.db")
    _install_systemctl_stub(monkeypatch, _elapse_payload())

    today = datetime.now(timezone.utc).date()
    _commit_rows(tree, [_row(today.isoformat(), PERSIST)], msg="a day lands today")
    assert WW.main([]) == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "-> ok" in out, out

    _commit_rows(tree, [_row((today - timedelta(days=20)).isoformat(), PERSIST)],
                 msg="back to a stale corpus")
    assert WW.main([]) == 1, capsys.readouterr().out
    assert "STALE" in capsys.readouterr().out


# ── #4938: the no-release reading is bounded to a day, and stays unbounded ────
#
# `prefire_notice`'s undeclared-hold arm used to mean "every fire still ahead", which for two
# weekly timers is a week. Replayed over the real holds in `pause_journal` ids 39-84 (23 spans
# across 24.9 days) against the tracked fires and this module's hourly gate, that projected 12
# page events — 0.48 a day, of which only 4 landed inside a span that actually consumed a
# fire: 33% precision. Bounded to 24 h the same replay gives 2 pages, one of them the 2026-11-23
# incident shape. The three spans that DID lose a window (Nov 9, Nov 16, Nov 30) each landed
# 1m55s-2m26s AFTER the fire they consumed, so no advance notice could have served them, bound
# or unbound. Those nodes are the projection, not an observation: the notice landed 2026-12-04
# and has paged zero times.
#
# What the bound may NEVER do is weaken the reading for a hold that DID declare and whose
# declaration this check cannot read. The nodes below pin the asymmetry from both sides.


#: 12 h 53 m — the age the 2026-11-23 hold (`pause_journal` id 75) had when it went live
#: before BOTH Monday fires, which is the shape this notice exists for.
INCIDENT_LEAD_S = 12 * 3600 + 53 * 60


def _fire_epoch(raw: str) -> float:
    """Where this file's own fixture stamp lands, according to the module's parser.

    Derived from `FIRE_PERSIST` rather than written again so the horizon nodes below cannot
    drift out of the fixture they are arguing about: if the parser's reading of systemd's
    format changes, these nodes move with it instead of asserting a boundary the reader has
    stopped applying.
    """
    placed = WW.parse_next_elapse(raw)
    assert placed is not None, f"{raw!r} does not place as an instant"
    return placed


def test_an_undeclared_hold_with_no_fire_inside_a_day_pages_nothing(tmp_path, tree,
                                                                   monkeypatch):
    """Clause 4: the bound's negative case — a Monday more than a day off is not a page.

    Four days of silence before a weekly window used to be one page per hour of the hold, and
    the hold here is the ordinary one: a person's, through Mission Control, naming no end. The
    fires are this file's own Monday slots, read at a `now` 24 h 1 m before the earlier of
    them, which is the smallest excursion past the bound — the boundary is what a horizon has
    to be tested at, and a node 6 days out would pass even under a 5-day constant.

    The `detail` is asserted as well as the silence: `notice is None` is the same answer a
    crashed check gives, and the whole reason `prefire_state` returns a reason is so a quiet
    week can be told apart from a check that never ran.
    """
    just_out = _fire_epoch(FIRE_PERSIST) - (WW.PREFIRE_HORIZON_S + 60.0)
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "1"}, now=just_out)
    assert pf["no_release"] is True, pf
    assert pf["notice"] is None, f"a fire {WW.PREFIRE_HORIZON_S + 60.0:.0f} s out still paged: {pf['notice']}"
    assert pf["covered"] == [], pf
    assert "horizon" in pf["detail"], (
        f"the silence blames something other than the horizon, so a reader cannot tell this "
        f"from an unrelated quiet week: {pf['detail']!r}")
    assert PERSIST in pf["detail"] and EGRESS in pf["detail"], (
        f"the detail does not name the units it declined to page: {pf['detail']!r}")


def test_an_undeclared_hold_with_a_fire_inside_a_day_pages_that_unit(tmp_path, tree,
                                                                    monkeypatch):
    """Clause 4's positive case, at the same boundary: one minute inside and it pages.

    The pair with the node above is the check. One node inside a day and one outside, at the
    same distance from the bound in opposite directions, is what makes the constant's VALUE
    the thing under test rather than merely the fact that some bound exists — a horizon of 12
    or 36 hours passes one of these two nodes and fails the other.

    The horizon is applied per unit, and this fixture shows what that means: the persistence
    slot is 23 h 59 m ahead and covered, while the egress slot — 4 h 16 m later, so 28 h 15 m
    out — is not. A notice that named both here would be paging about a fire the bound exists
    to exclude, and one that stayed silent would lose the fire that IS inside.
    """
    just_in = _fire_epoch(FIRE_PERSIST) - (WW.PREFIRE_HORIZON_S - 60.0)
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "1"}, now=just_in)
    assert pf["no_release"] is True, pf
    assert pf["covered"] == [PERSIST], (
        f"the horizon was not applied unit by unit: {pf['covered']!r} for fires "
        f"{WW.PREFIRE_HORIZON_S - 60.0:.0f} s and "
        f"{_fire_epoch(FIRE_EGRESS) - just_in:.0f} s ahead")
    body = pf["notice"]
    assert body and PERSIST in body, body
    assert EGRESS not in body.split("Not covered")[0], (
        f"the covered list names only persistence but the page leads with egress: {body}")
    assert "horizon" in body, (
        f"the page does not say a horizon was applied, so the reader is left assuming the "
        f"hold itself is what bounds the risk: {body}")


def test_the_incident_shape_still_pages_both_units_under_the_bound(tmp_path, tree,
                                                                  monkeypatch):
    """Clause 5: the bound must not cost this check the one page it exists to send.

    The 2026-11-23 hold went live 12 h 53 m before the 02:10 persistence fire, and both that
    and the 06:26 egress fire were consumed — `pause_journal` ids 75→76, the loss #4695 is
    about. 12 h 53 m is inside any horizon worth having, so the same incident, replayed at its
    own lead time under the bound, must still name BOTH units. This node is the reason the
    bound is 24 h and not, say, 6: a shorter constant would have silenced the only true
    positive in the 23-span replay.
    """
    incident_now = _fire_epoch(FIRE_PERSIST) - INCIDENT_LEAD_S
    pf = prefire(tmp_path, monkeypatch, tree, hold={"paused": "1"}, now=incident_now)
    assert pf["no_release"] is True, pf
    assert pf["covered"] == [EGRESS, PERSIST], (
        "the #4695 shape is no longer covered by the notice — the horizon has cost this check "
        "the one true positive its whole history contains")
    body = pf["notice"]
    assert PERSIST in body and EGRESS in body, (
        f"the page names one unit where the incident lost two: {body}")
    assert "declares NO release" in body, body


def test_a_release_this_check_cannot_place_keeps_the_unbounded_reading(
        tmp_path, tree, monkeypatch):
    """Clause 5's other half: an unreadable declaration must never become a silence.

    The same tree and the same `now` as the node that bounds an undeclared hold — the fires
    are ~24 h 1 m out, further than the horizon — but this hold DECLARES an end, in a form
    `_epoch_of` cannot place. An undeclared hold at this distance is silent; a declared-but-
    unreadable one must page anyway. That asymmetry is the safe direction: guessing "more than
    a day away" from a value this module could not parse would release the hold before every
    fire and answer "the hold clears before every window fire still ahead", which is
    silence bought with a parse failure. A release the reader CAN place, strictly before the
    fire, still releases the unit — that arm is the node above this section's neighbour, and
    the pair together is why `_epoch_of` returning None means "absent" for a missing row and
    "unreadable" for a present one.
    """
    just_out = _fire_epoch(FIRE_PERSIST) - (WW.PREFIRE_HORIZON_S + 60.0)
    pf = prefire(tmp_path, monkeypatch, tree,
                 hold={"paused": "1", "release": "sometime after the backups"},
                 now=just_out)
    assert pf["no_release"] is True, (
        "an unreadable declaration read as a PLACED release, so the wide reading below is "
        "the wrong arm being tested")
    assert pf["covered"] == [EGRESS, PERSIST], (
        f"a declaration this check cannot parse was treated as no declaration, and the hold "
        f"went silent ~24 h out: {pf}")
    body = pf["notice"]
    assert body and "cannot place" in body, (
        f"the page does not say the declaration was unreadable, so the reader cannot tell "
        f"which end they are being told the hold does not have: {body}")

    placed = prefire(tmp_path, monkeypatch, tree,
                     hold={"paused": "1", "release": _iso_local(just_out - 60.0)},
                     now=just_out)
    assert placed["covered"] == [] and placed["notice"] is None, (
        "a PARSEABLE release strictly before the fires still covered them — the bound and "
        "the declaration are being read by the same code path, which is the confusion this "
        "node's asymmetry exists to keep apart")


def _iso_local(epoch: float) -> str:
    """An offset-bearing ISO stamp for an epoch, the shape `pool.pause` now persists.

    Local to this section because it exists to hand the seeder a value in the exact form
    #4938's writer produces (UTC with an explicit offset), so the parseable half of the node
    above is testing a round trip the production writer can actually perform.
    """
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()
