#!/usr/bin/env python3
"""Append one row to the Inner Voice metrics series: `~/lloyd-data/_pipeline/reflection/iv-metrics.jsonl`.

Backlog #460. `scripts/iv_grade.py` can compute intervention rate, landed rate,
miss rate, tokens/turn, latency and the observer's dropped-verdict count, and has
always printed them to a terminal and then forgotten them. Over 2026-09-01..09-12
the measured baseline is 353 dropped verdicts out of 9,027 LLM calls (0.039), and
#458 was written off ONE hand-run of this script on 09-08; 37 more drops
accumulated in the following four days with nobody told, because the number only
existed in a terminal. That is the shape of the gap: the measurement works, the
*series* does not exist, so every question needing a before/after has no after.

This is the persistence half, and it is deliberately dumb:

  cd ~/lloyd && python3 scripts/iv_grade.py --json --since "$(date -d '26 hours ago' +%Y-%m-%dT%H:%M:%S)" \\
      | python3 scripts/iv_metrics_record.py --hours 26

It reads the grader's JSON on stdin, appends exactly one line, and prints a
one-line verdict. **It opens no database at all.** `iv_grade.py:1-6` states the
grader is read-only and must stay that way because the observer is writing that
table live, and `tests/integration/test_iv_guards.py:46` guards the table from
tests; so the series is a plain JSONL file and never a new column or a second
writer on `usage.db`.

`usage.db` is absent from this file on purpose, and `--out` exists so the
destination is never hardcoded — the tests run this against a fixture root.

Two things are not computed here but read. The observer's synchronous per-call
deadline is a BRANCH, not a key: `app/inner_voice/observer.py:_call_observer` reads
`inner_voice.observer.thinking` and takes `thinking_timeout_seconds` when it is true
(as `config.yaml` ships it) and only otherwise reads `timeout_seconds`, so this script
reproduces that branch and `sync_deadline_source` names the key that answered (#4673,
over #4345's rule that the value comes through `app.config.CONFIG` and is never copied
in here as a number). And the p90 it is compared against is the grader's
`sync_latency_ms_per_call_p90` — the LAST LLM call of each turn, the one a spoken turn
waits behind — not the blended `latency_ms_per_call_p90`, which on live traffic is
mostly off-critical-path reviews on a different deadline. Both come from config or from
the grader; a checkout that cannot supply either stores a null flag naming what it
tried — never a guessed bound and never a comparison it cannot make.

Window bounds. `inner_voice_observations.created_at` is written **local-naive**, while
UTC runs hours ahead of it, so a bound authored in a different clock does not shift the
window — it moves one end of it, silently. On this box (UTC−7) a `date -u` bound names a
local instant 7 hours later than intended, and the window loses its **oldest** 7 hours:
measured 2026-09-13 on one fixed 26-hour window, 182 LLM calls with the local bound
against 130 with `date -u`, `last` identical both ways. The query succeeds either way, so
the wrong one looks like a quiet night. That hazard is still here and is still this
script's reason for taking the bound as a string.

What is no longer here is #835's second, worse face. A date-only bound or SQLite's
`datetime('now')` renders with a *space*, and the stored rows carry a `T`; a raw
comparison of the two was decided by the separator (`T` 0x54 above space 0x20), so every
row of the bound's own day counted as "after the bound" whatever its hour — a 3-hour
window once reported 3,634 rows whose honest count was 0, and the two separator forms of
one instant disagreed 170 vs 4. `iv_grade.py`'s `WINDOW_CLAUSE` now normalises both sides
with `replace(..., 'T', ' ')` before comparing, so the window is decided by the clock and
the two forms cannot disagree. Local authorship is still mandatory: normalising the
separator does nothing about an instant that was wrong to begin with.

This script still takes the bound in local wall clock and still stamps `until` from the
same local clock the rows use, so the window in the row is the window that was asked for,
and the job that hands it the bound is told to hand it in local wall clock (#835, and the
ban on `date -u` in `~/obsidian/autonomy/86-*.md`).

What #2654 changed is that every timestamp in the row now *names* the zone it is in.
Before it, one payload stated one instant two ways: `recorded_at` came out
`2026-10-13T08:00:38+00:00` while `until` came out `2026-10-13T01:00:38.615062` — the same
instant on this UTC−7 box — and only one of the two said which clock it was read on, so
the row's own shape required every reader to already know the convention. Now
`since`/`until`/`first`/`last` are stamped with this machine's UTC offset
(`2026-10-13T01:00:38.615062-07:00`) and `recorded_at` keeps its `+00:00`. Naming the zone
is the whole fix: `_name_the_zone` only ever *appends* an offset, so the instant and the
wall-clock reading are untouched and the local window bound stays local — tagging it
`+00:00` instead would have shifted every window by 7 hours and re-broken #835. Rows
appended before #2654 keep their naive shape; the series is deliberately mixed-shape, and
`iv_metrics_mirror.py` refuses a shrinking copy, so nothing rewrites history.

Exit codes: 0 normal · 2 sustained breach (see the threshold block) · 3 nothing
usable on stdin.

Exit 2 is this process's, and it is *not* the autonomy run's exit code. The nightly
gets here through an agent's Bash tool, so 2 is that tool call's result; the run's own
status is the agent's turn, which exits 0 whether or not the series breached. What
closes that seam is not this script — it is the printed verdict line, which on a breach
contains the literal text `exit code 2`, which is what `_detect_silent_failures`
(`app/autonomy.py:27-33`, regex at `:30`) scans a run's terminal block for
(`app/autonomy.py:2268-2270`). Quote the line and the run is flagged, and the task's
`description`, which is what `_build_task_prompt` injects, is what tells the agent to
quote it. See `EXIT_BREACH` for why the number is in the prose.

That prose channel is the one a #460-class failure can still lose: it depends on a model
choosing to paste a token, and a calm paraphrase of the night erases the breach. Since
#1145 there is a second channel that is code's, and it does not care what the run says.
On the night a breach *starts* — this row is a breach and the newest previous row was
not, per `_prior_breaching` — this process calls the guardian's
`announce(level="warning")`: journal line plus desktop toast, voice off, and never
`alert()`, which would also append a ledger row and file a backlog task on every
subsequent night the bound stayed broken. One warning per breach, from `announce_breach`,
and a failed announcement costs neither the row nor the exit code.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from app.paths import PIPELINE_DIR  # noqa: E402

#: The series this script appends one row to, and the `--out` default below.
#: Named so a reader that only needs to know where the Inner Voice rows live
#: resolves it here rather than re-spelling the path: #2597's eval instrument
#: index is that reader, and its whole claim is that it reports each instrument's
#: OWN declared location, so a store spelled twice is a store it can get wrong.
DEFAULT_SERIES_PATH = PIPELINE_DIR / "reflection" / "iv-metrics.jsonl"

#: Dropped verdicts / LLM calls. **0.05 is Alan's ruling (#460), applied to this
#: constant by #1288 on 2026-09-20; the task file had said 0.05 since vault
#: 1eb0735e.** The measured baseline is 0.039 over 2026-09-01..09-12 — 353 drops over
#: 9,027 LLM calls: 234 at the 12 s deadline, 118 at 5 s; re-measured off `usage.db`
#: on 2026-09-20 at 0.0386 over the same local days. The retired 0.10 could not have
#: caught the one history that mattered: the degraded 2026-09-05..09-11 stretch ran
#: .0548 · .118 · .0341 · .0856 · .0526 · .0137 · .0086 per local day (320 drops over
#: 7,530 calls), so its 7-row median of 0.0526 was under 0.10 and 09-06's 0.118 was
#: the only night over it — one night, where `MIN_BREACH_ROWS` needs three. #458 was
#: written off a single hand-run inside that week. 0.05 sits between the two: above
#: the healthy weeks — 0.014 since, and the 9 rows recorded up to 2026-09-20 run
#: 0.0..0.0203 — and below that median, so it fires on a run of bad nights and stays
#: quiet otherwise. The other half of that ruling was the *channel* a breach reaches
#: (#1145), and it is `announce(level="warning")`, once per breach, from code — see
#: `announce_breach`; `EXIT_BREACH`'s prose remains the report-side half, the one that
#: depends on the nightly quoting it. The tests pin this default both to the number
#: stated in `~/obsidian/autonomy/86-*.md` and to 0.05 itself, so neither can drift
#: back silently.
DEFAULT_THRESHOLD = 0.05
#: Rows the median is taken over: the last 7 NIGHTS, one rate per night. A threshold
#: on a single night is a coin flip — the fleet's own history is one night at 0.118
#: followed by nights back at 0.014 and 0.009, which is a spike to read, not a week
#: to announce. Seven nights is also the window the ruled 0.05 was measured against:
#: that stretch's median is over it, every healthy week's median is under it.
#:
#: The key is the UTC date of `recorded_at`: **the window holds one row per UTC
#: `recorded_at` date — one rate per night — and the later run for a night wins.** It is
#: enforced where the window is read (`_prior_series`), not where the row is appended.
#: This constant counts nights, and `_night_key` is the function that says which night a
#: row is; #4623 is the reason the two are now the same number. The recorder still appends
#: one row per RUN, and a run
#: that dies after `iv_metrics_record.py` has appended — task #86's 300 s ceiling has
#: done that six times since 2026-09-26 (`architecture/autonomy-jobs.md`) — leaves a
#: second row on a night that already has one. Measured 2026-11-27: the live series is
#: 71 rows over 67 UTC dates, so two of the eight rates in the basis of a night like
#: 2026-11-19 were that one night's two runs, 25% of the median's weight from one
#: night's traffic instead of one slot in eight.
DEFAULT_WINDOW_ROWS = 7
#: Rates below this many can flag but cannot breach. Three nights is the smallest set
#: that is a trend rather than a reading — and a first night, alone in the file, would
#: otherwise alert about nothing but the series existing.
MIN_BREACH_ROWS = 3
#: Extra rows read behind the median window when counting unreadable ones.
READ_SLACK = 100
#: Sustained breach. 2 is the "refused/anomaly" code this repo already uses
#: (`scripts/skill_verdicts.py:633`, `scripts/validate_handoff.py`'s `main()` usage
#: branch, which `return 2`s before it touches a file). Named by function rather
#: than line: #2610 added the clock check above `main()` and moved that `return 2`
#: down ninety lines, which is exactly what a line number cannot survive. Named so the
#: value returned and the value printed in the verdict prose cannot drift apart —
#: `_verdict` embeds it in the line the runner scans for `exit code [1-9]`, so a
#: retuned code that only reached the `return` would silently un-arm the alert.
EXIT_BREACH = 2
#: Nothing usable on stdin (empty, unparseable, or a windowless report).
EXIT_NO_INPUT = 3


def _env_threshold() -> float | None:
    raw = os.environ.get("IV_METRICS_DROPPED_THRESHOLD", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        print(f"iv-metrics: ignoring unparseable IV_METRICS_DROPPED_THRESHOLD="
              f"{raw!r}", file=sys.stderr)
        return None


def _announce_enabled() -> bool:
    """Off only when someone says so: `IV_METRICS_ANNOUNCE=0`.

    The mute exists for the test suite, and it is the recorder's own rather than the
    guardian's `LLOYD_JOURNAL_ALERTS`/`LLOYD_DESKTOP_ALERTS` pair for one reason: the
    recorder decides whether to speak at all, so the switch has to sit where that
    decision is made. Without it, every suite run that reaches a breach appends a real
    line to the live journal and puts a real toast on the user's screen — which is
    precisely the 2026-09-07 incident `notify.py:_channel_on` documents ("a fake
    critical incident in the live journal is the same pollution the `external` gate was
    added for"). Production never sets it, so a breach always announces.
    """
    return os.environ.get("IV_METRICS_ANNOUNCE", "1").strip().lower() not in (
        "0", "false", "no", "off", "")


def _name_the_zone(value):
    """Give a timestamp text the offset it is missing, without moving the instant.

    #2654. The row's window fields arrive naive: `since` is the `--since` string the
    nightly handed the grader, and `first`/`last` are `inner_voice_observations.created_at`
    verbatim (`iv_grade.py:445-449`), which this box writes local-naive. Naive text in a
    machine-facing payload is read as UTC by every later reader, so a row carrying
    `"until": "…T01:00:38"` beside `"recorded_at": "…T08:00:38+00:00"` states one instant
    twice in two clocks and marks only one of them.

    The rule it applies is the one `.astimezone()` applies to a naive `datetime`: Python
    reads a naive instance as *local* time, so the offset for this box is what the value
    was silently claiming — `2026-10-11T23:00:38` becomes
    `2026-10-11T23:00:38-07:00`, same hour, same instant. What is *written* is that offset
    appended to the text it was given, never a re-render of a parsed datetime: `isoformat()`
    drops a fraction that happens to be zero, so re-serialising would silently rewrite the
    value's digits while pretending only to label them. Appending `+00:00`, or converting to
    UTC, would move the window's bounds by the offset and re-create #835's 7-hour hole, which
    is the failure this helper exists to avoid; `iv_grade.py`'s `WINDOW_CLAUSE` compares
    `--since` against the local-naive column, so the bound stays local and only gains its
    marker.

    Four cases pass through untouched, because a timestamp the recorder cannot read is not
    a timestamp it may rewrite: `None` (a window with no rows has no `first`/`last`), a
    value that already carries an offset (already zone-bearing — re-stamping it would be a
    conversion), a value `fromisoformat` cannot parse (kept verbatim, exactly as pre-#2654,
    so an unexpected grader shape still lands as data instead of a traceback), and — the one
    that is not obvious — **a bare date with no time of day**. An offset is a statement about
    a time of day, so there is nothing to name on `2026-09-29`, and appending one actively
    corrupts the value: the text becomes `2026-09-29-07:00`, which Python's `fromisoformat`
    (3.11+ reads the whole thing) hands back as **naive 07:00** — neither zone-bearing nor
    the midnight the string meant. Measured on 2026-10-13, on the review rung's finding:
    `fromisoformat("2026-09-29" + "-07:00")` is `datetime(2026, 9, 29, 7, 0)` with
    `tzinfo=None`. So a bare date passes through exactly as it came, and `iv_grade.py`'s
    `_parse_instant` plus the skill's reader both resolve it to midnight local, which keeps
    the two readers agreeing instead of inventing a seventh hour. Time-of-day is detected by
    a `:` in the text, which a bare date has never got.
    """
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is not None:
        return value
    if ":" not in value:
        return value
    # An aware `isoformat()` is exactly its own naive form plus the offset text, so that
    # slice is the marker this value was missing — and `value` keeps its own digits.
    tagged = parsed.astimezone()
    marker = tagged.isoformat()[len(tagged.replace(tzinfo=None).isoformat()):]
    return f"{value}{marker}"


def _local_now_text() -> str:
    """`until`: the run's instant, on the local clock, naming its own offset.

    Local on purpose — the same clock `created_at` is stored on, not the server's. See the
    module docstring and #835: `datetime.utcnow()` here would move `until` 7-8 hours ahead
    of the newest row it is claiming to bound. Since #2654 the stamp carries that zone
    instead of leaving it to be inferred: `.astimezone()` on a naive `now()` attaches this
    box's offset and changes neither the wall-clock reading nor the instant, so
    `until` reads `2026-10-13T01:00:38.615062-07:00` where it used to read the same text
    with no marker beside a UTC `recorded_at`.
    """
    return datetime.datetime.now().astimezone().isoformat(timespec="microseconds")


def _local_today() -> str:
    return datetime.date.today().isoformat()


def _rate(numer: float | None, denom: float | None) -> float | None:
    return None if not denom else round(numer / denom, 4)


def _dropped_verdicts(report: dict) -> tuple[int, int, dict]:
    """(dropped, error_total, per_deadline) from the grader's `cost.errors`.

    `iv_grade.py:257-259` buckets rows carrying an `error` by
    `error.split(':')[0]`, so a deadline miss arrives as `timeout after 12.0s` —
    the deadline text is part of the key, which is what makes "did a retuned
    deadline help?" a field comparison rather than a re-read of prose. A dropped
    verdict is recorded `action='noop'` with `error` set
    (`app/inner_voice/observer.py:957` writes the label, `:960-966` folds it into a
    noop), so `http_error` and anything else carrying an `error` also produced no
    verdict and belongs in the numerator. Because the grader's counter only sees
    truthy `error` values, every key here is evidence of a dropped call; the
    `no reason` guard below is defensive against a future grader that counts the
    healthy majority in the same map.
    """
    errors = report.get("cost", {}).get("errors", {}) or {}
    dropped, error_total, by_deadline = 0, 0, {}
    for key, count in errors.items():
        count = int(count or 0)
        if key == "no reason":
            continue
        error_total += count
        if key.startswith("timeout"):
            by_deadline[key] = count
        dropped += count
    return dropped, error_total, by_deadline


def over_bound(row: dict) -> bool:
    """Does this row's dropped-verdict count exceed its own recorded bound?

    The one-line check #460 asks a consumer to be able to do — `dropped_verdicts`
    against `threshold * llm_calls`, both read off the row, with no prose parsing and
    no re-derivation of the rate. Kept as a function rather than an expression inside
    `_row` so the nightly `flagged` field and anyone reading the file afterwards apply
    *the same* comparison: a threshold two places in the file, one of which can be
    edited, is how a bound stops meaning anything. Strictly `>` — a row sitting
    exactly on the bound is not a breach of it.

    Rows with no LLM calls or no bound answer False rather than raising or dividing:
    a night with no traffic has no rate to compare, and "could not measure" must not
    become "measured clean" — but it is `dropped_rate: null` in the row that says so,
    not this function silently reporting False for a row that did have a rate.
    """
    llm_calls = row.get("llm_calls") or 0
    threshold = row.get("threshold")
    if not llm_calls or threshold is None:
        return False
    return (row.get("dropped_verdicts") or 0) > threshold * llm_calls


def _numeric(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _count(value) -> int:
    """A grader's count as an `int`, 0 when the report carries none at all.

    `iv_grade.py:273-276` emits both miss counts unconditionally, so for a row the
    nightly job produces 0 means "the grader compared transcripts and found no
    terminal noop with a following user message" — never "no denominator was
    written". The rate itself is stored verbatim, so coercion can neither invent a
    scored night nor erase one (#1874).
    """
    return int(value) if _numeric(value) else 0


#: The key PATHS the observer's synchronous per-call deadline can come from, spelled
#: as `app/inner_voice/observer.py:_call_observer` reads them and walked out of
#: `CONFIG` below, so the number itself lives only in `config.yaml` and this file can
#: never disagree with it (#4345). The observer has no single synchronous deadline: it
#: takes the thinking key whenever `thinking` is on and the plain key ONLY as the
#: non-thinking fallback, so pinning one of the two here is how #4673 happened — every
#: row judged a measured percentile against a bound no live call was using.
THINKING_FLAG_KEY = "inner_voice.observer.thinking"
THINKING_DEADLINE_KEY = "inner_voice.observer.thinking_timeout_seconds"
NON_THINKING_DEADLINE_KEY = "inner_voice.observer.timeout_seconds"


def _config_walk(node: object, key_path: str):
    """One dotted key path out of a config tree, None once the walk leaves the dicts."""
    for part in key_path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


def _sync_deadline_ms() -> tuple[int | None, str]:
    """(the observer's synchronous per-call deadline in ms, which key answered).

    A percentile is only a verdict against a bound, and the bound that matters for a
    spoken turn is the one the synchronous terminal review runs on. There is no such
    thing as *the* observer deadline: `_call_observer` computes
    `thinking = bool(cfg.get("thinking", True))` and then takes
    `thinking_timeout_seconds` if thinking else `timeout_seconds`, and `config.yaml`
    ships `thinking: true` — so `timeout_seconds` is the value a spoken call never
    reads. `usage.db` said so before this file did: since 2026-11-01 its timeout errors
    are `timeout after 12.0s (call_slow)` and `timeout after 20.0s`, and
    `timeout after 8.0s` appears zero times, while every nightly row until #4673 stored
    the plain key's value as the bound the flag was ruled on. Reproducing the branch is
    the whole design: retuning the operative deadline in `config.yaml` moves the flag's
    bound in the next row, while a millisecond literal typed in here would have the
    series keep judging p90 against a bound that stopped existing the day anyone retuned
    it. #458 was exactly this mistake one unit up ("25.8 s/turn against a 12 s
    deadline"), and the flag born of it is the one being corrected.

    Returns `(None, why)` rather than a default when the config cannot be imported, or
    when the key this branch selects is absent or non-numeric. A guessed bound beside a
    measured percentile is a fabricated comparison, and a null with a stated reason is a
    row that admits it could not decide. That includes the case the observer answers with
    its own in-code default: this file does not copy a fallback the operator never
    wrote, because then no reader could tell a config that says twenty seconds from one
    this script invented.
    """
    try:
        from app.config import CONFIG
    except Exception as exc:                                    # noqa: BLE001
        # The keys are named even here: a bare `unavailable (ModuleNotFoundError)`
        # says something failed without saying which bound is now missing from the
        # row, and a reader of a null flag has to be able to tell this deadline from
        # any other source failure the series might one day carry. BOTH are named,
        # because with no config at all the branch itself is unknown — this is not a
        # row that looked at `thinking` and found it false.
        return None, (f"unavailable ({type(exc).__name__}): "
                      f"{THINKING_DEADLINE_KEY} / {NON_THINKING_DEADLINE_KEY}")
    flag = _config_walk(CONFIG, THINKING_FLAG_KEY)
    thinking = bool(flag) if flag is not None else True   # the observer's own default
    key = THINKING_DEADLINE_KEY if thinking else NON_THINKING_DEADLINE_KEY
    seconds = _config_walk(CONFIG, key)
    if not _numeric(seconds):
        # Same shape as the import failure: every null bound in the series says
        # `unavailable (why): the key`, so a reader of a null flag can tell which key
        # is missing from the row alone and does not have to know this function.
        return None, f"unavailable (absent or non-numeric): {key}"
    return int(round(float(seconds) * 1000)), key


def _over_sync_deadline(p90, deadline_ms) -> bool | None:
    """Is this window's SYNC-path p90 over the observer's synchronous deadline?

    `p90` is the grader's `sync_latency_ms_per_call_p90` — the last LLM call of each
    turn, which is that turn's synchronous terminal review — and NOT the blended
    `latency_ms_per_call_p90` (#4673). The blended figure is mostly off-critical-path
    reviews running on `async_timeout_seconds`, so ruling the synchronous flag on it
    compared one path's latency against the other path's deadline: measured 2026-11-28
    over the window since 2026-11-23T23:00 the blended p90 is 13,022 ms while the
    last-call p90 is 9,290 ms with 0.0% of turns over the operative 20 s bound. Both
    figures stay in the row; only which one the flag is ruled on changes.

    `None` when either number is missing: a window whose every LLM row errored has
    no p90 at all (`iv_grade.py`'s `_percentile` returns None on an empty list,
    #995), and a config that could not be read has no bound. Storing `False` for
    either case would file an unmeasured night as a night that fitted inside the
    deadline, which is the #1874 null-not-zero rule in flag form.
    """
    if not _numeric(p90) or not _numeric(deadline_ms):
        return None
    return float(p90) > float(deadline_ms)


def _night_key(row: dict) -> str | None:
    """Which UTC night a row is, from `recorded_at`; `None` when the row cannot say.

    The key the median window is deduped on (#4623), because the recorder appends one row
    per RUN and a run retried after it already appended leaves two rows on one night —
    2026-11-19 and 2026-11-24 each carry two on the live series, 2026-09-14 three, so the
    7-night window held 8 rows and one night took two of the eight slots.

    `recorded_at` is the field, and only the field: it has been stamped from
    `datetime.now(timezone.utc)` since #460 and every one of the 71 live rows ends
    `+00:00`, so its date IS the UTC date. `since`/`until` are local wall clock (#835)
    with the offset appended (#2654), and keying a night on those would decide "same
    night" by two clocks in one key — a 01:00 local run and a 04:40 local run on the 19th
    are the same local date and the same UTC date, but a 16:38-08:00 window and a
    04:40-08:00 window are not comparable instants, and the naive pre-#2654 rows carried no
    marker at all. A markerless `recorded_at` is still read as UTC, which is the clock it
    was written on.

    `None` — "this row names no night" — is the answer for a missing, blank or unparseable
    stamp, and a caller must treat it as that row's OWN night rather than as a shared one:
    a series that has lost its stamps keeps every night it has, and never collapses two
    real nights into one because neither could say what it was.
    """
    raw = row.get("recorded_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(datetime.timezone.utc)
    return moment.date().isoformat()


def _night_rates(nights: dict, exclude: str | None) -> list[float]:
    """The keyed rates, oldest-first, with one night optionally dropped.

    `exclude` is the night whose own row is being decided: its rate is that row's, so an
    earlier row of the same night is superseded and must not also sit in the basis — that
    is "later run wins" (`DEFAULT_WINDOW_ROWS`), and it is what keeps tonight in its own
    basis exactly once however many times it has already been run tonight.

    `exclude=None` excludes nothing. A row that names no night is its own night, which
    `_prior_series` encodes by giving it a key nothing else can have; folding the unnamed
    case into `exclude` would merge every unstamped row in the file into one night and
    silently shrink a 7-night window to 1.
    """
    if exclude is None:
        return list(nights.values())
    return [rate for night, rate in nights.items() if night != exclude]


def breach_basis(row: dict, prior_rates: list) -> list[float]:
    """The rates the median is taken over: the last `window_rows` prior rates plus this
    row's own — empty when the row has no rate, which is what "nothing to breach" means.

    ONE definition of the basis, shared by `_verdict` (which decides tonight),
    `_prior_breaching` (which decides whether last night was a breach) and `main` (which
    puts the median in the announcement). A second copy is how the toast could quote a
    median the decision did not use, and how "was last night a breach" could be
    re-derived over a different window than the one that night used.

    `prior_rates` is expected to hold AT MOST ONE rate per night, oldest-first — the
    contract `_prior_series` keeps by deduping on `_night_key` (#4623), and the reason a
    doubled night no longer weighs twice. This function slices, it does not key: it has no
    way to know which night a bare float came from, which is exactly why the keying has to
    happen at the read. A caller that hands it one rate per ROW gets one weight per ROW, so
    anything new that feeds this list goes through `_prior_series` or through `_night_key`.
    """
    own = row.get("dropped_rate")
    if not _numeric(own):
        return []
    # `is None`, not falsy: `--window-rows 0` is a real (if useless) request and
    # silently widening it back to 7 would make the basis a different window than the
    # one the caller asked for and the one the row stores.
    window = row.get("window_rows")
    window = DEFAULT_WINDOW_ROWS if window is None else int(window)
    return list(prior_rates or [])[-window:] + [float(own)]


def _row(report: dict, *, window_hours: float | None, threshold: float,
         threshold_source: str, window_rows: int) -> dict:
    """The JSONL row: every field a delta needs, numeric and flat.

    Field names follow `iv_grade.py`'s own report: `cost` carries the counts
    (`observations`, `turns`, `llm_calls`, `errors`), `precision_proxy` the landed
    rate, `recall_proxy` the miss rate. `landed_rate`/`miss_rate` arrive as `None`
    when there was nothing to score — no injects, or no session transcript to
    compare — and are stored as null rather than 0.0, so an unmeasurable night can
    never be read as "scored and clean". Because a null ratio on its own cannot say
    which of those it was, `miss_checked` and `miss_corrected` store the two counts
    `iv_grade.py:273-276` emits beside the ratio, and the grader sets that ratio to
    `None` exactly when its checked count is 0 — so in the row `miss_rate` is null
    if and only if `miss_checked` is 0 (#1874). A wrong `--hours` likewise cannot
    masquerade as a real change: the grader reports the bound it was handed, not
    the span it covered, so the requested span sits beside `since`.
    """
    scope = report.get("scope", {}) or {}
    cost = report.get("cost", {}) or {}
    precision = report.get("precision_proxy", {}) or {}
    recall = report.get("recall_proxy", {}) or {}
    llm_calls = int(cost.get("llm_calls", 0) or 0)
    dropped, error_total, by_deadline = _dropped_verdicts(report)
    deadline_ms, deadline_source = _sync_deadline_ms()
    return {
        # window: the bound as passed, the data's own ends, and the local instant
        # of measurement. `until` is local because `created_at` is local (#835), and
        # since #2654 every one of these four carries the offset it was read on
        # (`_name_the_zone` appends a marker and never converts), so the row states one
        # instant in one clock per field. Local is still the right clock: `iv_grade.py`'s
        # `WINDOW_CLAUSE` compares the `--since` text against the local-naive column, and
        # `~/obsidian/autonomy/86-*.md` mandates that bound be `date -d` wall clock — the
        # defect was the missing marker, never the zone.
        "since": _name_the_zone(scope.get("since")),
        "until": _local_now_text(),
        "window_hours": window_hours,
        "first": _name_the_zone(scope.get("first")),
        "last": _name_the_zone(scope.get("last")),
        # volumes
        "observations": int(cost.get("observations", 0) or 0),
        "turns": int(cost.get("turns", 0) or 0),
        "llm_calls": llm_calls,
        # the dropped-verdict rate: this series' alertable number
        "dropped_verdicts": dropped,
        "timeout_by_deadline": by_deadline,
        "error_total": error_total,
        "dropped_rate": _rate(dropped, llm_calls),
        # quality proxies, straight from the grader. The two counts beside
        # `miss_rate` are the denominator the ratio alone hides: with `llm_calls`
        # scored on the same night, `miss_rate: null` otherwise reads the same for
        # "no terminal noop had a following user message" and "there was no
        # transcript to compare" (#1874).
        "landed_rate": precision.get("landed_rate"),
        "miss_checked": _count(recall.get("terminal_noops_with_a_following_user_message")),
        "miss_corrected": _count(recall.get("followed_by_correction")),
        "miss_rate": recall.get("miss_rate"),
        # cost
        "observer_ms_per_turn": cost.get("observer_ms_per_turn"),
        "input_tokens_per_turn": cost.get("input_tokens_per_turn"),
        # The round-trip distribution, which is what `observer_ms_per_turn` is NOT:
        # that figure is the SUM of a window's LLM milliseconds over its turns
        # (#995), and a turn costs several calls, so it cannot say whether the
        # synchronous terminal review is slow enough to be waited behind by a
        # spoken turn. The grader has computed these four since #995 and this
        # recorder — the only writer of the series — dropped them until #4345, so
        # the question was unanswerable from any row ever written. `n` is the
        # denominator beside them, and it is `_count`ed like the miss counts:
        # `iv_grade.py` emits it unconditionally, so a stored 0 means the grader
        # measured and found no completed round-trip, never that no field was
        # written — and the three percentiles then stay None, because
        # `_percentile` answers "nothing to measure" with None, not 0 (#1874).
        "latency_ms_per_call_n": _count(cost.get("latency_ms_per_call_n")),
        "latency_ms_per_call_p50": cost.get("latency_ms_per_call_p50"),
        "latency_ms_per_call_p90": cost.get("latency_ms_per_call_p90"),
        "latency_ms_per_call_p99": cost.get("latency_ms_per_call_p99"),
        # The same four statistics over the SYNCHRONOUS path alone (#4673): the
        # grader's LAST-LLM-call-of-each-turn population, which is the terminal review
        # a spoken turn waits behind. The four above blend every call in the window —
        # on live traffic ~79% of them off-critical-path reviews running on a different
        # deadline — and until this round they were both the only latency in the row AND
        # the figure the flag below was ruled on. Both stay: the blended four are the
        # published trend and the population `async_timeout_seconds` is read against,
        # these are the ones the synchronous bound means. `n` is `_count`ed exactly as
        # the blended one is.
        "sync_latency_ms_per_call_n": _count(cost.get("sync_latency_ms_per_call_n")),
        "sync_latency_ms_per_call_p50": cost.get("sync_latency_ms_per_call_p50"),
        "sync_latency_ms_per_call_p90": cost.get("sync_latency_ms_per_call_p90"),
        "sync_latency_ms_per_call_p99": cost.get("sync_latency_ms_per_call_p99"),
        # The bound those percentiles are read against, stated as a value and its
        # source exactly the way `threshold`/`threshold_source` below state theirs
        # (#4345). WHICH key answers is the observer's own branch — thinking on takes
        # `inner_voice.observer.thinking_timeout_seconds`, thinking off takes
        # `inner_voice.observer.timeout_seconds` — and `sync_deadline_source` names the
        # one that did, so a row can never again state its fallback as its bound
        # (#4673).
        "sync_deadline_ms": deadline_ms,
        "sync_deadline_source": deadline_source,
        "latency_p90_over_sync_deadline": _over_sync_deadline(
            cost.get("sync_latency_ms_per_call_p90"), deadline_ms),
        # threshold state, so a breach is reconstructible from the file alone
        "threshold": threshold,
        "threshold_source": threshold_source,
        "window_rows": window_rows,
        "flagged": over_bound({"llm_calls": llm_calls, "threshold": threshold,
                               "dropped_verdicts": dropped}),
        "models": sorted((cost.get("models") or {}).keys()),
        "recorded_at": datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds"),
    }


def _prior_breaching(last: dict | None, prior_rates: list[float]) -> bool:
    """Was the newest existing row a breach, as that night computed it?

    Read from the row's own stored `breach` when it has one, and re-derived from its
    own stored `threshold`/`window_rows` when it does not — a re-derivation rather than
    a rate comparison, because "the median of the last 7 rows is over the bound" is not
    recoverable from one number. This is what makes "did a breach just *start*?" a
    question code can answer: without it the only signal is "this row is a breach", and
    a breach that has run for five nights would announce itself every night at 08:00.

    Rows appended before #460 stored no `breach` field, and a test fixture seeds prior
    rows as `{"since": ..., "dropped_rate": ...}` with no other keys, so the
    re-derivation is the normal path here, not a fallback for rot.
    """
    if not last:
        return False
    stored = last.get("breach")
    if isinstance(stored, bool):
        return stored
    threshold = last.get("threshold")
    if not _numeric(threshold):
        return False
    basis = breach_basis(last, prior_rates)
    return len(basis) >= MIN_BREACH_ROWS and statistics.median(basis) > threshold


def _prior_series(path: Path, keep: int,
                  own_night: str | None = None) -> tuple[list[float], int, bool]:
    """(rates of the last `keep` readable NIGHTS oldest-first, malformed count,
    was-the-newest-row-a-breach).

    The unit is a NIGHT, not a line: rows are folded onto `_night_key`'s UTC date as they
    are read, the later row for a night replacing the earlier one's rate, and
    `own_night` — the night of the row about to be appended, which `main` passes from the
    row it has already built — is excluded so that tonight is in its own basis exactly once
    no matter how many times it has already been recorded (#4623; see
    `DEFAULT_WINDOW_ROWS` for the 71-rows-over-67-nights series this is fixing and
    `_night_rates` for the supersession rule). Folding happens inside the loop rather than
    as a pass over the finished list, and that is not cosmetic: the third return value
    re-derives the newest row's breach over the basis *that row's own run* used, which is
    the keyed state as of that line, not the keyed state as of the end of the file.

    A row with no numeric `dropped_rate` still contributes nothing, and contributes nothing
    to a night's claim on a slot either: it is not an observation of its night, so it
    neither takes the slot nor evicts the rate an earlier row of the same night measured.
    Dropping that earlier rate would let a run that appended a null row un-count a real
    measurement — the same class as the `#1874` null-not-zero rule the row shape follows.

    `keep + READ_SLACK` still bounds the backward read at that many ROWS and the fold never
    widens it: a window of `keep` distinct nights is gathered from no further back than
    `keep` rows plus the slack, so a series whose tail is all one night yields a short
    window, not a whole-file read. Resisting that widening is the deliberate trade —
    reaching back for the 7 distinct nights a doubled tail owes would mean reading a
    multi-thousand-row file for a median, and the doubled nights are 4 rows in 71.

    Malformed lines — the realistic result of a run killed mid-append — are counted and
    reported rather than dropped silently: a series that is quietly rotting must not report
    "no breach" because its own tail stopped parsing.

    The newest row that actually parses decides the third value, even if a malformed
    line sits behind it: a corrupt tail must not read as "the breach just started". Its
    basis excludes its own night for the same reason `own_night` does above: that row's
    rate is the later word on its night, and a second slot for the same night is what
    would make a retried night double-weighted in the "did a breach just start?" answer too.
    """
    if not path.exists():
        return [], 0, False
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tail = lines[-(keep + READ_SLACK):]
    nights: dict[str, float] = {}
    malformed = 0
    last_row: dict | None = None
    last_basis: list[float] = []
    for offset, line in enumerate(tail):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        night = _night_key(row) if isinstance(row, dict) else None
        if isinstance(row, dict):
            # Snapshot the nights preceding THIS row, so the newest parsed row's breach
            # is re-derived over the basis its own run used — not over a list built by
            # blindly dropping the last element, which is only that row's own rate when
            # the newest row has a readable rate at all.
            last_row, last_basis = row, _night_rates(nights, night)
        rate = row.get("dropped_rate") if isinstance(row, dict) else None
        if isinstance(rate, (int, float)) and not isinstance(rate, bool):
            # A row that cannot name its night is its own night: a key nothing else can
            # have, so unstamped rows never collapse onto each other (see `_night_key`).
            nights[night if night is not None else f"unnamed@{offset}"] = float(rate)
    return (_night_rates(nights, own_night)[-keep:], malformed,
            _prior_breaching(last_row, last_basis))


def _verdict(row: dict, rates: list, malformed: int) -> tuple[bool, str]:
    """(breach, one-line report). The comparison is over fields, never prose.

    A row is `flagged` when its own rate exceeds the bound. A *breach* is the
    median of the last `window_rows` rates exceeding it, and only once at least
    `MIN_BREACH_ROWS` rates are on the table: one bad night is a report, a run of
    them is a fault. Median rather than "every row" so a single healthy night can
    stop an ongoing breach, and median rather than "any row" so a single spike
    cannot start one — the asymmetry a fixed bound needs to stay worth reading at
    night. No floor on `llm_calls`: a row too small to trust is still a row, and
    dropping rows from the denominator for being small is how a guard ends up
    reading its own missing input and reporting a verdict it cannot justify.
    """
    basis = breach_basis(row, rates)
    breach = (len(basis) >= MIN_BREACH_ROWS
              and statistics.median(basis) > row["threshold"])
    row["breach"] = breach
    row["breach_basis_rows"] = len(basis)
    # Stored, not recomputed at announcement time, for two reasons: the toast quotes the
    # number the decision was made on rather than one re-derived later, and a later
    # reader can reconstruct *why* this night alerted from the row alone — which is what
    # `threshold`/`window_rows`/`breach_basis_rows` are already in the file for.
    row["breach_median"] = (round(float(statistics.median(basis)), 6)
                            if basis else None)
    row["malformed_prior_rows"] = malformed
    rate_text = ("n/a" if row["dropped_rate"] is None
                 else f"{row['dropped_rate']:.4f}")
    parts = [
        f"iv-metrics: since={row['since']} llm_calls={row['llm_calls']} "
        f"dropped={row['dropped_verdicts']} rate={rate_text} "
        f"threshold={row['threshold']} (from {row['threshold_source']}, "
        f"median of {len(basis)} row(s), floor {MIN_BREACH_ROWS})",
        f"landed={row['landed_rate']} miss={row['miss_rate']}",
    ]
    if row["timeout_by_deadline"]:
        parts.append("timeouts=" + ",".join(
            f"{k}:{v}" for k, v in sorted(row["timeout_by_deadline"].items())))
    if malformed:
        parts.append(f"WARNING {malformed} unreadable prior row(s) in the series")
    if breach:
        parts[0] = "BREACH " + parts[0]
        # The token the autonomy runner actually reads. This process's exit code
        # never reaches the scheduler: the nightly runs the pipeline through an
        # agent's Bash tool, so 2 is that tool's result, not the task's, and the
        # run's own exit status is the agent's turn — which completes successfully
        # whether or not anything was wrong. The one automated surface that exists
        # is `_detect_silent_failures` (`app/autonomy.py:27-33`, regex at `:30`) scanning the run's
        # terminal block for `exit code [1-9]`. So the verdict line has to name its own
        # exit code, and the task tells the agent to quote this line verbatim: the
        # alert then survives an agent that describes the night in calm prose,
        # because the trigger is a substring of what it was told to paste.
        parts.append(f"dropped-verdict breach: exit code {EXIT_BREACH}")
    elif row["flagged"]:
        # Deliberately without the token above: one bad night is a report, not a
        # fault, and a run whose summary trips the failure detector when nothing is
        # sustained is how indicators get ignored (app/autonomy.py:36-43 records 33 false
        # positives in a week doing exactly that).
        parts[0] = "flagged (not sustained) " + parts[0]
    return breach, " | ".join(parts)


def breach_announcement(row: dict) -> tuple[str, str]:
    """Toast head and body for a breach that just STARTED. Pure, so it can be pinned.

    Every number is read back out of the row the recorder just wrote — including
    `breach_median` and `breach_basis_rows`, which `_verdict` stored rather than leaving
    the toast to re-derive, so the sentence cannot quote a median or a row count the
    decision did not use. That is why the parenthetical repeats `basis` instead of
    `window_rows`: the window is what was asked for, the basis is what was medianed, and
    a three-row series asked for seven used to say "median of 7 rows" in the toast beside
    a verdict line saying `median of 3 row(s)` — two bases for one decision, in the same
    message pair, which is the thing this function exists not to do.
    """
    basis = row.get("breach_basis_rows") or MIN_BREACH_ROWS
    median = row.get("breach_median")
    median_txt = f"{median:.4f}" if _numeric(median) else "n/a"
    return (
        "Inner Voice metrics: dropped-verdict breach",
        f"{basis} nightly rows medianed {median_txt} dropped verdicts per observer call, "
        f"over the bound of {row.get('threshold')} "
        f"({row.get('threshold_source', 'default')}, median of "
        f"{basis} row(s), floor {MIN_BREACH_ROWS}). Window "
        f"since={row.get('since')}: {row.get('dropped_verdicts')} of "
        f"{row.get('llm_calls')} observer calls returned no verdict. One warning per "
        f"breach; the series is "
        f"_pipeline/reflection/iv-metrics.jsonl.")


def announce_breach(row: dict) -> bool:
    """Send ONE guardian announcement for a breach that just started.

    `announce`, never `alert` — the ruling on #1145. `alert()` is the recording fan-out:
    it appends a ledger row, writes ALERT.md, and routes to `_backlog_task` for
    `critical`/`trigger`/`needs_human` (`notify.py:118-160`, backlog gate at
    `:157-159`), so a bound breach that lasts five nights through `alert` would file
    five tasks and five ledger rows for one condition. `announce()` (`notify.py:162-188`)
    has none of those channels — its whole body is `_journal`, `_desktop` and `_speak` —
    which is why a recurring condition can use it. This passes `voice=False`, so two of
    the three: a journal line and a toast, no spoken sentence. Same import route
    `app/prefix_miss.py:_announce` and `scripts/automod/promote.py:announce` take; the
    guardian lives outside the package and is not importable by name.

    This is the whole point of #1145: the reaching-a-person part is CODE's job. The
    recorder's exit 2 is a Bash tool result inside an agent turn, the turn exits 0
    either way, and the only thing upstream ever read was the literal text `exit code
    2` in the run's terminal block (`app/autonomy.py:2268-2270`, `_detect_silent_failures`) — so a
    run that paraphrased the verdict lost the breach. Whatever the nightly report says,
    the toast goes out.
    """
    if not _announce_enabled():
        # Loud, not silent. A mute that prints nothing is indistinguishable, in the run
        # record, from a night that decided not to announce — and this line is the only
        # place a reader of that record can see that the fan-out was switched off rather
        # than that it ran. Production never sets the mute, so seeing it means someone
        # did.
        print("iv-metrics: breach NOT announced (IV_METRICS_ANNOUNCE is off)",
              file=sys.stderr)
        return False
    try:
        gdir = REPO_ROOT / "agent-services" / "guardian"
        if not (gdir / "notify.py").is_file():
            return False
        if str(gdir) not in sys.path:
            sys.path.insert(0, str(gdir))
        import gstate
        import notify as notify_mod
        import policy

        notifier = notify_mod.Notifier(
            ledger=gstate.AutomodState(Path(policy.AUTOMOD_STATE)).ledger,
            state_dir=Path(policy.GUARDIAN_STATE),
            vault_root=policy.VAULT_ROOT,
            voice=False,
            voice_window=policy.VOICE_REPEAT_SECONDS,
        )
        title, body = breach_announcement(row)
        results = notifier.announce(title, body, level="warning")
        detail = (", ".join(f"{k}={'ok' if v else 'off'}"
                            for k, v in sorted(results.items())) or "no channel")
        if not any(results.values()):
            # Every room channel declined — muted, or the box has no session bus. Saying
            # "announced breach via journal=off, desktop=off" would report a success with
            # a footnote, and a permanently mute-proof-looking run record is how an alert
            # channel that stopped working reads as a clean series.
            print(f"iv-metrics: breach NOT announced — no channel reported success "
                  f"({detail})", file=sys.stderr)
            return False
        print(f"iv-metrics: announced breach via {detail}", file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001 — the bell never costs the row
        # Loud on stderr, and NOT raised: a missing guardian checkout, an unreadable
        # state dir or a dead session bus must not turn "the row is appended and the
        # exit code is 2" into "the nightly recorded nothing". `_announce` and
        # `promote.announce` swallow theirs silently; this one is on stderr because
        # the whole item is that a breach can go unannounced.
        print(f"iv-metrics: breach announcement FAILED ({exc}); the row is still "
              f"appended and the exit code is still {EXIT_BREACH}", file=sys.stderr)
        return False


# The outcome score (#833, IV plan R3) rides the nightly once a week. It had
# never produced a verdict: `iv_outcome_score.py` landed and nothing ran it.
OUTCOME_SCORE_EVERY_DAYS = 7


def _last_outcome_score_at(path: Path) -> datetime.datetime | None:
    """`recorded_at` of the newest row carrying an `outcome_score`, if any."""
    if not path.exists():
        return None
    last = None
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"outcome_score"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            stamp = row.get("recorded_at")
            if isinstance(stamp, str) and row.get("outcome_score"):
                try:
                    last = datetime.datetime.fromisoformat(stamp)
                except ValueError:
                    continue
    return last


def outcome_score_due(path: Path, now: datetime.datetime | None = None,
                      every_days: int = OUTCOME_SCORE_EVERY_DAYS) -> bool:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    last = _last_outcome_score_at(path)
    if last is None:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=datetime.timezone.utc)
    return (now - last) >= datetime.timedelta(days=every_days)


def weekly_outcome_score(days: int = OUTCOME_SCORE_EVERY_DAYS) -> dict:
    """Run `iv_outcome_score.py --json` over the last week, as a CHILD process.

    A subprocess rather than an import so this file keeps its rule — it opens no
    database — and the scorer keeps its own: usage.db opened read-only. The
    bound is local wall clock, like every other bound in this series (#835).
    A failure is recorded as `{"error": …}`, never as a missing week.

    `since` stays naive local for the child — that is the bound `iv_outcome_score.py`
    filters the local-naive column with, and rewriting it would move the week — while the
    copy stored in the row is stamped with its offset (#2654), because a bound echoed into
    a machine-facing payload is read by whoever next diffs two nights, not by the scorer
    that was already handed the instant.
    """
    import subprocess

    since = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S")
    stored_since = _name_the_zone(since)
    script = Path(__file__).resolve().parent / "iv_outcome_score.py"
    try:
        done = subprocess.run(
            [sys.executable, str(script), "--json", "--since", since],
            capture_output=True, text=True, timeout=300,
        )
        rep = json.loads(done.stdout)
    except Exception as exc:  # noqa: BLE001 — the row still lands
        return {"since": stored_since, "error": f"{type(exc).__name__}: {exc}"[:300]}
    return {
        "since": stored_since,
        "label": rep.get("label"),
        "turns_labelled": rep.get("turns_labelled"),
        "bad_turns": rep.get("bad_turns"),
        "base_rate": rep.get("base_rate"),
        "fn_pool": rep.get("fn_pool"),
        "classes": {k: {f: v.get(f) for f in ("n", "tp", "fp", "precision",
                                                "recall", "lift")}
                    for k, v in (rep.get("classes") or {}).items()},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hours", type=float, default=None,
                    help="the span `--since` covered, recorded as metadata; the "
                         "grader reports its bound, not its width")
    ap.add_argument("--threshold", type=float, default=None,
                    help=f"dropped/llm_calls bound (default "
                         f"{DEFAULT_THRESHOLD}, or $IV_METRICS_DROPPED_THRESHOLD)")
    ap.add_argument("--window-rows", type=int, default=DEFAULT_WINDOW_ROWS,
                    help="rows the median is taken over")
    ap.add_argument("--out", default=str(DEFAULT_SERIES_PATH),
                    help="series file to append one row to")
    ap.add_argument("--no-outcome-score", action="store_true",
                    help="skip the weekly iv_outcome_score attachment even when due")
    args = ap.parse_args(argv)

    raw = sys.stdin.read()
    if not raw.strip():
        print("iv-metrics: nothing on stdin; expected `iv_grade.py --json` piped in",
              file=sys.stderr)
        return EXIT_NO_INPUT
    try:
        report = json.loads(raw)
    except json.JSONDecodeError as exc:
        # The grader prints prose and exits 0 when no rows match, so a parse
        # failure is the usual sign that a window bound selected nothing. Loud.
        print(f"iv-metrics: stdin is not a grader JSON report ({exc}); first "
              f"80 chars: {raw[:80]!r}", file=sys.stderr)
        return EXIT_NO_INPUT
    if not isinstance(report, dict) or "scope" not in report:
        print("iv-metrics: not an iv_grade report", file=sys.stderr)
        return EXIT_NO_INPUT
    since = (report.get("scope") or {}).get("since")
    if not str(since or "").strip() or str(since) == "all time":
        # A windowless report is "all time": its rate would sit in the series
        # beside nightly rows and make every delta meaningless. Refuse the row
        # rather than poison the trend, and fail rather than look healthy.
        #
        # This branch stays ABOVE every `_name_the_zone` call, which all live in `_row`
        # and `weekly_outcome_score` below it (#2654 clause 3): the recorder must refuse a
        # missing bound exactly as it always did — exit 3, no row — and the zone-stamping
        # pass must never be the thing that first notices the bound is absent, because a
        # #2654-shaped refactor could turn "refuse loudly" into a traceback or, worse, a
        # stored row whose window is unknown.
        print("iv-metrics: report has no window bound (`since` is null) — run "
              "iv_grade.py with --since; refusing to store an all-time row",
              file=sys.stderr)
        return EXIT_NO_INPUT

    env_threshold = _env_threshold()
    threshold = (args.threshold if args.threshold is not None
                 else env_threshold if env_threshold is not None
                 else DEFAULT_THRESHOLD)
    source = ("--threshold" if args.threshold is not None
              else "IV_METRICS_DROPPED_THRESHOLD" if env_threshold is not None
              else "default")

    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    # The row is built BEFORE the prior nights are read, for one reason only: the read has
    # to exclude the night this row belongs to, and the honest source of that night is the
    # stamp this row itself carries. Calling `datetime.now(timezone.utc)` again for it would
    # read the clock twice for one instant and let a run that straddles midnight drop a
    # different night from the one it is writing — and it would be a second spelling of the
    # key, which is where a reader and a writer drift apart.
    row = _row(report, window_hours=args.hours, threshold=threshold,
               threshold_source=source, window_rows=args.window_rows)
    rates, malformed, was_breaching = _prior_series(
        out, args.window_rows, own_night=_night_key(row))
    if not args.no_outcome_score and outcome_score_due(out):
        row["outcome_score"] = weekly_outcome_score()
    # Annotate before the append: `breach` and `malformed_prior_rows` have to be
    # IN the stored row, or reconstructing why a night alerted means re-running
    # the median against a file that has since grown.
    breach, verdict = _verdict(row, rates, malformed)
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")

    print(verdict)
    oc = row.get("outcome_score")
    if oc:
        if oc.get("error"):
            print(f"iv-metrics: weekly outcome score failed: {oc['error']}")
        else:
            print(f"iv-metrics: weekly outcome score since {oc['since']}: "
                  f"{oc.get('turns_labelled')} turns labelled, base rate "
                  f"{oc.get('base_rate')}, classes {sorted(oc.get('classes') or {})}")
    if breach:
        # Returned for anyone running this by hand or in a pipeline that checks it.
        # NOT the alert: the nightly arrives through an agent's Bash tool, so this is
        # that tool call's status and the run's own exit status is the agent's turn,
        # which is 0 either way. Two things happen now, and neither depends on the
        # run's wording:
        #   * the verdict line printed above carries the literal text `exit code 2`,
        #     which `_detect_silent_failures` (`app/autonomy.py:27-33`, regex at `:30`)
        #     matches out of the run's terminal block — that is the report-side half, and it
        #     still needs the agent to quote the line;
        #   * and if this breach is the FIRST row of a run of them, one guardian
        #     announcement goes out from here, in code, whatever the model then says.
        #     That second part is #1145: the exit code stops at the tool result and the
        #     prose depends on a paraphrase, so a breach could vanish with the run's
        #     phrasing. The toast cannot.
        print(verdict, file=sys.stderr)
        if was_breaching:
            print("iv-metrics: breach was already present in the last row; not "
                  "announced again (one warning per breach)", file=sys.stderr)
        else:
            announce_breach(row)
    return EXIT_BREACH if breach else 0


if __name__ == "__main__":
    sys.exit(main())
