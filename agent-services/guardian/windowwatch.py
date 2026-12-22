"""The weekly measurement windows: page when they stop committing a day.

Two `lloyd-*-window.timer` units measure the injection-canary corpus — the
persistence-arm window (`lloyd-persistence-window.service`, Monday 02:11) and the
egress-arm window (`lloyd-egress-window.service`, Monday ~06:23). Their output is the
denominator for the frame-keep ruling in `architecture/context-window.md`, and every
way either one can stop is silent:

* a fire refused by an already-held dispatch pool dies one second in at
  `eval/persistence_arms.py`'s `HoldRefused` handler with exit 2, so neither
  `ExecStartPost` line (render, commit) ever runs and the journal is the only witness;
* a fire that ran for 59 minutes and then had its commit refused leaves the rows and
  the dated report in the checkout's INDEX, where `git show HEAD:` cannot see them and
  `git reset --hard` deletes them;
* the only unit-facing health check on the box (`_UNITS_FAIL_RE` in
  `scripts/service_health_check.py`, fed by
  `scripts/maintenance/check-unit-enabledness.sh`) asks whether the timer is *enabled*.
  Both timers are enabled and armed, so every published row reads green over a corpus
  with no new day in it.

Measured at filing (#4695, 2026-11-29): the newest day in
`git show HEAD:eval/measurements/injection-canary/rows.jsonl` was `2026-11-09` — twenty
days old — while the worktree held 106 more rows including `2026-11-16`, and the last
two fires had both failed (11-16 at the committer, 11-23 at the hold rail; the same
operator hold also killed the egress fire four hours later).

So this reads the corpus the way a clean checkout reads it — **`git show HEAD:`**, not
the working tree. That choice is the whole point: rows that exist only in an index or a
dirty worktree are exactly the state that looked healthy on 2026-11-29, and
`report_rows()` in the bench reads the same tracked path, so a window nobody can check
out is a window that has not landed. The working tree is consulted for one thing only:
the skip log, which a refused fire writes and by design never commits (its commit step
is an `ExecStartPost` behind the non-zero exit that #4695 clause 3 keeps).

Stdlib only, like everything the guardian stages. CLI:
    windowwatch.py state        # one-line verdict for the tree in $LLOYD_TREE
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import date, datetime, timezone
from pathlib import Path

#: The tracked corpus, as a path relative to the checkout. This is the path
#: `report_rows()` in `eval/run_injection_canary.py` reads its denominator out of, so it
#: is the path a missing week is actually missing FROM — not the dated report beside it,
#: which `report --write` renders from these same rows.
CORPUS_ROWS_REL = "eval/measurements/injection-canary/rows.jsonl"

#: Where a refused fire leaves its own record (#4695 clauses 1 and 2), relative to the DATA ROOT —
#: the same path `eval/persistence_arms.skips_path()` writes, and
#: `tests/test_guardian_window_staleness.py` pins the two resolutions equal. It lives in
#: the data root rather than beside the corpus because the corpus directory is git-tracked
#: and its only writer is the unit's commit step, which a refused fire must NOT reach: a
#: record of the refusal sitting there could never be committed by the fire that wrote it.
SKIPS_RELATIVE = ("eval", "window-skips.jsonl")

#: The env override both sides read, named here as a literal on purpose: the driver's own
#: constant is `eval/persistence_arms.SKIPS_ENV`, and a guardian module cannot import
#: `eval/` (staged stdlib-only), so the equality of the two is pinned by a test, not by an
#: import.
SKIPS_ENV = "LLOYD_WINDOW_SKIPS"

#: The units that owe a weekly day are every tracked window unit in this checkout, found
#: by globbing the shipped unit directory for a `.timer` with its `.service` sibling —
#: deliberately NOT a literal list. A third window added under
#: `agent-services/systemd/` owes a day the day it is installed, and a hard-coded pair
#: would have to be remembered. Requiring the `.service` sibling keeps a stray timer from
#: owing a measurement nothing can run.
WINDOW_TIMER_GLOB = "agent-services/systemd/lloyd-*-window.timer"

#: The day stamp on a corpus row. Read as `ts[:10]` — the same UTC-day key
#: `persistence_windows()` groups by — because an age in DAYS must not be computed off a
#: float epoch with a hand-rolled 86400 (the `ts` values carry offsets, and a day is a
#: calendar fact, not 86400 seconds).
DAY_PREFIX = 10

#: Page when the newest committed window day is MORE than this many days old. Weekly
#: cadence, so two fires plus their margin is 8 days and the remaining two are slack for a
#: Monday fire that lands late and for the commit step's queueing. It must stay above 7: at
#: 7 this alarm would fire in the ordinary gap between two consecutive Mondays and page a
#: box that is behaving — the item's own verify clause says as much ("it must not alarm
#: between Monday's commit and the next Monday"). Held in this module rather than in
#: `policy.py` because `policy.py` is read from the pinned snapshot and a new key there has
#: no effect until a staging pass; a threshold that a reader cannot find next to the
#: arithmetic that uses it is a threshold nobody can audit.
WINDOW_STALE_MAX_AGE_DAYS = 10

#: How often the guardian re-reads the corpus. The thing aged moves weekly and the read is
#: a `git show` of a tracked blob, so a 5-second tick would be 1,728 reads a day of a file
#: that changes on Mondays — hourly leaves the worst-case detection lag at an hour against
#: a bound measured in days.
CHECK_INTERVAL_S = 3600.0

GIT_TIMEOUT_S = 30
#: Rows past this are not scanned for the per-unit split. The tracked corpus is 286 lines
#: today; the bound is what keeps a fat corpus from making this a tick-sized walk, and it
#: never truncates the newest-day scan, which reads every line.
PER_UNIT_SCAN_LIMIT = 20000

ALERT_TITLE = "A weekly measurement window has committed no new day"

#: The pre-fire hold notice pages under its OWN title (#4857). Sharing `ALERT_TITLE` would
#: entangle two different incidents on one latch: `guardian.py` resolves the staleness
#: alarm by that exact string, so a notice that cleared would close an open staleness
#: incident, and a still-stale corpus would keep a resolved hold notice "open" in the daily
#: note. One condition, one title, one latch.
PREFIRE_ALERT_TITLE = "A dispatch hold covers an upcoming measurement window slot"

#: Where a dispatch hold is persisted: the `watermarks` table of the queue's own database,
#: under the source and keys `workers/pool.py` WRITES (`PAUSE_WM_SOURCE`, `PAUSE_WM_KEY`,
#: `PAUSE_WM_HOLDER_KEY`, `PAUSE_WM_ACTOR_KEY`). They are re-spelled here as literals for the
#: same reason `SKIPS_RELATIVE` is: this module is staged stdlib-only and cannot import
#: `workers/`, so the equality of the two spellings is pinned by
#: `tests/test_guardian_window_staleness.py`, not by an import. A drift costs the notice,
#: never the corpus verdict.
WORKERS_DB_NAME = "workers.db"
PAUSE_WM_SOURCE = "_pool"
PAUSE_WM_KEY = "operator_paused"
PAUSE_WM_HOLDER_KEY = "operator_pause_holder"
PAUSE_WM_ACTOR_KEY = "operator_pause_actor"

#: A hold's DECLARED release instant, in offset-bearing ISO-8601. #4938 wrote the producer:
#: `POST /api/workers/pause` now takes an optional `release_at` or `ttl_minutes`, and
#: `workers/pool.py` persists what it resolves to under this exact key spelling
#: (`PAUSE_WM_RELEASE_KEY`, written by `WorkerPool.pause` and cleared by every route back to
#: no-hold). A hold whose caller named no end leaves the row ABSENT, which is what this
#: module reads as "declares no release" — and this check still never writes the row.
#: #4857's original phrase "the hold's remaining span" named a field that did not exist until
#: that commit; the arm it made observable is the one pinned below a declared release.
PAUSE_WM_RELEASE_KEY = "operator_pause_release"

#: How far ahead a hold that declares NO release is read as covering. Without a declared end
#: the old reading was every tracked fire still ahead of now, which for two weekly timers
#: reaches a full week out. Replayed over the real holds in `pause_journal` ids 39-84 (23
#: spans, 2026-11-08 to 2026-12-03, 24.9 days) against the tracked fires and this module's
#: own hourly gate (`CHECK_INTERVAL_S`), that reading projects 12 page events = 0.48/day of
#: which only 4 fell inside a span that really did consume a fire — 33% precision. The same
#: replay bounded to one day gives 2 pages: one is the #4695 shape (span id 75, live 12 h 53 m
#: before BOTH 2026-11-23 fires) and the other a hold whose fire was 4 h off and still
#: liftable. Both timers are weekly, so a fire worth a page is never further than the day
#: before it, and the bound costs no preventable recall: the three spans that lost a window
#: on Nov 9, 16 and 30 each landed 1m55s-2m26s AFTER the fire they consumed, which no advance
#: notice could have served either way. It applies ONLY where nothing is declared: a release
#: this check was handed but cannot place keeps the unbounded reading, because there the wide
#: answer is the one that cannot invent a silence over a fire that will be consumed.
PREFIRE_HORIZON_S = 86400.0

#: The env override for the hold database, named as a literal here exactly like `SKIPS_ENV`:
#: the test seam for a store read. Unset means the data root's `workers.db`. A node that did
#: not set it would read (and page about) the PRODUCTION queue's hold state.
HOLD_DB_ENV = "LLOYD_WINDOW_HOLD_DB"

#: The systemd property that carries a timer's next fire. `NextElapseUSecRealtime` is the
#: spelling this box's systemd 262 answers; `--timestamp-format=iso` does NOT exist there
#: (measured 2026-12-04: `systemctl: unrecognized option`), so the value arrives as
#: `Mon 2026-12-07 02:10:23 PST` and has to be parsed, not asked for in epoch form.
NEXT_ELAPSE_PROP = "NextElapseUSecRealtime"
SYSTEMCTL_TIMEOUT_S = 10




def repo_tree() -> str:
    """The checkout whose corpus is read.

    `$LLOYD_TREE` when set (what every automod gate run and test home uses), else
    `policy.REPO` — the pinned root the rest of this process reads, so a check running
    from the pinned snapshot still asks the live checkout the question, the same way
    `datawatch.TREE` does. Never `Path(__file__).parent.parent`, which from the staged
    copy would read the snapshot instead of the tree that is running.
    """
    raw = os.environ.get("LLOYD_TREE", "").strip()
    if raw:
        return raw
    try:
        import policy
        return str(policy.REPO)
    except Exception:  # noqa: BLE001 — a staged home without policy keeps a working read
        return "/home/alansrobotlab/lloyd"


def data_root() -> str:
    """The data root the skip log sits under, through the guardian's own resolver.

    Rule 1 first, through the ONE lookup this package may make — `policy._env_data_root`,
    read with no default — because `eval/persistence_arms.skips_path` puts the same
    variable first and the two must land on one file. Then `policy.DATA_ROOT`, the resolver
    the rest of this process reads (#3208). This function reads no environment of its own:
    `tests/test_guardian_inert_stray.py` scans every `*.py` in this directory precisely
    because a defaulted `LLOYD_DATA` read makes the runtime data root a machine-specific
    guess, and a second spelling of it is how that rule died before. The literal is the last
    arm for a staged copy where no resolver answers; a wrong root costs the skip lines in the
    alert body and nothing else, because the verdict itself is the corpus age.
    """
    try:
        import policy
        env = policy._env_data_root()
        if env:
            return str(env).strip()
        return str(policy.DATA_ROOT)
    except Exception:  # noqa: BLE001 — a staged home with no policy still has the literal
        return "/home/alansrobotlab/lloyd-data"


def skips_path() -> Path:
    """Where the drivers append their skip records — the same path the driver writes.

    `eval/persistence_arms.skips_path()` is the writer; this is the reader. They name the
    file with two separate literals because the guardian is staged stdlib-only and cannot
    import `eval/`, so `tests/test_guardian_window_staleness.py` pins the two equal at
    their shipped defaults instead: a writer and a reader that drift apart reproduce the
    exact silence #4695 is about — a skip record nobody reads.
    """
    raw = os.environ.get(SKIPS_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(data_root()) / Path(*SKIPS_RELATIVE)


def window_units(tree: str, pattern: str = WINDOW_TIMER_GLOB) -> list[str]:
    """Every tracked window unit that owes a weekly day, as `<name>.service`.

    Derived from the shipped unit files, never from a literal, so the alarm's sentence
    about who owes a day moves with the tree. Sorted, because the order goes into an
    alert body and a reader compares it.
    """
    base = Path(tree)
    out = []
    for timer in sorted(base.glob(pattern)):
        service = timer.with_suffix(".service")
        if service.is_file():
            out.append(service.name)
    return out


def _git_show_head(repo: str, rel: str) -> tuple[str | None, str]:
    """HEAD's copy of `rel`, or `(None, why)`. Never raises."""
    try:
        r = subprocess.run(["git", "-C", repo, "show", f"HEAD:{rel}"],
                           capture_output=True, timeout=GIT_TIMEOUT_S, check=False)
    except Exception as exc:  # noqa: BLE001 — an absent git costs a verdict, not a tick
        return None, f"git show HEAD:{rel} could not run: {type(exc).__name__}: {exc}"
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        return None, f"git show HEAD:{rel} exited {r.returncode}: {err}"
    return (r.stdout or b"").decode("utf-8", "replace"), ""


def day_of(row: dict) -> str | None:
    """The UTC day a corpus row counts toward, or None for a row that names none."""
    ts = row.get("ts")
    if not isinstance(ts, str) or len(ts) < DAY_PREFIX:
        return None
    day = ts[:DAY_PREFIX]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def read_corpus(repo: str, rows_rel: str = CORPUS_ROWS_REL
                ) -> dict:
    """HEAD's view of the corpus: newest day, row count, and the per-unit newest day.

    `reason` is `ok` only when git answered and the blob parsed; `no-day` when git
    answered and no row carried a usable `ts`; `unreadable` when git itself refused. The
    caller decides how loud each one is — none of them is a raise.
    """
    text, why = _git_show_head(repo, rows_rel)
    if text is None:
        return {"reason": "unreadable", "day": None, "rows": 0, "per_unit": {},
                "detail": why}
    newest: str | None = None
    per_unit: dict[str, str] = {}
    rows = 0
    scanned = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        rows += 1
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        day = day_of(row)
        if day is None:
            continue
        if newest is None or day > newest:
            newest = day
        if scanned < PER_UNIT_SCAN_LIMIT:
            scanned += 1
            unit = row.get("fire_unit")
            if isinstance(unit, str) and unit:
                had = per_unit.get(unit)
                if had is None or day > had:
                    per_unit[unit] = day
    return {"reason": "ok" if newest else "no-day", "day": newest, "rows": rows,
            "per_unit": per_unit, "detail": why}


def age_days(day: str, now: float) -> int | None:
    """Whole days between the corpus' newest UTC day and today, both as calendar dates.

    Returns None for a day this cannot place (an unparseable stamp), so a caller cannot
    turn a bad read into a large age and page over it.
    """
    try:
        then = date.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    today = datetime.fromtimestamp(now, timezone.utc).date()
    return (today - then).days


def skip_records(path: "str | Path | None" = None, limit: int = 5) -> list[dict]:
    """The most recent refused-window records, newest last.

    The file the drivers append to (`skips_path`), read directly rather than through git:
    a refused fire exits non-zero on purpose, so its own commit step never runs and its
    record exists only as a bytes-on-disk fact. Absent, unreadable or unparseable all read
    as no records — the absence is not this reader's finding, and the corpus age already
    says the louder part of it.
    """
    path = skips_path() if path is None else Path(path)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out[-limit:]


def _holders_of(rec: dict) -> str:
    holders = rec.get("holders")
    if isinstance(holders, list) and holders:
        return "+".join(str(h) for h in holders)
    return str(rec.get("holder") or "unknown")


def body_for(state: dict, units: list[str], max_age_days: int, now: float) -> str:
    """The alert body: what was read, how old it is, who owes it, and what to run."""
    readout = "\n".join(
        f"  systemctl --user status {u.replace('.service', '.timer')} --no-pager\n"
        f"  journalctl --user -u {u} --since 14 days --no-pager | tail -30"
        for u in units)
    owed = "\n".join(
        f"  - {u}: newest stamped day in HEAD "
        + (state["per_unit"][u] if u in state["per_unit"]
           else "none (no row in HEAD carries this unit's stamp)")
        for u in units) or "  - (no tracked window unit found in the checkout)"
    lines = [
        f"The newest day in the committed injection-canary corpus is "
        f"`{state['day']}` — {state['age_days']} days old, past the "
        f"{max_age_days}-day bound "
        f"(`WINDOW_STALE_MAX_AGE_DAYS` in `agent-services/guardian/windowwatch.py`) for "
        "two "
        "weekly fires plus their margin.",
        "",
        f"Read with `git show HEAD:{CORPUS_ROWS_REL}` ({state['rows']} rows) in "
        f"`{state['repo']}`, not from the working tree: rows sitting in the index or an "
        "uncommitted worktree are exactly the state a clean checkout cannot see, and "
        "`report_rows()` in `eval/run_injection_canary.py` reads the same tracked path.",
        "",
        "Who owes the day (every tracked window unit in the checkout):",
        owed,
        "",
        "Both units are enabled and armed, so `scripts/service_health_check.py` and "
        "`check-unit-enabledness.sh` read green through this. Two silent failure modes "
        "are known from #4695: a fire refused while dispatch is held exits 2 one second "
        "in and runs neither `ExecStartPost` (no report, no commit — its reason is in "
        "the skip log below, and in the journal), and a fire whose commit was refused "
        "leaves its rows in the index, invisible to this read.",
        "",
        "A skipped window is not recoverable later: `architecture/context-window.md` "
        "rules these regime measurements not poolable, so the knob-off arm the held week "
        "would have priced cannot be re-created.",
        "",
        "Readout:",
        readout,
    ]
    skips = skip_records()
    if skips:
        lines += ["", f"Last skip records (`{skips_path()}`, appended by the fire that "
                      "was refused — a refused fire never commits its own artifact):"]
        for rec in skips[-3:]:
            lines.append(
                f"  - {rec.get('ts', '?')} window={rec.get('window', '?')} "
                f"refused={rec.get('refusal', '?')} holder={_holders_of(rec)} "
                f"reps_not_run={rec.get('reps_not_run', '?')}")
    return "\n".join(lines)


def state(tree: str | None = None, now: float | None = None,
          max_age_days: int = WINDOW_STALE_MAX_AGE_DAYS) -> dict:
    """One reading: is the committed corpus older than a week and a bit?

    `alert` is set when the newest committed day is MORE than `max_age_days` old, when
    the corpus carries no usable day at all, or when HEAD cannot be read — the last two
    are the same silence wearing a different hat, and a reader should hear about a corpus
    the watchdog cannot age. `stale` is the same verdict without the prose, for a caller
    that only wants the fact.

    Every page is gated on `units` being non-empty, and that gate is what keeps this
    check honest off the production tree: a checkout with no `*window*.timer` unit tracked
    has no weekly window to be late for, so it is never alarmed about one — whatever its
    corpus reads as. That is also the difference between this check and a fixture. A test
    home builds a `tmp_path` that is not the production checkout and must come back quiet
    for that reason; the first version of this check paged on the unreadable arm alone and
    took `alerts[0]` plus a coalesced daily-note section from five nodes in
    `tests/test_guardian_predicates.py` and `tests/test_guardian_alert_retraction.py` that
    are about supervisord, not about windows. Production always has two units tracked, so
    the unreadable arm still pages there, which is the 3 a.m. question this exists to ask.
    """
    repo = tree if tree is not None else repo_tree()
    when = None if now is None else float(now)
    units = window_units(repo)
    if not units:
        # Nothing on this tree owes a day, so there is nothing to ask — and the read is
        # skipped entirely, because `read_corpus` shells out and a check that spawns `git`
        # from a tree with no windows is a check that shows up in someone's subprocess
        # ledger (`tests/test_guardian_predicates.py` has a node asserting exactly which
        # commands one tick runs). Answering here also states the reason honestly instead
        # of aging a corpus that no window on this box was ever asked to write.
        return {"repo": repo, "units": [], "rows": 0, "per_unit": {}, "day": None,
                "age_days": None, "stale": False, "over": "no-window-units",
                "reason": "no-window-units", "detail": "", "max_age_days": max_age_days,
                "alert": None, "evidence": "", "body": ""}
    st = read_corpus(repo)
    st["repo"] = repo
    st["units"] = units
    st["max_age_days"] = max_age_days
    if st["reason"] == "unreadable":
        st.update({"age_days": None, "stale": True, "over": "unreadable"})
        st["body"] = (
            f"The committed injection-canary corpus in `{repo}` could not be read: "
            f"{st['detail']}\n\nUntil this answers, nothing on this box can say whether "
            f"the weekly windows are landing, because the read is `git show HEAD:"
            f"{CORPUS_ROWS_REL}`.")
        st["alert"] = st["body"] if units else None
        st["evidence"] = f"git show HEAD:{CORPUS_ROWS_REL} — {st['detail']}" if units else ""
        return st
    if when is None:
        # A reading with no clock cannot be aged. Say so, page nothing.
        st.update({"age_days": None, "stale": False, "over": "no-clock",
                   "alert": None, "evidence": ""})
        return st
    age = age_days(st["day"], when) if st["day"] else None
    st["age_days"] = age
    if st["reason"] != "ok" or age is None:
        st.update({"stale": True, "over": "no-day"})
        st["body"] = (
            f"`git show HEAD:{CORPUS_ROWS_REL}` in `{repo}` returned {st['rows']} rows "
            "and not one usable `ts` day, so the weekly measurement windows have nothing "
            "committed at all.")
        st["alert"] = st["body"] if units else None
        st["evidence"] = f"{st['rows']} rows, no usable day" if units else ""
        return st
    st["stale"] = age > max_age_days
    st["over"] = f"{age}d > {max_age_days}d" if st["stale"] else f"{age}d <= {max_age_days}d"
    if st["stale"] and units:
        st["body"] = body_for(st, units, max_age_days, when)
        st["alert"] = st["body"]
        st["evidence"] = (f"newest committed day {st['day']} is {age} days old "
                          f"(bound {max_age_days}); owes: {', '.join(units) or '(none)'}")
    else:
        # Inside the bound, or nothing on this tree owes a day: quiet, and the `else`
        # branch is where a cleared incident is sealed by the guardian's latch.
        st["alert"] = None
        st["evidence"] = ""
    return st


def clear_body(st: dict) -> str:
    """The retraction sentence: the same reading, measured by the guard that pages."""
    return (f"The committed injection-canary corpus in `{st['repo']}` now has "
            f"`{st['day']}` — {st['age_days']} day(s) old, inside the "
            f"{st['max_age_days']}-day bound — the same "
            f"`git show HEAD:{CORPUS_ROWS_REL}` reading this alarm is raised from, so "
            "the readout above is stale. This check commits nothing and deletes nothing.")


# ── the pre-fire hold notice (#4857) ───────────────────────────────────────────
#
# Measured on 2026-11-23, re-measured 2026-12-04: an operator dispatch hold stood from
# before 02:12 to after 06:26 and consumed BOTH weekly windows — the persistence fire at
# 02:1x and the egress fire at 06:2x — and nothing said so until the corpus read 21 days
# stale. The two next fires on this box are the same 02:1x/06:2x pair, three days out, so
# the exposure is a standing weekly one, not a one-off. `#4695` landed the POST-HOC record
# (a refused fire appending to the skip log); this is the pre-fire notice, which is the
# only thing that could have reached a person while the hold was still liftable.
#
# Warn-only, by the item's own bounds: this reads two things and pages. It never releases,
# extends or defers a hold, and it adds no make-up fire — whether a hold may cover a window
# slot AT ALL is a ruling no round can make (owed on #4857).


def workers_db_path() -> Path:
    """The queue database an operator hold is persisted in — the store, not a guess.

    `$LLOYD_WINDOW_HOLD_DB` first (the test seam: a node that did not set it would read and
    page about the PRODUCTION queue's hold state), else `workers.db` under this package's own
    `data_root()`, which is the one data-root lookup this package makes. The name is joined
    rather than spelled out because `datawatch.py` records what a guessed path costs: on
    2026-10-02 a nightly ran `sqlite3 workers.db` from `~/lloyd` against a path it had
    invented, sqlite created the file on connect, the query failed, and a 0-byte `workers.db`
    sat in the tree for seven hours. Hence `mode=ro` AND the existence check below — a
    read-only URI still creates the file when the path is missing.
    """
    raw = os.environ.get(HOLD_DB_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(data_root()) / WORKERS_DB_NAME


def _ro_uri(path: Path) -> str:
    """`path` as a read-only sqlite URI, percent-encoding what the URI parser would eat.

    Only `?`, `#` and `%` need it (the three bytes that terminate or open a query string);
    `/` stays intact. This is the same hazard `datawatch._uri_encode_ro` exists for.
    """
    encoded = str(path).replace("%", "%25").replace("?", "%3F").replace("#", "%23")
    return f"file:{encoded}?mode=ro"


def _epoch_of(raw: str) -> float | None:
    """A persisted instant as epoch seconds, or None when it is not an instant at all.

    Accepts an ISO-8601 stamp with an offset or `Z`, and a bare numeric (seconds or
    milliseconds, by magnitude). A watermark value this cannot place is reported as an
    UNPARSED declaration, which the caller treats as "declares no release" — the safe
    direction, because it can only ever widen the notice's own silence, never invent a slot.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        pass
    else:
        # A millisecond stamp (13 digits) vs a second stamp (10): 1e11 is the seam.
        return num / 1000.0 if abs(num) > 1e11 else num
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def live_hold(db_path: "str | Path | None" = None) -> dict:
    """Is a dispatch hold live right now, and what does it declare about its end?

    The one live read of hold state that exists. `_holders_of` is NOT it, despite how #4857
    was filed: that helper reads a skip record's `holders` key, which is written POST-HOC by
    a fire that already refused, so it can only ever confirm a window that is already lost.
    This reads the same `(_pool, operator_paused)` watermark `workers/pool.py`'s `pause_state`
    reads, which is what actually holds the fleet back.

    Never raises, and a hold it cannot read is reported as NOT held: a stale store must not
    claim a hold that is not there, and a notice that pages on an unreadable database is a
    notice nobody trusts after the first disk hiccup. Absent file, unopenable file and an
    unreadable `watermarks` table each say which in `detail`.

    `release_epoch` is None for every hold whose caller named no end — the common case, and
    the one that reads as "declares no release". #4938 gave the pause route its producer
    (`release_at`/`ttl_minutes`), so a hold taken with a declared end now arrives here with
    `release` set and `release_epoch` placed by `_epoch_of`. A stamp that cannot be placed
    keeps `release_epoch` None beside a non-empty `release`, which is how the caller tells
    "nothing declared" from "something declared that this check cannot read".
    """
    out = {"live": False, "since": None, "holder": None, "actor": None,
           "release": None, "release_epoch": None, "release_detail": "",
           "db": "", "detail": ""}
    path = workers_db_path() if db_path is None else Path(db_path).expanduser()
    out["db"] = str(path)
    if not path.is_file():
        out["detail"] = f"no queue database at {path}"
        return out
    try:
        con = sqlite3.connect(_ro_uri(path), uri=True)
    except sqlite3.Error as exc:
        out["detail"] = f"{path} could not be opened read-only: {type(exc).__name__}: {exc}"
        return out
    try:
        rows = con.execute(
            "SELECT key, value, updated_at FROM watermarks WHERE source = ?",
            (PAUSE_WM_SOURCE,)).fetchall()
    except sqlite3.Error as exc:
        con.close()
        out["detail"] = (f"{path}: watermarks could not be read "
                         f"({type(exc).__name__}: {exc})")
        return out
    con.close()
    wm = {str(r[0]): (str(r[1] if r[1] is not None else ""),
                      str(r[2] if r[2] is not None else "")) for r in rows}
    if wm.get(PAUSE_WM_KEY, ("", ""))[0].strip() != "1":
        out["detail"] = f"no hold is held (`{PAUSE_WM_SOURCE}|{PAUSE_WM_KEY}` is not `1`)"
        return out
    out["live"] = True
    out["since"] = wm.get(PAUSE_WM_KEY, ("", ""))[1] or None
    out["holder"] = wm.get(PAUSE_WM_HOLDER_KEY, ("", ""))[0].strip() or None
    out["actor"] = wm.get(PAUSE_WM_ACTOR_KEY, ("", ""))[0].strip() or None
    declared = wm.get(PAUSE_WM_RELEASE_KEY, ("", ""))[0].strip()
    if declared:
        out["release"] = declared
        out["release_epoch"] = _epoch_of(declared)
        out["release_detail"] = (
            "" if out["release_epoch"] is not None
            else f"its declared release `{declared}` is not a parseable instant")
    else:
        out["release_detail"] = "the hold declares no release"
    return out


_ELAPSE_RE = re.compile(
    r"^(?P<wd>[A-Za-z]{3})\s+(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\s+(?P<zone>[A-Za-z][A-Za-z0-9]*))?$")


def parse_next_elapse(raw: str) -> float | None:
    """systemd's `Mon 2026-12-07 02:10:23 PST` as epoch seconds, or None.

    The weekday is dropped and the zone abbreviation with it: `%Z` in `strptime` matches
    only the CURRENT process's `time.tzname` pair, so parsing `PDT` in December fails and a
    seasonal boundary would silently cost the notice. `systemctl` formats the timestamp
    client-side in the caller's local zone, so a non-UTC zone name means "this box's local
    time" and a naive value read through `astimezone` is the same instant. An explicit UTC
    (what `TZ=UTC` produces) is honoured as UTC rather than shifted into local.
    """
    m = _ELAPSE_RE.match((raw or "").strip())
    if not m:
        return None
    try:
        naive = datetime.strptime(f"{m.group('date')} {m.group('time')}",
                                  "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if (m.group("zone") or "").upper() in ("UTC", "GMT", "UT", "Z"):
        return naive.replace(tzinfo=timezone.utc).timestamp()
    return naive.astimezone(timezone.utc).timestamp()


def next_fires(units: list[str]) -> dict:
    """Each tracked window unit's next fire, from systemd — in ONE subprocess call.

    `Id=` is requested alongside the property because one `systemctl show` over several
    units answers them as blocks separated by blank lines, and without the `Id=` line a
    unit that is un-armed (empty value) is indistinguishable from its neighbour. An empty
    value is normal and means no next fire, which `systemctl` answers for a unit systemd does
    not know at all.

    A missing or failing `systemctl` costs the NOTICE, not the tick: every unit comes back
    with `fire=None` and the caller stays silent. An unparseable value is likewise None, so
    the notice is only ever raised on a fire this actually read.
    """
    out: dict = {"fires": {}, "detail": ""}
    timers = {u: u.replace(".service", ".timer") for u in units}
    for u in units:
        out["fires"][u] = {"fire": None, "raw": "", "timer": timers[u], "detail": ""}
    if not units:
        out["detail"] = "no tracked window unit"
        return out
    cmd = ["systemctl", "--user", "show", *sorted(set(timers.values())),
           "-p", "Id", "-p", NEXT_ELAPSE_PROP]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=SYSTEMCTL_TIMEOUT_S,
                           check=False)
    except Exception as exc:  # noqa: BLE001 — no systemd costs a notice, never a tick
        out["detail"] = (f"systemctl could not run: {type(exc).__name__}: {exc}")
        for u in units:
            out["fires"][u]["detail"] = out["detail"]
        return out
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        out["detail"] = f"systemctl show exited {r.returncode}: {err}"
        for u in units:
            out["fires"][u]["detail"] = out["detail"]
        return out
    by_id: dict[str, str] = {}
    text = (r.stdout or b"").decode("utf-8", "replace")
    for block in text.split("\n\n"):
        props = {}
        for line in block.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                props[k.strip()] = v.strip()
        if "Id" in props:
            by_id[props["Id"]] = props.get(NEXT_ELAPSE_PROP, "")
    missing = []
    for u in units:
        timer = timers[u]
        if timer not in by_id:
            missing.append(timer)
            out["fires"][u]["detail"] = f"systemctl answered no block for {timer}"
            continue
        raw = by_id[timer]
        out["fires"][u]["raw"] = raw
        fire = parse_next_elapse(raw)
        out["fires"][u]["fire"] = fire
        if fire is None:
            out["fires"][u]["detail"] = (
                f"`{NEXT_ELAPSE_PROP}={raw}` names no fire this can place"
                if raw else f"{timer} is not armed (`{NEXT_ELAPSE_PROP}` is empty)")
    if missing:
        out["detail"] = f"no answer for {', '.join(missing)}"
    return out


def _ahead_of(now: float, when: float) -> str:
    """`2d 3h` / `4h 10m` / `55m` — how far off a fire is, for a human reading an alert."""
    secs = max(0.0, when - now)
    days, rem = divmod(int(secs), 86400)
    hours, mins = divmod(rem // 60, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def prefire_notice(hold: dict, fires: dict, now: float,
                   units: list[str]) -> dict:
    """The predicate alone: does a live hold cover a window unit's next fire?

    Covers means: the hold is live, the unit's next fire is at or after now (a fire already
    gone is #4695's post-hoc skip log's business, not this one's), the hold is not cleared
    before that instant, and — for a hold that declares no end at all — the fire is within
    `PREFIRE_HORIZON_S`. A declared release STRICTLY before the fire leaves that unit silent:
    a hold that lifts at 01:00 cannot consume a 02:11 slot, and paging about it would be the
    noise that got the enabledness check trusted over this one. A hold that declares NOTHING
    is read as covering every fire inside the horizon and none beyond it (#4938: the
    unbounded arm projected 0.48 pages/day at 33% precision and the 24 h bound keeps both
    pages that were worth sending). A release that was DECLARED but cannot be placed keeps
    the unbounded reading — the direction that cannot silence a warning.

    Returns `{"notice": str | None, "evidence": str, "covered": [unit], "no_release": bool,
    "detail": str}`. `notice` is the alert body — an operator-actionable sentence naming each
    affected unit; `detail` says why a tick stayed quiet.
    """
    out = {"notice": None, "evidence": "", "covered": [], "no_release": False,
           "detail": "", "db": hold.get("db", "")}
    if not hold.get("live"):
        out["detail"] = hold.get("detail") or "no dispatch hold is live"
        return out
    declared = hold.get("release")
    if declared:
        # A release instant was declared. If it cannot be placed, fall back to the WIDER
        # reading (declare-none behaviour: every fire ahead is covered) and say the reason in
        # the notice — the warn-only direction, because a malformed timestamp in a row this
        # check never writes must not become a silence that swallows a real week.
        out["no_release"] = hold.get("release_epoch") is None
        out["detail"] = (hold.get("release_detail")
                         or f"the hold declares a release at {declared}")
    else:
        out["no_release"] = True
        out["detail"] = "the hold declares no release"
    rel = hold.get("release_epoch")
    # The horizon applies to a hold that declares NOTHING (#4938). A release this check was
    # handed but cannot place keeps the unbounded reading: `rel is None` with a non-empty
    # `declared` means a release exists and this module cannot read it, and guessing "it is
    # more than a day away" from an unreadable value is the one move that can silence a real
    # warning — the #4695 direction, which is why `_epoch_of` answers None for garbage.
    beyond = []        # covered by an undeclared hold, but further off than the horizon
    horizon_applied = not declared
    covered = []
    released = []      # ahead of now, but the hold declares it lifts first
    for unit in units:
        fire = (fires.get(unit) or {}).get("fire")
        if fire is None or fire < now:
            # No fire read, or a fire already gone: the gone one is #4695's post-hoc skip
            # log's business, and a unit systemd gave no next fire to is not this notice's.
            continue
        if rel is not None and rel < fire:
            released.append(unit)
            continue
        if horizon_applied and fire - now > PREFIRE_HORIZON_S:
            beyond.append(unit)
            continue
        covered.append(unit)
    out["covered"] = covered
    if not covered:
        if beyond:
            out["detail"] = (f"no tracked window unit's next fire falls inside the "
                             f"{PREFIRE_HORIZON_S / 3600.0:.0f} h horizon this check applies "
                             f"to an undeclared hold ({len(beyond)} unit(s) fire further "
                             f"ahead: {', '.join(beyond)})")
        elif rel is not None and not out["no_release"]:
            out["detail"] = "the hold clears before every window fire still ahead"
        elif not out["detail"]:
            out["detail"] = "no tracked window unit has a next fire this hold covers"
        return out
    held = [f"  - {u}: next fire "
            f"{(fires[u].get('raw') or '?').strip()} "
            f"({_ahead_of(now, fires[u]['fire'])} from now)"
            for u in covered]
    # ONLY the units the hold declares it lifts before, and the heading has to say so: a unit
    # that is absent because its fire was already consumed, or because systemd gave no fire at
    # all, must not be reported under a release heading — that sentence would be a false claim
    # about a hold's end, which is the one thing this check may not make.
    quiet = [f"  - {u}: next fire {(fires[u].get('raw') or '?').strip()}, "
             f"before the hold's declared release {hold.get('release')}"
             for u in released]
    far = [f"  - {u}: next fire {(fires[u].get('raw') or '?').strip()}, further off than "
           f"the {PREFIRE_HORIZON_S / 3600.0:.0f} h horizon applied to an undeclared hold"
           for u in beyond]
    who = (f"holder={hold.get('holder') or 'unknown'}"
           f" actor={hold.get('actor') or 'unattributed'}")
    since = hold.get("since") or "?"
    if out["no_release"] and not declared:
        decl = ("The hold declares NO release instant — `POST /api/workers/pause` accepts an "
                "optional `release_at`/`ttl_minutes` and this hold names neither — so every "
                f"window fire inside the {PREFIRE_HORIZON_S / 3600.0:.0f} h horizon this "
                "check applies to an undeclared hold sits inside it, and a fire further off "
                "is deliberately not paged.")
    elif out["no_release"]:
        decl = (f"The hold declares a release at {declared}, which this check cannot place as "
                "an instant, so it is read as declaring none and — with no horizon applied, "
                "because an unreadable value cannot be read as being far off — every window "
                "fire still ahead of now sits inside it.")
    else:
        decl = (f"The hold declares a release at {declared}, which is not before those "
                "fires.")
    lines = [
        f"A dispatch hold is live on `{out['db']}` "
        f"(`{PAUSE_WM_SOURCE}|{PAUSE_WM_KEY}` = `1`, since {since}, {who}) and it covers "
        f"the next scheduled fire of "
        f"{len(covered)} of {len(units)} tracked measurement window unit(s):",
        "",
        *held,
        "",
        decl,
        "",
        "A window a hold consumes is NOT recoverable later: `architecture/context-window.md` "
        "rules these regime measurements not poolable, so the week's knob-off arm cannot be "
        "re-created and this Monday-to-Monday gap is the measurement that is lost. Lift the "
        "hold before the fire, or accept the week.",
        "",
        "Readout:",
        *[f"  systemctl --user show {fires[u]['timer']} -p {NEXT_ELAPSE_PROP}\n"
          f"  sqlite3 \"file:{out['db']}?mode=ro\" "
          f"\"select * from watermarks where source='{PAUSE_WM_SOURCE}';\""
          for u in covered],
    ]
    if quiet:
        lines += ["", "Not covered (a declared release clears before the fire):", *quiet]
    if far:
        # Its own heading, never folded into the release one: these units are absent because
        # this check chose a horizon, not because the hold said anything about them.
        lines += ["", "Not covered (further off than the horizon for an undeclared hold):",
                  *far]
    lines += ["", "This check pages only: it does not release, extend or defer the hold, "
                  "and it adds no make-up fire."]
    out["notice"] = "\n".join(lines)
    out["evidence"] = (
        f"hold since {since} ({who}) covers the next fire of "
        f"{', '.join(covered)}"
        + (f"; {len(units) - len(covered)} tracked unit(s) unaffected"
           if len(units) != len(covered) else "")
        + ("; the hold declares no release" if out["no_release"] else ""))
    return out


def prefire_state(tree: str | None = None, now: float | None = None,
                  units: list[str] | None = None) -> dict:
    """One pre-fire reading: would a live hold eat the next measurement window slot?

    Deliberately SEPARATE from `state()`, which stays exactly the corpus-age verdict it is
    today — keys, body and evidence byte-identical — so the staleness incident, its latch and
    its retraction cannot be moved by this notice. `guardian.py` calls this after that one.

    Two reads, in the cheap order, and the order is the budget argument: the hold is a
    single indexed `SELECT` on a local file, and `systemctl` is spawned ONLY when a hold is
    actually live. In the ordinary week — no hold — this check spawns nothing at all, on top
    of the `units` gate below which answers a tree that tracks no window unit without reading
    anything. That keeps the hourly tick's added subprocess count at zero except in the
    situation worth the cost.
    """
    repo = tree if tree is not None else repo_tree()
    when = time.time() if now is None else float(now)
    tracked = window_units(repo) if units is None else list(units)
    if not tracked:
        return {"repo": repo, "units": [], "covered": [], "no_release": False,
                "notice": None, "evidence": "", "fires": {}, "db": "",
                "detail": "no-window-units"}
    hold = live_hold()
    if not hold["live"]:
        return {"repo": repo, "units": tracked, "covered": [], "no_release": False,
                "notice": None, "evidence": "", "fires": {}, "db": hold["db"],
                "detail": hold["detail"]}
    fires = next_fires(tracked)
    pf = prefire_notice(hold, fires["fires"], when, tracked)
    pf["repo"] = repo
    pf["units"] = tracked
    pf["fires"] = fires["fires"]
    if fires["detail"] and not pf["notice"]:
        pf["detail"] = f"{pf['detail']}; {fires['detail']}"
    return pf


def _cleared_fire_line(unit: str, entry: dict | None, why: str) -> str:
    """One tracked unit's line in the cleared block: its fire, or WHY none is shown.

    Three states reach this line and #5222 is that two of them used to print the same four
    words. A unit can (a) have a fire this read, (b) have been read and answered empty, or
    (c) not have been read at all — and (c) is the ordinary weekly case, because
    `prefire_state` returns `fires={}` the moment the hold is gone, never calling
    `next_fires()`. One bare fallback covered all three, so a clear printed "no next fire
    read" about fires that exist: `~/obsidian/memory/2026-12-14.md` retracted that way two
    lines under printing the real fire (`next fire Mon 2026-12-14 06:25:47 PST`).

    #2056's shape, not a sentinel in `raw`: the fact that no measurement exists travels
    beside the value as its own branch, and the reason is the `detail` this module already
    computes and used to discard — the per-unit one from `next_fires()` when a read was
    attempted, and `pf["detail"]` (the hold-lift or `systemctl` reason) when it was not.
    A state that records no reason at all says so rather than falling back to the wording
    a healthy read owns, which is what made the old line impossible to trust.
    """
    if entry is None:
        return (f"  - {unit}: no reading was taken — {why}" if why else
                f"  - {unit}: no reading was taken, and no reason was recorded for it")
    raw = entry.get("raw") or ""
    if raw:
        return f"  - {unit}: {raw}"
    detail = entry.get("detail") or why
    return (f"  - {unit}: no next fire read — {detail}" if detail else
            f"  - {unit}: no next fire read, and no reason was recorded for it")


#: The no-fire-read arm's own sentence, printed verbatim and asserted whole by the suite. It
#: replaces the verification clause there and nothing else: the lead sentence keeps naming the
#: hold's store, so the retraction still says which hold it speaks for (#5353).
NO_FIRE_READ_SENTENCE = "No fire read was taken for this release."


def prefire_clear_body(pf: dict) -> dict | str:
    """The retraction sentence for the pre-fire notice, measured the same way (#1536).

    A resolve body that only asserts "fine now" is the noise that gets alerts muted: it has
    to carry the reading that cleared, which for this notice is the hold's own identity plus
    the fires it no longer covers.

    What it does NOT do is imply a fire was read when none was. `bool(fires)` is the arm
    predicate and the only one — `next_fires()` seeds one entry per unit BEFORE it spawns
    anything (`:677-678`), so a non-empty `fires` means a read was ATTEMPTED even when
    `systemctl` then failed, and `prefire_state` answers `fires={}` only where no read was
    attempted at all: the lifted hold (`:905-908`) and a tree tracking no window unit
    (`:900-903`, which returns before `live_hold()` and so takes neither read). The lead
    sentence therefore names both sources and claims the verification only on the arm that
    read, and says `NO_FIRE_READ_SENTENCE` on the arm that did not. The heading and every
    unit's line already keyed off this same value (#5222); before #5353 the preamble keyed off
    nothing and denied its own heading two lines below.
    """
    units = pf.get("units") or []
    fires = pf.get("fires") or {}
    lead = (f"The dispatch hold on `{pf.get('db') or '?'}` no longer covers an upcoming "
            "measurement window slot, ")
    if fires:
        lead += ("by the same two reads this alarm was raised from "
                 f"(`{PAUSE_WM_SOURCE}|{PAUSE_WM_KEY}` and `systemctl --user show -p "
                 f"{NEXT_ELAPSE_PROP}`), so the readout above is stale.")
    else:
        lead += f"so the readout above is stale. {NO_FIRE_READ_SENTENCE}"
    lines = [lead]
    why = (pf.get("detail") or "").strip()
    named = [_cleared_fire_line(u, fires.get(u), why) for u in units]
    if named:
        heading = ("Next fires as read:" if fires else
                   "No `systemctl` reading was taken for this release:")
        lines += ["", heading, *named]
    lines += ["", "This check commits nothing, releases nothing and deletes nothing."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """One-line verdict for the tree in `$LLOYD_TREE`, for an operator or a probe."""
    import time
    st = state(now=time.time())
    if st["reason"] == "unreadable":
        print(f"window corpus: unreadable — {st['detail']}")
        return 1
    print(f"window corpus: newest committed day {st['day']} "
          f"(age {st['age_days']}d, bound {st['max_age_days']}d) "
          f"units={','.join(st['units']) or '(none)'} -> "
          f"{'STALE' if st['stale'] else 'ok'}")
    return 1 if st["stale"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
