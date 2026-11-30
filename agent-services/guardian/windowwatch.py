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
import subprocess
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
