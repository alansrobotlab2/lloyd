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
import subprocess
import sys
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
