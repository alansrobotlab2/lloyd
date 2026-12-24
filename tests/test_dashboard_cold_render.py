"""#1204: one cold `/api/dashboard` cycle over the real board, timed.

The page's render is gated on this one request (`DashboardPage.tsx:1146`
renders "Loading dashboard…" until the whole payload arrives), so page-render
time equals API time. Measured at triage, 2026-09-16: a cold cycle cost
**15.22 s over a 1,142-file board**, and the user saw "Loading dashboard…" for
exactly that long, recurring every 60 s on the scorecard TTL rather than once.

The budget is a MEASURED number, not an aspirational one, and since #1858 it
carries the corpus it was measured on with it. It was 6.0 s on the 1,142-file
board of 2026-09-16, then 8.0 s on a 1,450-file board on 2026-09-25, and both
times the board outgrew the bound rather than the code getting faster: the node
became the commonest parallel-only flake in the gate ledger — 11 rows naming it
before 2026-09-28 and 6 more after (`promotions.jsonl`, rung `tests`) — because
a cycle over a bigger corpus costs more and the number did not know it. So now:
`CALIBRATED_BOARD_FILES` records the board the table beside `COLD_BUDGET_S` was
walked over, `cold_budget_for_board` charges a cycle the same per-file allowance
spread over the board it actually walked, and a board that has drifted more than
`BOARD_DRIFT_FRACTION` away reddens
`test_the_board_is_still_the_size_the_budget_was_calibrated_on`, which tells the
reader to RE-BASE the calibration rather than raise the budget. Corpus growth
then costs a measurement, not a flake. (The loader swap alone measured 5.00 s
cold over the 1,142-file board; anything below it needs recommendation B — one
shared board walk, analytics off the read path — which #1199 holds.)

Four things keep this from being a stopwatch that always passes:

* the board file count is printed and asserted > 0 — the walk is the thing
  being timed, so a cycle over zero files is no measurement at all;
* the payload must actually carry the two heavy sections, because a `_gather`
  that swallowed an exception would return `{"error": ...}` in milliseconds and
  read as a speed-up;
* both caches are cleared before EVERY timed cycle, including the confirming
  one. A warm cycle costs 0.06 s and would trivially satisfy the bound while
  proving nothing about the cold path the user pays;
* one breach is a sample, not a verdict. A breaching cycle is re-measured once,
  cold, and the node reddens only if that second cycle breaches too — which is
  the difference between a load spike under `xdist -n 8` and a slow dashboard.
  `enforce_cold_cycle_budget` never runs a third cycle, so it cannot grind its
  way to a green.
"""

from __future__ import annotations

import ast
import gzip
import importlib.util
import json
import os
import math
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

import pytest

from app import frontmatter as fm
from app.routers import dashboard as dash
import board_presence
from board_presence import board_files_or_stop, timed_ledger_or_stop
from scripts.automod import backlog as B

#: The board this calibration was walked over, in item files (`*.md` with a
#: numeric name, which is how the dashboard counts them — the same rule
#: `board_files_or_stop(numeric_names=True)` applies). Re-based 2026-11-28 for #4665,
#: and all ten fresh-process serial cycles below printed exactly this count, so the
#: denominator and the durations describe one board and not two. The count this
#: replaces (`RETIRED_BOARD_FILES` below) described a board 17.39% smaller, and this
#: one is 40 files past that count's own +20% upper edge, 4,566, which is
#: `assert_board_within_calibration_drift`'s arithmetic rather than a census
#: (`int(RETIRED_BOARD_FILES * (1 + BOARD_DRIFT_FRACTION))`). This is a BOARD re-base:
#: no cold-path code changed between the two calibrations, so the walk is dearer only
#: because the corpus it walks is bigger.
#:
#: That distance is worth stating plainly because it is why this re-base is not
#: optional. #3860 was filed to clear a red drift node — 3,797 item files against that
#: node's 3,794 ceiling — and its own sets re-charged a board that had barely moved
#: since the pair above. This board has moved, and past the ceiling the retired count's
#: band allowed, so `test_the_board_is_still_the_size_the_budget_was_calibrated_on` is
#: red on main and stays red until the cycles below are what prices the budget. What
#: this re-base does NOT do is the other half of #3860's remit — moving the bound back
#: under the triage cost. The tail recorded below is dearer than the one it replaces
#: because it walked a 21.1% bigger corpus, and the disclosure beside
#: `COLD_BUDGET_MARGIN` says so in the open rather than waiting for a reviewer to
#: notice that a stale sentence said otherwise.
#:
#: ONE copy of the number lives in this file. `cold_budget_for_board` divides
#: the budget by it to get the per-file allowance the cycle is charged, and
#: `assert_board_within_calibration_drift` builds the +/- band from it, so the
#: two derived quantities can never disagree about which board the budget
#: describes. `test_the_calibrated_board_count_is_written_once_in_this_file`
#: reddens if the digits are ever typed again, in code or in a comment: a prose
#: copy is the thing that goes stale, and this file's last two calibrations each
#: left one behind (the 1,142-file board and the 1,450-file one, both of which
#: outlived their own budgets as sentences).
CALIBRATED_BOARD_FILES = 4606

#: Bytes of `promotions.jsonl` the calibrated cycle decoded, for the same
#: reason. NOT part of the denominator — the budget scales with the board, not
#: with the ledger, because pinning bytes decoded is a second change and #1858
#: left that ruling open (owed clause 2: the ledger is read by the cycle, grows
#: faster than the board, and is in none of the retention sweep's bounded
#: stores). A reader comparing today's cost against this table has to know both
#: inputs, since ledger growth can exhaust this budget with no code change and
#: no drift-test warning.
CALIBRATED_LEDGER_BYTES = 28_960_660

#: The calibration this one replaces, as DATA rather than as a sentence, and that
#: distinction is the point: every movement this file's prose quotes about a re-base
#: (how far the tail moved, how far the board moved, how much cheaper the walk went
#: per item file, whether the new count fell inside the retired band's ceiling) is
#: arithmetic on these two numbers and the constants above, and
#: `test_the_re_base_prose_recomputes_from_the_two_calibrations` re-runs that
#: arithmetic against the prose. Both figures are the record this round supersedes:
#: the 3,805-item board re-based at `b37e189b` (#3860), whose two serial sets came out
#: at 11.53 and 10.86 s and left the enforced bound 5.3% under the triage cost. The
#: ceiling that retired count's band allowed is 4,566, and this re-base's count is
#: past it — the distance `assert_board_within_calibration_drift` reports, and the
#: whole justification for the cycles below.
RETIRED_BOARD_FILES = 3805
RETIRED_P90_S = 11.53

#: The cold cycles `COLD_P90_S` is derived from: the two serial sets of THIS re-base
#: first, then the two sets of the re-base it replaces, carried verbatim. Each cycle ran
#: in a FRESH process (`pytest -q -s tests/test_dashboard_cold_render.py::
#: test_one_cold_dashboard_cycle_beats_the_budget`, one invocation per cycle) with
#: `/proc/loadavg`'s 1-minute figure stamped before each. Re-based 2026-11-28 for #4665,
#: taken in the worktree of round SM_20261128_115906 at commit `c421afc7` — the tree that
#: ran them, which committed no diff — and landed by SM_20261128_143621. It is a
#: board-growth re-base on unchanged cold-path code, so the number below is a cost, not
#: a claim about a speed-up. The runs are committed to the
#: VAULT, not left in the scratch checkout they were taken in:
#: `backlog/data/meas-4665-r2.log` (35 lines, 3,115 B) holds the ten cycles the two
#: `CURRENT_RE_BASE` rows of the table below re-derive their figures from, each line that
#: cycle's own duration, file count, `board:` reading and store size beside the load1
#: figure read before it. #3860's witnesses are carried beside it, unchanged:
#: `backlog/data/meas-3860-r2.log` (11 lines, 995 B), the ten cycles behind the retired
#: pair, plus `backlog/data/meas-3859.log` (294 lines, 24,238 B), the serial runs
#: recorded while the board held 3,796 item files, and
#: `backlog/data/meas-3860-retriage.log` (63 lines, 5,671 B), the run whose red drift
#: node (`assert 3799 <= 3794`) is what made that re-base necessary. VAULT paths, not
#: repo paths — `~/obsidian/` plus these, the spelling `app/usage_store.py`'s
#: `REPREFILL_WITNESS` already uses — because a unit test that opened them would be
#: measuring whichever machine ran it. What the repo carries instead is the
#: path-and-figure table in `tests/test_cold_cycle_witness_cites.py`, which reddens when
#: a cite here and a committed witness disagree.
#:
#:   set 1, machine load 9.9-10.82, 5 first samples: 16.27  16.68  16.84  17.37  17.50
#:   set 2, machine load 9.5-10.65, 5 first samples: 15.29  15.69  15.70  15.72  15.77
#: → the sets' p90s are 17.50 and 15.77 s, and the higher is
#: `COLD_P90_S`. The larger table below re-derives every figure from these lists, so a
#: mis-keyed row reddens `test_the_calibration_table_and_the_cycles_it_records_agree`.
#:
#: TWO sets at COMPARABLE LOAD, which is #3860's own instruction: its filing showed two
#: sets 17% apart on machine state alone (load 4.26-5.92 against load to 12.01), and
#: #3867's were 3.33-3.91 against 3.69-7.66.
#: Here the binding ratio between the two ranges is 1.14x against the 1.2x the
#: clause allows, and
#: `test_the_calibration_table_and_the_cycles_it_records_agree` holds the current re-base's
#: two ranges to it, so a future re-base that mixes a quiet set with a loaded one reddens
#: instead of recording the box. The consequence of holding the pair comparable is visible
#: in the two rows: the quieter set sits 9.9% below the louder at the tail and 6.8% below
#: it at the middle, 1.73 s of spread at the tail, where #3867's two sets were 9.1% apart.
#:
#: WHAT THAT CEILING CANNOT SEE, stated because this pair needed it said: both sets ran at
#: load1 in the 9.5-10.8 band, on a box with other work on it. The file's only load
#: instrument is this RELATIVE ceiling, which prices the two sets against each other and
#: is silent about whether the box was idle, so a pair taken at load ~10 is admissible by
#: every rail this file holds while a pair taken at load ~3 would read as quieter. The
#: other nine five-cycle sets in the same campaign's pool sit at load 2.83-7.74 and no
#: pairing of them with a set that carries a usable tail meets the 1.2x ceiling — the
#: closest is 1.26x — so this is the only recordable pair from that window, and each
#: cycle's stamp is in the witness for anyone who wants to price the load instead.
#:
#: HOW THE TEN CYCLES ARE TAKEN — #4648, and it replaced an instruction that said the two
#: sets were taken one after the other. Taking them in two unbroken blocks is what the
#: ceiling above cannot survive on this box: the two sets are now taken CYCLE-BY-CYCLE
#: INTERLEAVED (set 1 cycle 1, set 2 cycle 1, set 1 cycle 2, ...) so that a load which
#: rises through the four minutes rises inside BOTH sets instead of landing wholly inside
#: one, which is what the ceiling is actually grading — two ranges over the same tree, not
#: two eras of the machine. And NO cycle of a set may be recorded from a session that has an
#: automod round in flight: `pgrep -af "[s]cripts.automod.round"` must print nothing for the
#: whole run. The session that needs the cycles is the session that makes the box unfit to
#: take them — round SM_20261127_190055 aborted on a 1.36x pair whose 30.69 load stamp was
#: ANOTHER round's gate — and pausing rounds is necessary but not sufficient: the same box
#: measured 1.463x over 301 s with every round absent, on its interactive and GPU residents
#: (`chromium`, two `VLLM::EngineCore`). So a re-base names the residents that have to be
#: gone, not only the rounds.
#:
#: THE PRE-FLIGHT comes before any of the ten cycles are spent: sample `/proc/loadavg`'s
#: 1-minute figure every 15 s for 240 s — deliberately longer than the run it licenses, ten
#: cycles at the calibrated p90, because the ceiling grades a BAND across minutes and a sample
#: covering only the first 90 s of that span is not the band — and the window is usable only
#: if max/min <= 1.2 across those samples, the same figure `CURRENT_LOAD_RATIO_CEILING` puts
#: on the two sets.
#: `load_preflight_samples` collects them, `assert_load_window_usable` refuses the run, and
#: `LOAD_PREFLIGHT_SECONDS` and `LOAD_PREFLIGHT_INTERVAL_S` are the two numbers in
#: LOAD_PREFLIGHT_COMMAND, the window as one paste-able command:
#: for i in $(seq 1 17); do cut -d' ' -f1 /proc/loadavg; sleep 15; done
#: The bar IS the ceiling and nothing tighter: a 1.15 bar was
#: proposed at triage and measured, and it refused a quiet box — 1.164x across the first
#: 90 s of a sample taken with no round in flight, which is inside the ceiling the re-base
#: is itself held to. Refusing up front is the point: the alternative is discovering an
#: unusable window at the end, with the ten cycles already spent — which is exactly how
#: SM_20261127_190055 lost its attempt.
#:
#: THE ORDER IS THE CONTRACT: `COLD_P90_S` is derived over the rows that carry
#: `CURRENT_RE_BASE` and NOT over the whole table. Carrying history is right — a recovery
#: has to be quotable, and the +51.78% below is arithmetic on the retired pair —
#: but a retired set must not keep charging a retired cycle. A whole-table derivation at
#: these numbers yields #3867's 16.69 s tail, which is the figure that pushed the
#: enforced bound 37.1% ABOVE the triage cost, so it would have re-based this file
#: onto exactly the number #3860 exists to retire.
#:
#: The larger set's sorted summary, plus the board and ledger behind it. Format, one row
#: per set, parsed by `test_the_calibration_table_and_the_cycles_it_records_agree`, which
#: re-derives min, median, p90 and max from `_CALIBRATION_CYCLES_S` and reddens the row
#: that disagrees:
#:
#:     board  = CALIBRATED_BOARD_FILES item files (the numeric-name subset);
#:     ledger = the live store. #3860 read 30,934,537 B, +6.82% on the centre
#:              `CALIBRATED_LEDGER_BYTES`; these ten cycles read 22,417,686 B for the
#:              first four and 22,423,752 B from the fifth onward — one retention round
#:              settled mid-campaign, and 22.6% BELOW that centre, past the band's low
#:              edge. The centre stays ALONE regardless: `tests/test_retention_sweep.py`
#:              pins it by equality, #3860's clause 4 says to leave it, and the low side of
#:              the drift check is decided on #4140's fold witness rather than on band
#:              containment. `live_ledger_bytes()` below re-reads it the way a
#:              gate run does, so a claim about the store is a measurement and not a copy.
#:              THAT IS NOT THE SHAPE A GATE RUN DECODES, and the gap between the
#:              two is larger than the store's own growth: that helper takes the
#:              configured dir whenever it holds ANY bytes, and a gate's round state
#:              dir holds a ledger of its own that other tests in the same session
#:              append rows to, so the graded cycle decodes a few kilobytes and not
#:              these 30 MB. Read once on each side of this item: the review rung's
#:              own cycle printed `ledger for this pair: ... (6,140 bytes) | the
#:              configured state dir`, copied from the `review` rung's detail in
#:              `~/.local/state/lloyd-automod/rounds/SM_20261106_233502/gate.json`,
#:              and this round reproduced the substitution over a 6,000-byte scratch
#:              ledger under `LLOYD_AUTOMOD_STATE`, which printed that configured
#:              path beside a cold cycle of 10.848 s — against the 14.12-16.69 s of
#:              the serial runs below. The table therefore prices the live store, and
#:              a cycle inside a gate is cheaper than this table by most of what the
#:              store's decode costs. `live_ledger_bytes()` below deliberately reads
#:              the OPPOSITE precedence from `timed_ledger_or_stop`, for that reason.
#:              The centre stays alone for the same reason it did at #3867: the equality
#:              pin named above holds it, and #3860's clause 4 says to leave it.
#:     machine = 32 cores; load1 9.9-10.82 across set 1 and 9.5-10.65 across set 2,
#:              read out of the notes rather than retyped, and held to 1.2x for the
#:              current re-base by the node named above.
#:
#:     date   commit    files  min     median   p90     max
#:     serial, 5 runs, load 9.9-10.82:  min 16.27  median 16.84  p90 17.50  max 17.50
#:     serial, 5 runs, load 9.5-10.65:  min 15.29  median 15.70  p90 15.77  max 15.77
#:     serial, 5 runs, load 3.46-3.79:  min 9.86  median 10.42  p90 11.53  max 11.53
#:     serial, 5 runs, load 3.43-3.97:  min 10.15  median 10.21  p90 10.86  max 10.86
#:     serial, 8 runs, load 3.69-7.66:  min 14.12  median 16.35  p90 16.69  max 16.69
#:     serial, 5 runs, load 3.33-3.91:  min 14.44  median 14.71  p90 15.17  max 15.17
#:
#:     (p90 = nearest rank, so with n=5 it is the max and with n=8 the 8th sample: every
#:     row here is really a maximum, and a re-baser who shortens a set raises the constant
#:     without changing a measurement.)
#:
#:     #4665, 2026-11-28, from c421afc7 plus the shared board read, in a round worktree, 32
#:     cores. WHAT THIS RE-BASE IS FOR is the BOARD, and #3860's pair is the one it is quoted
#:     against: the measured tail moved +51.78% while the board moved +21.05% — 11.53 s
#:     to 17.50 s — so the walk went from 3.03 ms to 3.80 ms per
#:     item file — +25.4% per file, that is, 25.4% dearer. Most of the tail's 51.78% is the
#:     corpus: the board grew 21.05% and the per-file rate went up 25.4%, and the residue is
#:     what a window at load ~10 costs a walk, which is the same thing the 1.73 s of spread
#:     between the two sets says the relative ceiling cannot see. The count is 40
#:     files past the retired edge of 4,566, which is the drift node's own arithmetic
#:     (`int(RETIRED_BOARD_FILES * (1 + BOARD_DRIFT_FRACTION))`) and the only reason this
#:     campaign ran: unlike #3860, whose count sat inside the retired edge and whose cycle
#:     did not, this re-base is demanded by the corpus and not by a budget that had gone
#:     stale. `test_the_re_base_prose_recomputes_from_the_two_calibrations` recomputes
#:     every one of those figures from `RETIRED_BOARD_FILES`/`RETIRED_P90_S`, because this
#:     kind of sentence has already shipped once with the previous re-base's pair pasted
#:     into it.
#:
#:     Where the remaining cost is, measured rather than argued: #3860's triage sized the
#:     two candidates at ~3.4 s of memo-cold front matter and ~4 s of ledger re-decode out
#:     of a 15 s cycle. #3860 took the parse to one read per file per process, which is the
#:     front-matter half, and its 11.53 s tail sat 5.3% under the 12.18 s the ceiling
#:     allowed. Board growth has spent that slack and then some: the ledger's ~4 s is still
#:     in the cycle, and it is the reason the margin was not raised to spend the
#:     difference either — a wider band and a thinner margin are both instruments that would
#:     stop noticing a regression, and #1204's one shared board walk, which removes the
#:     ledger's cost instead of budgeting for it, remains the answer.

#: The current re-base's own cycles, and the retired ones, in ONE table with the re-base
#: named in each note. Retired sets are kept because the per-file charge and the recovery
#: figure above are arithmetic on them, and because a calibration with no history cannot
#: show that its own remedy was ever used; they are excluded from `COLD_P90_S` by
#: `_current_cycle_sets`, which is the ordering contract stated in code.
def _median_s(samples):
    """Middle of the sorted samples: the mean of the two middles for an even count."""
    ordered = sorted(samples)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def _p90_nearest_rank(samples: tuple[float, ...]) -> float:
    """Nearest-rank p90: the sample at ceil(0.9 * n), 1-based.

    Stated once so the calibration, the budget and the node that reads the table cannot
    each re-derive it differently. n=5 lands on the 5th sample (the max) and n=8 on the
    8th, which is why every row above is really a maximum — and why shortening a set
    raises the constant without changing a measurement.
    """
    ordered = sorted(samples)
    rank = max(1, math.ceil(0.9 * len(ordered)))
    return ordered[rank - 1]


def _calibration_load1(note: str) -> tuple[float, float]:
    """The 1-minute load average range a set's note says it was printed at.

    Every note carries "load A-B" because a duration without a machine state records the
    box and not the code — but until this round nothing read it back, so a note could
    misreport its own machine state and the agreement node would still pass. Parsing it is
    what turns "measure both sets at comparable load" from an instruction into an
    assertion.
    """
    m = re.search(r"load ([\d.]+)-([\d.]+)", note)
    if not m:
        raise AssertionError(
            "a calibration note must carry its 1-minute load range as 'load A-B', so a "
            f"reader can tell a fast cycle from a quiet machine: {note!r}")
    return float(m.group(1)), float(m.group(2))


#: The commit family the CURRENT calibration was walked from. A set's note names the commit
#: it ran at, which is what makes "the sets of this re-base" answerable instead of
#: "whatever the last two rows happen to be": a re-baser who appends history above the
#: current rows — as #3867's were appended — does not silently change what the budget is
#: charged from.
CURRENT_RE_BASE = "c421afc7"

_CALIBRATION_CYCLES_S: tuple[tuple[str, tuple[float, ...]], ...] = (
    ("set 1 2026-11-28 from c421afc7 + the shared board read, load 9.9-10.82",
     (16.27, 16.84, 16.68, 17.50, 17.37)),
    ("set 2 2026-11-28 from c421afc7 + the shared board read, load 9.5-10.65",
     (15.72, 15.69, 15.70, 15.29, 15.77)),
    ("set 1 2026-11-07 from e1f9bb58, load 3.69-7.66",
     (16.11, 16.36, 16.38, 16.5, 16.69, 16.34, 14.51, 14.12)),
    ("set 2 2026-11-07 from e1f9bb58, load 3.33-3.91",
     (15.01, 15.17, 14.71, 14.44, 14.68)),
)


def _load_of(note: str) -> str:
    """The 'A-B' load range a set's note records, as text, for row/set pairing."""
    lo, hi = _calibration_load1(note)
    return f"{lo}-{hi}"


#: The most that may separate the two sets of one re-base, as a ratio of their 1-minute load
#: averages. Set from #3860's own filing: its two sets differed 17% on machine state alone,
#: which is larger than the effect any of these re-bases is measuring.
CURRENT_LOAD_RATIO_CEILING = 1.2

#: The two numbers of the pre-flight described in the calibration block above: one
#: `/proc/loadavg` sample every `LOAD_PREFLIGHT_INTERVAL_S` seconds for
#: `LOAD_PREFLIGHT_SECONDS` before any cycle is spent. 240 s is deliberately at least the
#: run's own length — ten cycles at the calibrated `COLD_P90_S` — so the sampled band spans
#: the whole of the band the ceiling later grades; the node that pins this sentence
#: recomputes `10 * COLD_P90_S` rather than quoting it, so a re-base that moves the p90
#: reddens the comment's arithmetic instead of leaving it true-looking.
#: `LOAD_PREFLIGHT_SAMPLE_COUNT` is derived from them
#: rather than remembered: it is the `n` of `seq 1 n`, and a hand-typed count is how a
#: pre-flight starts sampling a shorter window than the run it is licensing.
LOAD_PREFLIGHT_SECONDS = 240
LOAD_PREFLIGHT_INTERVAL_S = 15
LOAD_PREFLIGHT_SAMPLE_COUNT = LOAD_PREFLIGHT_SECONDS // LOAD_PREFLIGHT_INTERVAL_S + 1

#: The pre-flight as one paste-able shell command, built from the two constants above so
#: the block, this string and `load_preflight_samples` cannot disagree about the window. The
#: calibration block cites it verbatim and
#: `test_the_calibration_block_states_the_load_preflight_before_the_four_minutes` reddens the
#: citation when these constants move.
LOAD_PREFLIGHT_COMMAND = (
    f"for i in $(seq 1 {LOAD_PREFLIGHT_SAMPLE_COUNT}); do cut -d' ' -f1 /proc/loadavg; "
    f"sleep {LOAD_PREFLIGHT_INTERVAL_S}; done")

#: The file the pre-flight reads. `/proc/loadavg`'s FIRST field is the 1-minute average —
#: the same figure each cycle's note stamps and the only one the ceiling is computed from.
LOADAVG_1MIN_PATH = "/proc/loadavg"


def load1_reading(path: str | os.PathLike = LOADAVG_1MIN_PATH) -> float:
    """The 1-minute load average, read the way the pre-flight and every note read it.

    Field 0 of `/proc/loadavg`, not field 1 or 2: the note beside a set and the pre-flight
    that licenses it have to be two readings of ONE instrument, or the pair's ratio and the
    window's band are computed from different quantities and agreeing with each other would
    prove nothing.
    """
    return float(Path(path).read_text(encoding="utf-8").split()[0])


def load1_band(samples: Sequence[float]) -> float:
    """max/min over a set of 1-minute readings: the pre-flight's shape of a ratio.

    The same arithmetic the two-set ceiling uses, applied to one window instead of two,
    which is why one constant (`CURRENT_LOAD_RATIO_CEILING`) carries both: a box that
    swings 1.3x while the ten cycles are being taken cannot yield two sets inside 1.2x of
    each other by luck of when each set happened to run.
    """
    if len(samples) < 2:
        raise AssertionError(
            f"{len(samples)} load samples decide nothing; the pre-flight needs "
            f"{LOAD_PREFLIGHT_SAMPLE_COUNT}")
    low = min(samples)
    if low <= 0:
        raise AssertionError(
            f"a 1-minute load reading of {low} is not a measurement, so the band over "
            f"{samples} is undefined rather than wide")
    return max(samples) / low


def load_preflight_samples(
        *, count: int = LOAD_PREFLIGHT_SAMPLE_COUNT,
        interval_s: float = LOAD_PREFLIGHT_INTERVAL_S,
        path: str | os.PathLike = LOADAVG_1MIN_PATH,
        sleep=time.sleep) -> list[float]:
    """Take the window the pre-flight asks for, and hand back what it saw.

    Nothing here runs a calibration cycle: the whole purpose is to answer "is this window
    usable" in the window's own length, BEFORE the ~240 s of cycles that would otherwise be
    thrown away. `sleep` is injectable so the suite can cross the four minutes without
    spending them.
    """
    readings: list[float] = []
    for i in range(count):
        readings.append(load1_reading(path))
        if i + 1 < count:
            sleep(interval_s)
    return readings


def assert_load_window_usable(samples: Sequence[float]) -> float:
    """Refuse a re-base whose window was never quiet enough to hold a 1.2x pair.

    Returns the band so a caller can record it beside the sets it just licensed — a set
    taken inside a window that measured 1.15x is a different piece of evidence from one
    taken inside 1.02x, and the file has no way to say which it got unless the pre-flight's
    own figure is kept with it.
    """
    band = load1_band(samples)
    assert band <= CURRENT_LOAD_RATIO_CEILING, (
        f"the pre-flight's {len(samples)} `/proc/loadavg` 1-minute samples spread "
        f"{band:.2f}x against the {CURRENT_LOAD_RATIO_CEILING}x the two sets are themselves "
        f"held to, so the window is not usable and no cycle may be recorded from it. Run "
        f"`{LOAD_PREFLIGHT_COMMAND}` again once the load has gone away — with automod "
        'dispatch paused AND the interactive/GPU residents absent, since '
        "`pgrep -af \"[s]cripts.automod.round\"` printing nothing was measured at 1.463x. "
        "A recorded load spike may NOT be deleted, clamped or dropped to bring the band "
        "under the ceiling: the stamp is the only evidence that a pair was or was not "
        "comparable, and a p90 reached by trimming stamps is a measurement of the trimmer.")
    return band


def assert_sets_taken_at_comparable_load(
        sets: Sequence[tuple[str, tuple[float, ...]]]) -> float:
    """The two-set load ceiling, as one assert that a falsification witness can aim at.

    Pulled out of `test_the_calibration_table_and_the_cycles_it_records_agree` by #4648 so
    that a seeded pair can be driven through it: the node itself pairs the recorded sets
    with the `#:     serial,` table rows by POSITION before it reaches this assert, so a
    pair that is not the shipped one can never arrive here by patching
    `_CALIBRATION_CYCLES_S` alone — it reddens at the pairing and the ceiling is never
    asked. Same arithmetic, same message, one call site.
    """
    (a_lo, a_hi), (b_lo, b_hi) = (_calibration_load1(note) for note, _ in sets)
    worst = max(a_hi / b_lo, b_hi / a_lo)
    assert worst <= CURRENT_LOAD_RATIO_CEILING, (
        f"the two sets were printed at load {a_lo}-{a_hi} and {b_lo}-{b_hi}: a ratio of "
        f"{worst:.2f}x against the {CURRENT_LOAD_RATIO_CEILING}x ceiling means the two tails "
        "are not comparable, and the higher one is a machine state rather than a "
        "measurement. Take the pair inside a PROBED WINDOW instead: sample `/proc/loadavg`'s "
        f"1-minute figure across at least the run's own length "
        f"(`{LOAD_PREFLIGHT_COMMAND}`) and record cycles only while max/min <= "
        f"{CURRENT_LOAD_RATIO_CEILING}, with `pgrep -af \"[s]cripts.automod.round\"` empty "
        "and the two sets taken cycle-by-cycle interleaved. A recorded load spike may NOT be "
        "deleted, clamped or dropped to reach the ceiling: the spike is the evidence that "
        "the pair was not comparable, and the higher tail is a coin flip on what else was "
        "running.")
    return worst


def _current_cycle_sets() -> list[tuple[str, tuple[float, ...]]]:
    """The sets of the re-base this calibration is on, and nothing older.

    `COLD_BUDGET_S` prices the code as it runs now, so it is derived from the current
    re-base's own cycles. The history below it in `_CALIBRATION_CYCLES_S` is kept because a
    recovery has to be quotable — the +51.78% above is arithmetic on the retired
    pair — but a retired set must not keep charging a retired cycle. Deriving over the whole
    table did exactly that: at these numbers the max over every row is #3867's 16.69 s,
    the tail that pushed the bound 37.1% ABOVE the triage cost, so a whole-table
    derivation would re-base this file onto the figure #3860 exists to retire.
    """
    sets = [(n, c) for n, c in _CALIBRATION_CYCLES_S if CURRENT_RE_BASE in n]
    if len(sets) < 2:
        raise AssertionError(
            f"the calibration must record at least two sets for its own re-base "
            f"({CURRENT_RE_BASE!r}); one set records a moment, not a distribution")
    return sets


COLD_P90_S = max(_p90_nearest_rank(cycles) for _, cycles in _current_cycle_sets())

#: Stated margin over that p90 (#1858 clause 1): 25%, arithmetic rather than the
#: "~30% headroom" the 2026-09-25 re-base claimed in prose. It has to cover the
#: worker contention the re-measurement does not absorb — the two sets in the table
#: above are 1.73 s apart at their tails, 11.0% of the quieter
#: one, and that is what the 25% is bought with.
#:
#: The enforced bound is 21.88 s, 43.7% ABOVE the 15.22 s triage cost.
#: That sentence is derived, not asserted-by-hand: `test_the_enforced_bound_is_pinned_
#: to_the_ceiling_it_outran` recomputes the number, the side and the percentage from
#: `COLD_P90_S`, this constant and `TRIAGE_COLD_S`, and reddens if the prose disagrees
#: about which side of the ceiling the bound is on. The record this one replaces sat
#: 5.3% SHORT OF it, and the one before that sat 37.1% ABOVE, disclosed at the time as
#: the price of a board the corpus grew past. This re-base moves the bound back above
#: without retiring the check and without softening anything: the walk is dearer because
#: the corpus is bigger (see the per-item-file figure above the table), not because a
#: cycle regressed, and the disclosure is stated in the same units #3867's was.
#:
#: The per-file half, which is the unit in which a 1,142-file 2026-09-16 run and a
#: today's run can be compared at all: per item file the bound is 4.75 ms against the
#: 13.33 ms/file that triage run recorded — 2.81x tighter, so a walk that regressed to
#: the triage rate still breaches this budget by 2.81x. That
#: multiple is the number to watch on the next re-base, because it is the last
#: comparison left: the p90 that would put the bound back at the triage cost at this
#: margin is 12.18 s, and the measured tail is 17.50 s, 5.32 s past it, so this is the
#: disclosure #3867 carried rather than a temporary one. Only a cheaper walk — #1204's
#: one shared board read — moves the bound back under; a wider band, a thinner margin or
#: a re-based p90 would only stop the check from noticing. A re-baser changes the table
#: and, if they must, this number; the budget follows arithmetically, and so must the
#: sentence above — or that node says so.
COLD_BUDGET_MARGIN = 1.25

#: Budget for one cold cycle over the board named by `CALIBRATED_BOARD_FILES`, charged
#: per file by `cold_budget_for_board`. The value this replaced: the retired p90 put the
#: bound at 14.41 s, 5.3% SHORT OF the triage cost — the last calibration on this ladder
#: whose bound sat under the cost the check exists to catch. The one before it, #3867,
#: put it at 20.86 s, 37.1% ABOVE that cost, and this re-base is the second time the
#: ladder has passed it; the value here is 21.88 s. Before it: 13.16 s
#: on the 3,162-file board walked over 2026-10-24, 15.80 s on a 3,162-file board with a
#: 12.64 s calibration, 9.74 s on a 2,180-file board and a 29,188,189-byte ledger, 9.55
#: s on a 1,804-file board, and 8.0 s on a 1,450-file board with a 6,286,192-byte
#: ledger. Triage baseline: 15.22 s over 1,142 files, 2026-09-16. Every calibration in
#: that ladder but #3867 and this one fired SHORT of the triage cost — 8.65 s was
#: 43.2% under it and 13.16 s was 13.5% under it — and the one that did not is the
#: reason #3860 exists. Where this bound stands now is the derived sentence above
#: `COLD_BUDGET_MARGIN`, not a restatement here.
COLD_BUDGET_S = COLD_P90_S * COLD_BUDGET_MARGIN

#: How far the live board may move from the calibrated one before the budget
#: stops describing it (#1858 clause 3).
BOARD_DRIFT_FRACTION = 0.20

#: The pain this file exists to prevent, in the unit the user felt it: one cold
#: cycle timed at #1204's triage on 2026-09-16 over that day's board — the run whose
#: 15.22 s the page sat showing "Loading dashboard…" for, and the reason a budget
#: exists at all. It is a constant now rather than a sentence because the enforced
#: bound has just moved ABOVE it, and a ceiling nothing can name is a ceiling nothing
#: can pin: `test_the_enforced_bound_is_pinned_to_the_ceiling_it_outran` computes the
#: relation from these two numbers plus `COLD_BUDGET_MARGIN`, and reddens when the
#: prose above `COLD_BUDGET_MARGIN` disagrees about which side of the ceiling the
#: bound is on, or by how much. The percentage is always relative to the triage cost
#: — `(bound - 15.22) / 15.22` — because the file had two conventions for it and one
#: of them is now retired.
TRIAGE_COLD_S = 15.22
TRIAGE_BOARD_FILES = 1142


def ms_per_item_file(seconds: float, board_files: int) -> float:
    """Milliseconds of cycle per item file: the unit the two corpora share.

    The only unit in which a 1,142-file measurement of 2026-09-16 and a
    board-three-times-that-size measurement of today can be compared at all. The
    absolute seconds cannot be, and this file spent two calibrations saying the
    ceiling they defined was intact while the corpus tripled underneath it.
    """
    return seconds / board_files * 1000.0


def cold_budget_for_board(board_files: int) -> float:
    """The budget owed by a cycle that walked `board_files` item files.

    `COLD_BUDGET_S` is the price of the calibrated board; spread over the files
    it was measured on it is a per-file allowance, and that allowance times the
    board actually walked is what this cycle pays. The floor at `COLD_BUDGET_S`
    means a board *smaller* than the calibrated one does not buy a tighter
    bound — the absolute number is the one the triage baseline is readable
    against, and a shrunken corpus is a calibration event anyway (the drift test
    says so). Growth past `BOARD_DRIFT_FRACTION` is not absorbed forever either:
    it reddens the drift test, which asks for a re-measurement rather than a
    bigger margin.
    """
    per_file = COLD_BUDGET_S / CALIBRATED_BOARD_FILES
    return max(COLD_BUDGET_S, per_file * board_files)


def assert_board_within_calibration_drift(live_board_files: int) -> None:
    """Redden when the board is no longer the corpus this budget measured.

    The band is `CALIBRATED_BOARD_FILES +/- BOARD_DRIFT_FRACTION`, derived from
    the constant rather than restated, so re-basing the calibration moves the
    band with it and cannot leave a stale +/-20% of a dead number behind.
    """
    low = int(CALIBRATED_BOARD_FILES * (1.0 - BOARD_DRIFT_FRACTION))
    high = int(CALIBRATED_BOARD_FILES * (1.0 + BOARD_DRIFT_FRACTION))
    assert low <= live_board_files <= high, (
        f"the cold-cycle budget is calibrated on a board of "
        f"{CALIBRATED_BOARD_FILES} item files and this board holds "
        f"{live_board_files} — outside the "
        f"+/-{BOARD_DRIFT_FRACTION:.0%} band ({low}..{high}). RE-BASE THE "
        f"CALIBRATION, do not raise the budget: re-run the node the way the "
        f"table beside `COLD_BUDGET_S` says (serial runs and `-n 8` runs over "
        f"the real board), then set `COLD_P90_S`, `CALIBRATED_BOARD_FILES` and "
        f"`CALIBRATED_LEDGER_BYTES` to what those runs measured. Raising "
        f"`COLD_BUDGET_MARGIN` instead keeps a green node that no longer "
        f"measures the board anyone has."
    )


def ledger_drift_band() -> tuple[int, int]:
    """The bytes the live store may sit between and still be the one measured.

    Both readers of the low edge take it from here: the drift check below, and the
    drift node that decides whether to ask the store for a fold witness at all. The
    file previously spelled `int(CALIBRATED_LEDGER_BYTES * ...)` out at four call
    sites, and #4140 is precisely about a floor that a node asks a store to escape
    and a helper refuses it on — those two spellings must be one number.
    """
    return (int(CALIBRATED_LEDGER_BYTES * (1.0 - BOARD_DRIFT_FRACTION)),
            int(CALIBRATED_LEDGER_BYTES * (1.0 + BOARD_DRIFT_FRACTION)))


class LedgerFoldWitness(NamedTuple):
    """What the fold leaves behind, read off the store and its rotations.

    The drift check's low edge used to be a byte magnitude, and a byte magnitude
    cannot tell a folded store from a truncated one — it can only get staler. The
    window was priced at `LEDGER_ARCHIVE_AGE_DAYS` x 1,992,001 B/day
    (`scripts/groundskeeper/retention-sweep.py`, `_WITNESS_RATE_B_PER_DAY` in
    `tests/test_retention_sweep.py`), and the live store arrives at 858,958 B/day as
    of 2026-11-15 — 43 % of that rate — so the floor `window x rate` sits above the
    whole legitimate sawtooth: 21,349,019 B post-fold, 22,207,977 B at the 1-day
    cadence the scheduler resolves today, both under the floor the calibration
    yields. No fold run at any cadence this box resolves can lift the store back
    into the band, and the node's own message told the reader to run the fold.

    So the low side is decided by what the fold is REQUIRED to keep, which a
    truncation cannot reproduce because the ledger is append-only: a `truncate()`
    keeps the OLDEST rows, which are the rows an archive already holds, and loses
    exactly the rows below. Three structural facts, all read through the sweep's own
    primitives (`_ledger_row_seconds` for an age, `_archive_plan` for the keep/drop
    partition, `LEDGER_ARCHIVE_GLOB` for where the rotations live):

    * `in_window_rows` — rows dated inside the window. The fold never archives
      these, so a live store with none has lost recent history.
    * `missing_rounds` — `round_id`s present in a rotation with no row left in the
      live file. `_archive_plan` holds back every round's newest row however old it
      is, so a folding store keeps one row per archived round forever, and a round
      that loses that row loses the answer `_settle_times` gives for it. This is the
      check against an EXTERNAL population, which is why it survives a store that is
      legitimately much smaller.

      It IS also a truncation detector, for one shape of round, and #4153 is the node
      that proved it. The row the fold holds back is itself an OLD row, and an
      append-only truncate keeps the old rows, so a truncate leaves standing every
      round whose NEWEST row sits outside the window. A round whose own rows straddle
      the boundary is held back by the `young` rule instead, so all of its old rows are
      in the rotation and only its in-window rows are live — and a truncate that drops
      the window's rows loses that round whole. The boundary advances a day a day and
      crosses every round's span in turn, so a round sits in that state for the width of
      its own span, once, as the window reaches it: the spans are short (the widest
      measured 2026-11-15 is 0.1365 d — 11,791 s on `SM_20261109_024659`) but the store
      carries 2,690 `round_id`s, so which round is straddling is a fact about the hour
      and the set may never be assumed empty. Both legs are therefore pinned where they
      are constructed: a lost row by
      `test_losing_one_settled_rounds_last_live_row_is_named_as_a_loss`, a round a
      truncate takes with it by
      `test_a_truncate_that_drops_a_straddling_rounds_only_young_rows_names_that_round`.
    * `archive_holds_window_rows` — rows inside the window that a rotation holds.
      Must be 0: the fold may not move a row it is required to keep.

    Deliberately NOT a byte total of the rotations. The three rotations on this box
    are 88,766,723 raw bytes, so "an archive covers the deficit" would found a
    1,024-byte store — the exact case `test_a_ledger_far_smaller_than_the_calibration_reddens_the_drift_check`
    demands stay red. Rows and rounds, never bytes.
    """

    live_bytes: int
    live_path: str
    live_rows: int
    in_window_rows: int
    in_window_bytes: int
    protected_rows: int          # kept by the fold though dated outside the window
    protected_bytes: int
    newest_live: float | None
    newest_archived: float | None
    archives: tuple[Path, ...]
    archived_rows: int
    archived_rounds: int
    archive_holds_window_rows: int
    missing_rounds: tuple[str, ...]

    def describe(self) -> str:
        """The accepted-on line the drift node prints, archives and all."""
        return (f"{self.live_bytes:,} B live over {self.live_rows:,} rows; "
                f"{self.in_window_rows:,} rows / {self.in_window_bytes:,} B inside "
                f"the window; {self.protected_rows:,} fold-protected rows "
                f"({self.protected_bytes:,} B) of rounds the fold has already "
                f"rotated; rotations read: "
                f"{', '.join(f'{a.name} ({a.stat().st_size:,} B gz)' for a in self.archives) or 'NONE'} "
                f"= {self.archived_rows:,} rows / {self.archived_rounds:,} rounds, "
                f"{len(self.missing_rounds)} of them with no live row")

    def deficit_problems(self, of_bytes: int | None = None) -> list[str]:
        """Why this store is NOT a folding store, empty if structurally it is one.

        One measurement read by both sides: the drift check raises on a non-empty
        list, and the accept-side node asserts this list is empty for the fixture it
        just built. A pair of separate predicates is where the two drift apart.

        `of_bytes` is the size the caller is asking about. A witness vouches only for
        the bytes it read itself, so passing a number this reading does not describe
        (the 0 and the 1,024 the truncation node parametrises, or any store swapped
        under the measurement after the witness was taken) is itself a deficit. That
        check lives here rather than at the accept point so it cannot be skipped by
        the way the witness arrived: a caller that hands one over gets the same
        comparison as a disk read, and the live store's own witness can never certify
        a truncated file.
        """
        problems: list[str] = []
        if of_bytes is not None and of_bytes != self.live_bytes:
            problems.append(
                f"the caller reports {of_bytes:,} bytes but this witness read "
                f"{self.live_bytes:,} from {self.live_path}, so nothing here vouches "
                f"for that number")
        if not self.archives:
            problems.append(
                "no rotation of any kind sits beside it, so no fold has ever run on "
                "this file")
        if self.live_rows == 0:
            problems.append("the live file holds no rows at all")
        if self.in_window_rows == 0:
            problems.append(
                f"it holds no row dated inside the "
                f"{_ledger_window_days()} d `LEDGER_ARCHIVE_AGE_DAYS` window, which "
                f"the fold never archives (newest live row "
                f"{_stamp(self.newest_live)}, newest rotated row "
                f"{_stamp(self.newest_archived)})")
        if self.missing_rounds:
            shown = ", ".join(self.missing_rounds[:5])
            problems.append(
                f"{len(self.missing_rounds)} round(s) the fold already rotated have "
                f"no row left in the live file ({shown}"
                f"{' …' if len(self.missing_rounds) > 5 else ''}), and "
                f"`_archive_plan` keeps every round's newest row however old, so a "
                f"folding store could not lose them")
        if self.archive_holds_window_rows:
            problems.append(
                f"{self.archive_holds_window_rows} row(s) inside the window sit in a "
                f"rotation, which is the fold archiving a row it must keep")
        return problems


def _ledger_window_days() -> int:
    """`LEDGER_ARCHIVE_AGE_DAYS`, read from the rung that owns it."""
    return _sweep_module().LEDGER_ARCHIVE_AGE_DAYS


def _stamp(seconds: float | None) -> str:
    """A UTC day for a row timestamp, or `none` when there is no dated row."""
    return "none" if seconds is None else time.strftime("%Y-%m-%d", time.gmtime(seconds))


def _ledger_lines(ledger: Path) -> list[tuple[bytes, dict | None]]:
    """The `(raw line, parsed row)` pair for one ledger, plain or gzipped.

    Built exactly the way `sweep_promotions_ledger:2019-2027` builds it, because the
    indices `_archive_plan` returns are into this list: blank lines and
    unparseable lines arrive as `None` rather than being skipped, and the length is
    the on-disk byte count, not the character count. The `.gz` branch is the
    rotations, which are what a below-floor store is accounted against.
    """
    opener = gzip.open if ledger.suffix == ".gz" else open
    rows: list[tuple[bytes, dict | None]] = []
    with opener(ledger, "rb") as handle:
        for line in handle:
            body = line.strip()
            try:
                row = json.loads(body.decode("utf-8", "replace")) if body else None
            except ValueError:
                row = None
            rows.append((line, row if isinstance(row, dict) else None))
    return rows


def _survives_a_truncate(mod, row: dict | None, window_start: float) -> bool:
    """Does this row outlive a truncate that keeps only pre-window rows?

    One predicate, read both by the fixture that writes such a file and by the helper
    that predicts what one loses — two spellings is where they disagree (#4153). An
    undated row does not survive: the cut is made at a date, and a row with no date to
    compare cannot land on the kept side of it.
    """
    return bool(row) and (s := mod._ledger_row_seconds(row)) is not None \
        and s <= window_start


def _rounds_a_truncate_loses(mod, rows: list[tuple[bytes, dict | None]],
                             now: float) -> set[str]:
    """Which rounds of `rows` a truncate loses entirely, per the fold's own plan.

    A round is lost when the fold archives one of its rows AND keeps none the truncate
    spares. `_archive_plan`'s `newest-of-round` rule guarantees that a round whose newest
    row sits outside the window keeps an OLD row, and such a round always outlives the
    cut; a round whose own rows straddle the boundary is held back only by `young` rows,
    every one of which the truncate drops (#4153). Answered from `_archive_plan`'s own
    return rather than a second guess at its rule, so the prediction and the fold cannot
    drift apart.
    """
    window_start = now - mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    archive_idx, kept_idx = mod._archive_plan(rows, now)
    archived = {str(rows[i][1]["round_id"]) for i in archive_idx
                if rows[i][1] and rows[i][1].get("round_id")}
    surviving: set[str] = set()
    for i in kept_idx:
        row = rows[i][1]
        if row and row.get("round_id") and _survives_a_truncate(mod, row, window_start):
            surviving.add(str(row["round_id"]))
    return archived - surviving


def ledger_fold_witness(ledger: Path, now: float | None = None, *,
                        archives: list[Path] | None = None) -> LedgerFoldWitness:
    """Read `ledger` and its rotations into the record the low side is judged on.

    `archives` defaults to the rotations `scripts/automod/state.py`'s
    `ledger_archives()` globs beside this ledger — the same reader the landed-outcomes
    report and the review contract use, so this check and they cannot disagree about
    which rotations exist. A caller may pass its own list to account a copy against
    the real rotations, which is what the truncation fixture does; both directions
    are exercised by `test_a_folding_store_below_the_byte_floor_is_accepted_on_its_fold_witness`.
    """
    mod = _sweep_module()
    now = time.time() if now is None else now
    window_start = now - mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    if archives is None:
        from scripts.automod import state as st
        archives = list(st.ledger_archives(ledger))

    rows = _ledger_lines(ledger)
    archive_idx, _kept = mod._archive_plan(rows, now)
    dropped = set(archive_idx)
    live_rounds: set[str] = set()
    newest_live: float | None = None
    in_window_rows = in_window_bytes = protected_rows = protected_bytes = 0
    for i, (line, row) in enumerate(rows):
        if row is None:
            continue
        if row.get("round_id"):
            live_rounds.add(str(row["round_id"]))
        stamp = mod._ledger_row_seconds(row)
        if stamp is None:
            continue
        newest_live = stamp if newest_live is None else max(newest_live, stamp)
        if stamp > window_start:
            in_window_rows += 1
            in_window_bytes += len(line)
        elif i not in dropped:
            protected_rows += 1
            protected_bytes += len(line)

    archived_rounds: set[str] = set()
    archived_rows = archive_holds_window_rows = 0
    newest_archived: float | None = None
    for archive in archives:
        for line, row in _ledger_lines(archive):
            if row is None:
                continue
            archived_rows += 1
            if row.get("round_id"):
                archived_rounds.add(str(row["round_id"]))
            stamp = mod._ledger_row_seconds(row)
            if stamp is None:
                continue
            newest_archived = stamp if newest_archived is None else max(newest_archived, stamp)
            if stamp > window_start:
                archive_holds_window_rows += 1

    return LedgerFoldWitness(
        live_bytes=ledger.stat().st_size, live_path=str(ledger), live_rows=len(rows),
        in_window_rows=in_window_rows, in_window_bytes=in_window_bytes,
        protected_rows=protected_rows, protected_bytes=protected_bytes,
        newest_live=newest_live, newest_archived=newest_archived,
        archives=tuple(archives), archived_rows=archived_rows,
        archived_rounds=len(archived_rounds),
        archive_holds_window_rows=archive_holds_window_rows,
        missing_rounds=tuple(sorted(archived_rounds - live_rounds)))


def assert_ledger_within_calibration_drift(live_ledger_bytes: int,
                                          fold: LedgerFoldWitness | None = None) -> None:
    """Redden when the ledger this cycle decodes is no longer the one measured.

    The same band as the board\'s, applied to the cycle\'s other input. Cost has
    two inputs and only one of them used to be checked: the board walked and the
    ledger decoded, and the unchecked half was the cheaper way to break the
    budget — `scripts.automod.state` re-reads `promotions.jsonl` whole on every
    cycle that misses its cache, and skips that cache entirely above 64 MiB, so a
    store nothing bounds can exhaust this budget with no code change and no
    warning. That is #1858\'s owed clause 2, and #1975 closed it by giving the
    store an owner.

    The remedy points the other way from the board\'s. A board grows only through
    work; this store has a bound now (`retention-sweep.py`\'s promotion ledger
    rung, store thirteen, which archives rows past `LEDGER_ARCHIVE_AGE_DAYS` into
    a gzip beside the live file), so the first question when this reddens is
    whether that rung ran and refused — and only then whether the calibration is
    simply older than the ledger. What is never the remedy is
    `COLD_BUDGET_MARGIN`: raising it accepts the slower cycle and leaves the
    store growing, which is the one thing the bound exists to prevent.

    `live_ledger_bytes` is a parameter and the caller reads it, exactly as the
    board arm does, so the band and the measurement are one comparison rather
    than two claims that have to be kept in agreement by hand.

    The LOW edge is not a byte comparison any more (#4140). Below the floor the
    verdict comes from `fold`, a `LedgerFoldWitness` read off the store and its
    rotations: absent it is read from `board_presence.live_ledger()` here, and a
    caller may hand one over to account a copy against rotations it did not write.
    Three outcomes, and the two red ones carry different advice on purpose. Inside
    the band, or below it with no structural deficit AND the witness measuring the
    very bytes reported: green, and the accept line is printed. A structural
    deficit: red, naming the rows the live file lost, and saying in as many words
    that the fold is not the cause — the old message told the reader to run the
    sweep, which is the operation that made the file smaller. A witness that read a
    different number than the one reported: red with the original calibration-and-
    FOLD advice, because nothing here vouches for that figure and a fixture's number
    must not be certified by a reading of a file nobody opened.
    """
    low, high = ledger_drift_band()
    if low <= live_ledger_bytes <= high:
        return

    if live_ledger_bytes > high:
        problem = (
            f"the cold cycle is calibrated on {CALIBRATED_LEDGER_BYTES:,} decoded "
            f"ledger bytes and the live `promotions.jsonl` holds "
            f"{live_ledger_bytes:,} — outside the "
            f"+/-{BOARD_DRIFT_FRACTION:.0%} band ({low:,}..{high:,}). FOLD THE STORE "
            f"OR RE-MEASURE, do not raise the budget: run "
            f"`scripts/groundskeeper/retention-sweep.py --apply` and read its "
            f"`promotions ledger:` line (a `REFUSED` there is this drift with a named "
            f"cause and the live file untouched), and if the rung reports the window "
            f"empty then `LEDGER_ARCHIVE_AGE_DAYS` needs the owed ruling rather than "
            f"a bigger constant. Re-basing means setting `CALIBRATED_LEDGER_BYTES` to "
            f"what the live file measures now. Raising `COLD_BUDGET_MARGIN` instead "
            f"accepts the slower cycle and leaves the store unbounded."
        )
    else:
        # Below the floor. The byte magnitude has nothing left to say: the floor is
        # `window x rate` and the live arrival rate (858,958 B/day on 2026-11-15) is
        # 43 % of the 1,992,001 B/day that priced it, so the whole legitimate
        # sawtooth sits under it and the message below tells the reader to run the
        # very operation that deepens the deficit (#4140). Decide it structurally —
        # computed here when the caller did not hand one over, which is the live
        # case, and handed in by the fixtures that account a copy against rotations
        # they did not write.
        if fold is None:
            fold = ledger_fold_witness(board_presence.live_ledger())
        problems = fold.deficit_problems(of_bytes=live_ledger_bytes)
        if not problems:
            print(f"ledger below the calibration floor and accepted on its fold "
                  f"witness: {fold.describe()}")
            return
        if fold.live_bytes == live_ledger_bytes and fold.archives:
            # A structural deficit, in a directory the fold demonstrably HAS run over.
            # Running the sweep cannot help: the rotations are the proof it ran, and
            # `_archive_plan`'s keep rule is what accounts for every row it moved. So
            # the message names the rows the live file lost instead of sending the
            # reader to run the operation that made the file smaller (#4140).
            problem = (
                f"the cold cycle is calibrated on {CALIBRATED_LEDGER_BYTES:,} decoded "
                f"ledger bytes and the live `promotions.jsonl` holds "
                f"{live_ledger_bytes:,}, below the {low:,} floor of the "
                f"+/-{BOARD_DRIFT_FRACTION:.0%} band, and the fold does not account "
                f"for it: " + "; ".join(problems) + ". What the store and its "
                f"rotations do hold: {fold.describe()}. THIS IS NOT THE FOLD: "
                f"`_archive_plan` keeps every row inside the "
                f"{_ledger_window_days()} d window and every round's newest row "
                f"however old, so no sweep run explains these away and re-running it "
                f"only shrinks the file further (#1975). Restore the lost rows from "
                f"the rotation that holds them, and do not raise the budget."
            )
        else:
            # The witness cannot vouch for this store, for one of two reasons, and both
            # keep the original advice: either the size reported is not the size the
            # reading took (a fixture's number, or a store swapped under the
            # measurement between the two calls — nothing here certifies a file nobody
            # opened, which is #2127's never-0 rule), or there is no rotation at all,
            # in which case the fold really may be the thing that has not run.
            problem = (
                f"the cold cycle is calibrated on {CALIBRATED_LEDGER_BYTES:,} decoded "
                f"ledger bytes and the live `promotions.jsonl` is reported at "
                f"{live_ledger_bytes:,}, below the {low:,} floor of the "
                f"+/-{BOARD_DRIFT_FRACTION:.0%} band, and the fold does not vouch for "
                f"it: " + "; ".join(problems) + f". The witness read "
                f"{fold.live_bytes:,} bytes from {fold.live_path}: "
                f"{fold.describe()}. A live ledger far from the calibrated size means "
                f"the fold is not running, or something truncated the store. FOLD THE "
                f"STORE (#1975): make the sweep archive the ledger and re-run, and do "
                f"not raise the budget."
            )
    raise AssertionError(problem)


def readable_ledger_rotation(ledger: Path) -> Path | None:
    """The first rotation beside `ledger` that is what its own name claims.

    `scripts/automod/state.py`'s `ledger_archives()` globs the pattern
    `promotions-archive-*.jsonl.gz` and reads no bytes. That is right for its own
    callers and not sufficient for the one question asked here — "is this directory a
    folding store's, or a run's scratch dir?" — where the point of the pattern is that
    a file can wear a rotation's name without being one. So the NAME comes from the
    shared reader and the SUBSTANCE is checked: the file has to gunzip to at least one
    non-empty line.

    One line, never the file: this decides what a file is, not what it holds, and the
    rotations beside this store are 65,684 rows that nobody needs to decompress to
    answer a question about provenance.
    """
    from scripts.automod import state as st
    for candidate in st.ledger_archives(ledger):
        try:
            with gzip.open(candidate, "rb") as handle:
                for line in handle:
                    if line.strip():
                        return candidate
        except (OSError, EOFError):
            # `gzip.BadGzipFile` is an `OSError`; a truncated or foreign file, or one
            # that is not a file at all, lands here and is not a rotation.
            continue
    return None


def live_ledger_bytes() -> tuple[int, str]:
    """Bytes in the promotion ledger, and which file that was.

    Deliberately the OPPOSITE precedence from `board_presence.timed_ledger_or_stop`,
    which the cycle's own timing node uses. That helper takes the configured state
    dir whenever it holds any bytes at all, because what a timing run needs is
    *something to decode*; this measurement needs the *store* the calibration was
    walked over, and the two differ exactly where a sandbox is involved. The gate
    runs a round with `LLOYD_AUTOMOD_STATE` on a scratch dir that other tests in
    the same session append a few rows to, so the configured path there holds a
    kilobyte stub — the first run of the drift node measured it and reddened on
    1,000-odd bytes against a 23 MB floor. A stub is not a shrunken store, and
    reporting one as the live size makes the check fire on the sandbox rather than
    on the world.

    So: the fixed home path (`board_presence.live_ledger()`, the seam the suite
    already uses for exactly this) first, because the calibration table describes
    that file; the configured path only when the home path holds no bytes; and a
    loud failure when neither does. Never 0, which would sit inside the band and
    read as a bounded store.

    Returns `(bytes, provenance)` — the caller prints which file it measured,
    because "inside the band" over the home store and over a configured fallback
    are different sentences.
    """
    live = board_presence.live_ledger()
    if live.is_file() and live.stat().st_size > 0:
        return live.stat().st_size, f"the live store ({live})"

    from scripts.automod import state as st
    configured = Path(st.LEDGER_PATH)
    if configured.is_file() and configured.stat().st_size > 0:
        size = configured.stat().st_size
        # #4140. This arm used to ask "is the configured store at least a
        # calibration-minus-20% byte magnitude?", and that answer had nothing to do
        # with what the file was. Once the live store legitimately sits BELOW that
        # floor — which it now does, the fold plus an arrival rate at 43 % of the
        # one that priced it — a scratch stub of the same magnitude would be
        # believed and a real store refused, so the node under `LLOYD_AUTOMOD_STATE`
        # would quietly stop measuring the file it is about. The question a stub
        # actually fails is structural: a run's scratch directory never accumulates
        # the fold's rotations, and a store the fold has ever run over always has
        # them. The candidate list comes from `scripts/automod/state.py`'s own
        # `ledger_archives()`, the reader the landed-outcomes report and the review
        # contract use, so this is one fact and not a second glob to drift; it is then
        # narrowed to one that gunzips, because a glob answers "what is it called" and
        # this arm is asking "what is it".
        rotation = readable_ledger_rotation(configured)
        if rotation is not None:
            return (size, f"the configured store ({configured}), which the fold has "
                          f"rotated ({rotation.name}); the live path {live} has no "
                          f"bytes")
        # No rotation beside it and no live store to compare against, so this file is
        # a run's scratch ledger and not a shrunken store: a real trim of this
        # corpus is what the fold rung does, and it says so in its own report
        # line. Naming it a drift would send a reader to look for a rung that
        # truncated a file that was never a store.
        raise AssertionError(
            f"no promotion ledger to measure: {live} is absent and {configured} "
            f"holds {size:,} bytes with no `promotions-archive-*.jsonl.gz` rotation "
            f"beside it — that is a run's scratch state dir, not the store "
            f"`CALIBRATED_LEDGER_BYTES` describes. Red rather than skipped: 0 or a "
            f"stub would report an unbounded store as a bounded one")

    raise AssertionError(
        f"no promotion ledger to measure at {live} or {configured}: the cold cycle "
        f"decodes this file, so `CALIBRATED_LEDGER_BYTES` cannot be checked here. "
        f"Red rather than skipped, because 0 bytes would sit inside the band and "
        f"report an unbounded store as a bounded one")


def _audit_nodes(tree: "ast.AST") -> tuple[list[str], list[str], list[str], dict[str, int]]:
    """(node names, nodes retired from a run, `live_vault` nodes, parametrized nodes).

    Read off the syntax tree rather than by grepping the file's text, and that is
    load-bearing: the first draft of this audit looked for the literal spellings
    `pytest.mark.skip` and `pytest.skip(` in the source, and reddened on this node's
    own assertion strings, which quote them. A guard that cannot tell a call from a
    mention of a call refuses the file it is standing in.

    `away` collects the two ways a node stops running without being deleted: an
    `skip`/`skipif`/`xfail` decorator, and a body-level `pytest.skip(...)` /
    `pytest.xfail(...)` / `pytest.importorskip(...)` call. `marked` is the
    `live_vault` list, which the gate deselects with `-m "not live_vault"`.
    """

    def chain(node) -> str:
        parts = []
        while isinstance(node, (ast.Attribute, ast.Name)):
            parts.append(node.attr if isinstance(node, ast.Attribute) else node.id)
            node = node.value if isinstance(node, ast.Attribute) else None
        return ".".join(reversed(parts))

    nodes: list[str] = []
    away: list[str] = []
    marked: list[str] = []
    parametrized: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        nodes.append(node.name)
        for decorator in node.decorator_list:
            name = chain(decorator.func) if isinstance(decorator, ast.Call) else chain(decorator)
            if name.endswith(("mark.skip", "mark.skipif", "mark.xfail")):
                away.append(f"{node.name}: @{name}")
            elif name.endswith("mark.live_vault"):
                marked.append(node.name)
            elif name.endswith("mark.parametrize"):
                args = getattr(decorator, "args", [])
                cases = len(args[1].elts) if len(args) > 1 and isinstance(
                    args[1], (ast.List, ast.Tuple)) else 0
                parametrized[node.name] = parametrized.get(node.name, 0) + cases
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call) and chain(inner.func) in (
                    "pytest.skip", "pytest.xfail", "pytest.importorskip"):
                away.append(f"{node.name}: {chain(inner.func)}() in the body")
    return nodes, away, marked, parametrized


def store_fullest_between_folds(*, live_bytes: int, cadence_days: float,
                                rate_bytes_per_day: float) -> float:
    """Bytes the store sits at at its HIGHEST on a fold every `cadence_days`.

    The fold trims the store back to its window each pass, so one cycle is: the size a
    fold leaves, then that plus everything arriving before the next pass. `live_bytes` is
    therefore the FLOOR, and there are two readings of it which #2575 made one agree with
    the other:

      * the size a fold leaves behind — what `sweep_promotions_ledger` would report as
        `after`, and what `_bytes_a_fold_leaves` computes from the fold's own plan. The
        same quantity `CALIBRATED_LEDGER_BYTES` was timed at: a store that had been
        folding for a month, which is what #2071's remedy restored.
      * the size on disk when pytest reached it. That reading is not merely elsewhere on
        the same sawtooth: it is the floor PLUS what has arrived since the last fold, and
        the bound then adds the cadence's growth again — two cycles priced as one. The gap
        is exactly what the last fold dropped, so it is 0 bytes right after a pass and a
        day's growth by the next: measured on the live store on 2026-10-11 it was 1,966,072
        bytes at 11:20Z and 834,006 bytes at 12:20Z, a fold having run in between, against
        growth of about 1.9 MB/day. #2071's own overage — the 27,066 bytes this file exists
        to re-derive — is two orders of magnitude smaller than the term.

    A census of the live file, with no cadence and no floor, answers a third question — the
    size on the day someone looked — which is what the drift node is for and not this one.
    """
    return live_bytes + cadence_days * rate_bytes_per_day


def cadence_outruns_band(*, live_bytes: int, cadence_days: float,
                         rate_bytes_per_day: float, ceiling_bytes: int) -> bool:
    """True when a fold every `cadence_days` lets the store top `ceiling_bytes`.

    This is #2071 in one line. The fold rung had existed since #1204 and
    `LEDGER_ARCHIVE_AGE_DAYS` had not moved, so the corpus was "bounded"; what made
    the bound false was that `autonomy/79-retention-sweep.md` scheduled the fold
    weekly while the store was growing at 2,208,597 B/day (measured 2026-10-02 over
    the row timestamps, 7-day mean). Seven days of that growth is 15,460,179 bytes —
    44% of the 34,752,792-byte ceiling — so the store topped the ceiling on the
    fifth day after a pass and sat 20.1% over it when the node reddened, then came
    back inside the band when the pass ran. A cadence slower than
    `(ceiling - live) / rate` days cannot bound the corpus at any point in its
    cycle, which is why a size check alone leaves the failure invisible between two
    passes and why fixing it by moving the ceiling fixes nothing: no ceiling contains
    a sawtooth whose amplitude is set by the cadence.
    """
    return store_fullest_between_folds(live_bytes=live_bytes, cadence_days=cadence_days,
                                       rate_bytes_per_day=rate_bytes_per_day) > ceiling_bytes


def centre_holds_the_sawtooth(*, floor_bytes: int, added_bytes: float,
                              drift_fraction: float) -> bool:
    """Is there ANY band centre covering a fold cycle of that shape?

    A centre covers it iff it is high enough that the post-fold floor sits above the
    band's bottom AND low enough that the floor plus one cadence's growth stays under
    its top: `(floor + added) / (1 + drift) <= centre <= floor / (1 - drift)`. Those
    two ends meet only when `added <= 2 * drift * floor / (1 - drift)` — a condition on
    the cadence and the growth that does not contain the centre at all.

    So past that cadence no value of `CALIBRATED_LEDGER_BYTES` bounds the store, which
    is why #2071 could not be fixed by moving the calibration, and why
    `test_the_board_is_still_the_size_the_budget_was_calibrated_on` can tell a reader to
    RE-BASE when the board moves while this node cannot: board growth is monotone so a
    centre can chase it, whereas a fold's amplitude is set by its own cadence.
    """
    return added_bytes <= 2 * drift_fraction * floor_bytes / (1 - drift_fraction)


def _sweep_module():
    """`scripts/groundskeeper/retention-sweep.py` loaded as a module.

    The file name has hyphens, so `import` cannot reach it; this is the same loader
    `tests/test_retention_sweep.py:74` uses, restated here rather than imported
    because this suite must not inherit that file's fixtures. Read-only — nothing
    here calls `sweep_promotions_ledger`.
    """
    script = (Path(__file__).resolve().parent.parent
              / "scripts" / "groundskeeper" / "retention-sweep.py")
    spec = importlib.util.spec_from_file_location("retention_sweep_for_cold_render",
                                                 script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _measured_growth_bytes_per_day(ledger: Path, now: float) -> float:
    """Mean bytes/day the store grew over its last 7 days, read on the fold's clock.

    `_ledger_row_seconds` is the sweep's own age rule, so a row this counts as 3 days
    old is 3 days old to the rung that would archive it — one clock, not two. A store
    younger than the window divides by the span it actually covers, so the box's first
    week yields a rate instead of a division by nothing.
    """
    mod = _sweep_module()
    floor = now - 7 * 86400
    oldest: float | None = None
    bytes_in_window = 0
    with ledger.open("rb") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            stamp = mod._ledger_row_seconds(row)
            if stamp is None:
                continue
            oldest = stamp if oldest is None else min(oldest, stamp)
            if stamp > floor:
                bytes_in_window += len(line)
    span_days = max(0.0, now - max(floor, oldest or now)) / 86400
    if span_days <= 0 or bytes_in_window == 0:
        raise AssertionError(
            f"{ledger}: no dated promotion row in the last 7 days, so the drift has no "
            f"measurable rate. Red rather than skipped — a store whose growth cannot be "
            f"read is exactly the case a byte-count check is blind to")
    return bytes_in_window / span_days


def _fold_cadence_days(front: dict) -> float | None:
    """The cadence one task's front matter schedules the fold at, in days.

    Resolved through `app.autonomy._frequency_interval_seconds` — the ONE predicate the
    dispatch loop and the stall alert already share (`next_run_gap`'s own words: two
    surfaces had to agree, so they were given one arithmetic) — rather than against
    `FREQUENCY_INTERVALS` in here. That table is what the WORD resolves to, and the
    scheduler consults `runs_per_day:` FIRST (`_frequency_interval_seconds` itself; and
    `scripts/autonomy/validate_tasks.py` states the same rule while it lints the pair for
    #2445: "#30 declared `frequency: daily` beside `runs_per_day: 3` and the scheduler
    obeys the number"). The word-only read this file shipped with was wrong in both
    directions: a fold scheduled twice a day was charged one day (a false red, since the
    sawtooth halves), and a schedule written the sub-daily way the linter itself names — a
    word outside the four-word map plus a matching `runs_per_day:`, which its own message
    calls "#24's `6x-daily` + `runs_per_day: 6`" (`scripts/autonomy/validate_tasks.py:374-383`)
    — resolved to NO interval at all, so the same read turned the remedy this file recommends
    into "no fold whatsoever, never due, ever".

    `None` means the scheduler resolves no interval at all, which is never due, ever: the
    caller asserts rather than assumes, because that failure is a ledger with no fold.
    """
    from app.autonomy import _frequency_interval_seconds

    seconds = _frequency_interval_seconds({"frequency": front.get("frequency", ""),
                                          "runs_per_day": front.get("runs_per_day")})
    return None if seconds is None else seconds / 86400.0


def _declared_fold_cadence_days() -> float:
    """The interval the retention rung is actually scheduled at, in days."""
    from app.autonomy import AUTONOMY_DIR

    task = AUTONOMY_DIR / "79-retention-sweep.md"
    assert task.is_file(), (
        f"{task} is the schedule the promotions fold runs on; it is not readable, so "
        f"the cadence this node is about cannot be checked")
    import yaml
    front = yaml.safe_load(task.read_text(encoding="utf-8").split("---\n", 2)[1])
    cadence = _fold_cadence_days(front)
    assert cadence is not None, (
        f"{task}: `frequency: {front.get('frequency')!r}` with "
        f"`runs_per_day: {front.get('runs_per_day')!r}` resolves to no interval through "
        f"`app.autonomy._frequency_interval_seconds`, which is never due, ever — the "
        f"scheduler would dispatch this task no times, leaving the ledger with no fold "
        f"whatsoever and no alarm about it")
    return cadence


def test_a_fold_cadence_too_slow_for_the_growth_rate_is_not_bounded():
    """The arithmetic that made #2071 red, pinned where the gate can see it.

    `test_the_ledger_is_still_the_size_the_budget_was_calibrated_on` reddened at
    34,779,858 bytes against a 34,752,792-byte ceiling — 27,066 bytes over, which
    reads like a rounding accident and is not one. The store had grown 2,208,597
    bytes/day while `autonomy/79-retention-sweep.md` declared `frequency: weekly`, so
    15.5 MB of rows arrived between two passes and the band — whose entire width is
    40% of whatever `CALIBRATED_LEDGER_BYTES` says on the day you read this — was
    crossed on the way up rather than by any code change. The two figures in this
    paragraph are that day's; the `ceiling` the node computes is derived from the
    calibration, so it moves whenever `CALIBRATED_LEDGER_BYTES` moves and the assert
    below is what says which way it went. The 2026-10-05 cold-cycle re-base did NOT
    move it: that re-base re-measured the board count and the cycle p90 and left the
    ledger centre at `CALIBRATED_LEDGER_BYTES`, so `ceiling` is still 34,752,792 and
    this assert is the witness that it is, not evidence of a move.

    The two figures it computes with are the ones measured on this box on 2026-10-02
    and pinned here rather than re-read, so the node is decidable on any box and in
    both directions: the weekly cadence that reddened the item is refused, the daily
    one this round schedules is accepted, the boundary sits where the arithmetic puts
    it, and a cadence faster than one that passes is never refused — a check that
    reddens at every cadence points at a lever that cannot fix it. Both this node and
    the live one call `cadence_outruns_band`, so the model cannot drift from its own
    witness.
    """
    floor = 27_265_006          # bytes a pass left behind, 2026-10-02 10:35
    rate = 2_208_597.0          # B/day, 7-day mean of row-dated bytes an hour later
    ceiling = int(CALIBRATED_LEDGER_BYTES * (1.0 + BOARD_DRIFT_FRACTION))
    assert ceiling == 34_752_792, f"ceiling moved to {ceiling:,}: recalibrate here too"

    assert cadence_outruns_band(live_bytes=floor, cadence_days=7.0,
                                rate_bytes_per_day=rate, ceiling_bytes=ceiling), (
        "a weekly fold over a store growing 2.2 MB/day was accepted: that is the "
        "cadence #2071 was filed for, and accepting it re-opens the item")
    assert not cadence_outruns_band(live_bytes=floor, cadence_days=1.0,
                                    rate_bytes_per_day=rate, ceiling_bytes=ceiling), (
        "the daily cadence this round schedules was refused, so the fix does not fix "
        "the arithmetic it names")

    # The boundary to two decimals: (ceiling - floor) / rate = 3.39 days. At or under
    # it the store is inside the band at the top of its cycle; over it, it is not.
    # That is what makes the red deterministic instead of a matter of timing.
    assert (ceiling - floor) / rate == pytest.approx(3.39, abs=0.005), (
        f"boundary moved to {(ceiling - floor) / rate:.2f} d: the pinned figures and "
        "the live measurement have diverged")
    assert not cadence_outruns_band(live_bytes=floor, cadence_days=3.39,
                                    rate_bytes_per_day=rate, ceiling_bytes=ceiling)
    assert cadence_outruns_band(live_bytes=floor, cadence_days=3.40,
                                rate_bytes_per_day=rate, ceiling_bytes=ceiling)

    # A fold that ran with no gap at all must never be refused: if it were, this would
    # be a red no schedule can cure, which is worse than no check.
    assert not cadence_outruns_band(live_bytes=floor, cadence_days=0.0,
                                    rate_bytes_per_day=rate, ceiling_bytes=ceiling), (
        "a fold that ran with no gap at all was refused — the node would then be "
        "unfixable by the only lever it points at")

    # And why this item could not be fixed by re-basing the centre. `floor` is inside
    # the band's bottom at the shipped centre, which is why the drift node was green at
    # 10:36 and red by 10:31; a weekly cycle from that floor tops 42.7 MB. For any
    # centre to cover it the centre would have to be at least 35.6 MB, whose own bottom
    # (28.5 MB) is above the floor — so the admissible interval is empty and re-basing
    # would have bought one green census and lost the check. The board's sibling node
    # tells a reader to RE-BASE when the board grows; a fold's sawtooth is a different
    # shape and the cadence is the only lever.
    assert not centre_holds_the_sawtooth(floor_bytes=floor, added_bytes=7 * rate,
                                         drift_fraction=BOARD_DRIFT_FRACTION), (
        "some centre is claimed to bound a weekly cycle at the pinned growth rate — if "
        "the band's +/-20% or these figures moved, re-derive this before repeating the "
        "claim that re-basing could not have fixed #2071")
    assert centre_holds_the_sawtooth(floor_bytes=floor, added_bytes=1 * rate,
                                     drift_fraction=BOARD_DRIFT_FRACTION), (
        "no centre bounds even a DAILY cycle at the pinned floor: the floor and the "
        "band have come apart, and a re-base will be needed as well as a cadence")
    admits = ((floor + rate) / (1 + BOARD_DRIFT_FRACTION),
              floor / (1 - BOARD_DRIFT_FRACTION))
    assert admits[0] <= CALIBRATED_LEDGER_BYTES <= admits[1], (
        f"a daily cycle at this rate admits a centre in [{admits[0]:,.0f}, "
        f"{admits[1]:,.0f}] and {CALIBRATED_LEDGER_BYTES:,} is outside it, so the "
        "constant #2071 left alone now needs its own ruling")
def _bytes_a_fold_leaves(ledger: Path, now: float, mod) -> int:
    """The size `sweep_promotions_ledger` would leave this store at, run right now.

    Computed by calling the fold's own `_archive_plan` and subtracting the bytes it
    decides to archive — not by re-deriving "older than the window" here. The age is only
    the first of that predicate's terms: an unparseable or unstamped line is kept
    (`_archive_plan:1782-1788`, and a boolean `ts` reads as no age because
    `_ledger_row_seconds` rejects `bool`), and every round's NEWEST row is held back however
    old it is (`:1767-1776` builds the newest map, `:1792-1796` keeps on it) so the board can
    still answer "is this closed?" while that round's record sits in the archive. On the
    live store that protection is not marginal — a dry run over a copy reported 1,376
    candidates, of which 817 survived as newest-of-round and only 559 were actually
    archived (830,001 bytes). A date filter that dropped all 1,376 would understate the
    floor by 1.1 MB and make the bound easier to satisfy than the fold that sets it, the
    exact failure the two-sides-one-predicate rule exists to prevent.

    Compaction (`_compact_oversized_rows`, the other thing the fold does on its apply
    path) shrinks surviving rows and is not modelled, so what this returns is an upper
    bound on the floor: the bound can only be too tight, never too loose.

    Bytes, not characters, and the `(line, row)` pair `_archive_plan` is called with is
    built the way `sweep_promotions_ledger:2019-2027` builds it — unparseable lines arrive
    as `None` rather than being skipped — because the indices it returns are into that list.
    """
    rows = []
    for line in ledger.read_bytes().splitlines(keepends=True):
        body = line.strip()
        try:
            row = json.loads(body.decode("utf-8", "replace")) if body else None
        except ValueError:
            row = None
        rows.append((line, row if isinstance(row, dict) else None))
    archive_idx, _kept = mod._archive_plan(rows, now)
    dropped = set(archive_idx)
    return sum(len(line) for i, (line, _r) in enumerate(rows) if i not in dropped)


def test_the_declared_fold_cadence_keeps_the_store_inside_the_band():
    """The cadence that schedules the fold is part of the bound, and is checked.

    #2071's red was a store 20.1% over its ceiling with nothing wrong in the code: the
    fold rung existed, `LEDGER_ARCHIVE_AGE_DAYS` had not moved, and the sweep still
    trimmed the store back inside the band the moment it ran. What was wrong was the
    schedule — `autonomy/79-retention-sweep.md` declared `frequency: weekly` — and a
    size check alone cannot see that, because between two passes the store is
    legitimately and predictably over the line while the file on disk looks fine.

    Both inputs are read rather than copied so the node goes red when either moves:
    the cadence from the task file that schedules the fold, the growth from the store's
    own row timestamps. The cadence is resolved by `_fold_cadence_days` — the
    scheduler's own predicate, `runs_per_day:` before the word — and the store entering
    the cycle is `_bytes_a_fold_leaves`, the fold's own keep/drop partition, not the
    size on disk: the sawtooth this models starts at the post-fold floor and ends one
    cadence later, and a live size read between two folds is the peak of one cycle
    charged with another's growth, which grows with the gap between fold runs.

    Deliberately NOT marked `live_vault` even though it reads the live store and
    `~/obsidian/autonomy/`, both of which no round controls: that marker is how a node
    opts out of the gate's run, and this check's whole value is that the gate sees it.
    The file's sibling drift nodes are unmarked for the same reason, and
    `test_no_node_of_this_file_is_marked_or_deleted_to_get_it_green` holds the file at
    zero markers so the exemption cannot be added later from inside the file.
    """
    led = board_presence.live_ledger()
    if not led.is_file():
        raise AssertionError(
            f"no promotion ledger at {led}: this node measures the store's growth "
            "rate, and with no store there is no cadence to judge — red, not skipped")
    now = time.time()
    rate = _measured_growth_bytes_per_day(led, now)
    assert rate > 0, (
        f"{led}: no row timestamps landed in the 14-day window, so the growth rate is "
        "0 B/day and every cadence would look safe. A denominator of zero is not a "
        "clean result")
    cadence_days = _declared_fold_cadence_days()

    live_bytes = _bytes_a_fold_leaves(led, now, _sweep_module())
    ceiling = int(CALIBRATED_LEDGER_BYTES * (1.0 + BOARD_DRIFT_FRACTION))
    peak = store_fullest_between_folds(live_bytes=live_bytes,
                                       cadence_days=cadence_days,
                                       rate_bytes_per_day=rate)
    print(f"post-fold floor {live_bytes:,} B (on disk now {led.stat().st_size:,} B); "
          f"growth {rate:,.0f} B/day; fold cadence {cadence_days:g} d; ceiling "
          f"{ceiling:,} B; peak {peak:,.0f} B")
    assert not cadence_outruns_band(live_bytes=live_bytes, cadence_days=cadence_days,
                                    rate_bytes_per_day=rate, ceiling_bytes=ceiling), (
        f"a fold every {cadence_days:g} d leaves the store at {peak:,.0f} bytes at its "
        f"highest against a {ceiling:,}-byte ceiling, so the size band is crossed by "
        f"arithmetic about {cadence_days * rate - (ceiling - live_bytes):,.0f} bytes "
        "before it is crossed by anything the code does. At this growth rate the "
        f"cadence fits in {(ceiling - live_bytes) / rate:.2f} d — schedule the fold "
        "more often, or make a ruling on what the band is worth if it cannot.")

def test_the_cadence_and_the_post_fold_floor_are_read_the_way_their_owners_read_them():
    """Both inputs the cadence bound is built from, pinned against the code that owns them.

    Each is a reader this file wrote for itself, which makes them exactly where a number
    drifts out of agreement with the thing it measures — #1121's two-surfaces failure, and
    the one that made this item red twice from a single cause.

    The `None` and sub-daily cases are the point, not decoration. A sub-daily cadence is
    writable: `scripts/autonomy/validate_tasks.py:374-383` accepts a word outside the
    four-word map so long as `runs_per_day:` carries it, in the reader's own words "the
    `Nx-daily` + `runs_per_day: N` idiom … not a contradiction but a sub-`hourly` cadence
    the word alone cannot express" (#24's `6x-daily` + 6). Verified against the linter for
    this node's two shapes: `2x-daily` + 2 and `every-4h` + 6 pass it, while a word-only
    `2x-daily` is an error — "the scheduler resolves no interval and will never dispatch it"
    — which is exactly the `None` case below. A `runs_per_day:` beside an IN-map word that
    disagrees is also an error (`:387-392`, 5% tolerance at `:124`/`:390`, #30 declaring
    `daily` while running 3×/day), and the scheduler still obeys the number; that shape is
    pinned here too, so what the bound charges never differs from what runs.

    The reader this replaces consulted the four words alone, so it charged a twice-daily
    fold as one day, and resolved both accepted sub-daily shapes to no interval at all —
    reporting "no fold whatsoever" about the very remedy this file's failure text recommends
    ("schedule the fold more often"). Advice and reader disagreed on whether it was
    followable.
    """
    import tempfile

    from app.autonomy import _frequency_interval_seconds

    # ── cadence: the number the scheduler waits, on both spellings ──────────────────
    cases = [
        ({"frequency": "daily"}, 1.0),                          # the word alone
        ({"frequency": "WEEKLY"}, 7.0),                         # the reader lowercases
        ({"frequency": "every-15min"}, 900.0 / 86400.0),
        ({"frequency": "2x-daily", "runs_per_day": 2}, 0.5),   # validate_tasks.py:374-383
        ({"frequency": "every-4h", "runs_per_day": 6}, 1.0 / 6),
        ({"frequency": "daily", "runs_per_day": 2}, 0.5),       # number wins; linter errors
        ({"frequency": "daily", "runs_per_day": 0}, 1.0),       # 0 is absent, not instant
        ({"frequency": "every-third-day"}, None),               # no interval at all
        ({"frequency": ""}, None),
    ]
    for front, expected in cases:
        assert _fold_cadence_days(front) == expected, front
        seconds = _frequency_interval_seconds({"frequency": front.get("frequency", ""),
                                               "runs_per_day": front.get("runs_per_day")})
        charged = None if seconds is None else seconds / 86400.0
        assert charged == (None if expected is None
                           else pytest.approx(expected, abs=1e-9)), (
            f"{front}: the cadence the bound charges is not the interval the scheduler "
            f"waits ({charged} against {expected}) — two surfaces, one arithmetic, #1121")

    assert _fold_cadence_days({"frequency": "daily"}) == 1.0, (
        "a 1-day cadence is the cycle the cold render was timed against (#2071 measured a "
        "20 s cold cycle while the fold ran daily), so the model below stops meaning that "
        "measurement if this stops answering 1.0")

    # ── floor: the fold's own keep/drop partition, on a ledger this node writes ──────
    mod = _sweep_module()
    now = 1_800_000_000.0
    day = 86400.0
    # (row, does the fold keep it). The shapes are the three terms of `_archive_plan`'s
    # predicate plus the protection that makes it not merely a date filter.
    cases = [
        ({"ts": now, "item_id": 7, "filler": "x" * 40}, True),                    # fresh
        ({"ts": now - (mod.LEDGER_ARCHIVE_AGE_DAYS - 0.5) * day, "item_id": 7}, True),
        ({"ts": now - 34 * day, "item_id": 7}, False),                             # expired
        ({"created_at": "2020-01-01T00:00:00+00:00", "item_id": 8}, False),        # ISO age
        ({"ts": True, "item_id": 9}, True),                                       # bool ts
        ({"item_id": 10}, True),                                                  # undated
        # Round 11's newest row survives even though it is 30 days old ("is this closed?"),
        # and its older sibling does not: the pair is what proves the rule bites both ways.
        ({"ts": now - 30 * day, "round_id": "SM_X", "landed_sha": "a" * 40,
          "item_id": 11}, True),
        ({"ts": now - 31 * day, "round_id": "SM_X", "landed_sha": "b" * 40,
          "item_id": 11}, False),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        led = Path(tmp) / "promotions.jsonl"
        kept_bytes = 0
        with led.open("wb") as handle:      # bytes, so `len` is the on-disk size
            for row, keep in cases:
                line = json.dumps(row).encode("utf-8") + b"\n"
                handle.write(line)
                if keep:
                    kept_bytes += len(line)
        modelled = _bytes_a_fold_leaves(led, now, mod)
        assert modelled == kept_bytes, (
            f"the model reports a post-fold floor of {modelled:,} B where the fold's own "
            f"keep/drop partition over the same rows keeps {kept_bytes:,} B")
        assert kept_bytes < led.stat().st_size, (
            "a synthetic ledger in which nothing is archived cannot tell the two readings "
            "of `live_bytes` apart, so the assertion above would prove nothing")
        # Second opinion from the rung itself: `sweep_promotions_ledger` in dry-run over
        # the same copy, whose report says how many bytes it WOULD drop and how many rows
        # survived as newest-of-round. A test calling the sweep must never point it at the
        # live ledger, so this runs only on the file written above.
        report = mod.sweep_promotions_ledger(False, now, ledger=led,
                                             backlog_dir=Path(tmp))
        assert report["refused"] is None, report["refused"]
        assert modelled == report["before"] - report["bytes"], (
            f"the model says {modelled:,} B survives, the fold's own report says "
            f"{report['before']:,} - {report['bytes']:,} B is dropped")
        assert report["kept_newest"] == 1, (
            f"{report['kept_newest']} rows survived as newest-of-round; the synthetic "
            "ledger above is built so exactly one does, and 0 means the protection that "
            "makes the fold more than a date filter is not exercised here")

    live = board_presence.live_ledger()
    if live.is_file():
        floor = _bytes_a_fold_leaves(live, time.time(), mod)
        assert 0 < floor <= live.stat().st_size, (
            f"post-fold floor {floor:,} B against {live.stat().st_size:,} B on disk — the "
            "floor is a partition of the store, so it cannot exceed it")


def test_no_node_of_this_file_is_marked_or_deleted_to_get_it_green():
    """#2071 clause 2: the green run is earned by the named node, not by hiding it.

    A fix that makes the corpus small and a change that removes the only reader of
    the number produce the same green run, so the difference is counted here rather
    than read off a diff. Denominators first, because a check over zero things is not
    a check — the rule this repo's own doc-claim file applies to its extract: `git
    show aaa2a5d0:tests/test_dashboard_cold_render.py | grep -cE '^(async )?def
    test_'` is 20 at #2071's base, so the floor here is 23 and a removal reddens this
    node instead of looking like tidying.

    What is counted is the spellings that retire a node from a green run: `skip`,
    `xfail` and `importorskip` anywhere in the file, and any `live_vault` mark, which
    the gate's `-m "not live_vault"` deselects. The file carried none of the first
    group at base and carries none now, and the file holds no `live_vault` node at all
    (#2071's round added one for a growth measurement and it was since dropped), so
    nothing here is deselected by the gate's marker. The assertions below are what keep
    that from becoming an unverified claim rather than a counted fact.
    """
    source = Path(__file__).read_text(encoding="utf-8")
    nodes, away, marked, parametrized = _audit_nodes(ast.parse(source))

    assert not away, (
        f"{sorted(away)} retire a node from the gate's own run: clause 2 forbids "
        f"reaching green by skipping, xfailing or deselecting one")

    assert "test_the_ledger_is_still_the_size_the_budget_was_calibrated_on" not in marked, (
        "the node #2071 was filed for is marked `live_vault`, which the gate's "
        '`-m "not live_vault"` deselects — the run would be green because the '
        "assertion never ran")
    assert "test_the_ledger_is_still_the_size_the_budget_was_calibrated_on" in nodes, (
        "the node #2071 was filed for is no longer in this file")

    # Counted, not remembered: 20 at #2071's base (the `git show aaa2a5d0 | grep -cE`
    # above), 23 at #2575's base, 24 with the node that round adds. The floor stays at 23
    # rather than rising to the current count, because this rail catches a node VANISHING,
    # and a floor a round raises to its own number satisfies that round and nothing after
    # it. (`pytest --collect-only` gives different numbers — 25 and 26 — because it counts
    # the parametrized cases; what is floored here is node definitions.)
    assert len(nodes) >= 23, (
        f"{len(nodes)} test nodes against a floor of 23: a node was removed rather than "
        f"made to pass")
    assert set(parametrized) == {
        "test_a_ledger_far_smaller_than_the_calibration_reddens_the_drift_check",
        "test_a_board_far_smaller_than_the_calibration_reddens_the_drift_check",
    }, (f"{sorted(parametrized)}: the two parametrized nodes are this file's "
        f"falsification witnesses — they are what prove the drift check can redden — "
        f"so neither may be emptied out or dropped while the file is being tidied")
    assert all(cases == 2 for cases in parametrized.values()), (
        f"{parametrized}: each of those nodes runs two cases (nothing to decode, and "
        f"a corpus truncated to noise); one case is a node that can no longer fail")


def empty_all_caches() -> None:
    """Forget every store a cold cycle is supposed to miss. All three of them.

    The response cache in `app.routers.dashboard`, the decoded-ledger cache in
    `scripts.automod.state`, and the front-matter parse store in
    `app.frontmatter` (`dash._FM_MEMO` is that same dict, re-exported). A cycle that
    hits any one of them costs milliseconds, so "cold" is a property of three stores
    and clearing two of them is how a warm cycle gets timed while reading as a cold
    one — which is what this function did until #3860.

    The third layer is worth 3.4 s of a ~11 s cycle on this board, measured in one
    process with the caches cleared between cycles (10.29 s with the parse store empty
    against 6.86 s with it warm at 3,847 entries), which is four times the 0.80 s a
    cycle used to have above its bound. So the name stayed `empty_both_caches` while
    the body grew a third clear: `enforce_cold_cycle_budget`'s docstring promised "Both
    caches are emptied before the second attempt, so the confirming cycle is as cold as
    the first", and on a tree with the parse store that promise was false — a first
    breach got a second sample that was 3.4 s cheaper for free. The node that fails the
    clause is `test_emptying_the_caches_forgets_the_front_matter_store_not_just_two`;
    this docstring is not the evidence.
    """
    dash._cache.clear()
    B._ledger_cache_clear()
    fm.memo_clear()


# The name the rest of this file and its callers use. It is kept because four nodes and
# the autouse fixture call it, and a rename would read as the fix being about the name.
empty_both_caches = empty_all_caches



def test_emptying_the_caches_forgets_the_front_matter_store_not_just_two():
    """Clause 3: all three cold-path stores are emptied, and this proves the third one is.

    #3860's re-base is only honest if a confirming cycle costs what a first cycle costs.
    `enforce_cold_cycle_budget` re-times a breaching cycle after clearing "both" caches,
    and until this round the front-matter parse store survived that clear: a first-cycle
    breach was corroborated by a sample 3.4 s cheaper for free, on a file whose margin
    over the old bound was 0.80 s.

    The entry count is asserted, not the function's name or its line count. A clear that
    called something unrelated, or cleared a dict that is not the one the loader reads,
    would leave a warm memo in place while looking like a fix — so the cycle here puts
    REAL entries in through the loader the dashboard uses, checks they are there, clears,
    and requires the count to have gone to zero on the very object the loader writes.
    """
    files = board_files_or_stop(what="the memo clear", numeric_names=True)
    assert files, "the board has no item files to parse"

    sample = files[0]
    parsed = dash._frontmatter(sample)
    assert isinstance(parsed, dict) and dash._FM_MEMO, (
        f"the loader did not populate the store it is supposed to populate: "
        f"{len(dash._FM_MEMO)} entries after parsing {sample.name}")
    warmed = len(dash._FM_MEMO)
    assert warmed > 0, "a parse must leave at least one entry to forget"
    assert dash._FM_MEMO is fm.FM_MEMO, (
        "the dashboard's store and the loader's store are different objects, so clearing "
        "one cannot forget the other's entries")

    empty_all_caches()
    assert fm.memo_size() == 0, (
        f"{warmed} parsed board files survived the cold-cache clear, so the confirming "
        f"cycle of enforce_cold_cycle_budget is being timed with the board's front matter "
        f"already parsed: {fm.memo_size()} entries left")
    assert dash._cache == {}, "the response cache survived the same clear"

@pytest.fixture(autouse=True)
def _cold():
    """Every timing test starts from an empty cache, in both layers."""
    empty_both_caches()
    yield
    empty_both_caches()


async def _cold_cycle() -> dict:
    """One cold call through the real route handler, decoded."""
    response = await dash.get_dashboard()
    return json.loads(response.body.decode("utf-8"))


async def enforce_cold_cycle_budget(*, board_files: int, run_cycle, grade,
                                    budget: float | None = None) -> float:
    """Time cold cycles until one is inside the budget — at most two.

    `run_cycle()` performs one timed cold cycle and returns
    `(seconds, payload)`; `grade(payload)` returns the reason that cycle measured
    nothing, or `None` for a real one. Both caches are emptied before the second
    attempt, so the confirming cycle is as cold as the first.

    One breach is not a verdict. Under `xdist -n 8` on a loaded box a single
    sample carries the scheduler's variance, which is how this node became the
    gate's commonest parallel-only flake: a cycle just under the budget at rest
    went over it under eight workers, with no code change behind the red. So the
    first cycle that breaches is followed by exactly one more, cold, and the node
    reddens only when both breach. Two is also the ceiling — a third cycle would
    be a way of grinding to a green, so `run_cycle` is called at most twice and
    `test_a_breaching_cycle_is_confirmed_by_exactly_one_more_cold_cycle` counts
    the calls to prove it.

    A cycle that `grade` refuses is not a breach and gets no retry: a fast error
    is not a slow dashboard, and re-measuring it would let a broken reader pass
    on the luck of its second attempt.
    """
    owed = cold_budget_for_board(board_files) if budget is None else budget
    first_seconds: float | None = None
    for attempt in (1, 2):
        if attempt == 2:
            empty_both_caches()
        seconds, payload = await run_cycle()
        complaint = grade(payload)
        if complaint:
            raise AssertionError(
                f"attempt {attempt} finished in {seconds:.2f}s and so is inside "
                f"the {owed:.2f}s budget, but it measured nothing: {complaint}. A "
                f"cycle that did not walk the board cannot retire a breach or "
                f"prove a speed-up, so this is a failure rather than a retry."
            )
        print(f"cold cycle{'' if attempt == 1 else ' (confirming)'}: "
              f"{seconds:.2f}s over {board_files} files; budget {owed:.2f}s")
        if seconds < owed:
            return seconds
        if attempt == 1:
            first_seconds = seconds
    raise AssertionError(
        f"two consecutive cold /api/dashboard cycles over {board_files} board "
        f"files both breached the {owed:.2f}s budget: {first_seconds:.2f}s then "
        f"{seconds:.2f}s. The second cycle ran with both caches emptied, so this "
        f"is the cold path and not a load spike. The calibration is "
        f"{COLD_BUDGET_S:.2f}s over {CALIBRATED_BOARD_FILES} item files and "
        f"{CALIBRATED_LEDGER_BYTES:,} ledger bytes; the triage baseline was "
        f"15.22 s at 1,142 files. The remaining cost is named on #1204: "
        f"re-walking the board per section (recommendation B) and re-decoding the "
        f"ledger (tests/test_backlog_ledger_cache.py)."
    )


def _grade_a_cold_cycle(payload: dict) -> str | None:
    """Why this payload is not a measurement, or None if it is one.

    The positive control from #1204, kept exactly where it was: the two sections
    that cost the time must have run. A `_gather` that swallows an exception
    returns `{"error": ...}` in milliseconds and reads as a speed-up, and a board
    scan that parses nothing returns `total: 0` after the full walk. Either one
    is a fast *nothing*, and a fast nothing must never retire a budget.
    """
    backlog = payload.get("backlog") or {}
    automod = payload.get("automod") or {}
    if not isinstance(backlog, dict) or "error" in backlog:
        return (f"the backlog section errored out ({backlog}), so the timed cycle "
                f"never walked the board — a fast error is not a fast dashboard")
    if not isinstance(automod, dict) or "error" in automod:
        return (f"the automod section errored out ({automod}), which is the "
                f"section that cost 13.07 s cold at triage; without it the "
                f"measurement is of a different request")
    if not backlog.get("total", 0) > 0:
        return (f"backlog.total reads {backlog.get('total')} — the scan parsed "
                f"nothing, so the budget would be met by a broken reader")
    return None


async def test_one_cold_dashboard_cycle_beats_the_budget(monkeypatch):
    # No conditional-skip marker on the board directory, and none anywhere on
    # this path: with one, a vault root that exists and a board that has been
    # emptied or moved reads as not-run. `board_files_or_stop` fails on every
    # state that leaves it nothing to walk — moved board, emptied board, no
    # vault. See tests/board_presence.py.
    files = board_files_or_stop(what="cold-cycle budget", numeric_names=True)
    ledger = timed_ledger_or_stop(monkeypatch, what="cold-cycle budget")
    ledger_bytes = ledger.path.stat().st_size
    print(f"board: {len(files)} item files; ledger {ledger.path}: "
          f"{ledger_bytes:,} bytes | {ledger.why}")
    assert ledger_bytes > 0, (
        f"{ledger.path} is empty, so this cycle decoded no ledger at all and the "
        f"budget does not constrain the ledger re-decode path"
    )
    budget = cold_budget_for_board(len(files))
    # What the machine was doing while this was timed. The table beside
    # `COLD_BUDGET_S` cannot carry it, and a red that prints only an elapsed against
    # a budget gets read as a regression by a reader with no way to tell a slow
    # dashboard from a busy box. The load average and the xdist worker id together
    # say which one it was. The example breach below is interpolated from `budget`
    # rather than written out: this file re-based `COLD_BUDGET_S` 7.64 -> 7.79, which
    # moved the budget at calibrated board size from 9.55s to 9.74s, and a hard-coded
    # illustration would have kept quoting the figure the same diff retired.
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    print(f"budget for this cycle: {budget:.2f}s = the calibrated "
          f"{COLD_BUDGET_S:.2f}s spread over {CALIBRATED_BOARD_FILES} files and "
          f"re-charged on {len(files)}")
    print(f"machine at measurement: xdist worker {worker}, "
          f"load 1/5/15 = {os.getloadavg()} ")

    async def one_cold_cycle():
        started = time.perf_counter()
        payload = await _cold_cycle()
        return time.perf_counter() - started, payload

    elapsed = await enforce_cold_cycle_budget(
        board_files=len(files),
        budget=budget,
        run_cycle=one_cold_cycle,
        grade=_grade_a_cold_cycle,
    )
    assert elapsed < budget, (
        f"the helper returned {elapsed:.2f}s, outside the {budget:.2f}s it was "
        f"given — it retired a breach it did not measure away"
    )


def test_the_board_is_still_the_size_the_budget_was_calibrated_on():
    """Redden when the corpus the budget measured has drifted out of its band.

    This is the node that turns the old flake into a maintenance signal. The
    budget was 8.0 s across two calibrations while the board grew past it, and
    the only thing that noticed was a parallel-only red on whatever round happened
    to be gated at the time. Now the growth itself reddens, once, with an
    instruction to re-measure.
    """
    files = board_files_or_stop(what="budget calibration drift", numeric_names=True)
    live = len(files)
    assert_board_within_calibration_drift(live)
    print(f"board drift: {live} item files live vs {CALIBRATED_BOARD_FILES} "
          f"calibrated — inside the +/-{BOARD_DRIFT_FRACTION:.0%} band")


def test_the_ledger_is_still_the_size_the_budget_was_calibrated_on():
    """Redden when the ledger this cycle decodes has drifted out of its band.

    Two ways to be green, and the line this prints says which one it used. Inside
    the +/-20% band is the old one. Below the floor the store is accepted only on the
    fold witness the check reads and this node repeats verbatim — the rotations it
    found, the in-window row count, and the fold-protected rows of rounds the archive
    already holds — because as of #4140 the floor itself is unreachable by any fold
    run this box resolves (21,349,019 B post-fold, 22,207,977 B at the 1-day cadence,
    both under the 23,168,528 B the calibration yields). A green that printed no
    witness is a store inside the band; there is no third path.

    The board's twin, and the reason it exists is the sentence in the table beside
    `COLD_P90_S`: a cycle decodes two things, the board and the ledger, and until
    #1975 only the first had a bound and only the first was checked. Ledger growth
    was therefore the silent way to break this budget — no code change, no test
    red, just a slower cycle until the timing node flaked and the flake got blamed
    on the machine.
    """
    size, why = live_ledger_bytes()
    low, high = ledger_drift_band()
    fold = ledger_fold_witness(board_presence.live_ledger())
    assert_ledger_within_calibration_drift(size, fold)
    where = (f"inside the +/-{BOARD_DRIFT_FRACTION:.0%} band"
             if size >= low else
             f"below the {low:,} floor and ACCEPTED ON ITS FOLD WITNESS: "
             f"{fold.describe()}")
    print(f"ledger drift: {size:,} bytes live vs {CALIBRATED_LEDGER_BYTES:,} "
          f"calibrated — {where}; {why}")


@pytest.mark.parametrize("live_ledger_bytes", [
    pytest.param(0, id="a-ledger-with-nothing-to-decode"),
    pytest.param(1024, id="a-ledger-truncated-to-noise"),
])
def test_a_ledger_far_smaller_than_the_calibration_reddens_the_drift_check(
        live_ledger_bytes):
    """A ledger much smaller than the calibration is as uncalibrated as a grown one.

    Two-sided for the board's reason, and one more reason that is this store's
    own: a truncate is exactly what a badly-written sixth rung would do to this
    file, and a budget that reads a shrunken decode as a win would call that an
    improvement. It is data loss; the node should say so.
    """
    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(live_ledger_bytes)
    message = str(caught.value)
    assert f"{CALIBRATED_LEDGER_BYTES:,}" in message, message
    assert f"{live_ledger_bytes:,}" in message, message
    assert "FOLD THE STORE" in message and "do not raise the budget" in message, message


def _fold_clock(mod, rows: list[tuple[bytes, dict | None]]) -> float:
    """The clock at which the fold over `rows` has a real job on BOTH sides of its boundary.

    The fixture used to ask its question at `time.time()`, and what a store answers there is
    a fact about the hour, not about the store. A fold that has just run leaves the live file
    holding exactly two kinds of row — the `young` ones inside the window, and one
    `newest-of-round` row for every round it rotated — and the next pass keeps BOTH kinds
    back, so its drop side is empty BY CONSTRUCTION until the boundary advances past a row
    that is nobody's newest row. Measured on the live store at 2026-11-27T06:30Z, inside one
    fold-cycle of the sweep that wrote `promotions-archive-202611.jsonl.gz`: `_archive_plan`
    returned an empty drop side with 15,081 rows kept `young` and all 2,676 rows older than
    the boundary kept as `newest-of-round`, and the three nodes that build their fixture here
    reddened together (backlog #4620, filed off round `SM_20261127_054731`'s `tests` rung;
    `test_the_fold_fixture_clock_armed_a_store_a_real_fold_had_just_emptied` is the node that
    reproduces that state on a clock of its own).

    So the clock is derived from the corpus rather than waited for, which is what this file
    already does for the two other hour-dependent facts it holds — #4153's "built here so it
    exists at every hour", and `tests/test_retention_sweep.py:6803`, whose witness nodes pass
    `as_of = max(row seconds)` to the same `_archive_plan` instead of the wall clock. Three
    steps, each of which buys one thing the nodes then assert:

    * the archivable population is read from `_archive_plan` ITSELF, over a clock past every
      row's age, where no row is `young` — so every index it returns is archivable and every
      index it keeps back is protected for good by one of its own rules (a round's newest
      row, an undated row, a malformed line). Restating that keep rule here would be the
      second spelling #4153 names as where a helper and the fold drift apart.
    * the boundary is the byte-median of those rows' dates, which puts at least half their
      bytes — and so at least one row — on the drop side.
    * the boundary is then clamped to one second below the newest dated row, so the newest
      row is always inside the window. Without the clamp a store whose median date IS its
      newest date (one enormous row) would leave `in_window_rows == 0`, and the accept-side
      node needs that number above 0.

    Returns the clock to ask at; the boundary itself is
    `now - LEDGER_ARCHIVE_AGE_DAYS * 86400`, which is where it lands by construction. The
    residual case the clamp cannot buy — a store in which the cut would leave nothing at all
    to move — is asserted at the one call site, with the clock in the message.
    """
    horizon = mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    stamps = [mod._ledger_row_seconds(row) for _line, row in rows if row]
    dated = [s for s in stamps if s is not None]
    assert dated, (
        "no dated row in this store, so no clock can arm the fold: every row is `no-age`, "
        "which `_archive_plan` keeps back at any clock whatever")
    newest = max(dated)
    archivable = mod._archive_plan(rows, newest + horizon + 1.0)[0]
    assert archivable, (
        f"the fold could move no row at ANY clock: every one of these {len(rows):,} rows is "
        f"either some round's newest row, undated or malformed, so no clock yields a "
        f"live/rotation pair — `young` and `newest-of-round` are the only keep reasons left")
    movable = sorted((mod._ledger_row_seconds(rows[i][1]), len(rows[i][0]))
                     for i in archivable)
    half = sum(n for _stamp, n in movable) / 2
    running = 0
    boundary = movable[-1][0]
    for stamp, size in movable:
        running += size
        if running >= half:
            boundary = stamp
            break
    return min(boundary, newest - 1.0) + horizon


def _folded_store_pair(tmp_path: Path, *,
                       omit_rounds_a_truncate_would_lose: bool = False,
                       store: Path | None = None) -> tuple[Path, Path, float]:
    """A live store and the rotation the fold made from it, both in `tmp_path`, plus the clock.

    Built by running the sweep's own `_archive_plan` over the real live store and
    writing both halves out — the keep side as `promotions.jsonl`, the drop side as
    `promotions-archive-202610.jsonl.gz` in the same directory, which is the layout
    `scripts/automod/state.py`'s `ledger_archives()` globs. Building the fixture with
    the code under test rather than hand-assembling rows is the whole point: the
    accepted-on case is only worth something if it is what the fold actually leaves,
    and then the arrival rate, the protected-row count and the round population are
    the live store's, not invented. The live store is read, never written.

    Returns the clock the fold was run at, and the caller has to read the pair back at
    that same clock: it is `_fold_clock`'s, not `time.time()`, because a store a fold has
    just passed over has nothing for the NEXT fold to move and the wall clock would then
    ask the question at an hour that has no answer (#4620). A pair is only a pair if the
    boundary that made it is the boundary the witness is read against, so the clock leaves
    the helper with the pair rather than being recomputed by each caller.

    `store` is the source, defaulting to the live store behind `board_presence.live_ledger()`
    — the seam that module exists for. A caller may point it at a store of its own, which is
    how the just-folded state that #4620 turned up gets built at all: the live store is only
    in that state for a few hours after a fold, and a node cannot wait for one.

    `omit_rounds_a_truncate_would_lose` drops whole rounds from the source read before
    the fold runs over it — the rounds `_rounds_a_truncate_loses` says a truncate that
    drops the window's rows would lose entirely, whose rows straddle the boundary and
    which the fold therefore keeps back only as `young` rows (#4153). Which rounds those
    are moves with the hour, so a node that wants the truncate to cost it ONE deficit has
    to say so here rather than assume the set is empty; the drop takes whole rounds out
    of BOTH halves, so what is left is exactly the store and rotation a box with no
    straddling round leaves, and every other round's classification is untouched because
    `_archive_plan` decides per `round_id`. Computed and applied over ONE read of the
    store: the live file is being appended to under this test, and a second read would
    let a row land between the prediction and the fold. One clock for the prediction and
    the plan, from the pre-drop read both of them see: two clocks here, or a clock taken
    after the drop, is where the prediction and the fold would disagree and the truncate
    node would report a round loss it did not cause.
    """
    mod = _sweep_module()
    source = board_presence.live_ledger() if store is None else store
    rows = _ledger_lines(source)
    assert len(rows) > 1000, f"{source} is not a store"
    now = _fold_clock(mod, rows)
    if omit_rounds_a_truncate_would_lose:
        doomed = _rounds_a_truncate_loses(mod, rows, now)
        rows = [pair for pair in rows
                if not (pair[1] and str(pair[1].get("round_id") or "") in doomed)]
    archive_idx, kept_idx = mod._archive_plan(rows, now)
    assert archive_idx, (
        f"the fold moved no row from {source} at the clock `_fold_clock` derived "
        f"({time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))}, boundary "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - mod.LEDGER_ARCHIVE_AGE_DAYS * 86400))})"
        f"{' after dropping the rounds a truncate would lose' if omit_rounds_a_truncate_would_lose else ''}"
        f", so there is no pair to write and no node below can fail")
    live = tmp_path / "promotions.jsonl"
    live.write_bytes(b"".join(rows[i][0] for i in sorted(kept_idx)))
    archive = tmp_path / "promotions-archive-202610.jsonl.gz"
    with gzip.open(archive, "wb") as handle:
        handle.write(b"".join(rows[i][0] for i in sorted(archive_idx)))
    return live, archive, now


def _a_just_folded_store(path: Path, now: float, *, rounds: int = 67,
                         rows_per_round: int = 15, span_days: float = 3.0) -> Path:
    """A store in the state a fold leaves behind, written to `path`: every row young.

    `rounds x rows_per_round` rows laid out in `round_id` order over the last `span_days`,
    every one of them inside the `LEDGER_ARCHIVE_AGE_DAYS` window at `now` — which is what a
    fold's own keep side looks like immediately after it runs, and the state that reddened
    #4620. Written at 1,005 rows rather than a handful because `_folded_store_pair` refuses
    anything smaller: below 1,000 rows the source is a stub and not a store, and a fixture
    that dodged that guard would certify a fold over a file the real check declines to read.
    Rows carry `ts` and `round_id`, the two fields `_archive_plan` reads, the same shape
    `test_a_truncate_that_drops_a_straddling_rounds_only_young_rows_names_that_round` writes;
    rounds are chronological so that the ones the cut falls below are SETTLED rounds, whose
    newest row is what keeps them out of the rotation.
    """
    total = rounds * rows_per_round
    step = span_days * 86400 / (total - 1)
    with path.open("wb") as handle:
        for index in range(total):
            row = {"ts": now - span_days * 86400 + index * step,
                   "round_id": f"SM_JUST_FOLDED_{index // rows_per_round:03d}"}
            handle.write(json.dumps(row).encode("utf-8") + b"\n")
    return path


def test_the_fold_fixture_clock_armed_a_store_a_real_fold_had_just_emptied(tmp_path, capsys):
    """A store with nothing left for the fold to move at the real clock still yields a pair.

    The regression this pins is #4620: three nodes in this file went red together because the
    fixture that builds their store asserted the fold had something to move, and at that hour
    it had nothing to move — the sweep had run within the hour and every row older than its
    boundary was somebody's newest row, which the next pass keeps back too. `_fold_clock`
    exists so the fixture stops depending on the hour, and this is the node that would fail
    if it were removed: on a store built to be exactly that post-fold state, the wall clock
    gets an empty drop side and the derived clock gets a pair the low-side check accepts.

    The rows here are hand-written on the live store's shape rather than the live store's own,
    for the reason #4153 already states: the state lasts a few hours after a fold and a node
    cannot wait for one. The live population stays certified by the three nodes below, which
    read the real store and lose nothing by the change — only the hour at which they ask
    became the fixture's rather than the machine's.
    """
    mod = _sweep_module()
    horizon = mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    store = _a_just_folded_store(tmp_path / "just-folded.jsonl", time.time())
    rows = _ledger_lines(store)

    # The premise first, as an assertion and not a comment: at the clock these nodes used to
    # ask at, this store has NO drop side. If that ever stops holding, the rest of this node
    # is measuring an ordinary store and #4620's shape is unpinned.
    assert mod._archive_plan(rows, time.time())[0] == [], (
        "the fixture store is no longer one a fold has just emptied — at the real clock some "
        "row sits past the window, so the clock derived below is not being asked to do the "
        "job #4620 needs done and this node proves nothing about it")

    live, archive, now = _folded_store_pair(tmp_path, store=store)
    stamps = sorted(s for s in (mod._ledger_row_seconds(r) for _line, r in rows if r)
                    if s is not None)
    boundary = now - horizon
    assert stamps[0] <= boundary < stamps[-1], (
        f"the derived clock put the fold's boundary at "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(boundary))}, outside the store's "
        f"own dated span {_stamp(stamps[0])}..{_stamp(stamps[-1])} — inside it is what makes "
        f"both halves non-empty, and the clamp against the newest row is the second half of "
        f"that guarantee")
    assert _ledger_lines(archive), "the rotation the fold wrote holds no rows"
    assert _ledger_lines(live), "the keep side the fold wrote holds no rows"

    fold = ledger_fold_witness(live, now)
    assert archive in fold.archives, fold.describe()
    assert fold.in_window_rows > 0, fold.describe()
    assert fold.protected_rows > 0, fold.describe()
    assert fold.missing_rounds == (), fold.describe()
    assert fold.deficit_problems() == [], fold.deficit_problems()
    assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    printed = capsys.readouterr().out
    assert "accepted on its fold witness" in printed, printed


def test_a_folding_store_below_the_byte_floor_is_accepted_on_its_fold_witness(
        tmp_path, capsys):
    """The store the fold leaves behind is green, and the check says what it read.

    #4140's accept side, over the live store's own rows: the keep half of a real
    `_archive_plan` pass sits under the +/-20% floor the calibration yields
    (23,168,528 bytes), so under the old byte magnitude this fixture was the exact
    failure the node reported — while the sweep had done nothing wrong. It is
    accepted because the fold is required to leave two things and both are there:
    rows dated inside the `LEDGER_ARCHIVE_AGE_DAYS` window, which the fold never
    archives, and one row of every round the rotation already holds
    (`_archive_plan` keeps each round's newest however old).

    And the accept is stated, not silently taken. A check that stops comparing on the
    low side and prints nothing is the false green #2127 was filed against, so the
    witness line — which rotations, how many rows of each kind — has to be in the
    output for this to count.

    Read back at the clock the helper derived, the one boundary that produced both halves:
    the rows, the rounds and the arrival rate are the live store's, and only the hour is the
    fixture's, because an hour chosen by the wall clock is an hour at which the fold may
    legitimately have nothing left to move (#4620).
    """
    live, archive, now = _folded_store_pair(tmp_path)
    fold = ledger_fold_witness(live, now)
    low, high = ledger_drift_band()

    assert fold.live_bytes < low, (
        f"the fixture is {fold.live_bytes:,} B, not below the {low:,} floor, so it "
        f"is not testing the low side at all")
    assert fold.in_window_rows > 0 and fold.protected_rows > 0, fold.describe()
    assert fold.archive_holds_window_rows == 0, fold.describe()
    assert fold.missing_rounds == (), fold.describe()
    assert fold.deficit_problems() == [], fold.deficit_problems()
    assert archive in fold.archives, fold.describe()

    assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    printed = capsys.readouterr().out
    assert "accepted on its fold witness" in printed, printed
    assert archive.name in printed, printed
    assert f"{fold.protected_rows:,}" in printed, printed


def test_a_truncated_store_with_every_rotation_present_reddens_and_names_the_rows(
        tmp_path):
    """Append-only truncation loses the in-window rows, and the witness sees it.

    #4140's red side, and the reason a rotation's BYTE total cannot be the witness:
    the three rotations beside the live store are 88,766,723 raw bytes, so "a
    rotation covers the deficit" would accept a 1,024-byte file — the exact case
    `test_a_ledger_far_smaller_than_the_calibration_reddens_the_drift_check` keeps
    red. Here every rotation is present and whole, and the store is still red.

    The truncation shape is the one this file makes possible: the ledger is
    append-only, so a truncate keeps the OLDEST rows — the ones a rotation already
    holds — and loses precisely the rows below. The fixture therefore keeps only the
    fold-protected rows and drops every row inside the window, and the message has to
    name what was lost instead of telling the reader to run the fold, which is the
    operation that made the file smaller in the first place.

    What the truncation must NOT do here is lose a round, and holding THAT fixed is
    what makes this node's green mean one thing (#4153). A round whose own rows straddle
    the window boundary is held back by `_archive_plan`'s `young` rule rather than its
    `newest-of-round` rule, so the rotation carries all of that round's old rows, the
    live half carries only in-window rows, and this truncate loses the round entirely —
    which is what happened on 2026-11-15, when the boundary crossed `SM_20261101_132930`
    (48 rows, 0.0606 d wide, first at 13:29:31 and last at 14:56:46 UTC) and this node
    went red on a SECOND leg. #4152 had read the store one morning, found no straddler,
    and written `missing_rounds == ()` as though it were an invariant; the boundary moves
    a day a day and crosses every round's span in turn, so that set is a fact about the
    hour. This node now holds the population fixed — the fixture omits the rounds a
    truncate would lose, computed from the fold's own plan over the same read and clock —
    so the red reported here is the in-window leg alone at every hour. The loss itself is
    pinned where it can be constructed, in
    `test_a_truncate_that_drops_a_straddling_rounds_only_young_rows_names_that_round`.
    """
    live, archive, now = _folded_store_pair(
        tmp_path, omit_rounds_a_truncate_would_lose=True)
    mod = _sweep_module()
    rows = _ledger_lines(live)
    window_start = now - mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    kept = [line for line, row in rows
            if _survives_a_truncate(mod, row, window_start)]
    assert kept, "the fixture store has no fold-protected rows to keep"
    truncated = tmp_path / "promotions.jsonl"
    truncated.write_bytes(b"".join(kept))
    fold = ledger_fold_witness(truncated, now, archives=[archive])

    assert fold.in_window_rows == 0, fold.describe()
    assert fold.missing_rounds == (), (
        f"{fold.describe()} — the fixture was built with "
        f"`omit_rounds_a_truncate_would_lose=True`, so no round this truncate reaches "
        f"may be missing; a name here means the helper and the fold disagree")
    assert fold.deficit_problems(), fold.describe()

    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    message = str(caught.value)
    assert "no row dated inside" in message, message
    assert "have no row left in the live file" not in message, message
    assert archive.name in message, message
    assert "THIS IS NOT THE FOLD" in message, message
    assert "FOLD THE STORE" not in message, message


def test_a_truncate_that_drops_a_straddling_rounds_only_young_rows_names_that_round(
        tmp_path):
    """A truncate CAN lose a round, and the witness names it (#4153).

    The shape the live store produced on 2026-11-15 at `SM_20261101_132930`, built here
    so it exists at every hour: `SM_STRADDLES` has rows on both sides of the boundary, so
    `_archive_plan` archives each of its OLD rows (none is that round's newest) and keeps
    only its in-window rows back as `young`. `SM_SETTLED` ran out entirely before the
    boundary, so its newest row is held back however old and the cut spares it. Built from
    hand-written rows on a fixed clock because the real store offers a straddler only
    while the sliding boundary happens to sit inside one round's span — which is the very
    hour-dependence that took #4152's assertion down, and the reason the mechanism needs
    a fixture that constructs it rather than one that waits for it.

    The round is asserted present BEFORE the cut and missing after it, so the node proves
    the truncate is what lost it and not the fold.
    """
    mod = _sweep_module()
    now = 1_800_000_000.0
    horizon = mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    day = 86400.0
    rows = [
        {"ts": now - (horizon + 3 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 2 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 1 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 2 * day), "round_id": "SM_STRADDLES"},
        {"ts": now - (horizon + 1 * day), "round_id": "SM_STRADDLES"},
        {"ts": now - (horizon - 1 * day), "round_id": "SM_STRADDLES"},
        {"ts": now - (horizon - 2 * day), "round_id": "SM_STRADDLES"},
    ]
    pairs = [(json.dumps(row).encode("utf-8") + b"\n", row) for row in rows]
    archive_idx, kept_idx = mod._archive_plan(pairs, now)
    assert _rounds_a_truncate_loses(mod, pairs, now) == {"SM_STRADDLES"}, (
        "the synthetic store holds no round a truncate would lose, so nothing below can "
        "fail: `_archive_plan` decided nothing here turns on the straddle")

    whole = tmp_path / "promotions.jsonl"
    whole.write_bytes(b"".join(pairs[i][0] for i in sorted(kept_idx)))
    archive = tmp_path / "promotions-archive-202610.jsonl.gz"
    with gzip.open(archive, "wb") as handle:
        handle.write(b"".join(pairs[i][0] for i in sorted(archive_idx)))

    before = ledger_fold_witness(whole, now, archives=[archive])
    assert before.missing_rounds == (), before.describe()
    assert before.in_window_rows == 2, before.describe()

    window_start = now - horizon
    truncated = tmp_path / "truncated.jsonl"
    truncated.write_bytes(b"".join(
        line for line, row in _ledger_lines(whole)
        if _survives_a_truncate(mod, row, window_start)))
    fold = ledger_fold_witness(truncated, now, archives=[archive])

    assert fold.in_window_rows == 0, fold.describe()
    assert fold.missing_rounds == ("SM_STRADDLES",), fold.describe()
    problems = fold.deficit_problems()
    assert len(problems) == 2, problems
    assert any("no row dated inside" in p for p in problems), problems
    assert any("SM_STRADDLES" in p and "have no row left in the live file" in p
               for p in problems), problems

    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    message = str(caught.value)
    assert "SM_STRADDLES" in message, message
    assert "no row dated inside" in message, message
    assert "have no row left in the live file" in message, message
    assert "THIS IS NOT THE FOLD" in message, message
    assert "FOLD THE STORE" not in message, message


def test_losing_one_settled_rounds_last_live_row_is_named_as_a_loss(tmp_path):
    """One round's last live row gone: the witness names it, and blames no fold.

    This is the loss `missing_rounds` exists to catch, pinned by deletion:
    `_archive_plan` keeps one OLD row per round whose newest row sits outside the window,
    so the rotation holds a round only while the live file holds that row, and the row is
    the sole thing `_settle_times` answers "when did this round last matter" with. Drop it
    and `sweep_automod_branches` counts the round `untracked` for ever — the failure
    the keep rule at `retention-sweep.py:_archive_plan` is load-bearing for (#2043). A
    truncate takes a round the same way once that round's rows straddle the boundary
    (#4153,
    `test_a_truncate_that_drops_a_straddling_rounds_only_young_rows_names_that_round`);
    the truncation node above is built so it cannot.

    Built from hand-written rows on a fixed clock, through the fold's own
    `_archive_plan`, for the reason #4153 states and this node used to be the
    counter-example to. It took its victim out of the LIVE store's fold pair, on the
    theory that a settled round keeps exactly 1 live row there and so is deletable
    without touching anything else. Both halves of that theory are facts about the hour.
    The sweep folds daily, so re-folding the live file only ever finds the rows that
    aged past the boundary since the last run: measured on 2026-11-25 that was ONE
    round, `SM_20261111_063848`, whose newest row sat INSIDE the window, which left it
    27 live rows and the singleton set empty — the red this node is now built not to
    have. A settled round is a singleton only between the hour its newest row passes the
    boundary and the next fold that moves its old rows out, so waiting for the live
    store to offer the shape is what made the node red at an arbitrary hour. Constructing
    it is what makes the red here mean the witness or the keep rule broke.

    Three rounds, and the assertions BEFORE the deletion are what make the one after it
    say something. `SM_SETTLED` (3 rows, all pre-boundary) is the victim, and it is
    asserted to hold exactly 1 live row — that is #2043's keep rule pinned, so breaking
    `_archive_plan`'s newest-of-round rule reddens this node here rather than quietly
    removing its subject. `SM_OTHER_SETTLED` is the control: a second settled round that
    keeps its 1 row and is asserted NOT missing, so the single deficit below belongs to
    the deletion and not to the fold. `SM_ACTIVE` straddles the boundary and keeps the
    in-window leg alive (#4153), so the red can only ever come from the `missing_rounds`
    leg, and the node still asserts ONE problem from ONE leg naming ONE round.
    """
    mod = _sweep_module()
    now = 1_800_000_000.0
    horizon = mod.LEDGER_ARCHIVE_AGE_DAYS * 86400
    day = 86400.0
    rows = [
        {"ts": now - (horizon + 3 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 2 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 1 * day), "round_id": "SM_SETTLED"},
        {"ts": now - (horizon + 5 * day), "round_id": "SM_OTHER_SETTLED"},
        {"ts": now - (horizon + 4 * day), "round_id": "SM_OTHER_SETTLED"},
        {"ts": now - (horizon + 2 * day), "round_id": "SM_ACTIVE"},
        {"ts": now - (horizon - 1 * day), "round_id": "SM_ACTIVE"},
        {"ts": now - (horizon - 2 * day), "round_id": "SM_ACTIVE"},
    ]
    pairs = [(json.dumps(row).encode("utf-8") + b"\n", row) for row in rows]
    archive_idx, kept_idx = mod._archive_plan(pairs, now)
    live = tmp_path / "promotions.jsonl"
    live.write_bytes(b"".join(pairs[i][0] for i in sorted(kept_idx)))
    archive = tmp_path / "promotions-archive-202610.jsonl.gz"
    with gzip.open(archive, "wb") as handle:
        handle.write(b"".join(pairs[i][0] for i in sorted(archive_idx)))

    live_lines = _ledger_lines(live)
    live_rounds = {}
    for _line, row in live_lines:
        if row and (rid := row.get("round_id")):
            live_rounds[str(rid)] = live_rounds.get(str(rid), 0) + 1
    archived_rounds = {str(row["round_id"]) for _line, row in _ledger_lines(archive)
                       if row and row.get("round_id")}
    victim = "SM_SETTLED"
    assert live_rounds == {victim: 1, "SM_OTHER_SETTLED": 1, "SM_ACTIVE": 2}, (
        f"the fold's keep rule left this population, so the deletion below is not the "
        f"one-sided loss this node is about: {live_rounds}")
    assert archived_rounds == {victim, "SM_OTHER_SETTLED", "SM_ACTIVE"}, archived_rounds

    before = ledger_fold_witness(live, now, archives=[archive])
    assert before.missing_rounds == (), before.describe()
    assert before.protected_rows == 2, before.describe()
    assert before.in_window_rows == 2, before.describe()

    pruned = tmp_path / "pruned.jsonl"
    pruned.write_bytes(b"".join(line for line, row in live_lines
                                if not (row and row.get("round_id") == victim)))
    fold = ledger_fold_witness(pruned, now, archives=[archive])

    assert fold.missing_rounds == (victim,), fold.describe()
    assert fold.in_window_rows == 2, fold.describe()
    assert fold.protected_rows == 1, (
        f"{fold.describe()} — the deletion must take the victim's ONE keep-rule row and "
        f"no other round's, so `SM_OTHER_SETTLED`'s row is the only one left standing")
    low, _high = ledger_drift_band()
    assert fold.live_bytes < low, fold.describe()
    problems = fold.deficit_problems(of_bytes=fold.live_bytes)
    assert len(problems) == 1, problems
    assert "have no row left in the live file" in problems[0], problems
    assert victim in problems[0], problems

    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    message = str(caught.value)
    assert victim in message, message
    assert "have no row left in the live file" in message, message
    assert "no row dated inside" not in message, message
    assert archive.name in message, message
    assert "THIS IS NOT THE FOLD" in message, message
    assert "FOLD THE STORE" not in message, message


def test_a_witness_of_other_bytes_never_certifies_a_size_a_caller_reports():
    """A real store's witness cannot vouch for a number it did not read.

    The accept path takes an optional witness, which is what lets a fixture account a
    copy against rotations it did not write — and the same door lets a caller hand the
    live store's structurally perfect witness over a truncated byte count and be
    believed. That is a false green wearing a real measurement, and it is the exact
    shape of the 1,024-byte case this file already keeps red, so both are seeded here
    against the LIVE store's own witness: 13,000-plus in-window rows and 0 missing
    rounds, a store no structural check would ever fault.

    The third case is the other direction, and it has to stay green or the fix is a
    refusal to accept anything: the same witness over the bytes it actually read is the
    accept #4140 is for.
    """
    fold = ledger_fold_witness(board_presence.live_ledger())
    assert fold.deficit_problems() == [], fold.describe()

    for reported in (1024, 0):
        with pytest.raises(AssertionError) as caught:
            assert_ledger_within_calibration_drift(reported, fold)
        message = str(caught.value)
        assert "so nothing here vouches for that number" in message, message
        assert f"{reported:,}" in message, message
        assert "FOLD THE STORE" in message, message

    assert_ledger_within_calibration_drift(fold.live_bytes, fold)


def test_a_store_with_no_rotation_beside_it_is_never_accepted_below_the_floor(
        tmp_path):
    """A keep-side with no rotation is not a folding store, and the advice stays.

    `_archive_plan`'s output with the drop side discarded and never rotated is
    byte-for-byte a store the fold has NOT run over: below the floor, in-window rows
    intact, every round still present. Accepting it on the in-window fact alone would
    take the one message this file is supposed to keep for a fold that has not run —
    #1975's `FOLD THE STORE` — and hand it to a directory where running the sweep is
    precisely the remedy. So the witness reports the missing rotations as a deficit,
    and because no rotation proves the fold ran, the low-side branch keeps the original
    advice instead of claiming `THIS IS NOT THE FOLD`.
    """
    live, _archive, now = _folded_store_pair(tmp_path)
    fold = ledger_fold_witness(live, now, archives=[])
    low, _high = ledger_drift_band()
    assert fold.live_bytes < low, fold.describe()
    assert fold.in_window_rows > 0, fold.describe()
    assert fold.missing_rounds == (), fold.describe()

    problems = fold.deficit_problems(of_bytes=fold.live_bytes)
    assert any("no rotation of any kind" in q for q in problems), problems

    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(fold.live_bytes, fold)
    message = str(caught.value)
    assert "no rotation of any kind" in message, message
    assert "FOLD THE STORE" in message, message
    assert "THIS IS NOT THE FOLD" not in message, message


def test_the_low_side_still_derives_from_the_one_calibration_and_bites_above_it(
        monkeypatch):
    """The low side changed mechanism; the band it kept did not, and both edges bite.

    Clause 4's real teeth, since the low side is no longer a byte comparison: this
    pins that the surviving band is still DERIVED — re-based from `CALIBRATED_LEDGER_BYTES`
    and `BOARD_DRIFT_FRACTION` and from nowhere else, so re-basing the calibration moves
    both edges together and no second hard-coded figure can be slipped in — and that the
    UPPER edge still reddens, which the whole low-side change had no reason to preserve
    and could quietly have dropped. A ceiling that stopped biting would leave a store
    growing without bound inside a check that prints a fold witness, which is the exact
    failure #1858 was filed against.

    The derivation is checked by moving the constant: patch
    `CALIBRATED_LEDGER_BYTES` and the band moves with it. A literal floor would sit
    there and disagree, which is what makes this a pin and not a restatement.
    """
    low, high = ledger_drift_band()
    assert (low, high) == (
        int(CALIBRATED_LEDGER_BYTES * (1.0 - BOARD_DRIFT_FRACTION)),
        int(CALIBRATED_LEDGER_BYTES * (1.0 + BOARD_DRIFT_FRACTION))), (low, high)

    # Patched through THIS module's own name, not a spelled-out path: pytest imports
    # this file as `test_dashboard_cold_render`, and naming it `tests.…` resolves a
    # second copy of the module, leaving the functions under test reading an
    # unpatched constant and the check passing for the wrong reason.
    monkeypatch.setattr(f"{__name__}.CALIBRATED_LEDGER_BYTES", 10_000_000)
    moved_low, moved_high = ledger_drift_band()
    assert (moved_low, moved_high) == (8_000_000, 12_000_000), (
        f"the band did not follow the constant it is derived from: "
        f"{moved_low:,}..{moved_high:,}")

    # And the upper edge still reddens on the live store's own witness, which the low
    # side would otherwise have been free to swallow: a perfect fold witness over a size
    # above the ceiling is still an unbounded store.
    monkeypatch.undo()
    fold = ledger_fold_witness(board_presence.live_ledger())
    assert fold.deficit_problems() == [], fold.describe()
    over = ledger_drift_band()[1] + 1
    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(over, fold)
    message = str(caught.value)
    assert f"{over:,}" in message and f"{CALIBRATED_LEDGER_BYTES:,}" in message, message
    assert "retention-sweep.py" in message, message


def test_a_ledger_that_outgrew_the_calibration_reddens_with_the_rung_named():
    """Past the band upward, the message points at the store's owner before the knob.

    The 7-day mean growth at calibration was about 2 MB/day, so this store leaves
    its band in days, not quarters — a month of unminded growth is enough, which
    is exactly how #1858 found the live file 4.5x its own docstring baseline with
    nothing red anywhere. The message has to name the rung that bounds the file
    first: a reader who reaches for `COLD_BUDGET_MARGIN` here has accepted the
    slower cycle and left the store growing.
    """
    outside = int(CALIBRATED_LEDGER_BYTES * 1.5)
    with pytest.raises(AssertionError) as caught:
        assert_ledger_within_calibration_drift(outside)
    message = str(caught.value)
    assert "retention-sweep.py" in message, message
    assert "promotions ledger:" in message, message
    assert "LEDGER_ARCHIVE_AGE_DAYS" in message, message
    assert "COLD_BUDGET_MARGIN" in message, message
    assert message.index("retention-sweep.py") < message.index("COLD_BUDGET_MARGIN"), (
        "the instruction to bound the store must come before the warning about "
        "the knob that hides the drift")


@pytest.mark.parametrize("live_board_files", [
    pytest.param(0, id="an-empty-board"),
    pytest.param(1, id="a-one-file-board"),
])
def test_a_board_far_smaller_than_the_calibration_reddens_the_drift_check(
        live_board_files):
    """A shrunken board is as uncalibrated as a grown one.

    Drift is two-sided on purpose: a cycle over almost nothing also costs almost
    nothing, and a budget calibrated on the real board would be met by a corpus
    that no longer exists. `board_files_or_stop` stops on a genuinely missing
    board; this catches a board that is present and no longer the one measured.
    """
    with pytest.raises(AssertionError) as caught:
        assert_board_within_calibration_drift(live_board_files)
    message = str(caught.value)
    assert str(CALIBRATED_BOARD_FILES) in message, message
    assert str(live_board_files) in message, message
    assert "RE-BASE" in message and "do not raise the budget" in message, message


def test_a_board_that_outgrew_the_calibration_reddens_the_drift_check():
    """The failure this whole clause exists for, exercised without waiting for it.

    Driven one file past the band rather than at some dramatic multiple, because
    the band's edge is the behaviour under test: 20% of growth is absorbed by the
    per-file charge, and the file past it is a calibration event.
    """
    outside = int(CALIBRATED_BOARD_FILES * (1.0 + BOARD_DRIFT_FRACTION)) + 1
    inside = int(CALIBRATED_BOARD_FILES * (1.0 + BOARD_DRIFT_FRACTION))
    assert_board_within_calibration_drift(inside)   # the band itself still passes
    with pytest.raises(AssertionError) as caught:
        assert_board_within_calibration_drift(outside)
    message = str(caught.value)
    assert f"{CALIBRATED_BOARD_FILES} item files" in message, message
    assert f"{outside}" in message, (
        f"the message must print the count it is reddening on: {message}")
    assert "RE-BASE" in message and "do not raise the budget" in message, message
    assert "COLD_BUDGET_MARGIN" in message, (
        f"the message has to name the dial the reader must NOT turn: {message}")


def test_the_budget_is_the_measured_p90_times_the_stated_margin():
    """Clause 1's arithmetic, pinned: no hand-tuned number sits between them."""
    assert COLD_BUDGET_MARGIN > 1.0, COLD_BUDGET_MARGIN
    assert COLD_BUDGET_S == pytest.approx(COLD_P90_S * COLD_BUDGET_MARGIN), (
        f"{COLD_BUDGET_S} is not {COLD_P90_S} x {COLD_BUDGET_MARGIN}: the budget "
        f"is a typed number again, not a re-based one")
    assert COLD_BUDGET_S >= COLD_P90_S, (
        f"the budget {COLD_BUDGET_S} is below the p90 it was derived from "
        f"{COLD_P90_S}")


@pytest.mark.asyncio
async def test_the_memo_wraps_the_real_state_request_and_counts_it(monkeypatch):
    """The memo is tested across the process boundary it actually sits on.

    The saving this diff made lives on `_agent_state`, an httpx GET of the MCP
    aggregator's `/state` — the boundary the cold cycle crossed twice and the reason
    the dashboard sat on "Loading…" for a minute. Round `SM_20261106_233502` proved it
    in `test_a_warm_cycle_pays_the_aggregator_round_trip_once_per_ttl`, which replaces
    `_agent_state` with a counting stub and drives `get_dashboard()`. That is a real
    test of the memo, but with `_agent_state` itself stubbed it cannot tell you the
    memo wraps THIS call and not some other one: a memo pasted onto `_primary_state`,
    or a route that fetched the registry beside the memo, counts the same there. The
    review rung named that gap on the diff that introduced the memo, so the diff now
    crosses the boundary instead of describing it.

    This node runs the product's own coroutine over the product's own
    `httpx.AsyncClient`, with only the transport replaced — `httpx.MockTransport`, the
    idiom `tests/test_mcp_transport.py` already uses against this same URL. The
    response is parsed by the product's `resp.json()`, the URL and the timeout are the
    product's, and the count is taken on the request as it leaves. A memo pinned onto
    any other call site changes the count and this node says so. The credential leg is
    pinned in `tests/test_mcp_transport.py` against a live loopback server; this node
    makes no claim about it.
    """
    import httpx

    from app.routers import dashboard as D

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"subagents": {}, "tasks": {}})

    real_client = httpx.AsyncClient

    def client_with_test_transport(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_with_test_transport)
    monkeypatch.setattr(D, "_MCP_STATE_URL", "http://127.0.0.1:1/state")
    monkeypatch.setattr(D, "_cache", {})

    first = await D._agent_states_cached()
    second = await D._agent_states_cached()
    assert first == second == {"subagents": {}, "tasks": {}}, (
        "the memo must hand back what the request returned, parsed by the product")
    assert len(seen) == 1, (
        f"two calls inside the TTL must be one request; the cycle paid {len(seen)}. "
        f"This is the duplicate the cold cycle was, and the memo is only worth what "
        f"it saves if it lands on this call site")
    assert seen[0].url.path == "/state", (
        f"the memo must sit on the STATE endpoint, not some other call: {seen[0].url}")

    stamp, value = D._cache["agents"]
    D._cache["agents"] = (stamp - D._AGENT_STATE_TTL_S - 1, value)
    await D._agent_states_cached()
    assert len(seen) == 2, (
        "an entry older than _AGENT_STATE_TTL_S must go out again, or the memo is not "
        "a TTL and the dashboard stops showing agents that just appeared")


@pytest.mark.asyncio
async def test_a_warm_cycle_pays_the_aggregator_round_trip_once_per_ttl(monkeypatch):
    """The section the warm ratio measures is memoised, and the TTL still binds.

    `test_the_warm_cycle_is_an_order_of_magnitude_cheaper_than_cold` states a
    ratio and names the failure it exists to catch — "a section recomputing on
    every poll regardless of TTL". The section that now does that is `agents`:
    one HTTP GET of the aggregator's `/state` per cycle, measured here at
    0.59-1.39 s per call while every other uncached section sat at or under
    0.163 s, which is what took the ratio from 23x to 8.7x under `-n 8`. Its
    ratio node passes or fails on that one call, so the call itself is pinned
    here, counted rather than timed: two cycles with everything else already
    warm fetch it ONCE, and pushing the memo's stamp one TTL into the past makes
    the next cycle fetch again — the TTL is a bound on staleness, not a way to
    stop asking.

    The rest of the cycle is stubbed to `{}` for this node, the way
    `test_dashboard_engine_metrics._build_client` stubs it, so the count is
    about `agents` alone and the node costs milliseconds instead of the ~16 s a
    real cold cycle over the live board takes.
    """
    for name in ("_network", "_recent_sessions", "_services", "_workers",
                 "_autonomy", "_backlog", "_automod", "_usage"):
        monkeypatch.setattr(dash, name, lambda: {})
    monkeypatch.setattr(dash.host_metrics, "collect", _async_empty)
    monkeypatch.setattr(dash, "_vllm", _async_empty)
    monkeypatch.setattr(dash, "_primary_state", _async_empty)

    fetches = []

    async def _counted_state():
        fetches.append(1)
        return {"subagents": {}, "tasks": {}}

    monkeypatch.setattr(dash, "_agent_state", _counted_state)
    dash._cache.clear()
    try:
        await dash.get_dashboard()
        assert len(fetches) == 1, (
            "the first cycle must fetch the registry once; it fetched "
            f"{len(fetches)}")
        await dash.get_dashboard()
        assert len(fetches) == 1, (
            "a warm cycle re-fetched the aggregator registry — that round trip "
            "is 0.59-1.39 s PER CALL measured here against the 0.019 s a "
            "memo-hit cycle takes, and re-fetching it every poll is what "
            f"puts the ratio under 10x; calls now: {len(fetches)}")
        stamp, value = dash._cache["agents"]
        assert value == {"subagents": {}, "tasks": {}}
        assert 0.0 <= time.monotonic() - stamp < dash._AGENT_STATE_TTL_S, (
            f"the memo is stamped {time.monotonic() - stamp:.3f}s ago; the entry "
            "has to age from when the response arrived, the way `_cached` ages "
            "a value that spent its own fetch time being produced")
        dash._cache["agents"] = (stamp - dash._AGENT_STATE_TTL_S, value)
        await dash.get_dashboard()
        assert len(fetches) == 2, (
            f"a memo aged past `_AGENT_STATE_TTL_S` ({dash._AGENT_STATE_TTL_S} s) "
            f"was still served: fetches {len(fetches)}, so the panel would show "
            "a registry nothing refreshed")
    finally:
        dash._cache.pop("agents", None)


async def _async_empty():
    return {}


def test_the_calibration_table_and_the_cycles_it_records_agree():
    """The `COLD_P90_S` table and `_CALIBRATION_CYCLES_S` are one measurement.

    Three surfaces used to hold this calibration: the measured durations, the prose
    table quoting them, and the constant the budget is charged from — and the only
    rail on that constant read `COLD_BUDGET_S == COLD_P90_S * COLD_BUDGET_MARGIN`,
    which is the budget's own definition, so it could not fail and could not notice a
    p90 typed with the margin already folded into it. The cycles are in the file as
    data now: each table row is re-derived here from the set it names, and the
    constant has to equal the largest p90 this file's own table quotes. A re-baser who
    edits one of the three surfaces and not the others reddens this node instead of
    shipping a budget nothing measures.

    Figures are compared with a 0.011 s tolerance because the table quotes them to
    two decimals and an even-count median of two-decimal samples sits on a rounding
    boundary: the 6-cycle set's median is 6.665 s, which prints as 6.66 or 6.67
    depending on the float, and the row quotes 6.67.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    rows = re.findall(
        r"^#: {5}serial, (\d+) runs, load (\d+\.\d+-\d+\.\d+):"
        r" +min (\d+\.\d+) +median (\d+\.\d+) +p90 (\d+\.\d+) +max (\d+\.\d+)$",
        text, re.MULTILINE)
    # Row-for-set pairing is over the CURRENT re-base's rows only: the table now carries
    # retired sets too, and a retired row whose prose was never re-typed must not be held to
    # arithmetic the current budget does not use. Every row still has to exist and parse —
    # `len(rows) >= 2` — and the current rows are asserted to be the FIRST rows, which is
    # what makes the pairing order meaningful rather than assumed.
    current = _current_cycle_sets()
    assert len(rows) >= len(current), (
        f"the table quotes {len(rows)} serial rows for {len(current)} current sets: every "
        f"current set must have a row, or the constant is checked against nothing")
    assert len(current) == 2, (
        f"the current re-base holds {len(current)} sets; the ceiling and comparability "
        "checks below are a pair's arithmetic")
    rows = rows[:len(current)]
    assert [(r[0], r[1]) for r in
            re.findall(r"^#: {5}serial, (\d+) runs, load (\d+\.\d+-\d+\.\d+):",
                       text, re.MULTILINE)][:len(current)] == \
           [(str(len(c)), _load_of(nm)) for nm, c in current], (
        "the current re-base's rows are not the first rows of the table, so pairing them "
        "positionally would compare a current budget against a retired set's numbers")

    quoted_p90 = []
    for (n, load, q_min, q_med, q_p90, q_max), (note, cycles) in zip(rows, current):
        row_load = _load_of(note)
        where = f"the load {row_load} row"
        assert int(n) == len(cycles), (
            f"{where}: it says {n} runs and the recorded set is {len(cycles)} "
            f"durations long")
        assert load == row_load, (
            f"{where}: its load range is {load!r} and the recorded one is "
            f"{row_load!r}")
        for label, have, quoted in (
                ("min", min(cycles), float(q_min)),
                ("median", _median_s(cycles), float(q_med)),
                ("p90", _p90_nearest_rank(cycles), float(q_p90)),
                ("max", max(cycles), float(q_max))):
            assert abs(have - quoted) <= 0.011, (
                f"{where} ({len(cycles)} cycles): its {label} is {quoted} and those "
                f"cycles give {have:.3f}")
        quoted_p90.append(float(q_p90))

    assert COLD_P90_S == pytest.approx(max(quoted_p90), abs=0.011), (
        f"COLD_P90_S is {COLD_P90_S} and the largest p90 the current re-base's rows quote "
        f"is {max(quoted_p90)}: the constant is the larger of the two measured tails, so "
        f"one of the two was changed without the other")

    # Clause 2: the two sets of the CURRENT re-base must be measured at comparable machine
    # state, because #3860 was filed on two sets 17% apart on load alone and the calibration
    # would then have recorded the box. Retired rows are exempt: #3867's pair really was
    # 3.33-3.91 against 3.69-7.66, and that is history, not a fresh mistake. The assert
    # itself lives in `assert_sets_taken_at_comparable_load` so that
    # `test_an_over_ceiling_pair_reddens_naming_the_preflight_and_the_no_trim_rule` can drive
    # a seeded pair through it — this node pairs sets with table rows by position first, so a
    # pair that is not the shipped one never reaches an assert inlined here.
    assert_sets_taken_at_comparable_load(current)


def test_the_node_names_cited_in_the_load_ceiling_comment_resolve_to_definitions():
    """A comment that names a node is a pointer, and this is the arm that follows it.

    The block above the comparability assert explains why that assert was extracted: so
    that a node named in backticks can drive a seeded pair through it. Until #4927 the
    name written there had never existed in this file, while the sentence beside it was
    true of the node that does ship — which is why nothing noticed for as long as it
    took. A reader who followed the comment opened a node that is not there, and the
    mis-citation class (#4651, #4677, and #4648's own reviewer note) has been closed by
    a person each time rather than by a rail.

    The scope is that block's comment lines and nothing wider, deliberately. Four cites
    elsewhere in this file cannot resolve as written — two line-wrapped halves of one
    node id, two paths of other test files, and one node name the constant's block
    above splits in the same way — so a file-wide arm is red at HEAD on cites that are
    right in their own terms. A backtick-quoted `test_*` name inside THIS block makes a
    narrower promise: the function is in this module.

    It is a positive check for the same reason it cannot be an absence check. Any
    whole-file absence arm reads text that includes its own body, so it has to type the
    name it forbids and then reddens on itself — the trap round SM_20261127_200018's
    first draft fell into. Resolving a citation to a definition never needs the retired
    spelling at all.
    """
    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    defined = {n.name for n in tree.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    hosts = [n for n in tree.body
             if getattr(n, "name", "")
             == "test_the_calibration_table_and_the_cycles_it_records_agree"]
    assert len(hosts) == 1, (
        "the block this pin reads lives inside that one node, so the pin finds it by name: "
        "any edit above it moves every later line number in a file this long")
    comments = "\n".join(line for line in ast.get_source_segment(source, hosts[0])
                         .splitlines() if line.strip().startswith("#"))
    cited = re.findall(r"`(test_[A-Za-z0-9_]+)`", comments)
    assert cited, (
        "no backtick-quoted node name is left in that block, so this pin resolves nothing "
        "and passes by deletion — the citation is the promise, and it has to be there to "
        "be kept")
    broken = sorted({name for name in cited if name not in defined})
    assert not broken, (
        f"`{', '.join(broken)}` is quoted in that block as a node of this file and is not a "
        "module-level def of it: the sentence beside it reads as true while pointing at "
        "nothing, which is how the last one sat unnoticed")


def _comment_prose() -> str:
    """This file's comment prose as one searchable string, markers and wraps folded.

    Every figure the two nodes below pin lives in a `#:` block that the file's own
    line-wrapping breaks across three or four lines, so a sentence a human wrote as
    one thought is not one string on disk. Stripping the `#:` markers and collapsing
    whitespace first is what lets a regex ask about the sentence rather than about the
    editor's line length.

    The result covers docstrings and assert messages too, which is deliberate: a
    figure quoted in a docstring is a claim on the same surface as one in a comment,
    and the `== 1` arms below are loud about a second copy rather than silently
    matching whichever one they find first.
    """
    raw = Path(__file__).read_text(encoding="utf-8")
    return re.sub(r"\s+", " ", re.sub(r"^[ \t]*#:[ \t]?", " ", raw, flags=re.MULTILINE))


def test_the_enforced_bound_is_pinned_to_the_ceiling_it_outran():
    """The bound's relation to the triage cost is arithmetic here, not prose.

    The review rung on round `SM_20261106_233502` refused that diff for a sentence
    that had outlived its number: the re-base raised the enforced bound from 13.16 s
    to 20.86 s, and the file went on claiming the bound stayed short of the triage
    cost it exists to catch, quoting the retired figure. Nothing could notice, because
    no assertion named the ceiling at all. So the ceiling is a constant now
    (`TRIAGE_COLD_S`), and this node computes the relation and compares it with the
    one sentence that states it.

    Two directions make it fail, which is the whole point. Quote a number, a side, or
    a percentage the constants do not give and it reddens — that catches the stale
    sentence. And leave the sentence alone while a re-base moves the budget back under
    the ceiling, so the disclosed breach stops being true, and it reddens too: a
    disclosure is a claim with an expiry date, and this file's last four calibrations
    each rewrote the number without rewriting the sentence beside it.

    The second half is the part that still holds and had no rail either. Absolute
    seconds cannot survive a corpus that triples; milliseconds per item file can, so
    the surviving invariant — the enforced allowance must stay under the per-file rate
    triage recorded — is asserted, and it is the terminal stop on the re-base ladder:
    a re-baser cannot keep absorbing a dearer walk past it.
    """
    prose = _comment_prose()
    bound = cold_budget_for_board(CALIBRATED_BOARD_FILES)
    assert bound == pytest.approx(COLD_BUDGET_S), (
        "a cycle over the calibrated board is charged the calibrated budget; the "
        "ceiling comparison is meaningless if the two disagree")
    pct = (bound - TRIAGE_COLD_S) / TRIAGE_COLD_S * 100.0

    hits = re.findall(
        r"[Tt]he enforced bound is (\d+\.\d+) s, (\d+\.\d)% (ABOVE|SHORT OF) the "
        r"([\d.]+) s triage cost", prose)
    assert len(hits) == 1, (
        f"exactly one sentence states where the enforced bound stands against the "
        f"triage cost, and this file states it {len(hits)} times: the node cannot "
        f"arbitrate between two disclosures")
    q_bound, q_pct, q_side, q_ceiling = hits[0]
    assert float(q_ceiling) == TRIAGE_COLD_S, (
        f"the sentence names a triage cost of {q_ceiling} s and the constant is "
        f"{TRIAGE_COLD_S}: the ceiling was retyped rather than referenced")
    assert abs(float(q_bound) - bound) <= 0.011, (
        f"the sentence quotes a bound of {q_bound} s; the constants give "
        f"{bound:.4f} s ({COLD_P90_S} x {COLD_BUDGET_MARGIN}). This is the arm that "
        f"caught a retired 13.16 s left standing beside a 20.86 s budget")
    assert abs(float(q_pct) - abs(pct)) <= 0.05, (
        f"the sentence says {q_pct}% and the arithmetic gives {abs(pct):.2f}% of "
        f"{TRIAGE_COLD_S} s")
    assert (q_side == "SHORT OF") == (bound < TRIAGE_COLD_S), (
        f"the sentence reads {q_side} while the bound is {bound:.2f} s against a "
        f"ceiling of {TRIAGE_COLD_S} s: the disclosure outlived the fact, which is "
        f"the exact failure this node was written for")

    bound_ms = ms_per_item_file(bound, CALIBRATED_BOARD_FILES)
    triage_ms = ms_per_item_file(TRIAGE_COLD_S, TRIAGE_BOARD_FILES)
    assert bound_ms < triage_ms, (
        f"the enforced allowance is {bound_ms:.2f} ms per item file and the triage "
        f"run recorded {triage_ms:.2f}: the check can no longer catch a walk as dear "
        f"as the one it was written against, in ANY unit. Absolute seconds already "
        f"went past — this is the last comparison left, and reaching it means #1204's "
        f"cheaper walk (one shared board walk), not a wider band, a thinner margin or "
        f"a re-based p90.")
    rates = re.findall(
        r"per item file the bound is (\d+\.\d+) ms against the ([\d.]+) ms/file "
        r"that triage run recorded — ([\d.]+)x tighter", prose)
    assert len(rates) == 1, f"expected one per-file disclosure, found {len(rates)}"
    q_bound_ms, q_triage_ms, q_headroom = rates[0]
    assert abs(float(q_bound_ms) - bound_ms) <= 0.005, (
        f"the prose says {q_bound_ms} ms/file, the constants give {bound_ms:.4f}")
    assert abs(float(q_triage_ms) - triage_ms) <= 0.005, (
        f"the prose says {q_triage_ms} ms/file at triage, the constants give "
        f"{triage_ms:.4f} from {TRIAGE_COLD_S} s over {TRIAGE_BOARD_FILES} files")
    assert abs(float(q_headroom) - triage_ms / bound_ms) <= 0.05, (
        f"the prose claims {q_headroom}x of headroom; the two rates give "
        f"{triage_ms / bound_ms:.2f}x")

    restore_p90 = TRIAGE_COLD_S / COLD_BUDGET_MARGIN
    # The constant is always TRIAGE / MARGIN; what flips is which side of the measured tail
    # it sits on. While the bound was OVER the ceiling it was a cut to make (BELOW the tail);
    # once the bound is under, the same number is the crossing point the tail has room to
    # grow to (ABOVE the tail) — which is why #3860's record states 12.18 s as headroom
    # rather than as an owed cut. Either way the figure is recomputed, so a stale one or a
    # flipped word reddens this.
    # The constant is always TRIAGE / MARGIN; what flipped with #3860 is which SIDE of the
    # measured tail it sits on. While the bound was over the ceiling the number was a cut to
    # make (BELOW the tail); with the bound under it the same figure is the crossing point the
    # tail may still grow to (ABOVE the tail), which is what the margin's headroom IS. The
    # prose states it either way and this recomputes it, so a stale figure reddens.
    back = re.search(
        r"the p90 that would put the bound (?:under|back at|at) the triage cost at this "
        r"margin is (\d+\.\d+) s", prose)
    assert back, (
        "the file must state where the p90 that reaches the ceiling sits against the tail it "
        "was measured on, because 'lower the margin' is the wrong remedy and that number is "
        "what says so")
    assert abs(float(back.group(1)) - restore_p90) <= 0.005, (
        f"the p90 that reaches the ceiling at this margin is {back.group(1)} s; the arithmetic "
        f"is {TRIAGE_COLD_S} / {COLD_BUDGET_MARGIN} = {restore_p90:.4f}")
    room = (restore_p90 / COLD_P90_S - 1) * 100
    # Which side of the ceiling the measured tail sits on has to be SAID, with the figure.
    # Both ends below are digit-bearing patterns rather than a bare phrase test, and the
    # reason is #4665: `_comment_prose()` covers assert messages on purpose, so a bare
    # phrase here is permanently true of the file and the arm could only ever pass with the
    # tail UNDER the ceiling — 12.18 s, 2.64 ms per item file at this board, cheaper than
    # any calibration on the ladder. A re-base that honestly records a tail past the
    # ceiling (board growth makes that the standing case) had no prose that could satisfy
    # it. A figure in a pattern is not matched by the line that holds the pattern, so each
    # end now asks for the number and recomputes it.
    if room > 0:
        roomy = re.search(r"the table's is (\d+\.\d+) s", prose)
        assert roomy, (
            f"the ceiling p90 is {restore_p90:.2f} s and the measured tail is "
            f"{COLD_P90_S} s, {abs(room):.2f}% of room to grow before the bound crosses the "
            "cost this check exists to catch; the record has to say the tail's figure beside "
            "that room, or a later re-base silently drops the disclosure")
        assert abs(float(roomy.group(1)) - COLD_P90_S) <= 0.005, (
            f"the prose quotes the table's tail as {roomy.group(1)} s; the cycles give "
            f"{COLD_P90_S} s")
    else:
        over = re.search(
            r"the measured tail is (\d+\.\d+) s, (\d+\.\d+) s past it", prose)
        assert over, (
            f"the measured tail {COLD_P90_S} s is {COLD_P90_S - restore_p90:.2f} s PAST the "
            f"{restore_p90:.2f} s p90 that reaches the ceiling at this margin, and the record "
            "has to state both figures: this is the state where 'lower the margin' looks "
            "cheap and is wrong, and the distance is what says so")
        assert abs(float(over.group(1)) - COLD_P90_S) <= 0.005, (
            f"the prose quotes the measured tail as {over.group(1)} s; the cycles give "
            f"{COLD_P90_S} s")
        assert abs(float(over.group(2)) - (COLD_P90_S - restore_p90)) <= 0.005, (
            f"the prose says the tail is {over.group(2)} s past the ceiling p90; the "
            f"arithmetic is {COLD_P90_S} - {restore_p90:.4f} = "
            f"{COLD_P90_S - restore_p90:.4f} s")


    retired = re.search(
        r"the retired p90 put the bound at (\d+\.\d+) s, ([\d.]+)% "
        r"(ABOVE|SHORT OF|under) the triage cost", prose)
    assert retired, (
        "the history of the ceiling is stated once, in the budget comment, and it has to "
        "carry its DIRECTION: for four calibrations the retired bound sat under the triage "
        "cost and the sentence said 'under', and #3867's sat above it — a check that matched "
        "only 'under' would have to be edited at exactly the moment the disclosure matters")
    retired_bound = RETIRED_P90_S * COLD_BUDGET_MARGIN
    assert abs(float(retired.group(1)) - retired_bound) <= 0.011, (
        f"the retired bound is quoted as {retired.group(1)} s against "
        f"{RETIRED_P90_S} x {COLD_BUDGET_MARGIN} = {retired_bound:.4f} s")
    retired_pct = (retired_bound - TRIAGE_COLD_S) / TRIAGE_COLD_S * 100
    assert abs(float(retired.group(2)) - abs(retired_pct)) <= 0.05, (
        f"the retired bound's distance from the ceiling is quoted as {retired.group(2)}%; on "
        f"this file's convention (relative to the triage cost) it is {abs(retired_pct):.2f}%")
    assert (retired_pct > 0) == (retired.group(3) == "ABOVE"), (
        f"the record says the retired bound was {retired.group(3)} the ceiling; the arithmetic "
        f"says {retired_bound:.2f} s against {TRIAGE_COLD_S} s, i.e. "
        f"{'ABOVE' if retired_pct > 0 else 'SHORT OF'} it")


def test_the_headroom_disclosure_states_the_arm_the_arithmetic_is_on():
    """#4665 clause 4's teeth, checked from outside the node that grades it.

    `test_the_enforced_bound_is_pinned_to_the_ceiling_it_outran` recomputes the bound
    against `TRIAGE_COLD_S` either way round, but its side-of-ceiling arm used to ask for
    a bare phrase — and because `_comment_prose()` deliberately covers assert messages,
    the phrase it asked for was inside the file it was searching, permanently. That left
    one end live only: `room > 0`, i.e. a tail under
    `TRIAGE_COLD_S / COLD_BUDGET_MARGIN` = 12.18 s, which at the board this record prices
    is 2.64 ms per item file against 3.03 ms at the cheapest calibration the ladder has
    ever recorded. So no prose at all could satisfy the node once the board grew past that
    point, and the red looked like a bad calibration rather than like a probe that reads
    its own source.

    This node is the falsifier for that shape: exactly one of the two disclosure forms has
    to be in the prose, it has to be the one the sign of `room` selects, its figures have
    to recompute, and no arm of that check may be a bare phrase again.
    """
    prose = _comment_prose()
    ceiling_p90 = TRIAGE_COLD_S / COLD_BUDGET_MARGIN
    room = (ceiling_p90 / COLD_P90_S - 1) * 100
    roomy = re.findall(r"the table's is (\d+\.\d+) s", prose)
    over = re.findall(r"the measured tail is (\d+\.\d+) s, (\d+\.\d+) s past it",
                      prose)
    if room > 0:
        assert len(roomy) == 1 and not over, (
            f"the tail {COLD_P90_S} s sits {abs(room):.2f}% under the {ceiling_p90:.2f} s "
            f"ceiling p90, so exactly the room form belongs in the prose; found "
            f"{len(roomy)} room and {len(over)} past forms")
    else:
        assert len(over) == 1 and not roomy, (
            f"the tail {COLD_P90_S} s sits {abs(room):.2f}% PAST the {ceiling_p90:.2f} s "
            f"ceiling p90, so exactly the past form belongs in the prose and the room form "
            f"must not be claimed; found {len(over)} past and {len(roomy)} room forms")
        assert abs(float(over[0][0]) - COLD_P90_S) <= 0.005, over
        assert abs(float(over[0][1]) - (COLD_P90_S - ceiling_p90)) <= 0.005, over
    src = Path(__file__).read_text(encoding="utf-8")
    # Assembled with chr(39) so this line cannot contain the marker it hunts: a probe
    # whose needle sits in the probing line is the shape that broke #4665's re-base.
    marker = '"the table' + chr(39) + 's is" in prose'
    assert marker not in src, (
        "the side-of-ceiling arm must not be a bare-phrase test: a phrase that also sits in "
        "the probing line is permanently true of this file, which is how #4665's re-base "
        "went red on a prose arm no prose could reach")



def test_the_re_base_prose_recomputes_from_the_two_calibrations():
    """Every movement the re-base record quotes is re-derived from both calibrations.

    `test_the_calibration_table_and_the_cycles_it_records_agree` re-derives the
    min/median/p90/max of each row, and the review rung pointed out that it stops
    there: the comparative figures — how far the tail moved, how far the board moved,
    how much dearer the walk went per file, how many files past the retired band the
    new count sat — are the sentences a reader actually acts on, and none of them was
    checked. One of them ("52.2%") was the previous re-base's pair pasted into this
    record, and another ("one file past") understated the drift node's own arithmetic
    by nine. Both shipped green.

    So the pair the record compares itself against is data (`RETIRED_BOARD_FILES`,
    `RETIRED_P90_S`), and each figure below is recomputed from it and matched against
    the sentence. A re-baser who replaces the cycles and the count but leaves the
    sentences now gets a red node naming each figure that no longer follows.
    """
    prose = _comment_prose()

    def one(pattern: str) -> tuple:
        hits = re.findall(pattern, prose)
        assert len(hits) == 1, (
            f"pattern {pattern!r} matched {len(hits)} passages; each pinned figure is "
            f"stated exactly once, and a second copy is how one goes stale")
        first = hits[0]
        return first if isinstance(first, tuple) else (first,)

    # Signed on purpose. Every re-base on record until #3860 was a board outgrowing its
    # band, so this sentence was pinned as two '+' figures; #3860 is the first whose WHOLE
    # POINT is that the tail went DOWN, and a node that matches only '+%' would have to be
    # edited regardless. What is asserted is that the stated figure EQUALS the computed one
    # in the direction the arithmetic points, so an inverted or stale number — including the
    # previous re-base's pair, the mistake this node exists to catch — reddens it either way.
    moved = one(r"[Tt]he measured tail moved ([+-][\d.]+)% while the board moved "
                r"([+-][\d.]+)%")
    tail_pct = (COLD_P90_S / RETIRED_P90_S - 1) * 100
    board_pct = (CALIBRATED_BOARD_FILES / RETIRED_BOARD_FILES - 1) * 100
    assert abs(float(moved[0]) - tail_pct) <= 0.06, (
        f"the tail moved from {RETIRED_P90_S} s to {COLD_P90_S} s, which is "
        f"{tail_pct:+.2f}%, and the record says {moved[0]}% — the figure that shipped "
        f"first here was the PREVIOUS re-base's pair (6.92 to 10.53), not this one's")
    assert abs(float(moved[1]) - board_pct) <= 0.06, (
        f"the board moved from {RETIRED_BOARD_FILES} to {CALIBRATED_BOARD_FILES} item "
        f"files, which is {board_pct:+.2f}%, and the record says {moved[1]}%")
    assert (float(moved[0]) > 0) == (tail_pct > 0), (
        "the record must carry the sign the arithmetic gives: a recovery stated as a "
        f"regression reads as the file getting slower ({tail_pct:+.2f}% stated {moved[0]}%)")

    # Signed, for the same reason as the tail figure above: the movement's direction is a
    # fact about the re-base. #3867's was '+32% dearer'; #3860's is '-30.9% per file', which
    # the prose spells out as 30.9% CHEAPER. The assertion below compares the signed number,
    # so a recovery written as a regression reddens it.
    dearer = one(r"from (\d+\.\d+) ms to (\d+\.\d+) ms per item file — "
                 r"([+-][\d.]+)% per file")
    ms_then = ms_per_item_file(RETIRED_P90_S, RETIRED_BOARD_FILES)
    ms_now = ms_per_item_file(COLD_P90_S, CALIBRATED_BOARD_FILES)
    assert abs(float(dearer[0]) - ms_then) <= 0.005, (
        f"the retired walk is quoted at {dearer[0]} ms/file and {RETIRED_P90_S} s "
        f"over {RETIRED_BOARD_FILES} files is {ms_then:.4f}")
    assert abs(float(dearer[1]) - ms_now) <= 0.005, (
        f"this walk is quoted at {dearer[1]} ms/file and {COLD_P90_S} s over "
        f"{CALIBRATED_BOARD_FILES} files is {ms_now:.4f}")
    assert round((ms_now / ms_then - 1) * 100, 1) == float(dearer[2]), (
        f"the per-file movement is quoted as {dearer[2]}% and the two rates give "
        f"{(ms_now / ms_then - 1) * 100:.2f}%")

    smaller = re.findall(r"described a board ([\d.]+)% smaller", prose)
    assert smaller, "the record says how much smaller the retired count was"
    smaller_pct = (1 - RETIRED_BOARD_FILES / CALIBRATED_BOARD_FILES) * 100
    assert all(abs(float(s) - smaller_pct) <= 0.06 for s in smaller), (
        f"'described a board X% smaller' reads {smaller}, but the two counts give "
        f"{smaller_pct}%")

    # Two shapes, because whether the count is PAST the retired band's upper edge or INSIDE
    # it is a fact about the re-base and not a stylistic choice: #3867's count was past it
    # (that is what forced that re-base), #3860's sits inside it (its re-base was forced by
    # the CYCLE, and the drift node would have passed on the retired count). Whichever word
    # the prose uses, the distance is the same subtraction, so a wrong number reddens this.
    past = re.findall(r"(\d+) files past", prose)
    inside = re.findall(r"(\d+) files INSIDE the retired edge", prose)
    edge = int(RETIRED_BOARD_FILES * (1.0 + BOARD_DRIFT_FRACTION))
    over = CALIBRATED_BOARD_FILES - edge
    stated = past or inside
    assert stated, (
        "the record must say how far the count sits from the retired band's upper edge — "
        "that distance is the drift node's own arithmetic, and it is the figure a reader "
        "checks a re-base's justification against")
    assert f"{edge:,}" in prose, (
        f"the record should name the retired edge it counted from ({edge:,}), so a "
        f"reader can check the subtraction instead of trusting it")
    assert all(int(p) == abs(over) for p in stated), (
        f"the record states {stated} files from a retired edge of {edge} against "
        f"{CALIBRATED_BOARD_FILES} files, and the drift node's own arithmetic "
        f"(`int({RETIRED_BOARD_FILES} * (1 + {BOARD_DRIFT_FRACTION}))` = {edge}) puts the "
        f"distance at {abs(over)}. The first version of that sentence understated its own "
        f"node by nine, and the edge is derived from a constant rather than remembered.")
    if over > 0:
        assert past, (
            f"{CALIBRATED_BOARD_FILES} is {over} past the edge {edge}, so the prose must "
            "say 'files past'")
    else:
        assert inside, (
            f"{CALIBRATED_BOARD_FILES} is {-over} INSIDE the edge {edge}, so the prose must "
            "say 'INSIDE the retired edge': calling a containment a breach is how a re-base "
            "gets justified by a drift node that never demanded it")

    apart = one(r"sits ([\d.]+)% below the louder at the tail and ([\d.]+)% below "
                r"it at the middle")
    # "quieter"/"louder" is which set came out FASTER, not which row prints first, so it is
    # chosen by the p90 rather than by position — the table's order is set 1 then set 2, and
    # #3860's set 1 is the slower of its pair.
    (quiet_note, quiet), (loud_note, loud) = sorted(
        _current_cycle_sets(), key=lambda nc: _p90_nearest_rank(nc[1]))
    quiet_load, loud_load = _calibration_load1(quiet_note), _calibration_load1(loud_note)
    tail_gap = (1 - _p90_nearest_rank(quiet) / _p90_nearest_rank(loud)) * 100
    mid_gap = (1 - _median_s(quiet) / _median_s(loud)) * 100
    assert round(tail_gap, 1) == float(apart[0]), (
        f"the {quiet_load} set's tail is {_p90_nearest_rank(quiet)} s against the "
        f"{loud_load} set's {_p90_nearest_rank(loud)} s: {tail_gap:.2f}% below, and "
        f"the record says {apart[0]}%")
    assert round(mid_gap, 1) == float(apart[1]), (
        f"the medians are {_median_s(quiet)} and {_median_s(loud)} s: "
        f"{mid_gap:.2f}% apart, and the record says {apart[1]}%")


def _calibration_block_prose() -> str:
    """The calibration procedure block's COMMENT prose, markers folded, code excluded.

    `_comment_prose` folds a following code line into the prose when the comment before it
    ends in ':' or '.', which is harmless for a phrase nobody bans and self-defeating for a
    node that quotes the sentence it exists to forbid: the node's own assert would supply
    the match. This returns only the `#:` lines above the table — where a procedure can
    legitimately live — so an absence check means what it says.
    """
    raw = Path(__file__).read_text(encoding="utf-8")
    at = raw.find("#:     serial, ")
    assert at > 0, (
        "the `#:     serial,` rows are gone, so there is no calibration block to read a "
        "procedure out of — and the witness cites node pairs against those rows")
    def marker_stripped(line: str) -> str:
        # The same two-step `_comment_prose` does: this file's comments are `#:`, and
        # stripping only the '#' leaves a ':' hanging at the head of every line, which
        # breaks a match for anything that spans a wrap.
        text = line.strip()[1:].strip()
        return text[1:].strip() if text.startswith(":") else text

    return re.sub(
        r"\s+", " ",
        " ".join(marker_stripped(line)
                 for line in raw[:at].splitlines()
                 if line.strip().startswith("#"))).strip()


def test_the_calibration_block_states_the_load_preflight_before_the_four_minutes():
    """#4648 clause 1: the block that prices the ten cycles states the window it needs.

    The ceiling has been in this file since `febf0a6b` and the condition under which the
    ten cycles may be taken was never written down, so every re-baser paid the discovery
    cost in wall clock — SM_20261127_190055 spent ~45 minutes and aborted on a 1.36x pair,
    and the round before it spent its own attempt the same way. The remedy is a sentence in
    the calibration block PLUS the two numbers it quotes being recomputed here, because a
    procedure sentence that no node reads is the exact artefact this file has already been
    burned by four times: true when written, load-bearing once read, silently false after
    the next re-base.

    The recomputed half is why the bar cannot drift. The prose's `max/min <= 1.2` is
    compared with `CURRENT_LOAD_RATIO_CEILING` itself, so widening the ceiling moves the
    stated bar and retyping the bar without the constant reddens this. Triage measured why
    it must stay AT the ceiling and not tighter: a proposed 1.15 bar refused a quiet box
    (1.164x over the first 90 s with every automod round absent), so a stricter pre-flight
    would refuse the only windows that exist and license nothing.
    """
    # Two views of the same procedure. `_calibration_block_prose` is comment-only and
    # bounded above the `#:     serial,` rows, so "stated exactly once" and "inside the
    # block" mean what they say — `_comment_prose` folds a following code line into its
    # prose, which makes a stated-once count a function of the test code. Clause 1 names
    # `_comment_prose()` as the pin, so the sentences are re-checked in that view too.
    block = _calibration_block_prose()
    prose = _comment_prose()

    def one(pattern: str) -> tuple:
        hits = re.findall(pattern, block)
        assert len(hits) == 1, (
            f"pattern {pattern!r} matched {len(hits)} passages; the procedure is stated "
            f"exactly once, and a second copy is how one goes stale")
        first = hits[0]
        return first if isinstance(first, tuple) else (first,)

    # The sampling rule: instrument, field, spacing and span, all four in one sentence, and
    # the two numbers compared with the constants that build the command below them.
    every = one(r"sample `/proc/loadavg`'s 1-minute figure every (\d+) s for (\d+) s")
    assert int(every[0]) == LOAD_PREFLIGHT_INTERVAL_S, (
        f"the block says one sample every {every[0]} s and `LOAD_PREFLIGHT_INTERVAL_S` is "
        f"{LOAD_PREFLIGHT_INTERVAL_S}")
    assert int(every[1]) == LOAD_PREFLIGHT_SECONDS, (
        f"the block says the window runs {every[1]} s and `LOAD_PREFLIGHT_SECONDS` is "
        f"{LOAD_PREFLIGHT_SECONDS}")
    assert (LOAD_PREFLIGHT_SAMPLE_COUNT * LOAD_PREFLIGHT_INTERVAL_S
            >= LOAD_PREFLIGHT_SECONDS), (
        f"{LOAD_PREFLIGHT_SAMPLE_COUNT} samples at {LOAD_PREFLIGHT_INTERVAL_S} s span "
        f"{LOAD_PREFLIGHT_SAMPLE_COUNT * LOAD_PREFLIGHT_INTERVAL_S} s, less than the "
        f"{LOAD_PREFLIGHT_SECONDS} s the block promises: an off-by-one in `seq 1 n` shaves "
        "the last sample off and the band comes from a shorter window than the run")
    # The window has to be at least as long as the run it is licensing, and the run's
    # honest length is arithmetic on this file: ten cycles at the calibrated tail.
    assert LOAD_PREFLIGHT_SECONDS >= 10 * COLD_P90_S, (
        f"a {LOAD_PREFLIGHT_SECONDS} s window does not cover ten cycles at the calibrated "
        f"p90 of {COLD_P90_S} s ({10 * COLD_P90_S} s), so the pre-flight samples a shorter "
        "span than the band the ceiling later grades")

    bar = one(r"the window is usable only if max/min <= ([\d.]+)")[0]
    assert float(bar) == CURRENT_LOAD_RATIO_CEILING, (
        f"the block admits a window at max/min <= {bar} and the ceiling the two sets are "
        f"themselves held to is {CURRENT_LOAD_RATIO_CEILING}: the pre-flight and the "
        "ceiling must be ONE figure, or a window passes that the pair it licenses cannot")

    # The command and the mechanism are cited, and the citation resolves. Prose naming a
    # helper that is not in the file is how an instruction ships ahead of its enforcement.
    assert LOAD_PREFLIGHT_COMMAND in block, (
        "the block must carry the paste-able pre-flight verbatim; it is built from "
        f"`LOAD_PREFLIGHT_SAMPLE_COUNT` and `LOAD_PREFLIGHT_INTERVAL_S`, so the two copies "
        f"of those numbers stop agreeing on a retype: {LOAD_PREFLIGHT_COMMAND}")
    for helper in ("load_preflight_samples", "assert_load_window_usable"):
        assert f"`{helper}`" in block, (
            f"the block names `{helper}` as the mechanism that collects or refuses the "
            "window, so a reader can run it instead of reconstructing it")
        assert callable(globals().get(helper)), (
            f"`{helper}` is cited in the block but is not defined in this file")
    assert "The bar IS the ceiling and nothing tighter" in block, (
        "the block has to say the bar is not stricter than the ceiling: a 1.15 bar was "
        "measured on this box and it refused a quiet window (1.164x over its first 90 s "
        "with no round in flight), which is a pre-flight that protects nothing")
    # The file-wide view, because clause 1 pins the sentence through `_comment_prose()` and
    # every other prose node in this file reads that one.
    for fragment in ("sample `/proc/loadavg`'s 1-minute figure every",
                     "the window is usable only if max/min <=",
                     LOAD_PREFLIGHT_COMMAND):
        assert fragment in prose, (
            f"{fragment!r} is in the calibration block but not in the prose every other "
            "prose node here searches, so the two views of the procedure have diverged")


def test_the_calibration_block_states_the_interleaved_round_free_procedure():
    """#4648 clause 2: the order the cycles are taken in, and what must be absent.

    The shipped instruction said the two sets were taken one after the other, and this node
    is the rail that keeps that ordering sentence from coming back. Two unbroken blocks mean
    a load that climbs during the four minutes climbs inside whichever block happens to be
    running, so the ceiling ends up grading the scheduler; interleaving (set 1 cycle 1, set 2
    cycle 1, ...) is what makes the pair two readings of ONE machine state, which is what the
    ceiling claims to check. And the round rule is the part a round cannot satisfy from
    inside itself: SM_20261127_190055 aborted on a 1.36x pair whose 30.69 load stamp was
    ANOTHER round's gate running beside it, so the session that needs the cycles is the one
    that makes the box unfit to take them.

    The node also pins that the block names WHICH load has to be absent. Triage measured a
    1.463x band over 301 s with `pgrep -af "[s]cripts.automod.round"` empty on all 21
    samples, on a box resident in `chromium` and two `VLLM::EngineCore` processes: an
    instruction that only says "no rounds" is satisfiable and still produces an unusable
    pair, which is a precondition that lies.
    """
    # Comment prose of the calibration block only. `_comment_prose` folds a following code
    # line into its result, and this node has to quote the exact sentence it forbids, so its
    # own assert would be the match it is looking for.
    block = _calibration_block_prose()

    assert "were taken back to back" not in block, (
        "the retired ordering instruction is back in the calibration block: two unbroken "
        "blocks are what the ceiling cannot survive on a box that swings, and #4648 replaced "
        "that sentence rather than supplementing it")

    order = re.findall(r"taken CYCLE-BY-CYCLE INTERLEAVED \(([^)]*)\)", block)
    assert len(order) == 1, (
        f"the interleaved ordering is stated {len(order)} times; the procedure is one "
        "sentence, and a second copy is the one that goes stale")
    assert order[0].startswith("set 1 cycle 1, set 2 cycle 1"), (
        f"the stated order is {order[0]!r}, which is not cycle-by-cycle alternation of the "
        "two sets — the ordering inside each cycle is the whole mechanism")

    round_free = re.findall(
        r"NO cycle of a set may be recorded from a session that has an automod round "
        r"in flight", block)
    assert len(round_free) == 1, (
        f"the round rule appears {len(round_free)} times; it is the precondition the "
        "session taking the cycles most often violates, so it has to be stated once and "
        "unmistakably")
    assert '`pgrep -af "[s]cripts.automod.round"`' in block, (
        "the rule must be checkable by the person taking the cycles, and the bracketed "
        "spelling is the one that does not match the grep itself")

    for resident in ("chromium", "VLLM::EngineCore"):
        assert resident in block, (
            f"the block has to name {resident}: pausing automod rounds was measured with "
            "every round absent and still came out at 1.463x, so 'no rounds' alone is a "
            "precondition an unusable box satisfies")


def test_an_over_ceiling_pair_reddens_naming_the_preflight_and_the_no_trim_rule(
        monkeypatch):
    """#4648 clause 3: the failure message is the remedy, and it survives a seeded pair.

    The shipped message said "Re-measure the quieter set" — an instruction that, on a box
    whose 1-minute average sits between 12 and 31 and does not settle, has no referent:
    there is no quieter set to re-measure, only a window to wait for and a run to refuse.
    So the message now names the command that decides, the ordering that keeps the pair
    comparable, and the one thing a re-baser under a red gate will otherwise do: delete the
    30.69 stamp that made the pair fail. That last arm is why this node exists — the aborted
    round's own item notes that trimming a stamp is the temptation, and a message that does
    not forbid it is an instruction to fabricate the calibration.

    Seeded through `_CALIBRATION_CYCLES_S` rather than by calling the table node, because
    that node pairs sets with the `#:     serial,` rows by POSITION and a seeded pair
    reddens at the pairing long before the ceiling — which is exactly why the assert lives in
    `assert_sets_taken_at_comparable_load` now, and the AST arm below is what keeps that
    extraction from becoming a second copy while the node quietly kept the old inline one.
    """
    seeded = (
        (f"set 1 seeded from {CURRENT_RE_BASE}, load 3.33-3.91",
         (15.01, 15.17, 14.71, 14.44, 14.68)),
        (f"set 2 seeded from {CURRENT_RE_BASE}, load 3.69-7.66",
         (16.11, 16.36, 16.38, 16.5, 16.69, 16.34, 14.51, 14.12)),
    )
    monkeypatch.setattr(f"{__name__}._CALIBRATION_CYCLES_S", seeded)
    current = _current_cycle_sets()
    assert len(current) == 2, "the seed must be reachable as this re-base's own pair"
    (a_lo, a_hi), (b_lo, b_hi) = (_calibration_load1(nm) for nm, _ in current)
    worst = max(a_hi / b_lo, b_hi / a_lo)
    assert worst > CURRENT_LOAD_RATIO_CEILING, (
        f"the seeded pair only reaches {worst:.2f}x, so it cannot demonstrate a ceiling "
        "that bites")

    with pytest.raises(AssertionError) as caught:
        assert_sets_taken_at_comparable_load(current)
    message = str(caught.value)
    assert f"{worst:.2f}x" in message, message
    assert LOAD_PREFLIGHT_COMMAND in message, (
        "the message must carry the command that decides whether a window is usable, or it "
        "is a red gate with no next step: " + message)
    assert "1-minute figure" in message, message
    assert "cycle-by-cycle interleaved" in message, message
    assert "may NOT be deleted" in message, (
        "a message that only says re-measure is, on a box with no quiet window, an "
        "instruction to drop the stamp that failed: " + message)
    assert "coin flip" in message, (
        "the message has to say what a trimmed p90 actually is, because the alternative to "
        "an honest red is a green nobody can use")

    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    graded = [n for n in tree.body
              if getattr(n, "name", "") ==
              "test_the_calibration_table_and_the_cycles_it_records_agree"]
    assert len(graded) == 1, "the shipped agreement node is not in the file once"
    calls = [ast.unparse(c) for c in ast.walk(graded[0]) if isinstance(c, ast.Call)]
    assert any("assert_sets_taken_at_comparable_load" in c for c in calls), (
        "the table node no longer routes through the extracted ceiling, so the assert this "
        "node falsifies is not the one that gates a re-base — two copies of an assert, one "
        "of them dead, is the failure mode the extraction had to avoid")


def test_the_load_ratio_ceiling_keeps_its_value_and_its_teeth():
    """#4648 clause 4: widening the ceiling is the one remedy this file may not take.

    `CURRENT_LOAD_RATIO_CEILING` has been 1.2 since the commit that introduced it
    (`febf0a6b`, and `git log -S` returns exactly that one commit), and every pair that has
    shipped since has consumed nearly all of it — #4665's re-base binds at 1.14x of the 1.2x
    allowed (95%), and the pair before it at 1.15x (96%). That is the instrument telling its
    owner it has no headroom, and the wrong answer is a bigger number: a ceiling wide enough
    for a box that swings 1.4x is a ceiling that cannot tell a quiet set from a loaded one,
    which is the exact failure #3860 was filed against. Whether the ceiling should move at
    all is the ruling #4647 owes: it is RELATIVE, so it cannot see the box's own baseline
    moving — #3860's pair was taken at load1 3.43-3.97, the one it blocks would have sat at
    12-31, and the record this file prices from today sits at 9.5-10.82 — and no round may
    decide that. This node keeps the value and the teeth until the ruling lands.

    Teeth, in both directions: #3867's recorded pair shape (3.33-3.91 against 3.69-7.66) must
    still redden, and the pair this calibration ships with (the two `CURRENT_RE_BASE` rows,
    whatever their ratio — recomputed below, not quoted) must still pass. A
    ceiling that cannot redden the first measures nothing; one that reddens the second is
    unusable. Those four ranges come out at 2.30 here, not at the 1.82 #4648 quotes for them:
    this file's formula is `max(hi_a/lo_b, hi_b/lo_a)`, which on 3.33-3.91 and 3.69-7.66 is
    7.66/3.33 = 2.30 against the friendlier cross-pairing's 1.06. Neither pairing is 1.82 and
    both redden, so the clause holds either way — but the figure a reader sees on a red gate
    is this file's, so a witness that asserted 1.82 would be pinning a number the instrument
    cannot print.
    """
    assert CURRENT_LOAD_RATIO_CEILING == 1.2, (
        f"the ceiling is {CURRENT_LOAD_RATIO_CEILING}: #4648 leaves it exactly where "
        "#3860 set it. Widening it is a ruling on the instrument, owed on #4647, and no "
        "re-base may take it as a convenience")

    block = _calibration_block_prose()
    shipped = re.findall(
        r"the binding ratio between the two ranges is ([\d.]+)x against the ([\d.]+)x the "
        r"clause allows", block)
    assert len(shipped) == 1, f"the shipped ratio is stated {len(shipped)} times"
    shipped_ratio, quoted_ceiling = shipped[0]
    shipped_worst = assert_sets_taken_at_comparable_load(_current_cycle_sets())
    assert float(quoted_ceiling) == CURRENT_LOAD_RATIO_CEILING, (
        f"the block quotes a {quoted_ceiling}x ceiling and the constant is "
        f"{CURRENT_LOAD_RATIO_CEILING}")
    assert round(shipped_worst, 2) == float(shipped_ratio), (
        f"the block says the shipped pair binds at {shipped_ratio}x; its own recorded ranges "
        f"give {shipped_worst:.4f}x, so the sentence has outlived the pair it describes")
    assert shipped_worst <= CURRENT_LOAD_RATIO_CEILING, (
        "the shipped pair must pass its own ceiling, or the calibration this file prices "
        "its budget from is red today")

    with pytest.raises(AssertionError) as caught:
        assert_sets_taken_at_comparable_load([
            ("set 1 seeded, load 3.33-3.91", (15.01, 15.17, 14.71, 14.44, 14.68)),
            ("set 2 seeded, load 3.69-7.66", (16.11, 16.36, 16.38, 16.5, 16.69)),
        ])
    busy = max(7.66 / 3.33, 3.91 / 3.69)
    assert busy > CURRENT_LOAD_RATIO_CEILING, busy
    assert f"{busy:.2f}x" in str(caught.value), str(caught.value)

    # The boundary itself, straddling rather than landing on it where binary floats allow:
    # 1.5 / 1.25 is exactly the float 1.2, so what is demonstrated is the inclusive `<=`,
    # and 1.51 / 1.25 is one hundredth of a load average past it.
    assert assert_sets_taken_at_comparable_load([
        ("edge set 1, load 1.25-1.5", (10.0, 10.1, 10.2)),
        ("edge set 2, load 1.25-1.5", (10.0, 10.1, 10.2)),
    ]) == CURRENT_LOAD_RATIO_CEILING, (
        "the ceiling is inclusive, and a witness that cannot show the inclusive edge "
        "passing has no way to tell 'at the ceiling' from 'over it'")
    with pytest.raises(AssertionError):
        assert_sets_taken_at_comparable_load([
            ("edge set 1, load 1.25-1.51", (10.0, 10.1, 10.2)),
            ("edge set 2, load 1.25-1.5", (10.0, 10.1, 10.2)),
        ])


def test_the_load_preflight_reads_the_one_minute_figure_and_refuses_a_swinging_window(
        tmp_path):
    """The seam #4648 adds, crossed: procfs in, a verdict out, without spending the run.

    `/proc/loadavg` is a process boundary in the only sense that matters here — a file the
    kernel writes, read by a test that must not care what the box is doing — so the sampler
    takes the path and the `sleep` as arguments and this node drives both. Two things are
    pinned. Field 0 is the figure: field 0 is the 1-minute average and the note beside every
    recorded set stamps that same field, so if the pre-flight read field 1 the window's band
    and the pair's ratio would be different quantities agreeing by luck. And the two windows
    triage measured on this box, one each way: 12.15→17.78 with no automod round in flight
    (1.463x, refused — the window a re-baser would otherwise burn four minutes inside) and
    13.85→14.15 (1.022x, accepted — the quiet window a 1.15 bar would also have refused).

    The samples below are triage's probe of 2026-11-27 (19:53:52Z onward, 21 samples over
    301 s), not a fresh measurement, and only the band is recomputed from them here.
    """
    probe = tmp_path / "loadavg"
    written = ["12.15 11.40 9.02 2/341 18842", "13.02 11.88 9.31 2/341 18842",
               "15.60 12.44 9.88 2/341 18842", "17.78 13.10 10.22 2/341 18842"]

    def advance(_seconds):
        probe.write_text(written[advance.i], encoding="utf-8")
        advance.i += 1

    advance.i = 1  # written[0] is the sample already on the file, not the next one
    probe.write_text(written[0], encoding="utf-8")
    readings = load_preflight_samples(count=4, interval_s=15, path=probe, sleep=advance)
    assert readings == [12.15, 13.02, 15.60, 17.78], (
        f"the sampler read {readings}, which is not field 0 of each sample in order — "
        "field 0 is the 1-minute figure the notes stamp and the ceiling grades")

    with pytest.raises(AssertionError) as caught:
        assert_load_window_usable(readings)
    message = str(caught.value)
    assert f"{load1_band(readings):.2f}x" in message, message
    assert LOAD_PREFLIGHT_COMMAND in message, message
    assert "may NOT be deleted" in message, message
    assert "dispatch paused" in message, message

    quiet = [13.88, 14.15, 14.09, 13.85, 13.97, 13.92]
    assert assert_load_window_usable(quiet) == pytest.approx(14.15 / 13.85), (
        "the quiet window triage measured has to be admitted: a pre-flight stricter than "
        "the ceiling refuses the only windows that occur and licenses no re-base at all")
    assert load1_band(quiet) < 1.15, (
        "the accepted window must sit inside the 1.15 bar triage proposed, so this witness "
        "is the counter-example to that proposal and not a new bar")

    with pytest.raises(AssertionError) as caught:
        load1_band([14.0])
    assert "decide nothing" in str(caught.value), str(caught.value)
    with pytest.raises(AssertionError) as caught:
        load1_band([0.0, 9.0])
    assert "not a measurement" in str(caught.value), str(caught.value)


def test_the_per_file_charge_reproduces_the_calibration_and_scales_from_it():
    """Clause 2: the budget's margin reads the calibrated count, one copy."""
    assert cold_budget_for_board(CALIBRATED_BOARD_FILES) == pytest.approx(
        COLD_BUDGET_S), "the per-file charge must be exact on its own calibration"
    assert cold_budget_for_board(CALIBRATED_BOARD_FILES * 2) == pytest.approx(
        COLD_BUDGET_S * 2), "a board twice the size is charged twice the budget"
    assert cold_budget_for_board(1) == COLD_BUDGET_S, (
        "a smaller board does not buy a tighter bound: the floor is the "
        "calibrated number, and a shrunken corpus is the drift test's business")


def test_the_calibrated_board_count_is_written_once_in_this_file():
    """No second copy of the calibrated count, in code or in prose.

    Reading the file's own text is how this can be checked over everything the
    next editor might write, including the comments that go stale quietly. The
    historical counts (1,142 and 1,450) are not this count and are allowed to
    stay where the story needs them; what may not exist is a second copy of the
    number the budget and the drift band are both derived from.
    """
    text = _file_text_without_this_node()
    for name, value in (("CALIBRATED_BOARD_FILES", CALIBRATED_BOARD_FILES),
                        ("CALIBRATED_LEDGER_BYTES", CALIBRATED_LEDGER_BYTES)):
        digits = str(value)
        spaced = f"{value:,}"
        # What may not exist is the number written anywhere but its own
        # assignment. An underscored literal (`28_960_660`) is caught because the
        # digits are compared with underscores stripped, and a thousands-separated
        # one in prose is caught through `spaced`. Historical counts (1,142 and
        # 1,450 files) are different numbers and stay where the story needs them.
        definition = f"{name} = "
        hits = [i for i, line in enumerate(text.splitlines(), 1)
                if (digits in line.replace("_", "") or spaced in line)
                and definition not in line]
        assert not hits, (
            f"{value} is written on {len(hits)} lines beyond its own assignment "
            f"({hits}); every one of those is a number nothing re-computes, and "
            f"`{name}`'s band, its budget-table row and its drift message are all "
            f"derived from the single definition")


def _file_text_without_this_node() -> str:
    """This file's text, minus the body of the written-once node itself.

    A node that greps its own file for a number necessarily matches the literals
    it types to do the grep, and counting those as drift makes it redder the more
    carefully it is written — which is how the first version of this check, with
    one constant, came back reporting the number on its own assertion lines. The
    node's own body is therefore cut before searching: what remains is the
    calibration's prose and every other line in the file, which is the surface
    that actually goes stale quietly.
    """
    lines = Path(__file__).read_text(encoding="utf-8").splitlines()
    marker = "def test_the_calibrated_board_count_is_written_once"
    out, skipping = [], False
    for line in lines:
        if line.startswith(marker):
            skipping = True
        elif skipping and (line.startswith("def ") or line.startswith("@")
                           or line.startswith("class ") or line.startswith("async def ")):
            skipping = False
        if not skipping:
            out.append(line)
    assert not any(line.startswith(marker) for line in out), (
        "the written-once node's own body was not excluded from its own search, "
        "which makes it red on its own literals")
    return "\n".join(out)


def _valid_payload() -> dict:
    """A payload the nothing-was-measured guard accepts, for a fake cycle."""
    return {"backlog": {"total": 7}, "automod": {"rounds": 3}}


async def test_a_breaching_cycle_is_confirmed_by_exactly_one_more_cold_cycle():
    """Slow then fast: the second cold sample retires the breach, and it is the
    last one. Clause 4 of #1858, driven by an injected cycle so the policy is
    pinned without a slow machine to demonstrate it on."""
    calls = []

    async def fake_cycle():
        calls.append(len(calls) + 1)
        durations = [COLD_BUDGET_S + 1.0, 0.5]
        return durations[len(calls) - 1], _valid_payload()

    elapsed = await enforce_cold_cycle_budget(
        board_files=CALIBRATED_BOARD_FILES, run_cycle=fake_cycle,
        grade=_grade_a_cold_cycle)
    assert elapsed == 0.5, elapsed
    assert len(calls) == 2, (
        f"a breach must be confirmed by exactly one more cycle; the injected "
        f"cycle ran {len(calls)} times")


async def test_two_breaching_cycles_fail_and_name_both_durations_and_the_board():
    """Slow then slow: a second breach is the verdict, and it is the last sample.

    The message is part of the clause. A reader of a red gate should not have to
    re-run anything to know what it cost and over what corpus.
    """
    calls = []

    async def fake_cycle():
        calls.append(len(calls) + 1)
        return COLD_BUDGET_S + [1.0, 2.5][len(calls) - 1], _valid_payload()

    with pytest.raises(AssertionError) as caught:
        await enforce_cold_cycle_budget(
            board_files=CALIBRATED_BOARD_FILES, run_cycle=fake_cycle,
            grade=_grade_a_cold_cycle)
    assert len(calls) == 2, (
        f"never a third cycle: the helper ran the injected cycle {len(calls)} "
        f"times, and a third sample would be a way of grinding to a green")
    message = str(caught.value)
    for expected in (f"{COLD_BUDGET_S + 1.0:.2f}s", f"{COLD_BUDGET_S + 2.5:.2f}s",
                     f"{CALIBRATED_BOARD_FILES} board files"):
        assert expected in message, (
            f"{expected!r} missing from the failure message: {message}")


async def test_a_cycle_inside_the_budget_is_measured_once():
    """No retry cost on the common path: the second cycle exists only for breaches."""
    calls = []

    async def fake_cycle():
        calls.append(1)
        return 0.5, _valid_payload()

    elapsed = await enforce_cold_cycle_budget(
        board_files=CALIBRATED_BOARD_FILES, run_cycle=fake_cycle,
        grade=_grade_a_cold_cycle)
    assert elapsed == 0.5 and len(calls) == 1, (elapsed, len(calls))


async def test_a_fast_error_fails_at_once_instead_of_buying_a_second_sample():
    """The nothing-was-measured guards stand in front of the retry.

    Clause 5's other half: a payload whose heavy section errored is not a breach
    waiting to be re-measured, it is a cycle that measured nothing. Retrying it
    would let a broken reader pass on the luck of its second attempt.
    """
    calls = []

    async def fake_cycle():
        calls.append(1)
        return 0.01, {"backlog": {"error": "boom"}, "automod": {}}

    with pytest.raises(AssertionError) as caught:
        await enforce_cold_cycle_budget(
            board_files=CALIBRATED_BOARD_FILES, run_cycle=fake_cycle,
            grade=_grade_a_cold_cycle)
    assert len(calls) == 1, (
        f"a nothing-was-measured cycle must not earn a retry; got {len(calls)}")
    assert "measured nothing" in str(caught.value), str(caught.value)


async def test_the_confirming_cycle_starts_from_emptied_caches(tmp_path):
    """The second cycle is cold, witnessed on the real cache objects.

    A breach retired by a warm cycle is worse than the flake this replaced: the
    0.06 s warm path clears any budget instantly. So the fake cycle plays the
    part of a real one — it populates both caches as `get_dashboard` and the
    ledger reader do — and what is asserted is what the *next* attempt finds:
    nothing. The positive control is the seeding itself, done in the first
    attempt, so the assertion cannot be satisfied by caches nobody filled.
    """
    from scripts.automod import state as S

    ledger = tmp_path / "promotions.jsonl"
    ledger.write_text(json.dumps({"event": "gate", "round_id": "SM_FAKE"}) + "\n",
                      encoding="utf-8")
    found_empty = []    # what each attempt observes on entry
    left_warm = []      # what each attempt leaves behind, having run

    async def fake_cycle():
        found_empty.append((dict(dash._cache), S.ledger_read_count(ledger)))
        dash._cache["payload"] = ({"backlog": {"total": 1}}, time.monotonic())
        S.ledger_rows(ledger)                     # warm the decoded-ledger cache
        left_warm.append((dict(dash._cache), S.ledger_read_count(ledger)))
        durations = [COLD_BUDGET_S + 1.0, 0.5]
        return durations[len(found_empty) - 1], _valid_payload()

    elapsed = await enforce_cold_cycle_budget(
        board_files=CALIBRATED_BOARD_FILES, run_cycle=fake_cycle,
        grade=_grade_a_cold_cycle)

    assert len(found_empty) == 2, found_empty
    assert elapsed == 0.5, elapsed
    cache_left, reads_left = left_warm[0]
    assert "payload" in cache_left and reads_left == 1, (
        f"the first attempt was supposed to leave both caches warm so there was "
        f"something for the reset to remove; it left {list(cache_left)} and "
        f"{reads_left} ledger read(s)")
    cache_found, reads_found = found_empty[1]
    assert cache_found == {}, (
        f"the confirming cycle found the response cache still populated: "
        f"{list(cache_found)} — a warm cycle cannot retire a breach")
    assert reads_found == 0, (
        f"the confirming cycle found the decoded ledger still cached "
        f"(reads={reads_found} since the last reset), so it would have been timed "
        f"with the ledger already in memory")


def test_a_sandbox_ledger_stub_never_becomes_the_drift_measurement(tmp_path, monkeypatch):
    """A few rows in the configured state dir is not the store this constant bounds.

    The regression this node exists for: the gate's first run of the drift arm
    reddened on a 1 KB file, because the suite's own `timed_ledger_or_stop` prefers
    the configured path whenever it has any bytes and a gate session seeds that
    path with rows appended by other tests. For a timing run a stub is fine — any
    bytes exercise the decode — but a SIZE assertion measured against a stub is a
    verdict about the sandbox, so the drift arm reads the live store first. Here
    the configured path holds a stub and the live path a full store, and the
    measurement must be the full store's.
    """
    from scripts.automod import state as st
    stub = tmp_path / "scratch" / "promotions.jsonl"
    stub.parent.mkdir(parents=True)
    stub.write_bytes(b'{"ts": 1.0, "event": "gate"}\n')
    full = tmp_path / "live-promotions.jsonl"
    full.write_bytes(b'{"ts": 1.0, "event": "gate"}\n' * 5000)
    monkeypatch.setattr(st, "LEDGER_PATH", stub)
    monkeypatch.setattr(board_presence, "live_ledger", lambda: full)

    size, why = live_ledger_bytes()
    assert size == full.stat().st_size, (
        f"the drift arm measured the {stub.stat().st_size}-byte sandbox stub at "
        f"{stub} instead of the {full.stat().st_size}-byte store the calibration "
        f"describes; the band is about the store, not about the run's scratch dir")
    assert "live store" in why, why

    # The fallback is reached by structure, not by a byte magnitude: the configured
    # file is believed when its own directory holds the fold's rotation. #4140
    # removed the `CALIBRATED_LEDGER_BYTES` re-base this node used to do — a
    # monkeypatch of a constant nobody re-measures, which is how a magnitude-gated
    # fallback stayed testable after the magnitude stopped describing anything. The
    # fixture now supplies the thing a scratch dir can never grow.
    monkeypatch.setattr(board_presence, "live_ledger",
                        lambda: tmp_path / "nothing-here.jsonl")
    rotation = stub.parent / "promotions-archive-202610.jsonl.gz"
    rotation.write_bytes(gzip.compress(
        b'{"round_id": "SM_old", "promoted_at": "2026-10-05T00:00:00+00:00"}\n'))
    size2, why2 = live_ledger_bytes()
    assert size2 == stub.stat().st_size, size2
    assert "configured store" in why2 and "no bytes" in why2, why2
    assert rotation.name in why2, (
        f"the fallback accepted without naming the rotation it accepted on: {why2}")

    # And with the rotation removed, that same stub is refused: no fold has ever
    # rotated this file, so it is a scratch file, and a node that measured it would
    # report a sandbox as a bounded store.
    rotation.unlink()
    with pytest.raises(AssertionError) as caught:
        live_ledger_bytes()
    assert "scratch state dir" in str(caught.value), caught.value

    # Wearing the rotation's NAME is not being one. `ledger_archives()` globs a
    # pattern and reads no bytes, so a glob alone would let a 200-byte text file turn
    # this stub into a store — which is how a scratch dir gets promoted to a
    # measurement again, the same failure this node exists to prevent, arriving by
    # filename instead of by size. `readable_ledger_rotation` is what closes it, so the
    # fixture is the impostor and then the real thing.
    rotation.write_bytes(b"not a gzip file, just 200 bytes of text\n" * 7)
    with pytest.raises(AssertionError) as caught:
        live_ledger_bytes()
    assert "scratch state dir" in str(caught.value), caught.value

    rotation.write_bytes(gzip.compress(
        b'{"round_id": "SM_old", "promoted_at": "2026-10-05T00:00:00+00:00"}\n'))
    size3, why3 = live_ledger_bytes()
    assert size3 == stub.stat().st_size, size3
    assert rotation.name in why3, why3


def test_no_ledger_at_all_is_red_and_not_a_zero(tmp_path, monkeypatch):
    """Neither path holding a ledger is red, never a 0 that sits inside the band.

    Zero would clear the band's floor and be reported as a drift, so the outcome
    is red either way; what this node pins is WHICH failure it is — the message has
    to name the missing store, because "0 bytes, outside the band" reads as a
    shrunken corpus and sends the reader looking for the rung that truncated a file
    that was never there.
    """
    from scripts.automod import state as st
    monkeypatch.setattr(st, "LEDGER_PATH", tmp_path / "absent" / "promotions.jsonl")
    monkeypatch.setattr(board_presence, "live_ledger",
                        lambda: tmp_path / "absent-live.jsonl")
    with pytest.raises(AssertionError) as caught:
        live_ledger_bytes()
    message = str(caught.value)
    assert "no promotion ledger to measure" in message, message
    assert "outside the" not in message, (
        f"a missing store must be named as missing, not as a byte drift: {message}")


def test_a_repointed_ledger_says_so(tmp_path, monkeypatch):
    """The `repointed` half of `timed_ledger_or_stop`, exercised on every box.

    Added because the round-SM_20260917_064456 advisory ("the ledger test repoints
    `S.LEDGER_PATH` at the live 6.3 MB file, so the test proves only the read
    shape, not the measured cost") is only answerable if the loud path is shown to
    be loud. On a box whose state dir already holds a ledger the helper returns
    `repointed=False` and the reason string is never read.

    Both sides are exercised here rather than hoped for: the substituted ledger is
    a file this test writes, and the configured path is a file that does not
    exist. No `if this box has a ledger` guard — a conditional green exit is as
    dishonest as a skip, and the round's whole block was about tests that could
    report a thing they did not do.
    """
    from scripts.automod import state as S

    configured = tmp_path / "state-dir" / "promotions.jsonl"      # absent
    stand_in = tmp_path / "promotions.jsonl"                      # the "live" one
    stand_in.write_text(json.dumps({"event": "land", "ok": True}) + "\n",
                        encoding="utf-8")
    monkeypatch.setattr(S, "LEDGER_PATH", configured)
    monkeypatch.setattr(board_presence, "live_ledger", lambda: stand_in)

    src = timed_ledger_or_stop(monkeypatch, what="repoint-branch check")
    assert src.repointed, (
        f"returned repointed=False while the configured path ({configured}) does "
        f"not exist and the live one ({stand_in}) does: the helper substituted a "
        f"ledger and reported it as the configured one")
    assert src.path == stand_in, f"expected the stand-in live ledger, got {src.path}"
    assert "REPOINTED" in src.why and "LLOYD_AUTOMOD_STATE" in src.why, (
        f"the reason a caller prints must name the substitution it made: "
        f"{src.why!r}")

    # And the other arm, same box: a configured ledger that exists is used as-is
    # and must NOT be reported as a substitution.
    monkeypatch.setattr(S, "LEDGER_PATH", stand_in)
    same = timed_ledger_or_stop(monkeypatch, what="non-repoint arm")
    assert not same.repointed and same.path == stand_in, (
        f"the helper called a configured ledger a substitution: {same}")
    print(f"repoint arm: {src.why[:100]}… | non-repoint arm: {same.why}")


def test_a_scan_slower_than_its_ttl_is_still_fresh_when_it_lands():
    """A cached value ages from when it exists, not from when its scan started.

    A scan spends time reading the world, and the value it hands back is that
    much old the moment it exists — nothing later makes it younger. So the entry
    is stamped when `fn()` returns. Stamped when the scan *begins*, the entry
    carries its own scan time as age before it has served anyone, and any scan
    slower than its own TTL is born expired: never served, recomputed by every
    reader for as long as the board lasts. That is not hypothetical here — the
    backlog walk of 3,760 item files costs 3.43 s cold measured 2026-11-05 and is
    assembled behind a 12.81 s health half on `_VAULT_SCAN_TTL_S` = 10.0, so its
    entry was 16.7 s old by the time the response went out and the next page load
    walked the board again. The warm cycle below is the stopwatch that measures
    the consequence; this node pins the cause on a key of its own, with no board
    and no stopwatch to be lenient about.

    The two timings are a scan that takes measurable time (0.05 s) against a TTL
    shorter than it (0.01 s), and the claim is a call count, so a loaded machine
    can only widen the gap between them, never close it.
    """
    dash._cache.clear()
    runs: list[int] = []

    def slow_scan() -> str:
        runs.append(len(runs) + 1)
        time.sleep(0.05)
        return "scanned"

    ttl = 0.01
    first = dash._cached("born_expired_probe", ttl, slow_scan)
    second = dash._cached("born_expired_probe", ttl, slow_scan)

    assert first == second == "scanned", (
        f"a cached entry has to return the value its scan produced, got "
        f"{first!r} then {second!r}")
    assert len(runs) == 1, (
        f"the scan ran {len(runs)} times for two calls made back to back, "
        f"though the value was produced less than {ttl:.2f} s ago and the TTL is "
        f"{ttl:.2f} s. An entry stamped at the start of its scan is born "
        "expired — it arrives already older than the window it is sold on, so "
        "every reader recomputes the whole scan. Stamp it when the value exists.")


def test_the_short_ttl_half_of_a_section_is_measured_last(monkeypatch):
    """A section assembled from two cached halves measures the short-TTL one last.

    `_backlog` builds one payload out of a cached pair: the raw counts on
    `_VAULT_SCAN_TTL_S`, and the `health` sub-object on `_SCORECARD_TTL_S`. Health
    is the slow half — 12.81 s measured 2026-11-05 over the live ledger, longer
    than the walk's 10.0 s TTL on its own — so whichever runs first is the one
    that arrives at the browser older than the window it was sold on, and
    measuring the walk first left its entry stale before the response was even
    assembled. One page load later (the ~0.4 s between the two cycles the warm
    test below times) that entry reads as expired and the board is walked again.

    This node is that defect made measurable without a corpus or a stopwatch:
    `health` is stubbed to sleep well past the walk's TTL — 0.50 s against a TTL
    of 0.20 s, so the wrong order overshoots by 2.5x instead of sitting on the
    boundary — and the claim is that when `_backlog()` returns, the short-TTL
    half is still inside its own TTL, which is only true if it was measured after
    the slow half. Both entries are read back out of `dash._cache`, and the
    payload is checked for both halves so a reorder cannot quietly drop one.
    """
    board = dash.vault_root() / "backlog"
    files = ([p for p in board.glob("*.md") if p.name[:1].isdigit()]
             if board.exists() else [])
    dash._cache.clear()
    ttl, slow_for = 0.20, 0.50

    def slow_health(backlog_dir) -> dict:
        time.sleep(slow_for)
        return {"pinned": "health half"}

    monkeypatch.setattr(dash, "_VAULT_SCAN_TTL_S", ttl)
    monkeypatch.setattr(dash, "_backlog_health", slow_health)
    out = dash._backlog()

    walk_entry = dash._cache.get("backlog")
    health_entry = dash._cache.get("backlog_health")
    assert walk_entry is not None and health_entry is not None, (
        "`_backlog()` must leave both cached halves behind, got "
        f"{'backlog' if walk_entry else '(no backlog entry)'} and "
        f"{'backlog_health' if health_entry else '(no backlog_health entry)'}")
    assert out.get("health") == {"pinned": "health half"}, (
        f"the health half has to reach the payload it was computed for, got "
        f"{out.get('health')!r}")
    assert isinstance(out.get("total"), int), (
        f"the raw-count half has to reach the payload too, got "
        f"{out.get('total')!r}")

    age = time.monotonic() - walk_entry[0]
    assert age < ttl, (
        f"the short-TTL half was {age:.2f} s old when `_backlog()` returned, "
        f"past the {ttl:.2f} s the section sells it on, while the slow half it "
        f"was assembled with took {slow_for:.2f} s to measure. Measuring the "
        "fast half first serves it already stale and leaves its entry expired "
        "for the next reader, which then walks the board again — "
        f"{len(files)} item files on this board. Measure the short-TTL half last.")
    assert walk_entry[0] > health_entry[0], (
        f"the short-TTL entry (stamp {walk_entry[0]:.3f}) has to be taken after "
        f"the long-TTL one ({health_entry[0]:.3f}); otherwise the half of the "
        "payload that promises the least staleness is its oldest measurement")


WARM_CYCLE_SAMPLES = 5


def warm_vs_cold_verdict(cold: float, warms: list[float]) -> tuple[float, float, bool]:
    """Grade a cold/warm pair as the 10x clause states it, and return the readings.

    The warm cost is the CHEAPEST sample in `warms`, never its mean or its last. A
    warm cycle is milliseconds of dict lookups, so a sample of it can only be
    inflated from the true cost — by the scheduler handing the worker away to one of
    the others while the gate's suite runs beside it — and can never be deflated
    below it. The floor is therefore the only estimator here that measures the code
    rather than the box.

    Taking it costs the clause nothing it was watching. The failure this node exists
    for — #1204 section 5's section recomputing on every poll — makes EVERY warm
    cycle expensive, so its floor is as high as its mean and 10x still fails.
    `test_a_dead_cache_still_reddens_under_the_warm_floor` pins that, because an
    estimator that only ever turns a red into a green is a way of grinding to green
    and not a measurement.
    """
    warm = min(warms)
    ratio = cold / warm if warm > 0 else float("inf")
    return warm, ratio, ratio >= 10


def test_a_dead_cache_still_reddens_under_the_warm_floor():
    """The floor estimator must be blind to noise and to nothing else.

    Two shapes, both from measurements this file already carries. The first is the
    sample round `SM_20260917_055508` said the old code let through — cold 1.69 s
    with a 0.9 s warm cycle, 1.9x — where every sample is expensive because the
    cache is not doing its job: the floor cannot rescue it and the verdict is False.
    The second is #3844's actual red, cold 5.548 s with samples scattered from
    0.071 s to 1.10 s by a busy scheduler: the floor reads the 0.071 s cycle, which
    is the only one of those five that was not descheduled, and the clause holds.

    A fully dead cache is the third case: warm identical to cold at 1.69 s, under
    1x, reddened. If a future edit makes this return True for either of the first
    and third shapes, the ratio clause has stopped being a measurement.
    """
    warm, ratio, within = warm_vs_cold_verdict(1.69, [0.90, 0.92, 0.88, 0.95, 0.91])
    assert not within, (
        f"a warm path that is expensive on every sample must redden, got {ratio:.1f}x")
    assert warm == 0.88, f"the floor is the cheapest sample, not its mean: {warm}"

    warm, ratio, within = warm_vs_cold_verdict(
        5.548, [0.840, 0.071, 0.620, 1.100, 0.300])
    assert within, (
        f"one unscheduled sample of a 71 ms warm cycle must satisfy the clause "
        f"despite the inflated ones, got {ratio:.1f}x")
    assert warm == 0.071, f"the floor is the cheapest sample: {warm}"

    _, ratio, within = warm_vs_cold_verdict(1.69, [1.69] * WARM_CYCLE_SAMPLES)
    assert not within, (
        f"warm reading exactly like cold is a dead cache, got {ratio:.1f}x")


def test_the_two_claused_nodes_are_executed_and_neither_was_marked_away():
    """#3844 clause 3: the two nodes this item names reached green by measuring.

    A red node has four cheap endings — `skip`, `xfail`, deletion, or a
    `live_vault` mark that the gate's own selection
    (`-m "not live_vault and not fault_injection"`) drops — and all four leave the
    suite green while the thing they covered stays unmeasured. The clause therefore
    asks that neither node took one, which is checkable without a timing run or a
    live store: the node exists in its file, carries no such decorator, its file
    carries no such module-level `pytestmark`, and its body still contains an
    `assert` rather than a print. The last arm is the one that matters after a fix
    like this round's, because hollowing an assertion out is the fifth cheap ending
    and it does not even need a marker.

    Pinned across both files on purpose: the item's two clauses are one acceptance,
    and a reader who has only this node can see both named nodes are still there,
    still decorated nothing, and still asserting.
    """
    import ast
    from pathlib import Path

    forbidden = ("skip", "skipif", "skip_if", "xfail", "live_vault")
    targets = {
        Path(__file__): "test_the_warm_cycle_is_an_order_of_magnitude_cheaper_than_cold",
        Path(__file__).with_name("test_retrieval_seed_anchoring.py"):
            "test_the_anchorless_residue_survives_the_corpus_growth_and_is_pinned",
    }
    for path, name in targets.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", "") == "pytestmark" for t in node.targets):
                rendered = ast.unparse(node.value)
                assert not any(f in rendered for f in forbidden), (
                    f"{path.name} put {rendered} on every node in the file, which is "
                    "how one marker retires a whole clause")
        fn = next((n for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == name), None)
        assert fn is not None, (
            f"{name} is not in {path.name} — a deleted or renamed node is not a "
            "passing one, and #3844 names it explicitly")
        marks = [ast.unparse(d) for d in fn.decorator_list]
        assert not any(f in m for m in marks for f in forbidden), (
            f"{name} is marked away by {marks}: the clause asks that it run")
        assert any(isinstance(n, ast.Assert) for n in ast.walk(fn)), (
            f"{name} contains no assert, so it can no longer fail and has stopped "
            "measuring the thing its name states")


async def test_the_warm_cycle_is_an_order_of_magnitude_cheaper_than_cold(monkeypatch):
    """The cold bound is only meaningful against a much cheaper warm baseline.

    Advisory finding on round `SM_20260917_055508`: "Docstring states a 10x
    warm/cold ratio contract but the code asserts only the absolute
    'warm < 1.0'; at the measured cold 1.69 s a 0.9 s warm cycle (1.9x) would
    pass while the stated contract is violated." Correct, and the fix is to
    measure both here rather than assert a number the neighbouring sentence
    never checks. Cold and warm are timed back to back in this one test, on the
    same board and the same ledger, so the ratio is a measured pair and not a
    pair of numbers from two runs.

    Measured on this branch at the 1,141-file board: cold 1.69 s, warm 0.073 s —
    a 23x ratio. The assert asks for 10x, the margin that says the caches are
    doing their job. #1204 section 5 measured the *old* warm path (a 2 s poll
    against `_VAULT_SCAN_TTL_S = 10.0`) and got every fifth request paying a ~2 s
    walk — a warm cycle at 1x the cold one, which is exactly what this fires on.

    The 10x is not a restatement of that 2 s/10 s pairing; it cannot be, since
    TTL-vs-poll is a schedule property and this is a wall-clock measurement. What
    it pins is the failure that pairing produced: a section recomputing on a poll
    whose TTL has not expired. If warm and cold ever read alike, the cache is
    dead and the cold test above has been timing the cache-miss path forever
    without saying so. The absolute `warm < 1.0` stays as the second half — it
    catches a machine where *both* cycles are slow, which a ratio cannot see.

    One warm sample is what #3844 found red at base 173d522c with this file's diff
    absent: cold 5.548 s against warm 0.840 s, 6.6x, on a box running the rest of
    the suite beside the node. Both figures were inflated by that load — the cold
    #3860 re-states both halves against the RE-BASED cold, because a ratio quoted against a
    retired 1.69 s is a ratio nobody can check: this node's memo-cold cycle on the re-based
    calibration measured cold 9.524 s against a warm floor of 0.018 s, 518.1x, over the same
    this calibration's item files, and its own tail is 17.50 s. Against that re-based cold
    the 10x bar is a warm cycle of 1.750 s or less and the absolute half is `warm < 1.0`, so
    the absolute floor is now the TIGHTER of the two — which is the direction the pair has
    always had and is why both are asserted rather than one. The load-bearing half remains
    the ratio: a dead cache shows up as warm ≈ cold, and against a 17.50 s tail that is a
    collapse the ratio sees at once, while `warm < 1.0` alone would still pass on a box where
    both cycles are slow. Both figures here are this node's own printed line, not the table's.

    one 3.3x the 1.69 s baseline, the warm one 11x its 0.073 s — and the ratio is
    the collateral, because a 73 ms cycle absorbs a scheduler stall as a large
    fraction of itself while a 5 s cycle barely notices it. This is the same
    parallel-only flake `enforce_cold_cycle_budget` documents for the cold bound
    and refuses to treat a single sample as a verdict about, so the warm side is
    now sampled `WARM_CYCLE_SAMPLES` times and read at its floor by
    `warm_vs_cold_verdict`. The cold side stays one sample because a cache cannot
    be made cold twice inside one process; `warm < 1.0` now bounds the floor, which
    is the weaker of the two readings of that half and says so: it reddens when even
    the best cycle on a saturated box exceeds a second.

    The aggregator's `/state` is answered in-process here. It is the one input this
    node does not own: the real call goes to whatever lloyd-mcp is running on the box,
    and a failed fetch is not memoised, so whenever the live aggregator was slower than
    `_MCP_TIMEOUT_S` every warm sample paid the full 2 s timeout — 2.019-2.040 s floors
    on every red recorded since the 5-sample floor landed, against a 0.02 s warm cycle
    when it answers. That made this node red in 92 of 112 parallel gate runs
    (2026-12-17..24) on the aggregator's weather, not the dashboard's caches. The memo
    on that call is pinned by `test_a_warm_cycle_pays_the_aggregator_round_trip_once_per_ttl`
    and `test_the_memo_wraps_the_real_state_request_and_counts_it`; this node keeps the
    memo in the path (only the round trip under it is replaced).
    """
    async def _registry_in_process():
        return {"subagents": {}, "tasks": {}}

    monkeypatch.setattr(dash, "_agent_state", _registry_in_process)
    files = board_files_or_stop(what="warm-vs-cold comparison", numeric_names=True)
    led = timed_ledger_or_stop(monkeypatch, what="warm-vs-cold comparison")
    print(f"ledger for this pair: {led.path} ({led.path.stat().st_size:,} bytes) "
          f"| {led.why}")
    cold_started = time.perf_counter()
    await _cold_cycle()
    cold = time.perf_counter() - cold_started
    warms = []
    for _ in range(WARM_CYCLE_SAMPLES):
        started = time.perf_counter()
        await _cold_cycle()
        warms.append(time.perf_counter() - started)
    warm, ratio, within_ratio = warm_vs_cold_verdict(cold, warms)
    print(f"cold {cold:.3f}s → warm {warm:.3f}s "
          f"(best of {len(warms)}: {', '.join(f'{w:.3f}' for w in warms)}) over the "
          f"same {len(files)} item files: {ratio:.1f}x")
    assert within_ratio, (
        f"the warm cycle took {warm:.3f}s — its cheapest of {len(warms)} samples, "
        f"all of them: {', '.join(f'{w:.3f}' for w in warms)} — against a cold cycle "
        f"of {cold:.3f}s: {ratio:.1f}x, under the 10x this clause states. Baseline on "
        f"this branch: cold 1.69 s, warm 0.073 s, 23x. A warm cycle costs "
        f"milliseconds of dict lookups, so a warm cycle whose BEST sample is "
        f"anywhere near the cold one means a section is recomputing on every poll "
        f"regardless of TTL — the 2 s spike in #1204 section 5, and it also means "
        f"the cold test above has been timing the cache-miss path while reading as a "
        f"bound.")
    assert warm < 1.0, (
        f"the best of {len(warms)} warm cycles, with every section cache warm, took "
        f"{warm:.2f}s. The ratio above can be satisfied by a machine where cold and "
        f"warm are both slow; this is the absolute half of the same claim.")


async def test_the_usage_section_publishes_by_skill_24h_beside_by_model_24h():
    """#783 clause 4: the per-skill breakdown reaches the payload a browser
    decodes, and the model breakdown it sits beside is untouched.

    Read through the real route handler, not by calling `_usage()` directly: the
    section is serialised by `_gather` on a worker thread (`dashboard.py:1165`),
    so this is the one assertion that catches a value the JSON encoder refuses
    and a block that never leaves the process. `by_model_24h`'s keys are pinned
    literally, because the frontend types it (`web/src/api.ts:2014`) and the
    clause is that its shape and rows do not change.
    """
    from app import usage_store
    from app.harness import skill_dispatch as sd

    usage_store.record_usage(
        session_id="dash-skill", model="primary", input_tokens=1200,
        output_tokens=60, cache_create=10, cache_read=900,
        skills=sd.skill_deliveries(
            '<skill name="youtube-transcript" score="4.1" excerpt="true">\n'
            "excerpt\n</skill>"),
    )

    payload = await _cold_cycle()
    usage = payload["usage"]
    assert "error" not in usage, f"the usage section errored out: {usage}"

    assert usage["by_model_24h"] == [
        {"model": "primary", "requests": 1, "input_tokens": 1200,
         "output_tokens": 60, "cache_create": 10, "cache_read": 900,
         "cost_usd": 0.0},
    ], usage["by_model_24h"]

    assert usage["by_skill_24h"] == [
        {"skill": "youtube-transcript", "route": "prefetch_excerpt",
         "requests": 1, "input_tokens": 1200, "output_tokens": 60,
         "cache_create": 10, "cache_read": 900},
    ], usage["by_skill_24h"]
    print("usage section: by_model_24h 1 row, by_skill_24h 1 row "
          "(youtube-transcript/prefetch_excerpt)")
